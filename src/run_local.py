"""Zero-Apify standalone CLI for running SaaS Pricing & Plan Diff Monitor locally.

Example:
    python -m src.run_local --url https://example.com/pricing --max-pages 5 --prev prev_snapshot.json --out output
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Sequence

from .core import DEFAULT_USER_AGENT, monitor_pricing_pages


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.run_local",
        description="Monitor public SaaS pricing pages, extract plans, and diff against a baseline snapshot.",
    )
    parser.add_argument(
        "--url",
        action="append",
        required=True,
        dest="urls",
        help="Public HTTP/HTTPS pricing page URL (repeat flag for multiple URLs).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=10,
        help="Maximum number of pricing pages to process (default: 10).",
    )
    parser.add_argument(
        "--prev",
        default=None,
        help="Path to a previous pricing-snapshot.json baseline file for diffing.",
    )
    parser.add_argument(
        "--out",
        default="output",
        help="Output directory for pricing-snapshot.json, diff-report.json, pricing-report.md, and pages.json (default: output).",
    )
    parser.add_argument(
        "--ignore-robots-txt",
        action="store_true",
        default=False,
        help="Skip robots.txt checks (keep false for normal public monitoring).",
    )
    parser.add_argument(
        "--allow-private-hosts",
        action="store_true",
        default=False,
        help="Allow localhost/private IPs (use ONLY for local smoke tests).",
    )
    parser.add_argument(
        "--delay-ms",
        type=int,
        default=300,
        help="Polite delay between page fetches in milliseconds (default: 300).",
    )
    parser.add_argument(
        "--no-plans-markdown",
        action="store_true",
        default=False,
        help="Omit per-page plansMarkdown from pages.json (pricing-report.md is still generated).",
    )
    parser.add_argument(
        "--user-agent",
        default=DEFAULT_USER_AGENT,
        help="Custom HTTP User-Agent header.",
    )
    return parser


def _print_summary(result: dict, out_dir: Path) -> None:
    summary = result["summary"]
    diff = result["diffReport"]

    print("")
    print("=== SaaS Pricing & Plan Diff Summary ===")
    print(f"Captured At:         {summary['capturedAt']}")
    print(
        f"Pages:               {summary['pagesSucceeded']} succeeded, "
        f"{summary['pagesFailed']} failed, "
        f"{summary['pagesSkippedRobots']} skipped (robots.txt)"
    )
    print(
        f"Total Plans:         {summary['totalPlans']} "
        f"(confidence high={summary['highConfidencePages']}, "
        f"medium={summary['mediumConfidencePages']}, "
        f"low={summary['lowConfidencePages']})"
    )
    print(
        f"Baseline Diff:       {'YES' if diff['comparedAgainstBaseline'] else 'NO'} "
        f"| pagesChanged={summary['pagesChanged']}, totalChanges={summary['totalChanges']}"
    )

    if diff["comparedAgainstBaseline"] and diff["totalChanges"] > 0:
        print("")
        print("Detected Changes:")
        for url in diff["addedPages"]:
            print(f"  - [PAGE ADDED] {url}")
        for url in diff["removedPages"]:
            print(f"  - [PAGE REMOVED] {url}")
        for p_diff in diff["pages"]:
            if not p_diff["hasChanges"]:
                continue
            url = p_diff["url"]
            for plan in p_diff["plansAdded"]:
                print(f"  - [PLAN ADDED] {url} -> {plan['name']} ({plan['priceRaw']})")
            for plan in p_diff["plansRemoved"]:
                print(f"  - [PLAN REMOVED] {url} -> {plan['name']} ({plan['priceRaw']})")
            for pc in p_diff["priceChanges"]:
                print(
                    f"  - [PRICE {pc['changeType'].upper()}] {url} -> {pc['planName']}: "
                    f"{pc['oldCurrency'] or ''} {pc['oldPrice']} -> "
                    f"{pc['currency'] or ''} {pc['newPrice']}"
                )
            for fc in p_diff["featureChanges"]:
                if fc["added"]:
                    print(
                        f"  - [FEATURES ADDED] {url} -> {fc['planName']}: "
                        + "; ".join(fc["added"])
                    )
                if fc["removed"]:
                    print(
                        f"  - [FEATURES REMOVED] {url} -> {fc['planName']}: "
                        + "; ".join(fc["removed"])
                    )

    print("")
    print("Saved Outputs:")
    print(f"  - {out_dir / 'pricing-snapshot.json'}")
    print(f"  - {out_dir / 'diff-report.json'}")
    print(f"  - {out_dir / 'pricing-report.md'}")
    print(f"  - {out_dir / 'pages.json'}")
    print("")


async def _run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    previous_snapshot = None
    if args.prev:
        prev_path = Path(args.prev)
        previous_snapshot = json.loads(prev_path.read_text(encoding="utf-8"))

    result = await monitor_pricing_pages(
        args.urls,
        max_pages=args.max_pages,
        respect_robots_txt=not args.ignore_robots_txt,
        request_delay_ms=args.delay_ms,
        user_agent=args.user_agent,
        previous_snapshot=previous_snapshot,
        include_raw_plans_markdown=not args.no_plans_markdown,
        allow_private_hosts=args.allow_private_hosts,
    )

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "pricing-snapshot.json").write_text(
        json.dumps(result["snapshot"], indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "diff-report.json").write_text(
        json.dumps(result["diffReport"], indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "pricing-report.md").write_text(
        result["markdownReport"],
        encoding="utf-8",
    )
    (out_dir / "pages.json").write_text(
        json.dumps(result["pages"], indent=2) + "\n",
        encoding="utf-8",
    )

    _print_summary(result, out_dir)
    return 0 if result["summary"]["pagesSucceeded"] > 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(argv))


if __name__ == "__main__":
    raise SystemExit(main())
