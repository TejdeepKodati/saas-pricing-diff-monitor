"""Core async pricing page fetcher, extractor, and snapshot diff engine.

This module intentionally has zero dependency on the `apify` SDK so it can run
both locally via `src/run_local.py` and inside an Apify Actor via `src/main.py`.
Only Python stdlib, `httpx`, `beautifulsoup4`, and `lxml` are used.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import urllib.robotparser
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Sequence
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "SaasPricingDiffMonitor/0.1 (+https://github.com/TejdeepKodati/saas-pricing-diff-monitor)"
)

ALLOWED_SCHEMES = frozenset({"http", "https"})
IGNORED_LINK_PREFIXES = ("mailto:", "tel:", "javascript:", "data:", "vbscript:", "blob:")

BLOCKED_LOCAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata.goog",
    }
)

NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")

REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
ROBOTS_ALLOW_STATUS_CODES = frozenset({401, 403, 404, 410})

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024
MAX_FEATURES_PER_PLAN = 10
MAX_FEATURE_LENGTH = 160
MAX_PLAN_NAME_LENGTH = 60

NOISE_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "iframe",
        "canvas",
        "template",
        "head",
        "nav",
        "footer",
    }
)

NOISE_ROLES = frozenset(
    {
        "navigation",
        "contentinfo",
        "dialog",
        "alertdialog",
    }
)

NOISE_ATTR_PATTERN = re.compile(
    r"(?:^|[\s_-])("
    r"cookie(?:s|-banner|-consent|-notice|-modal|-popup)?|"
    r"onetrust|cc-banner|gdpr|consent-banner|"
    r"site-header|site-footer|page-footer|navbar|breadcrumb(?:s)?|"
    r"faq|testimonial(?:s)?|review(?:s)?"
    r")(?:$|[\s_-])",
    re.IGNORECASE,
)

PRICING_PROTECT_PATTERN = re.compile(
    r"(?:pricing|price|plan|tier|package|billing|subscription|offer)",
    re.IGNORECASE,
)

CARD_ATTR_PATTERN = re.compile(
    r"(?:^|[\s_-])("
    r"pricing[-_]?card|price[-_]?card|pricing[-_]?tier|price[-_]?tier|"
    r"pricing[-_]?col(?:umn)?|price[-_]?col(?:umn)?|pricing[-_]?box|price[-_]?box|"
    r"pricing[-_]?plan|plan[-_]?card|tier[-_]?card|package[-_]?card|"
    r"pricing[-_]?option|pricing[-_]?item|offer[-_]?card|"
    r"plan|tier|package|card"
    r")(?:$|[\s_-])",
    re.IGNORECASE,
)

PRICING_CONTAINER_PATTERN = re.compile(
    r"(?:^|[\s_-])("
    r"pricing|prices|plans|tiers|packages|billing|subscriptions|"
    r"pricing[-_]?(?:grid|cards|table|tiers|plans|row|list|container|wrapper|section)|"
    r"plan[-_]?(?:grid|cards|list|row|container|wrapper)|"
    r"tier[-_]?(?:grid|cards|list|row|container|wrapper)"
    r")(?:$|[\s_-])",
    re.IGNORECASE,
)

PRICE_ELEMENT_ATTR_PATTERN = re.compile(
    r"(?:^|[\s_-])(price|amount|cost|fee|rate|pricing[-_]?value|plan[-_]?price)(?:$|[\s_-])",
    re.IGNORECASE,
)

PLAN_NAME_ATTR_PATTERN = re.compile(
    r"(?:^|[\s_-])(plan[-_]?(?:name|title|heading)|tier[-_]?(?:name|title)|package[-_]?name|card[-_]?title|title|name)(?:$|[\s_-])",
    re.IGNORECASE,
)

GENERIC_HEADING_PATTERN = re.compile(
    r"^(?:"
    r"pricing|plans|our plans|simple pricing|transparent pricing|"
    r"choose your plan|compare plans|features|all features|"
    r"faq|frequently asked questions|monthly|annual|yearly|"
    r"pricing plans|plans & pricing|plans and pricing|"
    r"subscription plans|ready to get started|get started"
    r")$",
    re.IGNORECASE,
)

CTA_TEXT_PATTERN = re.compile(
    r"^(?:"
    r"get started|start free trial|start trial|sign up|try free|try for free|"
    r"try now|buy now|choose plan|select plan|choose|select|subscribe|"
    r"contact sales|contact us|talk to sales|book a demo|request a demo|"
    r"get a quote|request quote|learn more|see details|view details|"
    r"most popular|best value|recommended|popular|current plan|upgrade|downgrade"
    r")(?:\s+(?:now|free|today))?[!.]?$",
    re.IGNORECASE,
)

CUSTOM_PRICE_PATTERN = re.compile(
    r"\b(?:"
    r"custom(?:\s+pricing|\s+plan|\s+quote)?|"
    r"contact\s+(?:sales|us)|"
    r"talk\s+to\s+(?:sales|us)|"
    r"request\s+(?:a\s+)?quote|"
    r"get\s+(?:a\s+)?quote|"
    r"let'?s\s+talk|"
    r"call\s+for\s+pricing|"
    r"quote\s+on\s+request|"
    r"bespoke\s+pricing"
    r")\b",
    re.IGNORECASE,
)

FREE_PRICE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9-])(?:free[\s-]+forever|always\s+free|free[\s-]+tier|free[\s-]+plan|free)(?![A-Za-z0-9-])",
    re.IGNORECASE,
)

HERO_ATTR_PATTERN = re.compile(
    r"(?:^|[\s_-])(?:hero|jumbotron|banner|masthead)(?:$|[\s_-])",
    re.IGNORECASE,
)

_INLINE_PRICE_TAIL_PATTERN = re.compile(
    r"\s*[-:|]?\s*(?:"
    r"(?:US\$|CA\$|AU\$|NZ\$|C\$|A\$|S\$|Rs\.?|USD|EUR|GBP|INR|CAD|AUD|JPY|CHF|SGD|NZD|SEK|NOK|DKK|\$|\u20ac|\u00a3|\u20b9|\u00a5)\s*\d.*"
    r"|"
    r"\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?\s*(?:USD|EUR|GBP|INR|CAD|AUD|JPY|CHF|SGD|NZD|SEK|NOK|DKK|Rs\.?|\u20ac|\u00a3|\u20b9|\u00a5).*"
    r")$",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_PATTERN = re.compile(r"[.!?;|()\n]|\s+[-]{1,2}\s+|,")
_TRAIL_CLAUSE_STOP_PATTERN = re.compile(r"[.!?;|\n]|\s+[-]{1,2}\s+|\bsave\s+", re.IGNORECASE)
_TRAIL_DISCOUNT_PATTERN = re.compile(
    r"^\s*(?:off|credit|credits|bonus|discount)\b", re.IGNORECASE
)
_BARE_PRICE_PERIOD_PATTERN = re.compile(
    r"(?<![A-Za-z0-9.,$\u20ac\u00a3\u20b9\u00a5])(\d{1,5}(?:\.\d{1,2})?)\s*/\s*(mo|month|yr|year|annum)\b",
    re.IGNORECASE,
)

# Pure ASCII regexes using \uXXXX escapes for non-ASCII currency glyphs.
# Ordered so multi-char prefixes (US$, CA$, Rs.) match before bare $.
CURRENCY_PREFIX_PATTERN = re.compile(
    r"(?P<currency>US\$|CA\$|AU\$|NZ\$|C\$|A\$|S\$|Rs\.?|INR|USD|EUR|GBP|CAD|AUD|JPY|CHF|SGD|NZD|SEK|NOK|DKK|\$|\u20ac|\u00a3|\u20b9|\u00a5)"
    r"\s*"
    r"(?P<amount>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)

CURRENCY_SUFFIX_PATTERN = re.compile(
    r"(?P<amount>\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"\s*"
    r"(?P<currency>(?:USD|EUR|GBP|INR|CAD|AUD|JPY|CHF|SGD|NZD|SEK|NOK|DKK|Rs\.?)(?![A-Za-z0-9])|\u20ac|\u00a3|\u20b9|\u00a5)",
    re.IGNORECASE,
)

DISCOUNT_CONTEXT_PATTERN = re.compile(
    r"\b(?:save|discount|off|worth|credit|credits|up\s+to|over|value|bonus)\b",
    re.IGNORECASE,
)

CURRENCY_SYMBOL_MAP = {
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "\u20ac": "EUR",
    "eur": "EUR",
    "\u00a3": "GBP",
    "gbp": "GBP",
    "\u20b9": "INR",
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "\u00a5": "JPY",
    "jpy": "JPY",
    "ca$": "CAD",
    "c$": "CAD",
    "cad": "CAD",
    "au$": "AUD",
    "a$": "AUD",
    "aud": "AUD",
    "s$": "SGD",
    "sgd": "SGD",
    "nz$": "NZD",
    "nzd": "NZD",
    "chf": "CHF",
    "sek": "SEK",
    "nok": "NOK",
    "dkk": "DKK",
}

ANNUAL_BILLING_PATTERN = re.compile(
    r"(?:/\s*(?:yr|year|annum)\b|\bper\s+year\b|\bbilled\s+(?:annually|yearly)\b|\bannually\b|\byearly\b|\bannual\b)",
    re.IGNORECASE,
)

MONTHLY_BILLING_PATTERN = re.compile(
    r"(?:/\s*(?:mo|month|mth)\b|/\s*(?:user|seat|member|agent)\s*/\s*(?:mo|month)\b|\bper\s+month\b|\bbilled\s+monthly\b|\bmonthly\b)",
    re.IGNORECASE,
)

ONETIME_BILLING_PATTERN = re.compile(
    r"(?:\bone[-\s]?time\b|\blifetime\b|\bpay\s+once\b|\bsingle\s+payment\b|\bper\s+license\b)",
    re.IGNORECASE,
)

UNIT_PATTERN = re.compile(
    r"(?:/\s*(?P<u1>user|seat|member|agent|editor|viewer|host|node|workspace|project|domain|organization|org|team)(?:\s*/|\b)|"
    r"\bper\s+(?P<u2>user|seat|member|agent|editor|viewer|host|node|workspace|project|domain|organization|org|team)\b)",
    re.IGNORECASE,
)

TABLE_FEATURE_HEADER_LABELS = frozenset(
    {"", "feature", "features", "plan", "plans", "compare", "capability", "capabilities", "included"}
)

TABLE_PRICE_ROW_PATTERN = re.compile(
    r"^(?:price|pricing|cost|fee|rate|monthly\s+price|annual\s+price|monthly|annual|starting\s+at)$",
    re.IGNORECASE,
)

TABLE_CHECK_VALUES = frozenset(
    {"\u2713", "\u2714", "\u2705", "yes", "true", "included", "check", "y"}
)

TABLE_NEGATIVE_VALUES = frozenset(
    {"", "-", "--", "\u2014", "\u2013", "\u2717", "\u2718", "\u00d7", "x", "no", "false", "n/a", "na", "none", "not included"}
)

SPA_MARKER_PATTERN = re.compile(
    r"(?:id=['\"](?:__next|root|app|__nuxt)['\"]|data-reactroot|ng-app=)",
    re.IGNORECASE,
)

JSONLD_TARGET_TYPES = frozenset(
    {
        "product",
        "softwareapplication",
        "webapplication",
        "service",
        "offer",
        "aggregateoffer",
    }
)


class UnsafeUrlError(ValueError):
    """Raised when a URL fails scheme or SSRF/private-host safety checks."""


class RobotsDisallowedError(Exception):
    """Raised when a URL or redirect target is disallowed by robots.txt."""

    def __init__(self, url: str) -> None:
        super().__init__(f"Disallowed by robots.txt: {url}")
        self.url = url


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _sanitize_text_ascii(text: str) -> str:
    """Normalize common currency glyphs, spaces, and dashes into portable ASCII."""
    if not text:
        return ""
    replacements = (
        ("\u00a0", " "),
        ("\u20ac", "EUR "),
        ("\u00a3", "GBP "),
        ("\u20b9", "INR "),
        ("\u00a5", "JPY "),
        ("\u2013", "-"),
        ("\u2014", "--"),
        ("\u2018", "'"),
        ("\u2019", "'"),
        ("\u201c", '"'),
        ("\u201d", '"'),
        ("\u2022", "-"),
        ("\u2713", "yes"),
        ("\u2714", "yes"),
        ("\u2705", "yes"),
        ("\u2717", "no"),
        ("\u2718", "no"),
        ("\u00d7", "x"),
    )
    out = text
    for old, new in replacements:
        out = out.replace(old, new)
    # Strip any remaining non-ASCII bytes cleanly to keep outputs strictly ASCII.
    out = out.encode("ascii", errors="ignore").decode("ascii")
    return _collapse_ws(out)


def _normalize_currency(token: str | None) -> str | None:
    if not token:
        return None
    cleaned = token.strip().lower()
    return CURRENCY_SYMBOL_MAP.get(cleaned)


def _parse_price_number(raw: str | int | float | None) -> float | None:
    """Parse numeric price strings across US, UK, and European decimal formats."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val < 0 or val != val:
            return None
        return round(val, 2)

    text = str(raw).strip()
    if not text:
        return None
    text = text.replace(" ", "")

    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            # European format: 1.299,99
            text = text.replace(".", "").replace(",", ".")
        else:
            # Standard format: 1,299.99
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            # European decimal: 29,99
            text = text.replace(",", ".")
        else:
            # Thousands separator: 1,299 or 1,000,000
            text = text.replace(",", "")
    elif "." in text:
        parts = text.split(".")
        if len(parts) > 2:
            # Multiple dots as thousands separators: 1.299.000
            text = text.replace(".", "")

    try:
        val = float(text)
    except ValueError:
        return None
    if val < 0 or val != val:
        return None
    return round(val, 2)


