# SaaS Pricing & Plan Diff Monitor

**Actor slug:** `tejdeep/saas-pricing-diff-monitor`

Lightweight, browserless Apify Actor that monitors public SaaS pricing pages, extracts structured plan tiers (name, numeric price, currency, billing cadence, raw label, unit, and key feature bullets), and computes deterministic diffs against a previous baseline snapshot JSON or a persistent named Key-Value Store.

Built for **competitive intelligence teams, RevOps, founders, SaaS buyers, and AI agents / MCP workflows** that need reliable pricing change tracking at low cost (256 MB RAM, zero headless browser overhead).

## Features

- **Three-stage extraction pipeline**
  1. **JSON-LD structured offers** (`Product`, `SoftwareApplication`, `WebApplication`, `Service`, `Offer`, `AggregateOffer`).
  2. **Heuristic pricing card/tier detector** (handles pricing grids, cards, columns, badges, and enterprise/custom tiers).
  3. **Pricing comparison table fallback** (maps column headers and price rows to plans with feature bullets).
- **Currency & billing normalization**
  - Normalizes `$` / `US$` -> `USD`, Euro glyph -> `EUR`, Pound glyph -> `GBP`, Rupee glyph / `Rs.` -> `INR`, Yen glyph -> `JPY`, plus `CAD`, `AUD`, `SGD`, `NZD`, `CHF`, `SEK`, `NOK`, `DKK`.
  - Detects `monthly`, `annual`, `one-time`, `custom`, and `free` billing cadences plus per-seat/per-user units.
  - Handles US/UK (`1,299.99`) and European (`1.299,99`, `29,99`) price formats.
- **Deterministic snapshot diff engine**
  - Reports `addedPages`, `removedPages`, `plansAdded`, `plansRemoved`, `priceChanges` (`delta`, `pctChange`, `changeType`), and `featureChanges` (`added`, `removed`).
  - Skips errored/non-HTML/blocked pages during comparison so temporary outages never produce false "plan removed" alerts.
- **Scheduled baseline persistence**
  - Pass `persistSnapshotStoreName` to automatically load the prior `pricing-snapshot.json` and save the latest snapshot across scheduled Apify runs.
- **Shareable Markdown report**
  - Writes `pricing-report.md` ready to paste into Slack, Notion, Linear, or a client deliverable.
- **Extraction confidence & diagnostics**
  - Rates every page `high`, `medium`, or `low` and emits actionable issues (`no-plans-detected`, `js-rendered-likely`, `missing-currency`, `partial-pricing`, `robots-disallowed`, `non-html`, `unsafe-url`).

## Pricing & Free-Tier Cap

Pay-per-event pricing:

| Event | Price (USD) | Charged When |
| --- | --- | --- |
| `pricing-page-checked` | `$0.01` / page | Only on successful HTTP `200..299` HTML pricing pages (never charged on errors, unfollowed redirects, SSRF blocks, robots skips, or non-HTML responses) |
| `diff-report-generated` | `$0.02` / run | Charged once when at least one pricing page succeeds |

Free-tier Apify preview accounts are capped at **3 pages per run**. Paying accounts can monitor up to **50 pages per run**.

## Input Example

```json
{
  "startUrls": [
    { "url": "https://example.com/pricing" }
  ],
  "maxPages": 10,
  "respectRobotsTxt": true,
  "requestDelayMs": 300,
  "userAgent": "SaasPricingDiffMonitor/0.1 (+https://github.com/TejdeepKodati/saas-pricing-diff-monitor)",
  "persistSnapshotStoreName": "my-saas-pricing-baselines",
  "includeRawPlansMarkdown": true
}
```

To diff manually without a named Key-Value Store, pass the previous run's `pricing-snapshot.json` object inside `previousSnapshot`.

## Output Artifacts

