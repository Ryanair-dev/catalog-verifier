# Catalog Verifier — Amazon Listing Verification

A local web app that automates the vetting of CPG vendor catalog products against their Amazon listings. Built for high-volume daily use by an e-commerce ops team.
---

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # add your API keys
python main.py
```

Open `http://127.0.0.1:8000`.

---

## Environment variables (`.env`)

| Variable | Required | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | Optional | AI Extractor and AI Re-check (GPT-4o / GPT-4o-mini) |
| `ANTHROPIC_API_KEY` | Optional | Claude-backed AI checks when configured |
| `AMZ_CLIENT_ID` / `SP_API_CLIENT_ID` | Optional | Analytics SP-API search |
| `AMZ_CLIENT_SECRET` / `SP_API_CLIENT_SECRET` | Optional | Analytics SP-API search |
| `REFRESH_TOKEN` / `SP_API_REFRESH_TOKEN` | Optional | Analytics SP-API search |
| `AMZ_SELLER_ID` / `SP_API_SELLER_ID` | Optional | Listing eligibility checks |
| `MARKETPLACE_ID` / `SP_API_MARKETPLACE_ID` | Optional | Defaults to `ATVPDKIKX0DER` (US) |
| `CATALOG_VERIFIER_API_TOKEN` | Optional | Requires `X-CV-Token` on API calls when set |
| `CATALOG_VERIFIER_MAX_UPLOAD_MB` | Optional | Upload size cap; defaults to `25` |
| `MONDAY_API_TOKEN` | Optional | Sends Report-button reports to the "Match Reports" Monday board. Server side only |
| `MONDAY_REPORTS_BOARD_ID` | Optional | That board's id (from its URL); the test copy while testing |
| `MONDAY_API_VERSION` | Optional | Monday API version; defaults to `2026-10` |
| `MONDAY_REPORTERS` | Optional | Only if "Reported by" is a People column: `Avi=123, Victoria=456` |
| `FEEDBACK_ADMIN_KEY` | Optional | Dev key for the feedback CSV and `/api/feedback/monday/status` |

All are optional. Features that need a missing key are disabled with a clear UI message.

### Analytics matcher and optional agents

Verification scans and Analytics keep their existing candidate retrieval and use the new matcher for scoring. Each scan/run can select **Weighted**, **Cascade**, or **Classifier**. Analytics' two LLM agents remain optional and off by default:

- The selected scorer is the source of automatic match verdicts in Verification, Match-from-Keepa, and Analytics. The older confidence-scoring engine is not used for these results. Pair Manager blacklist/verified records do not change automatic scan verdicts; blacklist status can still be shown. Explicit user verdict actions remain separate.
- Every Analytics offer title is normalized using the matcher’s `normalize_text()` before retrieval and scoring (lowercase, trim, collapse whitespace). The matcher’s own scoring code parses measurements, sizes, colors, and bundle counts from the title. The original uploaded title remains unchanged in catalog data and UI; abbreviation expansion is only done by the optional query agent on fallback rows.
- **LLM query fallback** runs only for catalog rows where regular retrieval returned no candidates. It expands abbreviated titles, searches Amazon, and can retry once with a revised query. Per-row queries, token use, and results are saved with the run.
- **LLM approval verifier** audits scorer-approved matches only. A flagged approval is downgraded to Review; review and rejected candidates are not sent for verification.

Both use Anthropic Claude and require `ANTHROPIC_API_KEY`. The run detail shows query-fallback token use and estimated cost per 10 fallback offers.

---

## Verification tab

### Workflow

1. Upload a vendor catalog (`.xlsx` / `.csv`) and map columns (UPC, Item ID, Title, ASIN).
2. Attach the matching Keepa Product Viewer export or standard Amazon export.
3. Click **Run Verification**. Results appear in three tabs: Approved / Review / Not Approved.
4. Work through the Review tab — Approve or Discard each item.
5. Export to a colour-coded `.xlsx` with all signals and a plain-English reason column.

### Confidence signals

