"""Apify Actor entrypoint for SaaS Pricing & Plan Diff Monitor.

The helper `build_effective_config` is intentionally pure and decoupled from the
`apify` SDK so it can be unit-tested locally without installing `apify`.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from .core import DEFAULT_USER_AGENT, monitor_pricing_pages

logger = logging.getLogger(__name__)

EVENT_PRICING_PAGE_CHECKED = "pricing-page-checked"
EVENT_DIFF_REPORT_GENERATED = "diff-report-generated"

FREE_TIER_MAX_PAGES = 3
DEFAULT_MAX_PAGES = 10
MIN_MAX_PAGES = 1
MAX_MAX_PAGES = 50

DEFAULT_REQUEST_DELAY_MS = 300
MIN_REQUEST_DELAY_MS = 0
MAX_REQUEST_DELAY_MS = 5000

SNAPSHOT_KV_KEY = "pricing-snapshot.json"
DIFF_REPORT_KV_KEY = "diff-report.json"
MARKDOWN_REPORT_KV_KEY = "pricing-report.md"


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    return default


def _extract_start_urls(raw_start_urls: Any) -> list[str]:
    if not isinstance(raw_start_urls, list):
        return []
    urls: list[str] = []
    for item in raw_start_urls:
        if isinstance(item, dict):
            if item.get("requestsFromUrl"):
                logger.warning(
                    "Ignoring unsupported startUrls entry with 'requestsFromUrl': %s",
                    item.get("requestsFromUrl"),
                )
            val = item.get("url")
            if isinstance(val, str) and val.strip():
                urls.append(val.strip())
        elif isinstance(item, str) and item.strip():
            urls.append(item.strip())
    return urls


def _is_chargeable_page(page: dict[str, Any]) -> bool:
    status = page.get("status")
    issues = page.get("issues") or []
    return (
        not isinstance(status, bool)
        and isinstance(status, int)
        and 200 <= status < 300
        and "non-html" not in issues
    )


def build_effective_config(actor_input: dict[str, Any], is_paying: bool) -> dict[str, Any]:
    """Normalize Actor input, enforce bounds, and apply free-tier safety caps.

    Always forces `allowPrivateHosts` to False so untrusted cloud inputs can
    never disable SSRF protection.
    """
    data = actor_input if isinstance(actor_input, dict) else {}

    start_urls = _extract_start_urls(data.get("startUrls"))

    requested_max_pages = _clamp_int(
        data.get("maxPages"), DEFAULT_MAX_PAGES, MIN_MAX_PAGES, MAX_MAX_PAGES
    )
    free_tier_capped = False
    notice = ""
    effective_max_pages = requested_max_pages
    if not is_paying and requested_max_pages > FREE_TIER_MAX_PAGES:
        effective_max_pages = FREE_TIER_MAX_PAGES
        free_tier_capped = True
        notice = (
            f"Free-tier preview limits monitoring to {FREE_TIER_MAX_PAGES} pages per run "
            f"(requested {requested_max_pages}). Upgrade to a paying Apify plan to "
            f"monitor up to {MAX_MAX_PAGES} pricing pages per run."
        )

    raw_ua = data.get("userAgent")
    user_agent = (
        raw_ua.strip()
        if isinstance(raw_ua, str) and raw_ua.strip()
        else DEFAULT_USER_AGENT
    )

    raw_prev = data.get("previousSnapshot")
    previous_snapshot = raw_prev if isinstance(raw_prev, dict) and raw_prev else None

    raw_store_name = data.get("persistSnapshotStoreName")
    persist_store_name = (
        raw_store_name.strip() if isinstance(raw_store_name, str) else ""
    )

    return {
        "startUrls": start_urls,
        "maxPages": effective_max_pages,
        "requestedMaxPages": requested_max_pages,
        "respectRobotsTxt": _as_bool(data.get("respectRobotsTxt"), True),
        "requestDelayMs": _clamp_int(
            data.get("requestDelayMs"),
            DEFAULT_REQUEST_DELAY_MS,
            MIN_REQUEST_DELAY_MS,
            MAX_REQUEST_DELAY_MS,
        ),
        "userAgent": user_agent,
        "previousSnapshot": previous_snapshot,
        "persistSnapshotStoreName": persist_store_name,
        "includeRawPlansMarkdown": _as_bool(data.get("includeRawPlansMarkdown"), True),
        "allowPrivateHosts": False,
        "isPaying": bool(is_paying),
        "freeTierCapped": free_tier_capped,
        "notice": notice,
    }


async def main() -> None:
    """Run the Apify Actor lifecycle, optional baseline KV store sync, and PPE billing."""
    from apify import Actor

    async with Actor:
        actor_input = await Actor.get_input() or {}
        is_paying = os.environ.get("APIFY_USER_IS_PAYING") == "1"
        config = build_effective_config(actor_input, is_paying=is_paying)

        if config["notice"]:
            Actor.log.warning(config["notice"])

        if not config["startUrls"]:
            await Actor.fail(
                status_message="Input 'startUrls' must contain at least one public http:// or https:// pricing URL."
            )
            return

        raw_start_urls = actor_input.get("startUrls") if isinstance(actor_input, dict) else []
        if isinstance(raw_start_urls, list):
            for entry in raw_start_urls:
                if isinstance(entry, dict) and entry.get("requestsFromUrl"):
                    Actor.log.warning(
                        "startUrls entry using 'requestsFromUrl' is not supported and was ignored: %s",
                        entry.get("requestsFromUrl"),
                    )

        previous_snapshot = config["previousSnapshot"]
        baseline_store = None
        baseline_loaded_from_store = False
        baseline_saved_to_store = False

        if config["persistSnapshotStoreName"]:
            baseline_store = await Actor.open_key_value_store(
                name=config["persistSnapshotStoreName"]
            )
            if previous_snapshot is None:
                loaded = await baseline_store.get_value(SNAPSHOT_KV_KEY)
                if isinstance(loaded, dict):
                    previous_snapshot = loaded
                    baseline_loaded_from_store = True
                    Actor.log.info(
                        "Loaded baseline %s from named KV store '%s'.",
                        SNAPSHOT_KV_KEY,
                        config["persistSnapshotStoreName"],
                    )

        Actor.log.info(
            "Starting pricing monitor: %d start URL(s), maxPages=%d, respectRobotsTxt=%s, baseline=%s",
            len(config["startUrls"]),
            config["maxPages"],
            config["respectRobotsTxt"],
            previous_snapshot is not None,
        )

        result = await monitor_pricing_pages(
            config["startUrls"],
            max_pages=config["maxPages"],
            respect_robots_txt=config["respectRobotsTxt"],
            request_delay_ms=config["requestDelayMs"],
            user_agent=config["userAgent"],
            previous_snapshot=previous_snapshot,
            include_raw_plans_markdown=config["includeRawPlansMarkdown"],
            allow_private_hosts=False,
        )

        charge_limit_reached = False
        for page in result["pages"]:
            if not charge_limit_reached and _is_chargeable_page(page):
                charge_result = await Actor.push_data(
                    page, charged_event_name=EVENT_PRICING_PAGE_CHECKED
                )
                if bool(getattr(charge_result, "event_charge_limit_reached", False)):
                    charge_limit_reached = True
                    Actor.log.warning(
                        "Event charge limit reached; skipping further event charges."
                    )
            else:
                await Actor.push_data(page)

        await Actor.set_value(
            SNAPSHOT_KV_KEY,
            result["snapshot"],
            content_type="application/json",
        )
        await Actor.set_value(
            DIFF_REPORT_KV_KEY,
            result["diffReport"],
            content_type="application/json",
        )
        await Actor.set_value(
            MARKDOWN_REPORT_KV_KEY,
            result["markdownReport"],
            content_type="text/markdown; charset=utf-8",
        )

        if baseline_store is not None and result["summary"]["pagesSucceeded"] > 0:
            await baseline_store.set_value(
                SNAPSHOT_KV_KEY,
                result["snapshot"],
                content_type="application/json",
            )
            baseline_saved_to_store = True
            Actor.log.info(
                "Saved latest %s to named KV store '%s'.",
                SNAPSHOT_KV_KEY,
                config["persistSnapshotStoreName"],
            )

        if not charge_limit_reached and result["summary"]["pagesSucceeded"] > 0:
            report_charge = await Actor.charge(
                event_name=EVENT_DIFF_REPORT_GENERATED, count=1
            )
            if bool(getattr(report_charge, "event_charge_limit_reached", False)):
                charge_limit_reached = True
                Actor.log.warning(
                    "Event charge limit reached during diff report billing."
                )

        summary_record = {
            "recordType": "summary",
            "snapshotKey": SNAPSHOT_KV_KEY,
            "diffReportKey": DIFF_REPORT_KV_KEY,
            "markdownReportKey": MARKDOWN_REPORT_KV_KEY,
            "baselineLoadedFromStore": baseline_loaded_from_store,
            "baselineSavedToStore": baseline_saved_to_store,
            "freeTierCapped": config["freeTierCapped"],
            "notice": config["notice"],
            "chargeLimitReached": charge_limit_reached,
            **result["summary"],
        }
        await Actor.push_data(summary_record)

        summary = result["summary"]
        await Actor.set_status_message(
            f"Done: {summary['pagesSucceeded']} page(s) checked, "
            f"{summary['totalPlans']} plan(s) extracted, "
            f"{summary['totalChanges']} change(s) across {summary['pagesChanged']} page(s)."
        )