def _format_price_raw(
    price: float | None,
    currency: str | None,
    billing: str,
    unit: str = "",
) -> str:
    if price is None:
        return "Custom" if billing == "custom" else "Unknown"
    if price == 0.0:
        if currency:
            return f"{currency} 0 (free)"
        return "Free"
    num_str = f"{int(price)}" if float(price).is_integer() else f"{price:.2f}"
    prefix = f"{currency} " if currency else ""
    suffix = ""
    if billing == "monthly":
        suffix = "/mo"
    elif billing == "annual":
        suffix = "/yr"
    elif billing == "one-time":
        suffix = " one-time"
    unit_part = f" {unit}" if unit else ""
    return f"{prefix}{num_str}{unit_part}{suffix}".strip()


def _detect_unit(text: str) -> str:
    match = UNIT_PATTERN.search(text or "")
    if not match:
        return ""
    unit = (match.group("u1") or match.group("u2") or "").lower()
    return f"per {unit}" if unit else ""


def _detect_billing(text: str, price: float | None = None) -> str:
    sample = text or ""
    if price == 0.0:
        return "free"
    if ONETIME_BILLING_PATTERN.search(sample):
        return "one-time"
    if ANNUAL_BILLING_PATTERN.search(sample):
        return "annual"
    if MONTHLY_BILLING_PATTERN.search(sample):
        return "monthly"
    if price is None:
        if CUSTOM_PRICE_PATTERN.search(sample):
            return "custom"
        if FREE_PRICE_PATTERN.search(sample):
            return "free"
    return "unknown"


def _is_discount_context(cleaned: str, start: int, end: int) -> bool:
    raw_lead = cleaned[max(0, start - 24) : start]
    segments = _CLAUSE_SPLIT_PATTERN.split(raw_lead)
    clause_lead = segments[-1] if segments else raw_lead
    trail_ctx = cleaned[end : min(len(cleaned), end + 12)]
    return bool(
        DISCOUNT_CONTEXT_PATTERN.search(clause_lead)
        or _TRAIL_DISCOUNT_PATTERN.match(trail_ctx)
    )


def _local_billing_and_unit(
    cleaned: str,
    start: int,
    end: int,
    amount: float | None,
) -> tuple[str, str]:
    raw_trail = cleaned[end : min(len(cleaned), end + 48)]
    trail_stop = _TRAIL_CLAUSE_STOP_PATTERN.search(raw_trail)
    local_trail = raw_trail[: trail_stop.start()] if trail_stop else raw_trail
    local_match_and_trail = cleaned[start:end] + local_trail

    billing = _detect_billing(local_match_and_trail, price=amount)
    unit = _detect_unit(local_match_and_trail)
    if billing == "unknown":
        raw_lead = cleaned[max(0, start - 24) : start]
        lead_segs = _CLAUSE_SPLIT_PATTERN.split(raw_lead)
        local_lead = lead_segs[-1] if lead_segs else raw_lead
        billing = _detect_billing(local_lead + cleaned[start:end], price=amount)
    return billing, unit


def _extract_price_from_text(
    text: str,
    *,
    allow_free_keyword: bool = True,
    allow_custom_keyword: bool = True,
    reject_discount_context: bool = False,
) -> dict[str, Any] | None:
    """Extract a single structured price dict from visible text."""
    cleaned = _collapse_ws(text)
    if not cleaned:
        return None

    for match in CURRENCY_PREFIX_PATTERN.finditer(cleaned):
        if reject_discount_context and _is_discount_context(
            cleaned, match.start(), match.end()
        ):
            continue
        amount = _parse_price_number(match.group("amount"))
        currency = _normalize_currency(match.group("currency"))
        if amount is None:
            continue
        billing, unit = _local_billing_and_unit(
            cleaned, match.start(), match.end(), amount
        )
        return {
            "price": amount,
            "currency": currency,
            "billing": billing,
            "unit": unit,
            "priceRaw": _format_price_raw(amount, currency, billing, unit),
        }

    for match in CURRENCY_SUFFIX_PATTERN.finditer(cleaned):
        if reject_discount_context and _is_discount_context(
            cleaned, match.start(), match.end()
        ):
            continue
        amount = _parse_price_number(match.group("amount"))
        currency = _normalize_currency(match.group("currency"))
        if amount is None:
            continue
        billing, unit = _local_billing_and_unit(
            cleaned, match.start(), match.end(), amount
        )
        return {
            "price": amount,
            "currency": currency,
            "billing": billing,
            "unit": unit,
            "priceRaw": _format_price_raw(amount, currency, billing, unit),
        }

    # Explicit bare number with billing period (e.g., "49/mo" with missing currency).
    for bare_match in _BARE_PRICE_PERIOD_PATTERN.finditer(cleaned):
        if reject_discount_context and _is_discount_context(
            cleaned, bare_match.start(), bare_match.end()
        ):
            continue
        amount = _parse_price_number(bare_match.group(1))
        period_tok = bare_match.group(2).lower()
        if amount is not None:
            if amount == 0.0:
                billing = "free"
            elif period_tok.startswith("y") or period_tok == "annum":
                billing = "annual"
            else:
                billing = "monthly"
            _, unit = _local_billing_and_unit(
                cleaned, bare_match.start(), bare_match.end(), amount
            )
            return {
                "price": amount,
                "currency": None,
                "billing": billing,
                "unit": unit,
                "priceRaw": _format_price_raw(amount, None, billing, unit),
            }

    if allow_custom_keyword and CUSTOM_PRICE_PATTERN.search(cleaned):
        return {
            "price": None,
            "currency": None,
            "billing": "custom",
            "unit": "",
            "priceRaw": "Custom",
        }

    if allow_free_keyword and FREE_PRICE_PATTERN.search(cleaned):
        return {
            "price": 0.0,
            "currency": None,
            "billing": "free",
            "unit": "",
            "priceRaw": "Free",
        }

    return None


def _parse_ipv4_part(part: str) -> int | None:
    if not part:
        return None
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", part):
        return int(part, 16)
    if re.fullmatch(r"0[0-7]+", part):
        return int(part, 8)
    if re.fullmatch(r"0|[1-9][0-9]*", part):
        return int(part, 10)
    return None


def _parse_legacy_ipv4(hostname: str) -> ipaddress.IPv4Address | None:
    """Parse standard and obfuscated IPv4 literals (decimal, hex, octal, short forms)."""
    parts = hostname.split(".")
    if not (1 <= len(parts) <= 4):
        return None

    values: list[int] = []
    for part in parts:
        val = _parse_ipv4_part(part)
        if val is None or val < 0:
            return None
        values.append(val)

    count = len(values)
    if count == 1:
        if values[0] > 0xFFFFFFFF:
            return None
        addr_int = values[0]
    elif count == 2:
        if values[0] > 0xFF or values[1] > 0xFFFFFF:
            return None
        addr_int = (values[0] << 24) | values[1]
    elif count == 3:
        if values[0] > 0xFF or values[1] > 0xFF or values[2] > 0xFFFF:
            return None
        addr_int = (values[0] << 24) | (values[1] << 16) | values[2]
    else:
        if any(v > 0xFF for v in values):
            return None
        addr_int = (
            (values[0] << 24) | (values[1] << 16) | (values[2] << 8) | values[3]
        )

    return ipaddress.IPv4Address(addr_int)