Default **Key-Value Store**:
- `pricing-snapshot.json` -- full structured snapshot (reusable as next run's `previousSnapshot`).
- `diff-report.json` -- deterministic page, plan, price, and feature diff output.
- `pricing-report.md` -- pure-ASCII Markdown summary table and diff highlights.

Default **Dataset**:
- One record per monitored pricing URL (`url`, `status`, `title`, `planCount`, `plans`, `hasFreeTier`, `hasEnterpriseCustom`, `extractionStrategy`, `extractionConfidence`, `issues`, `plansMarkdown`).
- Final uncharged summary record with `"recordType": "summary"`.

### Sample Page Record

```json
{
  "url": "https://example.com/pricing",
  "status": 200,
  "title": "Pricing - Example SaaS",
  "planCount": 3,
  "hasFreeTier": true,
  "hasEnterpriseCustom": true,
  "extractionStrategy": "pricing-card",
  "extractionConfidence": "high",
  "currencies": ["USD"],
  "issues": [],
  "plans": [
    {
      "name": "Free",
      "price": 0.0,
      "currency": "USD",
      "billing": "free",
      "priceRaw": "USD 0 (free)",
      "unit": "",
      "features": ["Up to 3 projects", "Community support"],
      "source": "pricing-card"
    },
    {
      "name": "Pro",
      "price": 29.0,
      "currency": "USD",
      "billing": "monthly",
      "priceRaw": "USD 29 per user/mo",
      "unit": "per user",
      "features": ["Unlimited projects", "Priority email support"],
      "source": "pricing-card"
    },
    {
      "name": "Enterprise",
      "price": null,
      "currency": null,
      "billing": "custom",
      "priceRaw": "Custom",
      "unit": "",
      "features": ["SSO & SAML", "Dedicated SLA"],
      "source": "pricing-card"
    }
  ]
}
```

### Sample Diff Output (`diff-report.json`)

```json
{
  "comparedAgainstBaseline": true,
  "previousCapturedAt": "2026-12-23T09:00:00Z",
  "currentCapturedAt": "2026-12-30T09:00:00Z",
  "addedPages": [],
  "removedPages": [],
  "skippedComparisonUrls": [],
  "pagesChanged": 1,
  "totalChanges": 2,
  "pages": [
    {
      "url": "https://example.com/pricing",
      "hasChanges": true,
      "plansAdded": [],
      "plansRemoved": [],
      "priceChanges": [
        {
          "planName": "Pro",
          "oldPrice": 29.0,
          "newPrice": 39.0,
          "delta": 10.0,
          "pctChange": 34.48,
          "oldCurrency": "USD",
          "currency": "USD",
          "oldBilling": "monthly",
          "billing": "monthly",
          "changeType": "increase"
        }
      ],
      "featureChanges": [
        {
          "planName": "Pro",
          "billing": "monthly",
          "added": ["Audit logs"],
          "removed": []
        }
      ]
    }
  ]
}
```

## AI Agent / MCP Usage

Call `tejdeep/saas-pricing-diff-monitor` from an MCP client or Apify API integration:
1. Invoke the Actor with `startUrls` (and optionally `persistSnapshotStoreName` for recurring checks).
2. Read the dataset summary item (`recordType == "summary"`) for `pagesChanged` and `totalChanges`.
3. Fetch `diff-report.json` for machine-readable deltas and `pricing-report.md` for human-ready summaries.

## Safety & Legal Guardrails

- Targets **public, logged-out HTTP/HTTPS pricing pages only**.
- Respects `robots.txt` per origin by default (including redirect hops); HTTP 5xx on `robots.txt` is treated conservatively as disallow-all.
- Enforces polite per-request delays (`requestDelayMs`, default `300 ms`).
- Blocks SSRF targets unconditionally in Apify Cloud (`allowPrivateHosts=False`): non-HTTP(S) schemes, embedded URL credentials, localhost/metadata/private IPs, IPv4-mapped IPv6, NAT64 `64:ff9b::/96`, obfuscated IPv4 literals, and DNS lookup failures.
- Streams HTTP responses with hard caps (5 MB HTML, 512 KB `robots.txt`) and aborts early on non-HTML `Content-Type`.
- Does NOT bypass logins, paywalls, or CAPTCHAs, and does NOT harvest PII.

## Local Development (Zero Apify Dependency)

Install core dependencies (`httpx`, `beautifulsoup4`, `lxml`), then run the standalone CLI:

```powershell
# Run baseline capture
python -m src.run_local --url https://example.com/pricing --max-pages 5 --out output

# Diff against a saved baseline snapshot
python -m src.run_local --url https://example.com/pricing --max-pages 5 --prev baseline/pricing-snapshot.json --out output
```

CLI flags:
- `--url` (repeatable, required): public pricing page URL.
- `--max-pages` (default `10`): maximum URLs to process.
- `--prev`: path to previous `pricing-snapshot.json`.
- `--out` (default `output`): output directory for `pricing-snapshot.json`, `diff-report.json`, `pricing-report.md`, and `pages.json`.
- `--delay-ms` (default `300`): delay between page fetches.
- `--ignore-robots-txt`: skip `robots.txt` checks (keep default `false` for public runs).
- `--allow-private-hosts`: allow localhost/private IPs ONLY for local smoke tests.
- `--no-plans-markdown`: omit `plansMarkdown` from `pages.json`.

Exit code is `0` when at least one pricing page succeeds, or `1` when zero pages succeed.
