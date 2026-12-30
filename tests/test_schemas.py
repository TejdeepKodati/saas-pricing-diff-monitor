"""Schema, Apify v1 contract, SKILL.md, and pure-ASCII checks."""

from __future__ import annotations

import json
import pathlib
import re
import sys

import pytest

ACTOR_ROOT = pathlib.Path(__file__).resolve().parent.parent
ACTOR_DIR = ACTOR_ROOT / ".actor"
SKILL_PATH = pathlib.Path(r"D:\Earn\skills\saas-pricing-diff-monitor-skill\SKILL.md")

if str(ACTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(ACTOR_ROOT))

from src import core, main as actor_main  # noqa: E402


def _load_json(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_actor_json_v1_wiring():
    data = _load_json(ACTOR_DIR / "actor.json")
    assert data["actorSpecification"] == 1
    assert data["name"] == "saas-pricing-diff-monitor"
    assert isinstance(data.get("title"), str) and data["title"].strip()
    assert isinstance(data.get("description"), str) and data["description"].strip()
    assert (ACTOR_DIR / data["dockerfile"]).resolve().is_file()
    assert (ACTOR_DIR / data["readme"]).resolve().is_file()
    assert (ACTOR_DIR / data["input"]).resolve().is_file()
    assert (ACTOR_DIR / data["output"]).resolve().is_file()
    assert (ACTOR_DIR / data["storages"]["dataset"]).resolve().is_file()
    assert data["defaultRunOptions"]["memoryMbytes"] == 256


def test_input_schema_v1_valid():
    data = _load_json(ACTOR_DIR / "input_schema.json")
    assert data["schemaVersion"] == 1
    assert data["type"] == "object"
    assert "startUrls" in data["required"]
    props = data["properties"]

    start_urls = props["startUrls"]
    assert start_urls["type"] == "array"
    assert start_urls["editor"] == "requestListSources"
    # Apify input schema disallows custom keys on requestListSources items.
    assert "items" not in start_urls

    for field_name, spec in props.items():
        if spec.get("type") == "integer":
            assert spec.get("editor") == "number", f"{field_name} missing editor:number"

    assert props["maxPages"]["default"] == actor_main.DEFAULT_MAX_PAGES
    assert props["maxPages"]["minimum"] == actor_main.MIN_MAX_PAGES
    assert props["maxPages"]["maximum"] == actor_main.MAX_MAX_PAGES
    assert props["requestDelayMs"]["default"] == actor_main.DEFAULT_REQUEST_DELAY_MS
    assert props["requestDelayMs"]["minimum"] == actor_main.MIN_REQUEST_DELAY_MS
    assert props["requestDelayMs"]["maximum"] == actor_main.MAX_REQUEST_DELAY_MS
    assert props["userAgent"]["default"] == core.DEFAULT_USER_AGENT


def test_output_schema_v1_templates_valid():
    data = _load_json(ACTOR_DIR / "output_schema.json")
    assert data["actorOutputSchemaVersion"] == 1
    assert data["type"] == "object"
    props = data["properties"]
    assert props["overview"]["template"] == "{{links.apiDefaultDatasetUrl}}/items?view=overview"
    assert props["dataset"]["template"] == "{{links.apiDefaultDatasetUrl}}/items"
    assert (
        props["pricingSnapshot"]["template"]
        == f"{{{{links.apiDefaultKeyValueStoreUrl}}}}/records/{actor_main.SNAPSHOT_KV_KEY}"
    )
    assert (
        props["diffReport"]["template"]
        == f"{{{{links.apiDefaultKeyValueStoreUrl}}}}/records/{actor_main.DIFF_REPORT_KV_KEY}"
    )
    assert (
        props["pricingReport"]["template"]
        == f"{{{{links.apiDefaultKeyValueStoreUrl}}}}/records/{actor_main.MARKDOWN_REPORT_KV_KEY}"
    )


def test_dataset_schema_v1_valid():
    data = _load_json(ACTOR_DIR / "dataset_schema.json")
    assert data["actorSpecification"] == 1
    field_props = data["fields"]["properties"]

    for name, spec in field_props.items():
        if spec.get("type") == "array":
            assert isinstance(spec.get("items"), dict), f"{name} missing explicit items"
            assert "type" in spec["items"], f"{name}.items missing type"

    assert isinstance(field_props["status"]["type"], list)
    assert "integer" in field_props["status"]["type"]
    assert "null" in field_props["status"]["type"]

    overview = data["views"]["overview"]
    transform_fields = overview["transformation"]["fields"]
    display_props = overview["display"]["properties"]
    for field in transform_fields:
        assert field in field_props, f"overview field {field} missing in fields.properties"
        assert field in display_props, f"overview field {field} missing in display.properties"


def test_pay_per_event_flat_and_matches_main():
    data = _load_json(ACTOR_DIR / "pay_per_event.json")
    assert isinstance(data, dict)
    assert set(data.keys()) == {
        actor_main.EVENT_PRICING_PAGE_CHECKED,
        actor_main.EVENT_DIFF_REPORT_GENERATED,
    }
    for event_name, spec in data.items():
        assert isinstance(spec, dict), f"{event_name} must be flat event object"
        assert isinstance(spec.get("eventTitle"), str) and spec["eventTitle"].strip()
        assert isinstance(spec.get("eventDescription"), str) and spec["eventDescription"].strip()
        assert isinstance(spec.get("eventPriceUsd"), (int, float))
        assert spec["eventPriceUsd"] > 0


def test_dockerfile_and_requirements():
    dockerfile = (ACTOR_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM apify/actor-python:3.12" in dockerfile
    assert "COPY requirements.txt" in dockerfile
    assert 'CMD ["python3", "-m", "src"]' in dockerfile

    reqs = (ACTOR_ROOT / "requirements.txt").read_text(encoding="utf-8")
    for pkg in ("apify", "httpx", "beautifulsoup4", "lxml"):
        assert re.search(rf"^{pkg}\b", reqs, re.MULTILINE), f"Missing requirement {pkg}"


def test_skill_md_frontmatter_and_alignment():
    assert SKILL_PATH.is_file()
    text = SKILL_PATH.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    parts = text.split("---\n", 2)
    assert len(parts) == 3, "Invalid YAML frontmatter delimiters"
    fm = parts[1]
    assert re.search(r"^name:\s*saas-pricing-diff-monitor\s*$", fm, re.MULTILINE)
    assert re.search(r"^description:\s*\S+", fm, re.MULTILINE)
    for token in (
        actor_main.EVENT_PRICING_PAGE_CHECKED,
        actor_main.EVENT_DIFF_REPORT_GENERATED,
        actor_main.SNAPSHOT_KV_KEY,
        actor_main.DIFF_REPORT_KV_KEY,
        actor_main.MARKDOWN_REPORT_KV_KEY,
    ):
        assert token in text, f"SKILL.md missing reference to {token}"


def test_all_actor_and_skill_files_pure_ascii():
    offenders: list[str] = []
    targets: list[pathlib.Path] = [
        p
        for p in ACTOR_ROOT.rglob("*")
        if (
            p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and ".pytest_cache" not in p.parts
        )
    ]
    targets.append(SKILL_PATH)

    for path in targets:
        raw = path.read_bytes()
        non_ascii_positions = [idx for idx, b in enumerate(raw) if b > 127]
        if non_ascii_positions:
            offenders.append(f"{path}: {len(non_ascii_positions)} non-ASCII byte(s)")
    assert not offenders, "Non-ASCII bytes found: " + "; ".join(offenders)