def _is_unsafe_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        elif ip_obj in NAT64_NETWORK:
            embedded = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if _is_unsafe_ip(embedded):
                return True

    return (
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_url_safety(
    url: str,
    *,
    allow_private_hosts: bool = False,
    resolve_dns: bool = True,
) -> None:
    """Validate that a URL is HTTP/HTTPS and does not target non-public hosts.

    Raises UnsafeUrlError if validation fails. Blocks embedded credentials,
    localhost/local/metadata hostnames, non-global literal IPv4/IPv6 addresses
    (including IPv4-mapped IPv6, NAT64 64:ff9b::/96, and legacy obfuscated IPv4
    literals). When `resolve_dns=True` and `allow_private_hosts=False`, live DNS
    resolution fails closed on OSError or non-global resolved IPs.
    """
    if not url or not isinstance(url, str):
        raise UnsafeUrlError("URL must be a non-empty string.")

    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError(f"Unsupported URL scheme: {scheme or 'none'}")

    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeUrlError("URL is missing a hostname.")

    if parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("URLs with embedded credentials are not allowed.")

    if allow_private_hosts:
        return

    if (
        hostname in BLOCKED_LOCAL_HOSTNAMES
        or hostname.endswith(".localhost")
        or hostname.endswith(".local")
    ):
        raise UnsafeUrlError(f"Blocked local hostname: {hostname}")

    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = _parse_legacy_ipv4(hostname)

    if ip_obj is not None:
        if _is_unsafe_ip(ip_obj):
            raise UnsafeUrlError(f"Blocked non-public IP address: {hostname}")
        return

    if not resolve_dns:
        return

    try:
        addr_infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError(
            f"DNS resolution failed for hostname '{hostname}': {exc}"
        ) from exc

    if not addr_infos:
        raise UnsafeUrlError(f"DNS returned no addresses for hostname '{hostname}'.")

    public_seen = False
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = sockaddr[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if _is_unsafe_ip(resolved_ip):
            raise UnsafeUrlError(
                f"Hostname '{hostname}' resolves to non-public IP: {raw_ip}"
            )
        public_seen = True

    if not public_seen:
        raise UnsafeUrlError(
            f"Hostname '{hostname}' did not resolve to any valid public IP."
        )


async def _check_url_safety(
    url: str,
    *,
    allow_private_hosts: bool,
    resolve_dns: bool,
) -> None:
    await asyncio.to_thread(
        validate_url_safety,
        url,
        allow_private_hosts=allow_private_hosts,
        resolve_dns=resolve_dns,
    )


def _build_prepared_url(
    url: str,
    base_url: str | None = None,
    *,
    strip_trailing_slash: bool,
) -> str | None:
    if not url or not isinstance(url, str):
        return None

    raw = url.strip()
    if not raw or raw.startswith("#"):
        return None

    if raw.lower().startswith(IGNORED_LINK_PREFIXES):
        return None

    resolved = urljoin(base_url, raw) if base_url else raw
    parts = urlsplit(resolved)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        return None

    hostname = (parts.hostname or "").strip().lower()
    if not hostname:
        return None

    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt

    # Preserve embedded credentials so validate_url_safety rejects them explicitly.
    if parts.username is not None or parts.password is not None:
        userinfo = parts.username or ""
        if parts.password is not None:
            userinfo = f"{userinfo}:{parts.password}"
        netloc = f"{userinfo}@{netloc}"

    path = parts.path or "/"
    path = re.sub(r"/{2,}", "/", path)
    if strip_trailing_slash and path != "/" and path.endswith("/"):
        path = path.rstrip("/") or "/"

    return urlunsplit((scheme, netloc, path, parts.query, ""))


def normalize_url(url: str, base_url: str | None = None) -> str | None:
    """Normalize a URL into a canonical comparison/deduplication key."""
    return _build_prepared_url(url, base_url=base_url, strip_trailing_slash=True)


def _prepare_fetch_url(url: str, base_url: str | None = None) -> str | None:
    """Prepare a URL for HTTP fetching while preserving trailing slashes."""
    return _build_prepared_url(url, base_url=base_url, strip_trailing_slash=False)


def _get_origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _is_html_content_type(content_type: str, body_sample: str = "") -> bool:
    ct = (content_type or "").lower()
    if "text/html" in ct or "application/xhtml+xml" in ct:
        return True
    if not ct and body_sample:
        head = body_sample[:512].lower()
        return any(tok in head for tok in ("<!doctype html", "<html", "<body", "<main", "<h1"))
    return False


def _looks_like_html_body(text: str) -> bool:
    head = (text or "").lstrip()[:256].lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def _make_disallow_all_parser() -> urllib.robotparser.RobotFileParser:
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(["User-agent: *", "Disallow: /"])
    return rp


async def _safe_fetch_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    allow_private_hosts: bool,
    resolve_dns: bool,
    max_bytes: int,
    abort_if_non_html: bool = False,
    robots_check: Callable[[str], Awaitable[bool]] | None = None,
    max_redirects: int = 5,
    timeout: float = 15.0,
) -> tuple[int, str, str, str, bool]:
    """Stream an HTTP GET response with SSRF-safe redirects and hard byte caps."""
    current_url = url
    for hop in range(max_redirects + 1):
        await _check_url_safety(
            current_url,
            allow_private_hosts=allow_private_hosts,
            resolve_dns=resolve_dns,
        )
        if hop > 0 and robots_check is not None:
            allowed = await robots_check(current_url)
            if not allowed:
                raise RobotsDisallowedError(current_url)

        async with client.stream(
            "GET",
            current_url,
            follow_redirects=False,
            timeout=timeout,
        ) as response:
            status = response.status_code
            content_type = response.headers.get("content-type", "")

            if status in REDIRECT_STATUS_CODES:
                location = response.headers.get("location")
                if not location:
                    return status, content_type, "", current_url, False
                raw_next = urljoin(current_url, location.strip())
                await _check_url_safety(
                    raw_next,
                    allow_private_hosts=allow_private_hosts,
                    resolve_dns=resolve_dns,
                )
                next_url = _prepare_fetch_url(raw_next)
                if next_url is None:
                    raise UnsafeUrlError(f"Blocked invalid redirect target: {location}")
                current_url = next_url
                continue

            if status >= 400:
                return status, content_type, "", current_url, False

            if abort_if_non_html and content_type and not _is_html_content_type(content_type):
                return status, content_type, "", current_url, False

            chunks: list[bytes] = []
            total = 0
            truncated = False
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                remaining = max_bytes - total
                if len(chunk) > remaining:
                    if remaining > 0:
                        chunks.append(chunk[:remaining])
                        total += remaining
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)

            encoding = response.encoding or "utf-8"
            try:
                body = b"".join(chunks).decode(encoding, errors="replace")
            except LookupError:
                body = b"".join(chunks).decode("utf-8", errors="replace")
            return status, content_type, body, current_url, truncated

    raise httpx.TooManyRedirects(f"Exceeded {max_redirects} redirects for {url}")


async def _get_robot_parser(
    client: httpx.AsyncClient,
    origin: str,
    cache: dict[str, urllib.robotparser.RobotFileParser | None],
    *,
    allow_private_hosts: bool,
    resolve_dns: bool,
    timeout: float,
) -> urllib.robotparser.RobotFileParser | None:
    if origin in cache:
        return cache[origin]

    robots_url = f"{origin}/robots.txt"
    parser: urllib.robotparser.RobotFileParser | None = None
    try:
        status, ct, body, _, _ = await _safe_fetch_text(
            client,
            robots_url,
            allow_private_hosts=allow_private_hosts,
            resolve_dns=resolve_dns,
            max_bytes=MAX_ROBOTS_BYTES,
            abort_if_non_html=False,
            timeout=timeout,
        )
        if status == 200 and not _is_html_content_type(ct) and not _looks_like_html_body(body):
            rp = urllib.robotparser.RobotFileParser()
            rp.parse(body.splitlines())
            parser = rp
        elif status in ROBOTS_ALLOW_STATUS_CODES:
            logger.info("robots.txt at %s returned %s; treating as allowed.", robots_url, status)
        elif status == 429 or 500 <= status < 600:
            logger.warning(
                "robots.txt at %s returned %s; treating conservatively as disallowed.",
                robots_url,
                status,
            )
            parser = _make_disallow_all_parser()
        else:
            logger.warning(
                "Unexpected status %s fetching %s; treating as allowed.",
                status,
                robots_url,
            )
    except UnsafeUrlError as exc:
        logger.warning(
            "Unsafe URL fetching %s (%s); failing closed as disallowed.",
            robots_url,
            exc,
        )
        parser = _make_disallow_all_parser()
    except httpx.HTTPError as exc:
        logger.warning("Could not fetch %s (%s); treating as allowed.", robots_url, exc)

    cache[origin] = parser
    return parser


def _tag_attr_blob(tag: Tag) -> str:
    parts: list[str] = []
    classes = tag.get("class")
    if isinstance(classes, list):
        parts.extend(str(c) for c in classes)
    elif classes:
        parts.append(str(classes))
    for attr in ("id", "data-testid", "data-test", "data-plan", "data-tier", "aria-label"):
        val = tag.get(attr)
        if val:
            parts.append(str(val))
    return " ".join(parts)


def _get_jsonld_types(node: dict[str, Any]) -> set[str]:
    raw_type = node.get("@type")
    if isinstance(raw_type, str):
        return {raw_type.lower().split("/")[-1]}
    if isinstance(raw_type, list):
        return {str(t).lower().split("/")[-1] for t in raw_type if t}
    return set()


def _parse_jsonld_billing(offer: dict[str, Any]) -> tuple[str, str]:
    text_hints: list[str] = []
    for key in ("name", "description", "billingDuration", "unitText"):
        val = offer.get(key)
        if isinstance(val, str) and val.strip():
            text_hints.append(val.strip())

    spec = offer.get("priceSpecification")
    specs: list[dict[str, Any]] = []
    if isinstance(spec, dict):
        specs.append(spec)
    elif isinstance(spec, list):
        specs.extend(item for item in spec if isinstance(item, dict))

    for sp in specs:
        for key in ("name", "description", "unitText", "billingDuration"):
            val = sp.get(key)
            if isinstance(val, str) and val.strip():
                text_hints.append(val.strip())
        ref_qty = sp.get("referenceQuantity")
        if isinstance(ref_qty, dict):
            unit_code = str(ref_qty.get("unitCode") or "").upper()
            unit_text = str(ref_qty.get("unitText") or "").lower()
            if unit_code in ("ANN", "YEAR", "YR") or "year" in unit_text or "ann" in unit_text:
                text_hints.append("annual")
            elif unit_code in ("MON", "MONTH", "MO") or "month" in unit_text:
                text_hints.append("monthly")
        duration = str(sp.get("billingDuration") or "").upper()
        if "P1Y" in duration or "P12M" in duration:
            text_hints.append("annual")
        elif "P1M" in duration:
            text_hints.append("monthly")

    combined = " ".join(text_hints)
    return _detect_billing(combined), _detect_unit(combined)


