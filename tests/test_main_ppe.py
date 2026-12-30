"""End-to-end tests for src/main.py config normalization and PPE billing."""

from __future__ import annotations

import asyncio
import pathlib
import sys
import types
from dataclasses import dataclass

import pytest

ACTOR_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ACTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(ACTOR_ROOT))

from src import main as actor_main  # noqa: E402


# ---------------------------------------------------------------------------
# build_effective_config and _is_chargeable_page
# ---------------------------------------------------------------------------


def test_build_effective_config_free_tier_cap_and_safety():
    cfg_free = actor_main.build_effective_config(
        {
            "startUrls": [
                {"url": "https://a.example/pricing"},
                {"requestsFromUrl": "https://bad.example/list.txt"},
                "https://b.example/pricing",
            ],
            "maxPages": 10,
            "requestDelayMs": 99999,
            "allowPrivateHosts": True,
            "userAgent": "   ",
            "persistSnapshotStoreName": "  my-baselines  ",
            "previousSnapshot": ["not-a-dict"],
        },
        is_paying=False,
    )
    assert cfg_free["startUrls"] == ["https://a.example/pricing", "https://b.example/pricing"]
    assert cfg_free["maxPages"] == 3
    assert cfg_free["requestedMaxPages"] == 10
    assert cfg_free["freeTierCapped"] is True
    assert "3 pages" in cfg_free["notice"]
    assert cfg_free["requestDelayMs"] == 5000
    assert cfg_free["allowPrivateHosts"] is False
    assert cfg_free["userAgent"]
    assert cfg_free["persistSnapshotStoreName"] == "my-baselines"
    assert cfg_free["previousSnapshot"] is None

    cfg_paid = actor_main.build_effective_config(
        {"startUrls": [{"url": "https://a.example/pricing"}], "maxPages": 999},
        is_paying=True,
    )
    assert cfg_paid["maxPages"] == 50
    assert cfg_paid["freeTierCapped"] is False
    assert cfg_paid["notice"] == ""


def test_is_chargeable_page():
    assert actor_main._is_chargeable_page({"status": 200, "issues": []}) is True
    assert actor_main._is_chargeable_page({"status": 299, "issues": []}) is True
    assert actor_main._is_chargeable_page({"status": 300, "issues": []}) is False
    assert actor_main._is_chargeable_page({"status": 302, "issues": []}) is False
    assert actor_main._is_chargeable_page({"status": 399, "issues": []}) is False
    assert actor_main._is_chargeable_page({"status": 200, "issues": ["non-html"]}) is False
    assert actor_main._is_chargeable_page({"status": 404, "issues": ["http-404"]}) is False
    assert actor_main._is_chargeable_page({"status": 500, "issues": ["http-500"]}) is False
    assert actor_main._is_chargeable_page({"status": None, "issues": ["unsafe-url"]}) is False
    assert actor_main._is_chargeable_page({"status": True, "issues": []}) is False


def test_empty_previous_snapshot_dict_loads_from_named_store(monkeypatch):
    monkeypatch.setenv("APIFY_USER_IS_PAYING", "1")
    cfg = actor_main.build_effective_config(
        {"startUrls": [{"url": "https://a.example/pricing"}], "previousSnapshot": {}},
        is_paying=True,
    )
    assert cfg["previousSnapshot"] is None

    prior_snapshot = {"schemaVersion": 1, "capturedAt": "2026-12-01T00:00:00Z", "pages": []}
    store = FakeKVStore(initial={"pricing-snapshot.json": prior_snapshot})
    fake_actor = FakeActor(
        {
            "startUrls": [{"url": "https://a.example/pricing"}],
            "previousSnapshot": {},
            "persistSnapshotStoreName": "my-pricing-store",
        },
        named_store=store,
    )
    _install_fake_apify(monkeypatch, fake_actor)

    seen_prev = {}

    async def fake_monitor(urls, **kwargs):
        seen_prev["val"] = kwargs.get("previous_snapshot")
        return _make_page_result(
            [{"url": "https://a.example/pricing", "status": 200, "planCount": 1, "issues": []}]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor)
    asyncio.run(actor_main.main())

    assert seen_prev["val"] == prior_snapshot
    summary = fake_actor.pushed_items[-1][0]
    assert summary["baselineLoadedFromStore"] is True