Select **Weighted**, **Cascade**, or **Classifier** in the scan wizard. These are the same matcher scorers used in Analytics; their own signals and verdict rules determine the automatic result. Existing Verify scans still compare catalog rows with their supplied ASINs, while Match-from-Keepa still retrieves candidates from the attached Keepa export.

### Override actions

| Tab | Available actions |
|---|---|
| Approved | **Reject** → moves to Not Approved, blacklists the pair |
| Review | **Approve** (tags *Reviewed*) · **Discard** → Not Approved, blacklists |
| Not Approved | **Promote to Approved** (tags *Manually Approved*) |

Bulk buttons per tab apply the action to every visible row.

### Export (20 columns)

`UPC/EAN · Item ID · Vendor Title · Brand · ASIN · Amazon Title · Confidence Score · Verdict · Review Status · UPC Signal · Item ID Signal · Brand Signal · Title Signal · Pack Signal · Amz Pack · Barcode DB Match · Duplicate Flag · Original Verdict · Notes · Reason`

---

## Analytics tab

### Workflow

1. Upload a vendor catalog file. Step through the wizard: pick the header row, map columns (UPC, Title, Brand, Item ID).
2. Choose search methods (UPC, title keyword, brand+keyword) and page depth.
3. Click **Start Run**. The SP-API engine searches Amazon for each catalog item, scores the candidates, and assigns verdicts.
4. Review results in the run detail view — promote, reject, or bulk-action by verdict bucket.

### Search methods

| Method | How it works |
|---|---|
| UPC barcode | `SearchCatalogItems` by `EAN` identifier |
| Title keyword | Cleans the vendor title (optionally via GPT-4o) and searches by keyword |
| Brand + keyword | Narrows the keyword search to the vendor's brand |

Results are deduplicated and ranked by confidence score.

---

## AI features

### AI Extractor
Calls GPT-4o to unabbreviate terse vendor titles token-by-token and extract structured attributes (product type, size, pack count, variant, form). Any new abbreviations discovered are silently added to the library under *Product Attributes*. Toggle the **AI Extract** button in the scan wizard.

### AI Re-check
A second-pass audit on existing scan results. For each row in the selected verdict buckets, GPT-4o-mini reviews the vendor title, Amazon title, current verdict, and signal breakdown, and returns a *suggested* verdict + one-line reason. Suggestions are displayed alongside the original verdict — nothing auto-applies. Available from the **AI Re-check** button in the scan header.

| Model | Approx. cost/row |
|---|---|
| gpt-4o-mini | ~$0.000083 |
| gpt-4o | ~$0.00083 |

---

## Pair Manager tab

Search the blacklist by UPC or ASIN. Shows the confidence at rejection, the failed signals, and the date. Use **Unlock Pair** to remove a pair from the blacklist if a rejection was made in error.

---

## Abbreviation library

10 built-in categories: Colors, Sizes, UOMs, Forms, Sterility, Materials, Scents, Flavors, Packaging, Product Attributes. Editable from the Settings side panel. The AI Extractor auto-learns into *Product Attributes*. The library is used by both the rule-based extractor and as known-abbreviation context for GPT-4o.

---

## Barcode lookup chain

Five keyless sources tried in order: Open Food Facts → Open Beauty Facts → Open Products Facts → UPC Item DB → DuckDuckGo scrape. Results are looked up on demand and retained on the current results row; each row has a **Clear cache** button to force a fresh lookup.

---

## Project structure