def _extract_jsonld_features(node: dict[str, Any], parent: dict[str, Any] | None = None) -> list[str]:
    candidates: list[str] = []
    for src in (node, parent or {}):
        fl = src.get("featureList")
        if isinstance(fl, list):
            for item in fl:
                cleaned = _sanitize_text_ascii(str(item))
                if cleaned:
                    candidates.append(cleaned[:MAX_FEATURE_LENGTH])
        elif isinstance(fl, str) and fl.strip():
            parts = [p.strip() for p in re.split(r"[\n,;]+", fl) if p.strip()]
            for part in parts:
                cleaned = _sanitize_text_ascii(part)
                if cleaned:
                    candidates.append(cleaned[:MAX_FEATURE_LENGTH])
        if candidates:
            break

    if not candidates:
        desc = node.get("description")
        if isinstance(desc, str) and desc.strip():
            cleaned_desc = _sanitize_text_ascii(desc)
            if 5 <= len(cleaned_desc) <= MAX_FEATURE_LENGTH:
                candidates.append(cleaned_desc)

    deduped: list[str] = []
    seen: set[str] = set()
    for feat in candidates:
        key = feat.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(feat)
        if len(deduped) >= MAX_FEATURES_PER_PLAN:
            break
    return deduped


def _offer_to_plan(offer: dict[str, Any], parent: dict[str, Any] | None = None) -> dict[str, Any] | None:
    types = _get_jsonld_types(offer)
    raw_name = offer.get("name") or (parent.get("name") if parent else None) or "Plan"
    name = _sanitize_text_ascii(str(raw_name))[:MAX_PLAN_NAME_LENGTH]
    if not name:
        name = "Plan"

    spec = offer.get("priceSpecification")
    spec_dict: dict[str, Any] = {}
    if isinstance(spec, dict):
        spec_dict = spec
    elif isinstance(spec, list):
        for item in spec:
            if isinstance(item, dict):
                spec_dict = item
                break

    currency_raw = (
        offer.get("priceCurrency")
        or spec_dict.get("priceCurrency")
        or (parent.get("priceCurrency") if parent else None)
    )
    currency = _normalize_currency(str(currency_raw)) if currency_raw else None
    if currency is None and isinstance(currency_raw, str) and len(currency_raw.strip()) == 3:
        currency = currency_raw.strip().upper()

    price: float | None = None
    price_raw_override = ""

    billing, unit = _parse_jsonld_billing(offer)

    if "aggregateoffer" in types:
        low_price = _parse_price_number(offer.get("lowPrice"))
        high_price = _parse_price_number(offer.get("highPrice"))
        if low_price is not None:
            price = low_price
            if high_price is not None and high_price != low_price:
                cur = f"{currency} " if currency else ""
                lo_s = f"{int(low_price)}" if low_price.is_integer() else f"{low_price:.2f}"
                hi_s = f"{int(high_price)}" if high_price.is_integer() else f"{high_price:.2f}"
                suffix = "/mo" if billing == "monthly" else ("/yr" if billing == "annual" else "")
                price_raw_override = f"{cur}{lo_s}-{hi_s}{suffix}"
        elif high_price is not None:
            price = high_price
    else:
        raw_price = offer.get("price")
        if raw_price is None:
            raw_price = spec_dict.get("price")
        if raw_price is None:
            raw_price = offer.get("lowPrice")
        price = _parse_price_number(raw_price)

    if price == 0.0:
        billing = "free"
    elif price is None and billing == "unknown":
        desc_text = str(offer.get("description") or "")
        if CUSTOM_PRICE_PATTERN.search(f"{name} {desc_text}"):
            billing = "custom"
        elif price_raw_override == "":
            return None

    features = _extract_jsonld_features(offer, parent=parent)
    price_raw = price_raw_override or _format_price_raw(price, currency, billing, unit)

    return {
        "name": name,
        "price": price,
        "currency": currency,
        "billing": billing,
        "priceRaw": price_raw,
        "unit": unit,
        "features": features,
        "source": "json-ld",
    }


def _extract_plans_from_jsonld(soup: BeautifulSoup) -> list[dict[str, Any]]:
    plans: list[dict[str, Any]] = []
    seen_offer_ids: set[int] = set()

    def walk(node: Any, parent: dict[str, Any] | None = None) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, parent=parent)
            return
        if not isinstance(node, dict):
            return

        if "@graph" in node and isinstance(node["@graph"], list):
            walk(node["@graph"], parent=parent)

        types = _get_jsonld_types(node)
        offers = node.get("offers")
        if offers is not None and types.intersection(
            {"product", "softwareapplication", "webapplication", "service"}
        ):
            offer_items = (
                offers
                if isinstance(offers, list)
                else ([offers] if isinstance(offers, dict) else [])
            )
            for off in offer_items:
                if not isinstance(off, dict):
                    continue
                if _get_jsonld_types(off).intersection({"offer", "aggregateoffer"}):
                    walk(off, parent=node)
                elif id(off) not in seen_offer_ids:
                    seen_offer_ids.add(id(off))
                    plan = _offer_to_plan(off, parent=node)
                    if plan:
                        plans.append(plan)
            return

        if types.intersection({"offer", "aggregateoffer"}):
            if id(node) in seen_offer_ids:
                return
            seen_offer_ids.add(id(node))
            if "aggregateoffer" in types and isinstance(node.get("offers"), (list, dict)):
                nested = node.get("offers")
                plans_before = len(plans)
                walk(nested, parent=parent or node)
                if len(plans) > plans_before:
                    return
            plan = _offer_to_plan(node, parent=parent)
            if plan:
                plans.append(plan)
            return

        for key, value in node.items():
            if key in ("@context", "offers"):
                continue
            if isinstance(value, (dict, list)):
                walk(value, parent=node if types else parent)

    for script in soup.find_all("script"):
        script_type = str(script.get("type") or "").lower()
        if "ld+json" not in script_type:
            continue
        raw = script.string or script.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            continue
        walk(payload)

    return plans


def _remove_noise_elements(soup: BeautifulSoup) -> None:
    for tag in list(soup.find_all(list(NOISE_TAGS))):
        tag.decompose()

    for tag in list(soup.find_all(True)):
        if getattr(tag, "attrs", None) is None:
            continue
        if tag.name in ("html", "body", "main"):
            continue
        role = str(tag.get("role") or "").lower()
        blob = _tag_attr_blob(tag)
        if role in NOISE_ROLES or (blob and NOISE_ATTR_PATTERN.search(blob)):
            # Never strip a wrapper that holds pricing structures.
            if tag.name in ("section", "article") and PRICING_PROTECT_PATTERN.search(blob):
                continue
            if tag.find(attrs={"class": PRICING_CONTAINER_PATTERN}):
                continue
            tag.decompose()


def _clean_plan_name(raw: str) -> str:
    text = _sanitize_text_ascii(raw)
    text = re.sub(r"\s*(?:#|\u00b6)+$", "", text).strip()
    # Strip trailing badges like "Popular" when concatenated directly.
    text = re.sub(r"\s+(?:most popular|popular|best value|recommended)$", "", text, flags=re.IGNORECASE).strip()
    return text


def _strip_inline_price_from_label(raw: str) -> str:
    return _INLINE_PRICE_TAIL_PATTERN.sub("", raw).strip()


def _extract_card_plan_name(card: Tag) -> str | None:
    # Prefer heading elements first.
    for heading in card.find_all(["h2", "h3", "h4", "h1"]):
        name = _clean_plan_name(heading.get_text(" ", strip=True))
        if not name or len(name) > MAX_PLAN_NAME_LENGTH or name.endswith("?"):
            continue
        if GENERIC_HEADING_PATTERN.match(name) or CTA_TEXT_PATTERN.match(name):
            continue
        if _extract_price_from_text(name, allow_free_keyword=False, allow_custom_keyword=False):
            # If the heading itself embeds the price (e.g. "Pro - $49" or "Starter 9 EUR/mo"), strip it.
            stripped = _strip_inline_price_from_label(name)
            if stripped and not GENERIC_HEADING_PATTERN.match(stripped):
                return stripped
            continue
        return name

    # Fallback: explicit name/title class or data attribute.
    for elem in card.find_all(True):
        blob = _tag_attr_blob(elem)
        if blob and PLAN_NAME_ATTR_PATTERN.search(blob):
            name = _clean_plan_name(elem.get_text(" ", strip=True))
            if (
                name
                and len(name) <= MAX_PLAN_NAME_LENGTH
                and not name.endswith("?")
                and not GENERIC_HEADING_PATTERN.match(name)
                and not CTA_TEXT_PATTERN.match(name)
            ):
                return name

    data_plan = card.get("data-plan") or card.get("data-tier")
    if data_plan:
        name = _clean_plan_name(str(data_plan))
        if name and len(name) <= MAX_PLAN_NAME_LENGTH:
            return name

    return None