# ---------------------------------------------------------------------------
# Mock Apify SDK harness for await main()
# ---------------------------------------------------------------------------


@dataclass
class FakeChargeResult:
    event_charge_limit_reached: bool = False


class FakeLog:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, msg: str, *args) -> None:
        self.infos.append(msg % args if args else msg)

    def warning(self, msg: str, *args) -> None:
        self.warnings.append(msg % args if args else msg)


class FakeKVStore:
    def __init__(self, initial: dict | None = None) -> None:
        self.data: dict = dict(initial or {})
        self.set_calls: list[tuple[str, object, str | None]] = []

    async def get_value(self, key: str):
        return self.data.get(key)

    async def set_value(self, key: str, value, content_type: str | None = None) -> None:
        self.data[key] = value
        self.set_calls.append((key, value, content_type))


class FakeActor:
    def __init__(
        self,
        actor_input: dict,
        *,
        named_store: FakeKVStore | None = None,
        push_charge_limit_on: int | None = None,
        report_charge_limit: bool = False,
    ) -> None:
        self._input = actor_input
        self.named_store = named_store or FakeKVStore()
        self.opened_store_names: list[str] = []
        self.pushed_items: list[tuple[dict, tuple, dict]] = []
        self.kv_sets: dict[str, tuple[object, str | None]] = {}
        self.charge_calls: list[dict] = []
        self.failed_messages: list[str] = []
        self.status_messages: list[str] = []
        self.log = FakeLog()
        self._push_charge_limit_on = push_charge_limit_on
        self._charged_push_count = 0
        self._report_charge_limit = report_charge_limit

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get_input(self):
        return self._input

    async def fail(self, status_message: str = "") -> None:
        self.failed_messages.append(status_message)

    async def set_status_message(self, msg: str) -> None:
        self.status_messages.append(msg)

    async def open_key_value_store(self, name: str | None = None) -> FakeKVStore:
        self.opened_store_names.append(name or "")
        return self.named_store

    async def push_data(self, data: dict, *args, **kwargs):
        # Enforce keyword-only charged_event_name usage.
        assert not args, "charged_event_name must be passed as keyword argument"
        self.pushed_items.append((data, args, kwargs))
        if "charged_event_name" in kwargs:
            self._charged_push_count += 1
            hit = (
                self._push_charge_limit_on is not None
                and self._charged_push_count >= self._push_charge_limit_on
            )
            return FakeChargeResult(event_charge_limit_reached=hit)
        return None

    async def set_value(self, key: str, value, content_type: str | None = None) -> None:
        self.kv_sets[key] = (value, content_type)

    async def charge(self, *, event_name: str, count: int = 1):
        self.charge_calls.append({"event_name": event_name, "count": count})
        return FakeChargeResult(event_charge_limit_reached=self._report_charge_limit)


def _install_fake_apify(monkeypatch, fake_actor: FakeActor) -> None:
    mod = types.ModuleType("apify")
    mod.Actor = fake_actor
    monkeypatch.setitem(sys.modules, "apify", mod)


def _make_page_result(pages: list[dict]) -> dict:
    succeeded = sum(1 for p in pages if isinstance(p.get("status"), int) and 200 <= p["status"] < 400 and "non-html" not in (p.get("issues") or []))
    failed = sum(1 for p in pages if not (isinstance(p.get("status"), int) and 200 <= p["status"] < 400 and "non-html" not in (p.get("issues") or [])) and "robots-disallowed" not in (p.get("issues") or []))
    robots = sum(1 for p in pages if "robots-disallowed" in (p.get("issues") or []))
    total_plans = sum(p.get("planCount", 0) for p in pages)
    return {
        "pages": pages,
        "snapshot": {"schemaVersion": 1, "capturedAt": "2026-12-30T00:00:00Z", "pages": pages, "pagesSucceeded": succeeded, "pagesFailed": failed, "pagesMonitored": len(pages), "totalPlans": total_plans},
        "diffReport": {"comparedAgainstBaseline": False, "pagesChanged": 0, "totalChanges": 0, "pages": [], "addedPages": [], "removedPages": [], "skippedComparisonUrls": []},
        "markdownReport": "# Report\n",
        "summary": {
            "capturedAt": "2026-12-30T00:00:00Z",
            "pagesMonitored": len(pages),
            "pagesSucceeded": succeeded,
            "pagesFailed": failed,
            "pagesSkippedRobots": robots,
            "totalPlans": total_plans,
            "comparedAgainstBaseline": False,
            "pagesChanged": 0,
            "totalChanges": 0,
            "addedPagesCount": 0,
            "removedPagesCount": 0,
            "highConfidencePages": succeeded,
            "mediumConfidencePages": 0,
            "lowConfidencePages": len(pages) - succeeded,
        },
    }


