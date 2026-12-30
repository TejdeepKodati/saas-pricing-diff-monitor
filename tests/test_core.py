"""Unit and mock-transport integration tests for src/core.py."""

from __future__ import annotations

import asyncio
import json
import pathlib
import socket
import sys

import httpx
import pytest

ACTOR_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ACTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(ACTOR_ROOT))

from src import core  # noqa: E402


# ---------------------------------------------------------------------------
# SSRF and URL safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "ftp://example.com/pricing",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "http:///no-host",
        "http://user:pass@example.com/pricing",
        "http://user@example.com/pricing",
        "http://:pass@example.com/pricing",
        "http://@example.com/pricing",
        "http://example.com\\@127.0.0.1/",
        "http://localhost/pricing",
        "http://localhost./pricing",
        "http://sub.localhost/pricing",
        "http://printer.local/pricing",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata.goog/",
        "http://127.0.0.1/",
        "http://127.0.0.1./",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://100.127.255.254/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://192.0.2.1/",
        "http://[::1]/",
        "http://[::1%25eth0]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:100.64.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:0:127.0.0.1]/",
        "http://[::127.0.0.1]/",
        "http://[2002:7f00:1::]/",
        "http://[64:ff9b::127.0.0.1]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[64:ff9b:1::127.0.0.1]/",
        "http://0x7f000001/",
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://0251.0376.0251.0376/",
        "http://127.1/",
        "http://127.0.1/",
        "http://0/",
    ],
)
def test_validate_url_safety_blocks_unsafe_targets(bad_url: str):
    with pytest.raises(core.UnsafeUrlError):
        core.validate_url_safety(bad_url, allow_private_hosts=False, resolve_dns=False)


def test_validate_url_safety_allows_public_ip_literal():
    core.validate_url_safety("https://93.184.216.34/pricing", resolve_dns=True)