def _extract_card_price(card: Tag, plan_name: str) -> dict[str, Any] | None:
    # Pass 1: Elements explicitly labeled as price/amount/cost/rate.
    price_elems: list[Tag] = []
    for elem in card.find_all(True):
        if elem.name in ("li", "ul", "ol", "a", "button"):
            continue
        blob = _tag_attr_blob(elem)
        if blob and PRICE_ELEMENT_ATTR_PATTERN.search(blob):
            price_elems.append(elem)

    # Prefer leaf-ish price elements to avoid concatenating unrelated text.
    for elem in price_elems:
        text = _collapse_ws(elem.get_text(" ", strip=True))
        if not text or len(text) > 120:
            continue
        parsed = _extract_price_from_text(
            text,
            allow_free_keyword=True,
            allow_custom_keyword=True,
            reject_discount_context=True,
        )
        if parsed is not None:
            # Check parent text for billing cadence if the price element only held "$49".
            if parsed["billing"] == "unknown" and isinstance(elem.parent, Tag):
                parent_txt = _collapse_ws(elem.parent.get_text(" ", strip=True))
                if len(parent_txt) <= 140:
                    billing = _detect_billing(parent_txt, price=parsed["price"])
                    unit = parsed["unit"] or _detect_unit(parent_txt)
                    if billing != "unknown":
                        parsed["billing"] = billing
                        parsed["unit"] = unit
                        parsed["priceRaw"] = _format_price_raw(
                            parsed["price"], parsed["currency"], billing, unit
                        )
            return parsed

    # Pass 2: Non-list short text blocks inside the card.
    non_list_texts: list[str] = []
    for elem in card.find_all(["p", "div", "span", "strong", "b"]):
        if elem.find_parent(["ul", "ol", "a", "button"]):
            continue
        if elem.find(["ul", "ol"]):
            continue
        txt = _collapse_ws(elem.get_text(" ", strip=True))
        if not txt or len(txt) > 90:
            continue
        non_list_texts.append(txt)

    # First look for explicit numeric prices, avoiding discount snippets.
    for txt in non_list_texts:
        parsed = _extract_price_from_text(
            txt,
            allow_free_keyword=False,
            allow_custom_keyword=False,
            reject_discount_context=True,
        )
        if parsed is not None:
            return parsed

    # Next look for explicit custom / contact sales text.
    combined_header = " ".join(non_list_texts[:6])
    if CUSTOM_PRICE_PATTERN.search(combined_header):
        return {
            "price": None,
            "currency": None,
            "billing": "custom",
            "unit": "",
            "priceRaw": "Custom",
        }

    # Check if the card CTA says "Contact sales" and plan name hints enterprise/custom.
    card_text_all = _collapse_ws(card.get_text(" ", strip=True))
    if ("enterprise" in plan_name.lower() or "custom" in plan_name.lower()) and CUSTOM_PRICE_PATTERN.search(card_text_all):
        return {
            "price": None,
            "currency": None,
            "billing": "custom",
            "unit": "",
            "priceRaw": "Custom",
        }

    # Finally look for Free tier.
    if FREE_PRICE_PATTERN.search(plan_name) or FREE_PRICE_PATTERN.search(combined_header):
        return {
            "price": 0.0,
            "currency": None,
            "billing": "free",
            "unit": "",
            "priceRaw": "Free",
        }

    return None


def _extract_card_features(card: Tag) -> list[str]:
    features: list[str] = []
    seen: set[str] = set()
    for li in card.find_all("li"):
        if li.find_parent(["a", "button"]):
            continue
        text = _sanitize_text_ascii(li.get_text(" ", strip=True))
        if not text or len(text) < 2:
            continue
        if CTA_TEXT_PATTERN.match(text):
            continue
        if len(text) > MAX_FEATURE_LENGTH:
            text = text[: MAX_FEATURE_LENGTH - 3].rstrip() + "..."
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        features.append(text)
        if len(features) >= MAX_FEATURES_PER_PLAN:
            break
    return features


def _parse_card_candidate(card: Tag) -> dict[str, Any] | None:
    blob = _tag_attr_blob(card)
    h1_tag = card.find("h1")
    if h1_tag is not None:
        if blob and HERO_ATTR_PATTERN.search(blob):
            return None
        for anc in h1_tag.parents:
            if anc is card:
                break
            if isinstance(anc, Tag) and HERO_ATTR_PATTERN.search(_tag_attr_blob(anc)):
                return None
    text_len = len(_collapse_ws(card.get_text(" ", strip=True)))
    if text_len < 10 or text_len > 4000:
        return None
    name = _extract_card_plan_name(card)
    if not name:
        return None
    price_info = _extract_card_price(card, name)
    if price_info is None:
        return None
    features = _extract_card_features(card)

    # Filter out generic non-pricing promo cards that accidentally mention "free".
    if (
        price_info["billing"] == "free"
        and price_info["currency"] is None
        and not features
        and not FREE_PRICE_PATTERN.search(name)
        and not PRICE_ELEMENT_ATTR_PATTERN.search(_tag_attr_blob(card))
    ):
        return None

    return {
        "name": name,
        "price": price_info["price"],
        "currency": price_info["currency"],
        "billing": price_info["billing"],
        "priceRaw": price_info["priceRaw"],
        "unit": price_info["unit"],
        "features": features,
        "source": "pricing-card",
    }


def _extract_plans_from_cards(soup: BeautifulSoup) -> list[dict[str, Any]]:
    raw_candidates: list[Tag] = []
    seen_ids: set[int] = set()

    def add_candidate(tag: Tag) -> None:
        tid = id(tag)
        if tid in seen_ids:
            return
        seen_ids.add(tid)
        raw_candidates.append(tag)

    # Source A: Elements whose class/id/data-* looks like a pricing card/tier.
    for tag in soup.find_all(["section", "article", "div", "li"]):
        if tag.name == "li" and tag.find_parent("ul") and tag.find_parent(attrs={"class": CARD_ATTR_PATTERN}):
            continue
        blob = _tag_attr_blob(tag)
        if blob and CARD_ATTR_PATTERN.search(blob):
            add_candidate(tag)

    # Source B: Direct children of obvious pricing grid/row containers.
    for container in soup.find_all(["section", "article", "div", "ul"]):
        blob = _tag_attr_blob(container)
        if not blob or not PRICING_CONTAINER_PATTERN.search(blob):
            continue
        children = [
            c
            for c in container.children
            if isinstance(c, Tag) and c.name in ("div", "article", "section", "li")
        ]
        if len(children) >= 2:
            parsed_children = [c for c in children if _parse_card_candidate(c) is not None]
            if len(parsed_children) >= 2:
                for child in parsed_children:
                    add_candidate(child)

    # Keep only valid leaf-level plan cards (skip outer wrappers containing >=2 cards).
    valid_map: dict[int, tuple[Tag, dict[str, Any]]] = {}
    for tag in raw_candidates:
        plan = _parse_card_candidate(tag)
        if plan is not None:
            valid_map[id(tag)] = (tag, plan)

    plans: list[dict[str, Any]] = []
    valid_ids = set(valid_map.keys())
    for tid, (tag, plan) in valid_map.items():
        # If this tag contains another valid plan-card descendant, skip the outer wrapper.
        has_valid_descendant = any(
            id(desc) in valid_ids and id(desc) != tid
            for desc in tag.find_all(["section", "article", "div", "li"])
        )
        if has_valid_descendant:
            continue
        plans.append(plan)

    return plans


def _extract_table_rows(table: Tag) -> list[list[str]]:
    rows: list[list[str]] = []
    sections: list[Tag] = []
    for child in table.children:
        if isinstance(child, Tag):
            if child.name in ("thead", "tbody", "tfoot"):
                sections.append(child)
            elif child.name == "tr":
                sections.append(table)
                break

    if not sections:
        tr_tags = table.find_all("tr")
    elif sections == [table]:
        tr_tags = [c for c in table.children if isinstance(c, Tag) and c.name == "tr"]
    else:
        tr_tags = []
        for sec in sections:
            for c in sec.children:
                if isinstance(c, Tag) and c.name == "tr":
                    tr_tags.append(c)

    for tr in tr_tags:
        cells = [c for c in tr.children if isinstance(c, Tag) and c.name in ("th", "td")]
        if not cells:
            continue
        expanded: list[str] = []
        for cell in cells:
            cell_text = _collapse_ws(cell.get_text(" ", strip=True))
            raw_colspan = cell.get("colspan")
            span = 1
            if raw_colspan is not None:
                try:
                    span = max(1, min(20, int(str(raw_colspan).strip())))
                except (TypeError, ValueError):
                    span = 1
            expanded.extend([cell_text] * span)
        rows.append(expanded)
    return rows


def _extract_plans_from_tables(soup: BeautifulSoup) -> list[dict[str, Any]]:
    all_plans: list[dict[str, Any]] = []

    for table in soup.find_all("table"):
        rows = _extract_table_rows(table)
        if len(rows) < 2:
            continue

        header_row = rows[0]
        if len(header_row) < 2:
            continue

        first_col_label = header_row[0].strip().lower()
        start_col = 1 if first_col_label in TABLE_FEATURE_HEADER_LABELS or len(header_row) >= 3 else 0

        plan_cols: list[tuple[int, str, dict[str, Any] | None]] = []
        for idx in range(start_col, len(header_row)):
            raw_hdr = header_row[idx]
            if not raw_hdr:
                continue
            inline_price = _extract_price_from_text(
                raw_hdr,
                allow_free_keyword=False,
                allow_custom_keyword=False,
            )
            name = raw_hdr
            if inline_price is not None:
                name = _strip_inline_price_from_label(raw_hdr)
            name = _clean_plan_name(name)
            if not name or len(name) > MAX_PLAN_NAME_LENGTH:
                continue
            if name.lower() in TABLE_FEATURE_HEADER_LABELS:
                continue
            plan_cols.append((idx, name, inline_price))

        if len(plan_cols) < 2:
            continue

        price_row_idx: int | None = None
        col_prices: dict[int, dict[str, Any]] = {
            idx: p for idx, _, p in plan_cols if p is not None
        }

        if len(col_prices) < 2:
            for r_idx, row in enumerate(rows[1:], start=1):
                row_label = row[0].strip().lower() if start_col == 1 and row else ""
                is_labeled_price = bool(row_label and TABLE_PRICE_ROW_PATTERN.match(row_label))
                matches: dict[int, dict[str, Any]] = {}
                for col_idx, _, _ in plan_cols:
                    if col_idx >= len(row):
                        continue
                    parsed = _extract_price_from_text(
                        row[col_idx],
                        allow_free_keyword=True,
                        allow_custom_keyword=True,
                    )
                    if parsed is not None:
                        matches[col_idx] = parsed
                if (is_labeled_price and len(matches) >= 1) or len(matches) >= 2:
                    price_row_idx = r_idx
                    col_prices = matches
                    break

        if len(col_prices) < 2:
            # Not a recognizable pricing comparison table.
            continue

        for col_idx, plan_name, _ in plan_cols:
            price_info = col_prices.get(col_idx)
            if price_info is None:
                continue
            features: list[str] = []
            seen: set[str] = set()
            for r_idx, row in enumerate(rows[1:], start=1):
                if r_idx == price_row_idx:
                    continue
                if col_idx >= len(row):
                    continue
                row_label = _sanitize_text_ascii(row[0]) if start_col == 1 and row else ""
                cell_raw = row[col_idx].strip()
                cell_lower = cell_raw.lower()
                if cell_lower in TABLE_NEGATIVE_VALUES:
                    continue
                if cell_lower in TABLE_CHECK_VALUES:
                    feat = row_label
                else:
                    cell_clean = _sanitize_text_ascii(cell_raw)
                    feat = f"{row_label}: {cell_clean}" if row_label else cell_clean
                if not feat or len(feat) < 2:
                    continue
                if len(feat) > MAX_FEATURE_LENGTH:
                    feat = feat[: MAX_FEATURE_LENGTH - 3].rstrip() + "..."
                fkey = feat.lower()
                if fkey in seen:
                    continue
                seen.add(fkey)
                features.append(feat)
                if len(features) >= MAX_FEATURES_PER_PLAN:
                    break

            all_plans.append(
                {
                    "name": plan_name,
                    "price": price_info["price"],
                    "currency": price_info["currency"],
                    "billing": price_info["billing"],
                    "priceRaw": price_info["priceRaw"],
                    "unit": price_info["unit"],
                    "features": features,
                    "source": "pricing-table",
                }
            )

    return all_plans