def test_main_fails_on_empty_start_urls(monkeypatch):
    fake_actor = FakeActor({"startUrls": []})
    _install_fake_apify(monkeypatch, fake_actor)
    asyncio.run(actor_main.main())
    assert len(fake_actor.failed_messages) == 1
    assert not fake_actor.pushed_items
    assert not fake_actor.charge_calls


def test_main_ppe_billing_only_charges_valid_html_pages(monkeypatch):
    monkeypatch.setenv("APIFY_USER_IS_PAYING", "1")
    fake_actor = FakeActor(
        {
            "startUrls": [{"url": "https://ok.example/pricing"}],
            "maxPages": 10,
            "allowPrivateHosts": True,
        }
    )
    _install_fake_apify(monkeypatch, fake_actor)

    captured_kwargs: dict = {}

    async def fake_monitor(urls, **kwargs):
        captured_kwargs.update(kwargs)
        return _make_page_result(
            [
                {"url": "https://ok.example/pricing", "status": 200, "planCount": 2, "issues": []},
                {"url": "https://err.example/pricing", "status": 404, "planCount": 0, "issues": ["http-404"]},
                {"url": "https://pdf.example/pricing.pdf", "status": 200, "planCount": 0, "issues": ["non-html"]},
                {"url": "https://rob.example/pricing", "status": None, "planCount": 0, "issues": ["robots-disallowed"]},
                {"url": "http://127.0.0.1:9999/", "status": None, "planCount": 0, "issues": ["unsafe-url"]},
            ]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor)
    asyncio.run(actor_main.main())

    # SSRF flag must always be forced False.
    assert captured_kwargs["allow_private_hosts"] is False

    charged_pushes = [
        item for item in fake_actor.pushed_items if item[2].get("charged_event_name") is not None
    ]
    assert len(charged_pushes) == 1
    assert charged_pushes[0][0]["url"] == "https://ok.example/pricing"
    assert charged_pushes[0][2]["charged_event_name"] == "pricing-page-checked"

    assert fake_actor.charge_calls == [{"event_name": "diff-report-generated", "count": 1}]
    assert set(fake_actor.kv_sets.keys()) == {
        "pricing-snapshot.json",
        "diff-report.json",
        "pricing-report.md",
    }
    summary_item = fake_actor.pushed_items[-1][0]
    assert summary_item["recordType"] == "summary"
    assert "charged_event_name" not in fake_actor.pushed_items[-1][2]
    assert summary_item["chargeLimitReached"] is False


def test_main_honors_event_charge_limit_on_push_and_charge(monkeypatch):
    monkeypatch.setenv("APIFY_USER_IS_PAYING", "1")
    fake_actor = FakeActor(
        {"startUrls": [{"url": "https://a.example/pricing"}, {"url": "https://b.example/pricing"}]},
        push_charge_limit_on=1,
    )
    _install_fake_apify(monkeypatch, fake_actor)

    async def fake_monitor(urls, **kwargs):
        return _make_page_result(
            [
                {"url": "https://a.example/pricing", "status": 200, "planCount": 1, "issues": []},
                {"url": "https://b.example/pricing", "status": 200, "planCount": 1, "issues": []},
            ]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor)
    asyncio.run(actor_main.main())

    assert fake_actor.pushed_items[0][2].get("charged_event_name") == "pricing-page-checked"
    assert "charged_event_name" not in fake_actor.pushed_items[1][2]
    assert fake_actor.charge_calls == []
    assert fake_actor.pushed_items[-1][0]["chargeLimitReached"] is True

    # Now test charge limit returned from Actor.charge(diff-report-generated).
    fake_actor2 = FakeActor(
        {"startUrls": [{"url": "https://a.example/pricing"}]},
        report_charge_limit=True,
    )
    _install_fake_apify(monkeypatch, fake_actor2)

    async def fake_monitor_one(urls, **kwargs):
        return _make_page_result(
            [{"url": "https://a.example/pricing", "status": 200, "planCount": 1, "issues": []}]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor_one)
    asyncio.run(actor_main.main())
    assert fake_actor2.charge_calls == [{"event_name": "diff-report-generated", "count": 1}]
    assert fake_actor2.pushed_items[-1][0]["chargeLimitReached"] is True