```
catalog-verifier/
├── main.py                         # FastAPI entrypoint
├── Dockerfile                      # Container image (see "Deploying to Azure")
├── routers/                        # One file per API area (~26 routers)
│   ├── scans.py                    # Scan lifecycle, verify, AI re-check
│   ├── analytics.py                # Analytics runs CRUD + verdict overrides
│   ├── verify.py · export.py · barcode.py · pairs.py · library.py · settings.py
│   ├── feedback.py                 # Report button → Monday "Match Reports" board
│   ├── vendor_offers.py · create_po.py · reorder_analytics.py · …  # Price Desk / PO tools
│   └── health_check.py · eligibility.py · walmart.py · …
├── services/
│   ├── database.py                 # SQLite layer (auto-created on first run)
│   ├── confidence.py               # Weighted signal scoring + ASIN floor
│   ├── extractor.py                # Rule-based + GPT-4o attribute extraction
│   ├── ai_recheck.py               # GPT-4o-mini second-pass verdict suggestions
│   ├── barcode_lookup.py           # 5-source barcode chain
│   ├── azure_sql.py                # Live SellerCloud catalog mirror (Azure SQL)
│   ├── analytics/
│   │   ├── runner.py               # SP-API search orchestration
│   │   ├── matching_core/          # Weighted, Cascade, Classifier scorers + LLM agents
│   │   ├── ai_check.py             # LLM audit of Review candidates
│   │   ├── ai_cost.py              # AI spend ledger + estimates (AI Costs tab)
│   │   ├── upc_lookup.py           # Barcode DB lookup + agreement marks
│   │   ├── vision_check/           # Image comparison (vendor vs Amazon)
│   │   ├── data_cleaning/          # Amazon title cleaner + cross-run cache
│   │   └── parser.py               # Catalog file parsing
│   └── spapi/                      # SP-API client, LWA auth, rate limiter
├── static/
│   ├── index.html · app.js · styles.css   # SPA shell + all UI logic
│   └── sample/                     # Demo data (catalog + Keepa exports)
├── mcp_server/                     # MCP wrapper around the API (for agents/automation)
├── blacklist/                      # Marketplace blacklist sub-app
├── scripts/                        # Evals & maintenance (answer-sheet checks, matcher evals)
├── tests/
├── abbreviations.json              # Library seed data
├── requirements.txt
└── .env                            # Local secrets — never committed, never in the image
```

---

## Database tables

| Table | Purpose |
|---|---|
| `scans` | Scan metadata (name, status, file names, counts) |
| `scan_catalog_rows` | Parsed catalog rows per scan |
| `scan_amazon_rows` | Attached Amazon/Keepa rows per scan, keyed by ASIN |
| `scan_results` | Per-row verdict + signals JSON |
| `analytics_runs` | Analytics run metadata |
| `analytics_catalog_rows` | Source rows for each analytics run |
| `analytics_candidates` | SP-API candidate matches with verdicts |
| `keepa_imports` | Raw Keepa rows keyed by ASIN, reusable across scans |
| `amazon_imports` | Raw Amazon export rows keyed by ASIN, reusable across scans |
| `blacklisted_pairs` | Rejected UPC/ASIN pairs with confidence + signals + date |
| `verified_items` | Final approved rows with review status |
| `attribute_cache` | Normalised attributes per (UPC, ASIN) |
| `abbreviation_library` | Categorised abbreviation entries (user + AI) |
| `settings` | Threshold key/value pairs |

---

## API surface

### Health
| Method | Endpoint | Returns |
|---|---|---|
| `GET` | `/api/health` | `{ status, ai_available }` |

### Scans
| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/scans/preview` | Parse a catalog file, return headers + sample rows |
| `POST` | `/api/scans` | Create a scan (multipart: file + mapping JSON) |
| `GET` | `/api/scans` | List all scans |
| `GET` | `/api/scans/{id}` | Scan detail + results |
| `DELETE` | `/api/scans/{id}` | Delete a scan |
| `POST` | `/api/scans/{id}/amazon` | Attach an Amazon/Keepa export to a scan |
| `POST` | `/api/scans/{id}/verify` | Score supplied ASINs with the selected matcher |
| `POST` | `/api/scans/{id}/verdict` | Update a single row verdict |
| `POST` | `/api/scans/{id}/bulk-verdict` | Update multiple row verdicts |
| `POST` | `/api/scans/{id}/mark-exported` | Mark scan as exported |
| `POST` | `/api/scans/{id}/ai-estimate` | Cost + row count preview for AI re-check |
| `POST` | `/api/scans/{id}/ai-recheck` | Run AI re-check on selected verdict buckets |

### Analytics
| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/analytics/preview` | Parse catalog file, return raw rows for wizard |
| `POST` | `/api/analytics/runs` | Create + start an analytics run |
| `GET` | `/api/analytics/runs` | List all runs |
| `GET` | `/api/analytics/runs/{id}` | Run detail + candidates |
| `GET` | `/api/analytics/status` | SP-API credentials probe |
| `POST` | `/api/analytics/runs/{id}/candidates/verdict` | Override one candidate verdict |
| `POST` | `/api/analytics/runs/{id}/candidates/bulk_verdict` | Bulk verdict override |