def _plan_dedupe_key(plan: dict[str, Any]) -> tuple[str, str, float | None, str | None]:
    return (
        _collapse_ws(str(plan.get("name") or "")).lower(),
        str(plan.get("billing") or "unknown").lower(),
        plan.get("price"),
        plan.get("currency"),
    )


def _merge_and_dedupe_plans(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    source_rank = {"json-ld": 3, "pricing-card": 2, "pricing-table": 1}
    merged: dict[tuple[str, str, float | None, str | None], dict[str, Any]] = {}

    for plan in plans:
        key = _plan_dedupe_key(plan)
        if key not in merged:
            merged[key] = {
                "name": _sanitize_text_ascii(str(plan.get("name") or "Plan")),
                "price": plan.get("price"),
                "currency": plan.get("currency"),
                "billing": plan.get("billing") or "unknown",
                "priceRaw": _sanitize_text_ascii(str(plan.get("priceRaw") or "")),
                "unit": _sanitize_text_ascii(str(plan.get("unit") or "")),
                "features": list(plan.get("features") or []),
                "source": plan.get("source") or "pricing-card",
            }
        else:
            existing = merged[key]
            # Merge unique features so JSON-LD plans can enrich with HTML card bullets.
            existing_keys = {f.lower() for f in existing["features"]}
            for feat in plan.get("features") or []:
                if feat.lower() not in existing_keys and len(existing["features"]) < MAX_FEATURES_PER_PLAN:
                    existing["features"].append(feat)
                    existing_keys.add(feat.lower())
            if source_rank.get(plan.get("source", ""), 0) > source_rank.get(existing["source"], 0):
                existing["source"] = plan["source"]
            if not existing["unit"] and plan.get("unit"):
                existing["unit"] = _sanitize_text_ascii(str(plan["unit"]))

    result = list(merged.values())
    result.sort(
        key=lambda p: (
            0 if p["price"] is not None else 1,
            float(p["price"]) if p["price"] is not None else 0.0,
            str(p["name"]).lower(),
            str(p["billing"]),
        )
    )
    return result


def extract_pricing_from_html(html: str, url: str) -> dict[str, Any]:
    """Extract structured SaaS pricing plans, confidence, and issues from HTML."""
    raw_html = html or ""
    try:
        soup = BeautifulSoup(raw_html, "lxml")
    except Exception:
        soup = BeautifulSoup(raw_html, "html.parser")

    title = ""
    if soup.title and soup.title.string:
        title = _sanitize_text_ascii(soup.title.string)

    description = ""
    meta_desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta_desc is None:
        meta_desc = soup.find("meta", attrs={"property": re.compile(r"^og:description$", re.I)})
    if meta_desc is not None and meta_desc.get("content"):
        description = _sanitize_text_ascii(str(meta_desc.get("content")))

    # Strategy 1: JSON-LD structured offers before stripping <script> tags.
    jsonld_plans = _extract_plans_from_jsonld(soup)

    # Strip noise elements before heuristic DOM inspection.
    _remove_noise_elements(soup)

    h1 = ""
    h1_tag = soup.find("h1")
    if h1_tag is not None:
        h1 = _sanitize_text_ascii(h1_tag.get_text(" ", strip=True))

    visible_text = _collapse_ws(soup.get_text(" ", strip=True))
    visible_word_count = len(visible_text.split()) if visible_text else 0

    # Strategy 2: Heuristic pricing card / tier detector.
    card_plans = _extract_plans_from_cards(soup)

    # Strategy 3: Pricing table fallback.
    table_plans = _extract_plans_from_tables(soup) if len(jsonld_plans) + len(card_plans) < 2 else []

    combined: list[dict[str, Any]] = []
    if jsonld_plans:
        combined.extend(jsonld_plans)
    if card_plans:
        combined.extend(card_plans)
    if table_plans:
        combined.extend(table_plans)

    plans = _merge_and_dedupe_plans(combined)

    sources_used = sorted({p["source"] for p in plans})
    if not sources_used:
        extraction_strategy = "none"
    elif len(sources_used) == 1:
        extraction_strategy = sources_used[0]
    else:
        extraction_strategy = "mixed"

    currencies = sorted({p["currency"] for p in plans if p.get("currency")})
    has_free_tier = any(
        p["billing"] == "free" or (p["price"] is not None and p["price"] == 0.0)
        for p in plans
    )
    has_enterprise_custom = any(
        p["billing"] == "custom"
        or ("enterprise" in p["name"].lower() and p["price"] is None)
        for p in plans
    )

    issues: list[str] = []
    if not plans:
        issues.append("no-plans-detected")
        if visible_word_count < 80 or (
            SPA_MARKER_PATTERN.search(raw_html) and visible_word_count < 150
        ):
            issues.append("js-rendered-likely")
    else:
        if any(p["price"] is not None and p["price"] > 0 and not p["currency"] for p in plans):
            issues.append("missing-currency")
        if all(p["price"] is None for p in plans):
            issues.append("partial-pricing")

    priced_count = sum(1 for p in plans if p["price"] is not None)
    if not plans:
        confidence = "low"
        issues.append("low-confidence")
    elif jsonld_plans and priced_count >= 1 and "missing-currency" not in issues:
        confidence = "high"
    elif len(plans) >= 2 and priced_count >= 1 and "missing-currency" not in issues:
        confidence = "high"
    else:
        confidence = "medium"

    return {
        "url": url,
        "title": title,
        "h1": h1,
        "description": description,
        "plans": plans,
        "planCount": len(plans),
        "currencies": currencies,
        "hasFreeTier": has_free_tier,
        "hasEnterpriseCustom": has_enterprise_custom,
        "extractionStrategy": extraction_strategy,
        "extractionConfidence": confidence,
        "issues": issues,
    }


def _is_valid_snapshot_page(page: dict[str, Any]) -> bool:
    if not isinstance(page, dict) or not page.get("url"):
        return False
    status = page.get("status")
    if status is not None and (
        isinstance(status, bool) or not isinstance(status, int) or not (200 <= status < 300)
    ):
        return False
    issues = set(page.get("issues") or [])
    if issues.intersection({"non-html", "robots-disallowed", "unsafe-url"}):
        return False
    return True


def _normalize_feature_key(text: str) -> str:
    cleaned = _collapse_ws(text).lower()
    return cleaned.rstrip(".;:")


def compute_pricing_diff(
    previous_snapshot: dict[str, Any] | None,
    current_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Compute a deterministic diff between a baseline snapshot and the current snapshot."""
    current_captured_at = (
        current_snapshot.get("capturedAt") if isinstance(current_snapshot, dict) else None
    )
    if not isinstance(previous_snapshot, dict) or not isinstance(
        previous_snapshot.get("pages"), list
    ):
        return {
            "comparedAgainstBaseline": False,
            "previousCapturedAt": None,
            "currentCapturedAt": current_captured_at,
            "addedPages": [],
            "removedPages": [],
            "skippedComparisonUrls": [],
            "pagesChanged": 0,
            "totalChanges": 0,
            "pages": [],
        }

    prev_pages_map: dict[str, dict[str, Any]] = {}
    for page in previous_snapshot.get("pages") or []:
        if not _is_valid_snapshot_page(page):
            continue
        key = normalize_url(str(page["url"])) or str(page["url"])
        prev_pages_map[key] = page

    curr_pages_map: dict[str, dict[str, Any]] = {}
    skipped_comparison_urls: list[str] = []
    for page in current_snapshot.get("pages") or []:
        if not isinstance(page, dict) or not page.get("url"):
            continue
        key = normalize_url(str(page["url"])) or str(page["url"])
        if not _is_valid_snapshot_page(page):
            skipped_comparison_urls.append(key)
            continue
        curr_pages_map[key] = page

    skipped_set = set(skipped_comparison_urls)
    added_pages = sorted(key for key in curr_pages_map if key not in prev_pages_map)
    removed_pages = sorted(
        key for key in prev_pages_map if key not in curr_pages_map and key not in skipped_set
    )
    matched_urls = sorted(key for key in curr_pages_map if key in prev_pages_map)

    page_diffs: list[dict[str, Any]] = []
    pages_changed = 0
    total_changes = len(added_pages) + len(removed_pages)

    for url_key in matched_urls:
        old_plans = list(prev_pages_map[url_key].get("plans") or [])
        new_plans = list(curr_pages_map[url_key].get("plans") or [])

        # Pass 1: Match by normalized (name, billing).
        old_by_exact: dict[tuple[str, str], dict[str, Any]] = {}
        new_by_exact: dict[tuple[str, str], dict[str, Any]] = {}
        for p in old_plans:
            pk = (
                _collapse_ws(str(p.get("name") or "")).lower(),
                str(p.get("billing") or "unknown").lower(),
            )
            old_by_exact.setdefault(pk, p)
        for p in new_plans:
            pk = (
                _collapse_ws(str(p.get("name") or "")).lower(),
                str(p.get("billing") or "unknown").lower(),
            )
            new_by_exact.setdefault(pk, p)

        matched_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        unmatched_old_keys: list[tuple[str, str]] = []
        unmatched_new_keys: list[tuple[str, str]] = []

        for pk, old_p in old_by_exact.items():
            if pk in new_by_exact:
                matched_pairs.append((old_p, new_by_exact[pk]))
            else:
                unmatched_old_keys.append(pk)
        for pk in new_by_exact:
            if pk not in old_by_exact:
                unmatched_new_keys.append(pk)

        # Pass 2: Match remaining plans sharing a unique normalized name (catches billing changes).
        rem_old_by_name: dict[str, list[tuple[str, str]]] = {}
        rem_new_by_name: dict[str, list[tuple[str, str]]] = {}
        for pk in unmatched_old_keys:
            rem_old_by_name.setdefault(pk[0], []).append(pk)
        for pk in unmatched_new_keys:
            rem_new_by_name.setdefault(pk[0], []).append(pk)

        consumed_old: set[tuple[str, str]] = set()
        consumed_new: set[tuple[str, str]] = set()
        for name_key, old_keys in rem_old_by_name.items():
            new_keys = rem_new_by_name.get(name_key) or []
            if len(old_keys) == 1 and len(new_keys) == 1:
                ok = old_keys[0]
                nk = new_keys[0]
                matched_pairs.append((old_by_exact[ok], new_by_exact[nk]))
                consumed_old.add(ok)
                consumed_new.add(nk)

        plans_added = [
            new_by_exact[pk] for pk in unmatched_new_keys if pk not in consumed_new
        ]
        plans_removed = [
            old_by_exact[pk] for pk in unmatched_old_keys if pk not in consumed_old
        ]

        price_changes: list[dict[str, Any]] = []
        feature_changes: list[dict[str, Any]] = []

        for old_p, new_p in matched_pairs:
            old_price = old_p.get("price")
            new_price = new_p.get("price")
            old_cur = old_p.get("currency")
            new_cur = new_p.get("currency")
            old_bill = str(old_p.get("billing") or "unknown")
            new_bill = str(new_p.get("billing") or "unknown")
            plan_name = str(new_p.get("name") or old_p.get("name") or "Plan")

            old_is_num = not isinstance(old_price, bool) and isinstance(
                old_price, (int, float)
            )
            new_is_num = not isinstance(new_price, bool) and isinstance(
                new_price, (int, float)
            )
            both_numeric = old_is_num and new_is_num
            price_changed = False
            change_type = ""
            delta: float | None = None
            pct_change: float | None = None

            if both_numeric:
                old_f = float(old_price)
                new_f = float(new_price)
                if old_cur != new_cur and (old_cur or new_cur):
                    price_changed = True
                    change_type = "currency-change"
                elif abs(new_f - old_f) > 1e-9:
                    price_changed = True
                    delta = round(new_f - old_f, 2)
                    pct_change = (
                        round(((new_f - old_f) / old_f) * 100.0, 2)
                        if old_f != 0.0
                        else None
                    )
                    change_type = "increase" if new_f > old_f else "decrease"
                elif old_bill != new_bill:
                    price_changed = True
                    delta = 0.0
                    pct_change = 0.0
                    change_type = "billing-change"
            elif old_is_num and not new_is_num:
                price_changed = True
                change_type = "became-custom"
            elif not old_is_num and new_is_num:
                price_changed = True
                change_type = "became-priced"
            elif old_bill != new_bill:
                price_changed = True
                change_type = "billing-change"

            if price_changed:
                price_changes.append(
                    {
                        "planName": plan_name,
                        "oldPrice": old_price,
                        "newPrice": new_price,
                        "delta": delta,
                        "pctChange": pct_change,
                        "oldCurrency": old_cur,
                        "currency": new_cur or old_cur,
                        "oldBilling": old_bill,
                        "billing": new_bill,
                        "changeType": change_type,
                    }
                )

            old_feat_map = {
                _normalize_feature_key(str(f)): str(f)
                for f in (old_p.get("features") or [])
                if str(f).strip()
            }
            new_feat_map = {
                _normalize_feature_key(str(f)): str(f)
                for f in (new_p.get("features") or [])
                if str(f).strip()
            }
            added_feats = [new_feat_map[k] for k in sorted(new_feat_map) if k not in old_feat_map]
            removed_feats = [old_feat_map[k] for k in sorted(old_feat_map) if k not in new_feat_map]
            if added_feats or removed_feats:
                feature_changes.append(
                    {
                        "planName": plan_name,
                        "billing": new_bill,
                        "added": added_feats,
                        "removed": removed_feats,
                    }
                )

        plans_added.sort(key=lambda p: str(p.get("name") or "").lower())
        plans_removed.sort(key=lambda p: str(p.get("name") or "").lower())
        price_changes.sort(key=lambda p: (str(p.get("planName") or "").lower(), str(p.get("billing") or "")))
        feature_changes.sort(key=lambda p: (str(p.get("planName") or "").lower(), str(p.get("billing") or "")))

        has_changes = bool(plans_added or plans_removed or price_changes or feature_changes)
        page_change_count = (
            len(plans_added)
            + len(plans_removed)
            + len(price_changes)
            + sum(len(fc["added"]) + len(fc["removed"]) for fc in feature_changes)
        )
        if has_changes:
            pages_changed += 1
            total_changes += page_change_count

        page_diffs.append(
            {
                "url": curr_pages_map[url_key]["url"],
                "hasChanges": has_changes,
                "plansAdded": plans_added,
                "plansRemoved": plans_removed,
                "priceChanges": price_changes,
                "featureChanges": feature_changes,
            }
        )

    return {
        "comparedAgainstBaseline": True,
        "previousCapturedAt": previous_snapshot.get("capturedAt"),
        "currentCapturedAt": current_captured_at,
        "addedPages": added_pages,
        "removedPages": removed_pages,
        "skippedComparisonUrls": sorted(skipped_set),
        "pagesChanged": pages_changed,
        "totalChanges": total_changes,
        "pages": page_diffs,
    }


def _escape_md_cell(text: str) -> str:
    return _sanitize_text_ascii(text).replace("|", "\\|")


def _render_page_plans_markdown(page: dict[str, Any]) -> str:
    plans = page.get("plans") or []
    if not plans:
        return "No pricing plans detected."
    lines = [
        "| Plan | Price | Currency | Billing | Source |",
        "| --- | --- | --- | --- | --- |",
    ]
    for plan in plans:
        price_val = plan.get("price")
        if price_val is None:
            price_str = "Custom" if plan.get("billing") == "custom" else "N/A"
        elif float(price_val).is_integer():
            price_str = str(int(price_val))
        else:
            price_str = f"{float(price_val):.2f}"
        lines.append(
            "| "
            + " | ".join(
                [
                    _escape_md_cell(str(plan.get("name") or "Plan")),
                    price_str,
                    _escape_md_cell(str(plan.get("currency") or "-")),
                    _escape_md_cell(str(plan.get("billing") or "unknown")),
                    _escape_md_cell(str(plan.get("source") or "-")),
                ]
            )
            + " |"
        )
    return "\n".join(lines)


def render_markdown_report(
    current_snapshot: dict[str, Any],
    diff_report: dict[str, Any],
) -> str:
    """Render a concise, shareable pure-ASCII Markdown pricing & diff report."""
    def _a(value: Any) -> str:
        return _sanitize_text_ascii(str(value)) if value is not None else ""

    lines: list[str] = [
        "# SaaS Pricing & Plan Diff Report",
        "",
        f"- **Captured At:** {_a(current_snapshot.get('capturedAt') or 'unknown')}",
        f"- **Pages Monitored:** {current_snapshot.get('pagesMonitored', 0)}",
        f"- **Pages Succeeded:** {current_snapshot.get('pagesSucceeded', 0)}",
        f"- **Pages Failed:** {current_snapshot.get('pagesFailed', 0)}",
        f"- **Total Plans Extracted:** {current_snapshot.get('totalPlans', 0)}",
        f"- **Compared Against Baseline:** {'Yes' if diff_report.get('comparedAgainstBaseline') else 'No'}",
        f"- **Pages Changed:** {diff_report.get('pagesChanged', 0)}",
        f"- **Total Changes:** {diff_report.get('totalChanges', 0)}",
        "",
        "## Diff Highlights",
        "",
    ]

    if not diff_report.get("comparedAgainstBaseline"):
        lines.append(
            "Baseline captured. Provide this run's `pricing-snapshot.json` on the next run "
            "(or configure `persistSnapshotStoreName`) to detect price, plan, and feature diffs."
        )
    elif diff_report.get("totalChanges", 0) == 0:
        lines.append("No pricing, plan, or feature changes detected against the baseline snapshot.")
    else:
        for added_url in diff_report.get("addedPages") or []:
            lines.append(f"- **[PAGE ADDED]** {_a(added_url)}")
        for removed_url in diff_report.get("removedPages") or []:
            lines.append(f"- **[PAGE REMOVED]** {_a(removed_url)}")
        for p_diff in diff_report.get("pages") or []:
            if not p_diff.get("hasChanges"):
                continue
            url = _a(p_diff.get("url"))
            for plan in p_diff.get("plansAdded") or []:
                lines.append(
                    f"- **[PLAN ADDED]** {url} -> {_a(plan.get('name'))} ({_a(plan.get('priceRaw'))})"
                )
            for plan in p_diff.get("plansRemoved") or []:
                lines.append(
                    f"- **[PLAN REMOVED]** {url} -> {_a(plan.get('name'))} ({_a(plan.get('priceRaw'))})"
                )
            for pc in p_diff.get("priceChanges") or []:
                ctype = _a(pc.get("changeType")).upper()
                cur = _a(pc.get("currency") or "")
                old_cur = _a(pc.get("oldCurrency") or "")
                plan_name = _a(pc.get("planName"))
                old_bill = _a(pc.get("oldBilling"))
                bill = _a(pc.get("billing"))
                if pc.get("changeType") in ("increase", "decrease"):
                    delta = pc.get("delta")
                    pct = pc.get("pctChange")
                    pct_str = f" ({pct:+.2f}%)" if pct is not None else ""
                    delta_str = f"{delta:+.2f}" if delta is not None else "n/a"
                    lines.append(
                        f"- **[PRICE {ctype}]** {url} -> {plan_name} "
                        f"({bill}): {old_cur} {pc.get('oldPrice')} -> "
                        f"{cur} {pc.get('newPrice')} [delta {delta_str}{pct_str}]"
                    )
                else:
                    lines.append(
                        f"- **[{ctype}]** {url} -> {plan_name}: "
                        f"{old_cur} {pc.get('oldPrice')} ({old_bill}) -> "
                        f"{cur} {pc.get('newPrice')} ({bill})"
                    )
            for fc in p_diff.get("featureChanges") or []:
                fc_plan = _a(fc.get("planName"))
                if fc.get("added"):
                    lines.append(
                        f"- **[FEATURES ADDED]** {url} -> {fc_plan}: "
                        + "; ".join(_a(f) for f in fc["added"])
                    )
                if fc.get("removed"):
                    lines.append(
                        f"- **[FEATURES REMOVED]** {url} -> {fc_plan}: "
                        + "; ".join(_a(f) for f in fc["removed"])
                    )

    if diff_report.get("skippedComparisonUrls"):
        lines.append("")
        lines.append(
            "Skipped comparison (fetch error / non-HTML / blocked): "
            + ", ".join(_a(u) for u in diff_report["skippedComparisonUrls"])
        )

    lines.extend(
        [
            "",
            "## Extracted Pricing Summary",
            "",
            "| URL | Plan | Price | Currency | Billing | Confidence |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )

    any_rows = False
    for page in current_snapshot.get("pages") or []:
        plans = page.get("plans") or []
        url = _escape_md_cell(str(page.get("url") or ""))
        conf = _escape_md_cell(str(page.get("extractionConfidence") or "low"))
        if not plans:
            any_rows = True
            issues_str = ", ".join(str(i) for i in (page.get("issues") or [])) or "none"
            lines.append(f"| {url} | (none: {_escape_md_cell(issues_str)}) | - | - | - | {conf} |")
            continue
        for plan in plans:
            any_rows = True
            price_val = plan.get("price")
            if price_val is None:
                price_str = "Custom" if plan.get("billing") == "custom" else "N/A"
            elif float(price_val).is_integer():
                price_str = str(int(price_val))
            else:
                price_str = f"{float(price_val):.2f}"
            lines.append(
                f"| {url} | {_escape_md_cell(str(plan.get('name') or 'Plan'))} | "
                f"{price_str} | {_escape_md_cell(str(plan.get('currency') or '-'))} | "
                f"{_escape_md_cell(str(plan.get('billing') or 'unknown'))} | {conf} |"
            )

    if not any_rows:
        lines.append("| (none) | - | - | - | - | - |")

    lines.extend(["", "## Page Details", ""])
    for page in current_snapshot.get("pages") or []:
        url = _a(page.get("url") or "")
        lines.append(f"### {url}")
        lines.append(
            f"- HTTP: `{page.get('status')}` | Confidence: `{_a(page.get('extractionConfidence'))}` "
            f"| Strategy: `{_a(page.get('extractionStrategy'))}` | Plans: `{page.get('planCount', 0)}`"
        )
        issues = page.get("issues") or []
        if issues:
            lines.append(f"- Issues: {', '.join(f'`{_a(i)}`' for i in issues)}")
        if page.get("error"):
            lines.append(f"- Error: {_a(page['error'])}")
        plans = page.get("plans") or []
        if plans:
            lines.append("")
            lines.append(_render_page_plans_markdown(page))
            for plan in plans:
                feats = plan.get("features") or []
                if feats:
                    lines.append("")
                    lines.append(
                        f"**{_a(plan.get('name'))} features:** "
                        + "; ".join(_a(f) for f in feats)
                    )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _make_failed_page_record(
    url: str,
    *,
    requested_url: str,
    status: int | None,
    error: str,
    issues: list[str],
    captured_at: str,
    include_raw_plans_markdown: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "url": url,
        "requestedUrl": requested_url,
        "status": status,
        "title": "",
        "h1": "",
        "description": "",
        "plans": [],
        "planCount": 0,
        "currencies": [],
        "hasFreeTier": False,
        "hasEnterpriseCustom": False,
        "extractionStrategy": "none",
        "extractionConfidence": "low",
        "issues": issues,
        "error": _sanitize_text_ascii(error),
        "capturedAt": captured_at,
    }
    if include_raw_plans_markdown:
        record["plansMarkdown"] = "No pricing plans detected."
    return record


async def monitor_pricing_pages(
    start_urls: Sequence[str],
    *,
    max_pages: int = 10,
    respect_robots_txt: bool = True,
    request_delay_ms: int = 300,
    user_agent: str = DEFAULT_USER_AGENT,
    previous_snapshot: dict[str, Any] | None = None,
    include_raw_plans_markdown: bool = True,
    allow_private_hosts: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    request_timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Fetch public pricing URLs, extract plans, compute snapshot diff, and render reports."""
    captured_at = _now_utc_iso()
    effective_max = max(1, int(max_pages))
    delay_s = max(0, int(request_delay_ms)) / 1000.0
    resolve_dns = (transport is None) and (not allow_private_hosts)

    # Deduplicate input URLs while preserving raw fetch strings so SSRF checks reject bad URLs.
    targets: list[str] = []
    seen_norm: set[str] = set()
    for raw in start_urls or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        raw_trimmed = raw.strip()
        prepared = _prepare_fetch_url(raw_trimmed)
        if prepared is None:
            # Keep invalid-scheme URLs so they appear explicitly as unsafe-url errors.
            if raw_trimmed not in seen_norm:
                seen_norm.add(raw_trimmed)
                targets.append(raw_trimmed)
        else:
            norm_key = normalize_url(prepared) or prepared
            if norm_key not in seen_norm:
                seen_norm.add(norm_key)
                targets.append(prepared)
        if len(targets) >= effective_max:
            break

    robot_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
    page_records: list[dict[str, Any]] = []
    pages_succeeded = 0
    pages_failed = 0
    pages_skipped_robots = 0

    headers = {
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    async with httpx.AsyncClient(
        headers=headers,
        transport=transport,
        follow_redirects=False,
    ) as client:

        async def _robots_check(candidate_url: str) -> bool:
            if not respect_robots_txt:
                return True
            origin = _get_origin(candidate_url)
            rp = await _get_robot_parser(
                client,
                origin,
                robot_cache,
                allow_private_hosts=allow_private_hosts,
                resolve_dns=resolve_dns,
                timeout=request_timeout_s,
            )
            if rp is None:
                return True
            return bool(rp.can_fetch(headers["User-Agent"], candidate_url))

        for idx, target_url in enumerate(targets):
            if idx > 0 and delay_s > 0:
                await asyncio.sleep(delay_s)

            try:
                await _check_url_safety(
                    target_url,
                    allow_private_hosts=allow_private_hosts,
                    resolve_dns=resolve_dns,
                )
            except UnsafeUrlError as exc:
                pages_failed += 1
                page_records.append(
                    _make_failed_page_record(
                        target_url,
                        requested_url=target_url,
                        status=None,
                        error=str(exc),
                        issues=["unsafe-url"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue

            if respect_robots_txt:
                allowed = await _robots_check(target_url)
                if not allowed:
                    pages_skipped_robots += 1
                    page_records.append(
                        _make_failed_page_record(
                            target_url,
                            requested_url=target_url,
                            status=None,
                            error=f"Disallowed by robots.txt: {target_url}",
                            issues=["robots-disallowed"],
                            captured_at=captured_at,
                            include_raw_plans_markdown=include_raw_plans_markdown,
                        )
                    )
                    continue

            try:
                status, content_type, body, final_url, truncated = await _safe_fetch_text(
                    client,
                    target_url,
                    allow_private_hosts=allow_private_hosts,
                    resolve_dns=resolve_dns,
                    max_bytes=MAX_HTML_BYTES,
                    abort_if_non_html=True,
                    robots_check=_robots_check if respect_robots_txt else None,
                    timeout=request_timeout_s,
                )
            except RobotsDisallowedError as exc:
                pages_skipped_robots += 1
                page_records.append(
                    _make_failed_page_record(
                        target_url,
                        requested_url=target_url,
                        status=None,
                        error=str(exc),
                        issues=["robots-disallowed"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue
            except UnsafeUrlError as exc:
                pages_failed += 1
                page_records.append(
                    _make_failed_page_record(
                        target_url,
                        requested_url=target_url,
                        status=None,
                        error=str(exc),
                        issues=["unsafe-url"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue
            except httpx.HTTPError as exc:
                pages_failed += 1
                page_records.append(
                    _make_failed_page_record(
                        target_url,
                        requested_url=target_url,
                        status=None,
                        error=str(exc),
                        issues=["fetch-error"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue

            if not (200 <= status < 300):
                pages_failed += 1
                page_records.append(
                    _make_failed_page_record(
                        final_url,
                        requested_url=target_url,
                        status=status,
                        error=f"HTTP {status}",
                        issues=[f"http-{status}"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue

            if not _is_html_content_type(content_type, body):
                pages_failed += 1
                page_records.append(
                    _make_failed_page_record(
                        final_url,
                        requested_url=target_url,
                        status=status,
                        error=f"Skipped non-HTML Content-Type: {content_type or 'unknown'}",
                        issues=["non-html"],
                        captured_at=captured_at,
                        include_raw_plans_markdown=include_raw_plans_markdown,
                    )
                )
                continue

            extracted = extract_pricing_from_html(body, final_url)
            if truncated and "html-truncated" not in extracted["issues"]:
                extracted["issues"].append("html-truncated")

            record: dict[str, Any] = {
                **extracted,
                "requestedUrl": target_url,
                "status": status,
                "error": "",
                "capturedAt": captured_at,
            }
            if include_raw_plans_markdown:
                record["plansMarkdown"] = _render_page_plans_markdown(record)

            pages_succeeded += 1
            page_records.append(record)

    total_plans = sum(int(p.get("planCount", 0)) for p in page_records)
    high_conf = sum(1 for p in page_records if p.get("extractionConfidence") == "high")
    med_conf = sum(1 for p in page_records if p.get("extractionConfidence") == "medium")
    low_conf = sum(1 for p in page_records if p.get("extractionConfidence") == "low")

    current_snapshot: dict[str, Any] = {
        "schemaVersion": 1,
        "capturedAt": captured_at,
        "pagesMonitored": len(page_records),
        "pagesSucceeded": pages_succeeded,
        "pagesFailed": pages_failed,
        "pagesSkippedRobots": pages_skipped_robots,
        "totalPlans": total_plans,
        "pages": page_records,
    }

    diff_report = compute_pricing_diff(previous_snapshot, current_snapshot)
    markdown_report = render_markdown_report(current_snapshot, diff_report)

    summary: dict[str, Any] = {
        "capturedAt": captured_at,
        "startUrls": targets,
        "pagesMonitored": len(page_records),
        "pagesSucceeded": pages_succeeded,
        "pagesFailed": pages_failed,
        "pagesSkippedRobots": pages_skipped_robots,
        "totalPlans": total_plans,
        "comparedAgainstBaseline": diff_report["comparedAgainstBaseline"],
        "pagesChanged": diff_report["pagesChanged"],
        "totalChanges": diff_report["totalChanges"],
        "addedPagesCount": len(diff_report["addedPages"]),
        "removedPagesCount": len(diff_report["removedPages"]),
        "highConfidencePages": high_conf,
        "mediumConfidencePages": med_conf,
        "lowConfidencePages": low_conf,
    }

    return {
        "pages": page_records,
        "snapshot": current_snapshot,
        "diffReport": diff_report,
        "markdownReport": markdown_report,
        "summary": summary,
    }