def test_validate_url_safety_dns_fail_closed_and_private_ip(monkeypatch):
    def fake_err(*args, **kwargs):
        raise OSError("dns down")

    monkeypatch.setattr(socket, "getaddrinfo", fake_err)
    with pytest.raises(core.UnsafeUrlError, match="DNS resolution failed"):
        core.validate_url_safety("https://pricing.example.com", resolve_dns=True)

    def fake_empty(*args, **kwargs):
        return []

    monkeypatch.setattr(socket, "getaddrinfo", fake_empty)
    with pytest.raises(core.UnsafeUrlError, match="no addresses"):
        core.validate_url_safety("https://pricing.example.com", resolve_dns=True)

    def fake_private(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.5.6", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_private)
    with pytest.raises(core.UnsafeUrlError, match="non-public IP"):
        core.validate_url_safety("https://pricing.example.com", resolve_dns=True)

    def fake_public(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_public)
    core.validate_url_safety("https://pricing.example.com", resolve_dns=True)


def test_trailing_slash_preservation_and_userinfo_retention():
    assert core._prepare_fetch_url("HTTPS://Example.COM:443//pricing/") == "https://example.com/pricing/"
    assert core.normalize_url("HTTPS://Example.COM:443//pricing/") == "https://example.com/pricing"
    assert core._prepare_fetch_url("http://user:pass@example.com/pricing") == "http://user:pass@example.com/pricing"
    assert core._prepare_fetch_url("https://example.com/pricing#top") == "https://example.com/pricing"


def test_monitor_blocks_embedded_creds_before_normalization():
    async def run():
        called = False

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, text="<html></html>")

        res = await core.monitor_pricing_pages(
            ["https://admin:secret@example.com/pricing"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert not called
        assert res["summary"]["pagesFailed"] == 1
        assert res["summary"]["pagesSucceeded"] == 0
        assert "unsafe-url" in res["pages"][0]["issues"]

    asyncio.run(run())


def test_monitor_blocks_redirect_to_private_ip_and_checks_hop_robots():
    async def run():
        def handler_ssrf(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

        res_ssrf = await core.monitor_pricing_pages(
            ["https://a.example/pricing"],
            transport=httpx.MockTransport(handler_ssrf),
            request_delay_ms=0,
        )
        assert res_ssrf["summary"]["pagesFailed"] == 1
        assert "unsafe-url" in res_ssrf["pages"][0]["issues"]

        def handler_robots_hop(req: httpx.Request) -> httpx.Response:
            if req.url.host == "a.example" and req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.host == "a.example" and req.url.path == "/pricing":
                return httpx.Response(302, headers={"location": "https://b.example/plans/"})
            if req.url.host == "b.example" and req.url.path == "/robots.txt":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/plain"},
                    text="User-agent: *\nDisallow: /plans\n",
                )
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

        res_hop = await core.monitor_pricing_pages(
            ["https://a.example/pricing"],
            transport=httpx.MockTransport(handler_robots_hop),
            request_delay_ms=0,
        )
        assert res_hop["summary"]["pagesSkippedRobots"] == 1
        assert "robots-disallowed" in res_hop["pages"][0]["issues"]

    asyncio.run(run())


def test_robots_5xx_disallows_and_trailing_slash_preserved_in_fetch():
    async def run():
        seen_paths: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_paths.append(f"{req.url.host}{req.url.path}")
            if req.url.host == "five.example" and req.url.path == "/robots.txt":
                return httpx.Response(503, headers={"content-type": "text/plain"}, text="busy")
            if req.url.host == "ok.example" and req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.host == "ok.example" and req.url.path == "/pricing/":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    text="<html><body><div class='pricing-card'><h3>Pro</h3><p class='price'>$19/mo</p></div></body></html>",
                )
            return httpx.Response(404)

        res = await core.monitor_pricing_pages(
            ["https://five.example/pricing", "https://ok.example/pricing/"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert "ok.example/pricing/" in seen_paths
        assert "five.example/pricing" not in seen_paths
        assert res["summary"]["pagesSkippedRobots"] == 1
        assert res["summary"]["pagesSucceeded"] == 1

    asyncio.run(run())


def test_robots_redirect_to_private_ip_fails_closed():
    """Security policy check: if robots.txt redirects to 127.0.0.1, fail closed as disallowed."""
    async def run():
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/robots.txt":
                return httpx.Response(302, headers={"location": "http://127.0.0.1/robots.txt"})
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html><body><div class='pricing-card'><h3>Pro</h3><p class='price'>$29/mo</p></div></body></html>",
            )

        res = await core.monitor_pricing_pages(
            ["https://evil-robots.example/pricing"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert "robots-disallowed" in res["pages"][0]["issues"]

    asyncio.run(run())


def test_streaming_byte_cap_and_non_html_early_abort():
    async def run():
        big_body = "<html><body>" + ("x" * (core.MAX_HTML_BYTES + 10000)) + "</body></html>"

        class CountingStream(httpx.AsyncByteStream):
            def __init__(self, payload: bytes, chunk_size: int = 65536):
                self.payload = payload
                self.chunk_size = chunk_size
                self.bytes_yielded = 0

            async def __aiter__(self):
                for i in range(0, len(self.payload), self.chunk_size):
                    chunk = self.payload[i : i + self.chunk_size]
                    self.bytes_yielded += len(chunk)
                    yield chunk

        pdf_stream = CountingStream(b"%PDF-1.7" + b"0" * 200000, chunk_size=1024)

        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            if req.url.path == "/big":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html"},
                    stream=CountingStream(big_body.encode("utf-8")),
                )
            if req.url.path == "/file.pdf":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/pdf"},
                    stream=pdf_stream,
                )
            return httpx.Response(404)

        res = await core.monitor_pricing_pages(
            ["https://cap.example/big", "https://cap.example/file.pdf"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        by_path = {p["url"].split("/")[-1]: p for p in res["pages"]}
        assert "html-truncated" in by_path["big"]["issues"]
        assert "non-html" in by_path["file.pdf"]["issues"]
        assert pdf_stream.bytes_yielded == 0
        assert res["summary"]["pagesSucceeded"] == 1
        assert res["summary"]["pagesFailed"] == 1

    asyncio.run(run())


def test_redirect_without_location_not_treated_as_success():
    """HTTP 302 with missing Location header and empty body should not be pagesSucceeded."""
    async def run():
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(302, headers={"content-type": "text/html"}, text="")

        res = await core.monitor_pricing_pages(
            ["https://broken-redirect.example/pricing"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert res["summary"]["pagesSucceeded"] == 0
        assert res["summary"]["pagesFailed"] == 1

    asyncio.run(run())


def test_dedupes_urls_with_and_without_trailing_slash():
    async def run():
        hits = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal hits
            if req.url.path == "/robots.txt":
                return httpx.Response(404)
            hits += 1
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html><body><h1>Pricing</h1></body></html>")

        res = await core.monitor_pricing_pages(
            ["https://dup.example/pricing", "https://dup.example/pricing/"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert hits == 1
        assert res["summary"]["pagesMonitored"] == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Extraction: JSON-LD, Cards, Tables, SPA detection
# ---------------------------------------------------------------------------


def test_extract_jsonld_product_offers_and_aggregate():
    html = """
    <html><head><title>Acme Pricing</title></head><body>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "SoftwareApplication",
          "name": "Acme Cloud",
          "featureList": ["SSO", "Audit logs"],
          "offers": [
            {"@type": "Offer", "name": "Free", "price": "0", "priceCurrency": "USD"},
            {
              "@type": "Offer",
              "name": "Pro",
              "priceCurrency": "USD",
              "priceSpecification": {
                "@type": "UnitPriceSpecification",
                "price": "29",
                "billingDuration": "P1M",
                "unitText": "per seat"
              }
            }
          ]
        },
        {
          "@type": "Product",
          "name": "Suite",
          "offers": {
            "@type": "AggregateOffer",
            "lowPrice": "19",
            "highPrice": "99",
            "priceCurrency": "EUR"
          }
        }
      ]
    }
    </script>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://acme.example/pricing")
    assert out["extractionStrategy"] == "json-ld"
    assert out["extractionConfidence"] == "high"
    assert out["hasFreeTier"] is True
    by_name = {p["name"]: p for p in out["plans"]}
    assert by_name["Free"]["price"] == 0.0
    assert by_name["Free"]["billing"] == "free"
    assert by_name["Pro"]["price"] == 29.0
    assert by_name["Pro"]["billing"] == "monthly"
    assert by_name["Pro"]["unit"] == "per seat"
    assert by_name["Suite"]["price"] == 19.0
    assert by_name["Suite"]["currency"] == "EUR"
    assert by_name["Suite"]["priceRaw"] == "EUR 19-99"


def test_extract_cards_multicurrency_free_custom_and_discount_bait():
    html = """
    <html><body>
      <div class="pricing-grid">
        <div class="pricing-card">
          <h3>Hobby</h3>
          <p class="price">Free forever</p>
          <ul><li>1 project</li></ul>
        </div>
        <div class="pricing-card">
          <h3>Starter USD</h3>
          <p class="price-note">Save $100 annually</p>
          <p class="price">$29/mo</p>
          <ul><li>5 projects</li><li>Email support</li></ul>
        </div>
        <div class="pricing-card">
          <h3>EU Team</h3>
          <p class="price">\u20ac49,99/mo</p>
          <ul><li>SSO \u2014 included</li></ul>
        </div>
        <div class="pricing-card">
          <h3>UK Biz</h3>
          <p class="price">\u00a379/mo</p>
          <ul><li>Priority support</li></ul>
        </div>
        <div class="pricing-card">
          <h3>India Growth</h3>
          <p class="price">\u20b91,499/mo</p>
          <ul><li>UPI billing</li></ul>
        </div>
        <div class="pricing-card">
          <h3>Enterprise</h3>
          <p class="price">Custom pricing</p>
          <a href="/sales">Contact sales</a>
          <ul><li>Dedicated SLA</li></ul>
        </div>
      </div>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://saas.example/pricing")
    assert out["extractionStrategy"] == "pricing-card"
    assert out["extractionConfidence"] == "high"
    assert out["hasFreeTier"] is True
    assert out["hasEnterpriseCustom"] is True
    assert out["currencies"] == ["EUR", "GBP", "INR", "USD"]

    by_name = {p["name"]: p for p in out["plans"]}
    assert by_name["Hobby"]["price"] == 0.0
    assert by_name["Starter USD"]["price"] == 29.0
    assert by_name["Starter USD"]["currency"] == "USD"
    assert by_name["EU Team"]["price"] == 49.99
    assert by_name["EU Team"]["currency"] == "EUR"
    assert by_name["EU Team"]["features"] == ["SSO -- included"]
    assert by_name["UK Biz"]["price"] == 79.0
    assert by_name["UK Biz"]["currency"] == "GBP"
    assert by_name["India Growth"]["price"] == 1499.0
    assert by_name["India Growth"]["currency"] == "INR"
    assert by_name["Enterprise"]["price"] is None
    assert by_name["Enterprise"]["billing"] == "custom"


def test_discount_bait_save_100_per_year_not_extracted_as_price():
    """Discount text 'Save $100/yr' must never be parsed via bare-number fallback."""
    assert (
        core._extract_price_from_text(
            "Save $100/yr",
            allow_free_keyword=False,
            allow_custom_keyword=False,
            reject_discount_context=True,
        )
        is None
    )
    for sample in ("Save $100/yr - $29/mo", "$29/mo - Save $100/yr"):
        parsed = core._extract_price_from_text(
            sample,
            allow_free_keyword=False,
            allow_custom_keyword=False,
            reject_discount_context=True,
        )
        assert parsed is not None, f"Failed to parse real price from {sample!r}"
        assert parsed["price"] == 29.0, f"Wrong price for {sample!r}: {parsed}"
        assert parsed["currency"] == "USD", f"Wrong currency for {sample!r}: {parsed}"
        assert parsed["billing"] == "monthly", f"Wrong billing for {sample!r}: {parsed}"


def test_robots_429_disallows_conservatively():
    async def run():
        page_hit = False

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal page_hit
            if req.url.path == "/robots.txt":
                return httpx.Response(429, headers={"content-type": "text/plain"}, text="too many requests")
            page_hit = True
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html><body><div class='pricing-card'><h3>Pro</h3><p class='price'>$29/mo</p></div></body></html>",
            )

        res = await core.monitor_pricing_pages(
            ["https://rate-limited.example/pricing"],
            transport=httpx.MockTransport(handler),
            request_delay_ms=0,
        )
        assert not page_hit
        assert res["summary"]["pagesSkippedRobots"] == 1
        assert "robots-disallowed" in res["pages"][0]["issues"]

    asyncio.run(run())


def test_aggregate_offer_recurses_nested_offers():
    html = """
    <html><body>
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Acme SaaS",
        "offers": {
          "@type": "AggregateOffer",
          "lowPrice": "10",
          "highPrice": "99",
          "priceCurrency": "USD",
          "offerCount": 2,
          "offers": [
            {"@type": "Offer", "name": "Starter", "price": "10", "priceCurrency": "USD", "description": "per month"},
            {"@type": "Offer", "name": "Pro", "price": "99", "priceCurrency": "USD", "description": "per month"}
          ]
        }
      }
      </script>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://agg.example/pricing")
    by_name = {p["name"]: p for p in out["plans"]}
    assert "Starter" in by_name
    assert "Pro" in by_name
    assert by_name["Starter"]["price"] == 10.0
    assert by_name["Starter"]["billing"] == "monthly"
    assert by_name["Pro"]["price"] == 99.0
    assert by_name["Pro"]["billing"] == "monthly"


def test_table_suffix_currency_clean_strip():
    html = """
    <html><body>
      <table>
        <thead><tr><th>Feature</th><th>Starter 9 EUR/mo</th><th>Pro 29 EUR/mo</th></tr></thead>
        <tbody>
          <tr><td>Projects</td><td>3</td><td>Unlimited</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://eu.example/pricing")
    by_name = {p["name"]: p for p in out["plans"]}
    assert "Starter" in by_name
    assert "Pro" in by_name
    assert by_name["Starter"]["price"] == 9.0
    assert by_name["Starter"]["currency"] == "EUR"
    assert by_name["Pro"]["price"] == 29.0
    assert by_name["Pro"]["currency"] == "EUR"


def test_jsonld_missing_currency_not_high_confidence():
    html = """
    <html><body>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Offer","name":"Pro","price":"29"}
      </script>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://nocur.example/pricing")
    assert "missing-currency" in out["issues"]
    assert out["extractionConfidence"] != "high"


def test_hyphenated_worry_free_heading_not_false_positive_free_plan():
    """Hero H1 containing 'Worry-Free' inside section#plans must not become a Free plan."""
    html = """
    <html><body>
      <section id="plans">
        <div class="row">
          <div id="pricing-hero" class="col-sm-12 text-center">
            <h1>Fully Managed, Worry-Free Cron Job Monitoring Service</h1>
            <p>Monitor 20 cron jobs for free. Affordable plans when you need more.</p>
          </div>
        </div>
        <div class="row">
          <div class="pricing-card"><h3>Hobbyist</h3><p class="price">$0</p><ul><li>20 jobs</li></ul></div>
          <div class="pricing-card"><h3>Business</h3><p class="price">$20/mo</p><ul><li>100 jobs</li></ul></div>
        </div>
      </section>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://hc.example/pricing/")
    names = [p["name"] for p in out["plans"]]
    assert "Fully Managed, Worry-Free Cron Job Monitoring Service" not in names
    assert "Hobbyist" in names
    assert "Business" in names


def test_extract_pricing_table_fallback():
    html = """
    <html><body>
      <table>
        <thead><tr><th>Feature</th><th>Basic</th><th>Team</th><th>Corp</th></tr></thead>
        <tbody>
          <tr><td>Price</td><td>$10/mo</td><td>$30/mo</td><td>Custom</td></tr>
          <tr><td>SSO</td><td>-</td><td>yes</td><td>yes</td></tr>
          <tr><td>Seats</td><td>1</td><td>10</td><td>Unlimited</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://tbl.example/pricing")
    assert out["extractionStrategy"] == "pricing-table"
    assert out["extractionConfidence"] == "high"
    by_name = {p["name"]: p for p in out["plans"]}
    assert by_name["Basic"]["price"] == 10.0
    assert by_name["Team"]["price"] == 30.0
    assert "SSO" in by_name["Team"]["features"]
    assert "SSO" not in by_name["Basic"]["features"]
    assert by_name["Corp"]["billing"] == "custom"


def test_extract_js_rendered_spa_detection():
    html = '<html><body><div id="__next"></div><script src="/app.js"></script></body></html>'
    out = core.extract_pricing_from_html(html, "https://spa.example/pricing")
    assert out["planCount"] == 0
    assert out["extractionStrategy"] == "none"
    assert out["extractionConfidence"] == "low"
    assert "no-plans-detected" in out["issues"]
    assert "js-rendered-likely" in out["issues"]
    assert "low-confidence" in out["issues"]


def test_extract_jsonld_card_merge_enriches_features():
    html = """
    <html><body>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Offer","name":"Pro","price":"29","priceCurrency":"USD","description":"per month"}
      </script>
      <div class="pricing-card">
        <h3>Pro</h3>
        <p class="price">$29/mo</p>
        <ul><li>Audit logs</li><li>Priority support</li></ul>
      </div>
    </body></html>
    """
    out = core.extract_pricing_from_html(html, "https://merge.example/pricing")
    assert out["planCount"] == 1
    assert out["plans"][0]["source"] == "json-ld"
    assert "Audit logs" in out["plans"][0]["features"]
    assert "Priority support" in out["plans"][0]["features"]


# ---------------------------------------------------------------------------
# Diff engine and Markdown report
# ---------------------------------------------------------------------------


def test_compute_pricing_diff_without_baseline():
    curr = {"capturedAt": "2026-12-30T00:00:00Z", "pages": []}
    diff = core.compute_pricing_diff(None, curr)
    assert diff["comparedAgainstBaseline"] is False
    assert diff["pagesChanged"] == 0
    assert diff["totalChanges"] == 0


def test_compute_pricing_diff_changes_and_outage_skip():
    prev = {
        "capturedAt": "2026-12-01T00:00:00Z",
        "pages": [
            {
                "url": "https://a.example/pricing/",
                "status": 200,
                "issues": [],
                "plans": [
                    {"name": "Starter", "price": 10.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 10/mo", "features": ["Email support", "1 GB"]},
                    {"name": "Pro", "price": 20.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 20/mo", "features": ["API"]},
                    {"name": "Legacy", "price": 5.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 5/mo", "features": []},
                ],
            },
            {
                "url": "https://flaky.example/pricing",
                "status": 200,
                "issues": [],
                "plans": [{"name": "Basic", "price": 9.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 9/mo", "features": []}],
            },
            {
                "url": "https://gone.example/pricing",
                "status": 200,
                "issues": [],
                "plans": [{"name": "Solo", "price": 15.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 15/mo", "features": []}],
            },
        ],
    }
    curr = {
        "capturedAt": "2026-12-30T00:00:00Z",
        "pagesMonitored": 3,
        "pagesSucceeded": 2,
        "pagesFailed": 1,
        "totalPlans": 4,
        "pages": [
            {
                "url": "https://a.example/pricing",
                "status": 200,
                "extractionConfidence": "high",
                "extractionStrategy": "pricing-card",
                "planCount": 3,
                "issues": [],
                "plans": [
                    {"name": "Starter", "price": 15.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 15/mo", "features": ["Email support.", "5 GB"]},
                    {"name": "Pro", "price": 16.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 16/mo", "features": ["API"]},
                    {"name": "Scale", "price": 99.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 99/mo", "features": ["SLA"]},
                ],
            },
            {
                "url": "https://flaky.example/pricing",
                "status": 503,
                "extractionConfidence": "low",
                "extractionStrategy": "none",
                "planCount": 0,
                "issues": ["http-503"],
                "error": "HTTP 503",
                "plans": [],
            },
            {
                "url": "https://new.example/pricing",
                "status": 200,
                "extractionConfidence": "high",
                "extractionStrategy": "pricing-card",
                "planCount": 1,
                "issues": [],
                "plans": [{"name": "Plus", "price": 12.0, "currency": "USD", "billing": "monthly", "priceRaw": "USD 12/mo", "features": []}],
            },
        ],
    }

    diff = core.compute_pricing_diff(prev, curr)
    assert diff["comparedAgainstBaseline"] is True
    assert diff["addedPages"] == ["https://new.example/pricing"]
    assert diff["removedPages"] == ["https://gone.example/pricing"]
    assert diff["skippedComparisonUrls"] == ["https://flaky.example/pricing"]
    assert diff["pagesChanged"] == 1

    a_diff = next(p for p in diff["pages"] if "a.example" in p["url"])
    assert [p["name"] for p in a_diff["plansAdded"]] == ["Scale"]
    assert [p["name"] for p in a_diff["plansRemoved"]] == ["Legacy"]

    pc_map = {pc["planName"]: pc for pc in a_diff["priceChanges"]}
    assert pc_map["Starter"]["delta"] == 5.0
    assert pc_map["Starter"]["pctChange"] == 50.0
    assert pc_map["Starter"]["changeType"] == "increase"
    assert pc_map["Pro"]["delta"] == -4.0
    assert pc_map["Pro"]["pctChange"] == -20.0
    assert pc_map["Pro"]["changeType"] == "decrease"

    assert len(a_diff["featureChanges"]) == 1
    assert a_diff["featureChanges"][0]["added"] == ["5 GB"]
    assert a_diff["featureChanges"][0]["removed"] == ["1 GB"]

    # addedPage(1) + removedPage(1) + planAdded(1) + planRemoved(1) + priceChanges(2) + featAdded(1) + featRemoved(1)
    assert diff["totalChanges"] == 8

    md = core.render_markdown_report(curr, diff)
    assert md.isascii()
    assert "[PRICE INCREASE]" in md
    assert "[PRICE DECREASE]" in md
    assert "[PLAN ADDED]" in md
    assert "[PLAN REMOVED]" in md
    assert "[FEATURES ADDED]" in md
    assert "[FEATURES REMOVED]" in md
    assert "Skipped comparison" in md


def test_render_markdown_report_sanitizes_non_ascii_from_previous_snapshot():
    """Report must stay pure ASCII even when previousSnapshot carries Unicode glyphs."""
    prev = {
        "capturedAt": "2026-01-01T00:00:00Z",
        "pages": [
            {
                "url": "https://example.com/pricing",
                "status": 200,
                "issues": [],
                "plans": [
                    {
                        "name": "Pro\u2014Old",
                        "price": 29.0,
                        "currency": "EUR",
                        "billing": "monthly",
                        "priceRaw": "\u20ac29/mo",
                        "features": ["API \u2013 v1"],
                    }
                ],
            }
        ],
    }
    curr = {
        "capturedAt": "2026-01-02T00:00:00Z",
        "pagesMonitored": 1,
        "pagesSucceeded": 1,
        "pagesFailed": 0,
        "totalPlans": 1,
        "pages": [
            {
                "url": "https://example.com/pricing",
                "status": 200,
                "extractionConfidence": "high",
                "extractionStrategy": "pricing-card",
                "planCount": 1,
                "issues": [],
                "plans": [
                    {
                        "name": "Pro",
                        "price": 39.0,
                        "currency": "EUR",
                        "billing": "monthly",
                        "priceRaw": "EUR 39/mo",
                        "features": ["API v2"],
                    }
                ],
            }
        ],
    }
    diff = core.compute_pricing_diff(prev, curr)
    md = core.render_markdown_report(curr, diff)
    assert md.isascii(), "Markdown report emitted non-ASCII characters from previousSnapshot"