### Other
| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/api/verify/ai` | Single-title AI extraction |
| `POST` | `/api/barcode/lookup` | Barcode lookup chain |
| `POST` | `/api/export` | Generate Excel export |
| `POST` | `/api/pairs/search` | Search blacklist |
| `POST` | `/api/pairs/unlock` | Remove a pair from blacklist |
| `GET/POST` | `/api/library` | Abbreviation library CRUD |
| `GET/POST` | `/api/settings/thresholds` | Read/write verdict thresholds |

---

## Deploying to Azure (Container Apps)

The code side is ready: `Dockerfile`, `.dockerignore`, and the app reads its
database path from an environment variable. Everything below happens in one
resource group.

### Sanity check locally

```
docker build -t catalog-verifier .
docker run --rm -p 8000:8000 --env-file .env catalog-verifier
# open http://localhost:8000 — the app should load
```

### 1. Push the image

Build and push to the container registry (create one in the resource group if
there is none):

```
az acr login --name <registry>
docker build -t <registry>.azurecr.io/catalog-verifier:latest .
docker push <registry>.azurecr.io/catalog-verifier:latest
```

### 2. Storage for the database

The container's own filesystem is wiped on every redeploy, so the SQLite file
must live on mounted storage:

1. Storage account → **File share** (a few GB).
2. Container Apps **Environment** → add that share as a storage definition.
3. In the container app: add a **volume** for it + a **volume mount** at `/data`.

### 3. The container app

- Image: `catalog-verifier:latest` from the registry.
- **Ingress**: enabled, target port **8000**.
- **Scale**: min replicas **1**, max replicas **1** — never more. The app is
  single-process by design (SQLite + in-memory run state); two replicas would
  corrupt the data. Scale up (bigger CPU/RAM), never out.

### 4. Settings (environment variables)

Secrets live in the Key Vault; the container app references them from there.
Add every variable the team's `.env` has (names are in `.env.example`), plus
these container-specific ones:

| Setting | Value | Why |
|---|---|---|
| `CATALOG_DB_PATH` | `/data/catalog_verifier.db` | DB lives on the mounted share, not inside the container |
| `CATALOG_DB_JOURNAL` | `DELETE` | SQLite WAL mode does not work on network storage |

Enter values exactly as in `.env` — no quotes, no trailing spaces.

### 5. Keep the existing history (optional)

To carry over the runs/verdicts accumulated so far, upload the current
`catalog_verifier.db` from the old host machine into the file share
(portal → storage account → File shares → Upload) **before** first start.
Starting with no file is also fine — the app creates an empty database.

### 6. Before sharing the link

- Microsoft sign-in (the Entra app) must be on and required — the app has no
  login of its own.
- Health probe, if asked: `GET /api/health`.
- **Stop the copy running on the old host machine** the moment the cloud one
  is live. The app runs background jobs (mailbox sync, weekly reports, PO
  automation) — two live copies would send emails and create reports twice.

---

## Troubleshooting

**AI Re-check / AI Extractor does nothing** — check that `OPENAI_API_KEY` is set in `.env` and the server was restarted after editing it.

**Analytics runs stay in "Error"** — SP-API credentials are missing or invalid. Check `AMZ_*` or `SP_API_*` keys in `.env`. The `/api/analytics/status` endpoint confirms whether the credentials are accepted.

**Not Approved items all score 0** — their ASINs are missing from the Keepa export. Add the missing ASINs to the Keepa Product Viewer and re-export.

**Barcode lookups all return "Not Found"** — the public APIs may be rate-limiting. Click **Clear cache** on the row to retry.

**"Failed to fetch" on file upload** — hard-refresh the browser (Ctrl+Shift+R) to reload the latest `app.js`, then try again.

**Want to reset everything** — delete `catalog_verifier.db` and restart. The DB is recreated with seed data.