def test_main_named_kv_store_load_save_and_skip_on_zero_success(monkeypatch):
    monkeypatch.setenv("APIFY_USER_IS_PAYING", "1")
    prior_snapshot = {"schemaVersion": 1, "capturedAt": "2026-12-01T00:00:00Z", "pages": []}
    store = FakeKVStore(initial={"pricing-snapshot.json": prior_snapshot})
    fake_actor = FakeActor(
        {
            "startUrls": [{"url": "https://a.example/pricing"}],
            "persistSnapshotStoreName": "my-pricing-store",
        },
        named_store=store,
    )
    _install_fake_apify(monkeypatch, fake_actor)

    seen_prev = {}

    async def fake_monitor(urls, **kwargs):
        seen_prev["val"] = kwargs.get("previous_snapshot")
        return _make_page_result(
            [{"url": "https://a.example/pricing", "status": 200, "planCount": 1, "issues": []}]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor)
    asyncio.run(actor_main.main())

    assert fake_actor.opened_store_names == ["my-pricing-store"]
    assert seen_prev["val"] == prior_snapshot
    assert len(store.set_calls) == 1
    assert store.set_calls[0][0] == "pricing-snapshot.json"
    summary = fake_actor.pushed_items[-1][0]
    assert summary["baselineLoadedFromStore"] is True
    assert summary["baselineSavedToStore"] is True

    # Zero succeeded pages: do not overwrite baseline KV store and do not charge report event.
    store2 = FakeKVStore(initial={"pricing-snapshot.json": prior_snapshot})
    fake_actor2 = FakeActor(
        {
            "startUrls": [{"url": "https://bad.example/pricing"}],
            "persistSnapshotStoreName": "my-pricing-store",
        },
        named_store=store2,
    )
    _install_fake_apify(monkeypatch, fake_actor2)

    async def fake_monitor_fail(urls, **kwargs):
        return _make_page_result(
            [{"url": "https://bad.example/pricing", "status": 500, "planCount": 0, "issues": ["http-500"]}]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor_fail)
    asyncio.run(actor_main.main())

    assert not store2.set_calls
    assert not fake_actor2.charge_calls
    summary2 = fake_actor2.pushed_items[-1][0]
    assert summary2["baselineLoadedFromStore"] is True
    assert summary2["baselineSavedToStore"] is False


def test_main_explicit_previous_snapshot_overrides_named_store_load(monkeypatch):
    monkeypatch.setenv("APIFY_USER_IS_PAYING", "0")
    store_snap = {"schemaVersion": 1, "capturedAt": "2026-11-01T00:00:00Z", "pages": []}
    explicit_snap = {"schemaVersion": 1, "capturedAt": "2026-12-20T00:00:00Z", "pages": []}
    store = FakeKVStore(initial={"pricing-snapshot.json": store_snap})
    fake_actor = FakeActor(
        {
            "startUrls": [{"url": "https://a.example/pricing"}],
            "maxPages": 10,
            "previousSnapshot": explicit_snap,
            "persistSnapshotStoreName": "my-pricing-store",
        },
        named_store=store,
    )
    _install_fake_apify(monkeypatch, fake_actor)

    seen = {}

    async def fake_monitor(urls, **kwargs):
        seen["max_pages"] = kwargs.get("max_pages")
        seen["prev"] = kwargs.get("previous_snapshot")
        return _make_page_result(
            [{"url": "https://a.example/pricing", "status": 200, "planCount": 1, "issues": []}]
        )

    monkeypatch.setattr(actor_main, "monitor_pricing_pages", fake_monitor)
    asyncio.run(actor_main.main())

    assert seen["max_pages"] == 3
    assert seen["prev"] == explicit_snap
    summary = fake_actor.pushed_items[-1][0]
    assert summary["freeTierCapped"] is True
    assert summary["baselineLoadedFromStore"] is False
    assert summary["baselineSavedToStore"] is True
    assert any("Free-tier preview" in w for w in fake_actor.log.warnings)
