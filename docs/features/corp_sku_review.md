<!-- doc-check: corp-sku-review-7c1d -->
# CORP SKU Review (weekly, for Lalita)

## What it is

Every Monday Lalita gets a "CORP SKU Review" workbook: the corporate-return items that the
"Corporate Returns - DMs and extra product" Monday board puts up for an ECOM decision, with
the matching Amazon listing (when there is one) and its numbers. It used to be built by hand
from a Teams card. This feature builds it inside the app on a schedule, so it keeps running
while nobody is at the PC.

Due: Mondays by 12:00 PM. The app runs it at **08:00 America/New_York**. If the app was off at
08:00 and starts on a Monday before noon, it runs right away (catch-up).

## Architecture

`services/corp_sku_review.py` (logic + scheduler), `routers/corp_sku_review.py` (API + Tasks panel).

1. **Monday board, read with the Monday API** (`MONDAY_API_TOKEN`, the same token Match Reports
   uses; board `CORP_REVIEW_BOARD_ID`, default 7472049249). The Azure Monday mirror (`monday`
   schema in fbidb, like `services/monday_eta.py`) does **not** sync this board: only its name is
   there, no groups or items (checked 2026-12-08). So the mirror is used only when no token is
   set (by board **name** `CORP_REVIEW_BOARD_NAME`), which today returns 0 items. Group by
   **title** (`CORP_REVIEW_GROUP`, default "Require Review"), columns by **title** ("Our sku",
   "Units", "Unit Price", "Disposition", "Debit Memo Reason"). Only items whose Disposition text
   is `CORP_REVIEW_DISPOSITION` (default "ECOM Review"). Item name = MPN. Order = created_at.
2. **SellerCloud** via `azure_sql.fetch_rows()` (the cached catalog view):
   - Vendor Title = `ProductName` of the CORP SKU (falls back to the main SKU's);
   - main SKU = CORP SKU without the trailing `-C`, only if it exists;
   - FBA SKUs = `<main>(_QY<n>)?-FBA<digits>`, not Disabled; the first one with an ASIN gives
     the ASIN (and `_QY<n>` is a pack hint).
3. **Amazon search** for items with no FBA ASIN: one Offer Analysis run (`start_analytics_run`,
   UPC + ItemID + Title, medical mode, 2 pages), named "CORP SKU Review MM.DD.YYYY", so it is
   also visible/reviewable in the Offer Analysis tab. Waits up to 40 min. Only the best
   **verified** candidate goes into Analytics. Review candidates (up to 5 per item) go to the
   "Check ASINs" sheet. A failed search never stops the file.
   The same CORP SKU twice on the board (two lots) is searched once.
4. **Keepa** `fetch_products` (2-day cache) for every ASIN, then **Approved + Storage fee** from
   `vendor_offers_template_export.enrich_asins` (SP-API restrictions + catalog dimensions; this
   replaces RevSeller). Storage falls back to the Keepa-volume estimate.
5. **qty/case** from the vendor title: the last "Case/Box/Pack/... of N", "(Each)" = 1, else
   SellerCloud QtyPerCase. **amz pack** in the same unit: pieces in the Amazon listing
   (`pack_multiplier.listing_units` on the Amazon title) when qty/case counts pieces, else the
   FBA SKU's `_QY<n>`, else Keepa package qty, else 1. Unsure cells are yellow (`FFF2CC`).
6. **Workbook** (built with openpyxl, no template file needed):
   - `Analytics`: the manual CORP layout (CORP SKU, main SKU, FBA sku, ASIN, Link, Approved, MPN,
     Vendor Title, Amazon title, qty, qty/case, Est. Monthly Units Sold, amz pack, Case cost,
     Product Cost, Product cost * amz pack, BB current/30d/90d, Net Profit, Net Margin, ROI,
     FBA/Referral/Storage/Prep fees, ranks, BB seller + shares, Amazon %, FBM/FBA sellers,
     Brand, Category, Ratings, Variation Parent). Formulas follow Ryan's analytics-final-filler
     skill: BB fallback current→30d→90d coloured green/yellow/pink, Referral 8% under $10 else
     15%, Prep 0.25, Net Profit / Margin / ROI. Rows with an ASIN first (A-Z), the rest after.
   - `Order`: empty, template headers + EXT/Total formulas.
   - `Keepa`: Keepa-export headers, one row per ASIN.
   - `offer`: the Monday list (Item, Our sku, Unit price, Units, Debit Memo Reason).
   - `Check ASINs`: only when there are review candidates.
7. **Output**: always saved to Settings > Saved files (`job_results`, 14 days) and, when
   `CORP_REVIEW_OUTPUT_DIR` is set, written there (meant to be the synced
   `...\Offer Analytics Requests\Lalita\CORP` folder). Then a Teams Adaptive Card to
   `CORP_REVIEW_TEAMS_WEBHOOK_URL` (a Workflows "post to a chat when a webhook request is
   received" URL), with counts, the item list, the file location and the message to forward.
   **Nothing is sent to Lalita automatically**: a person checks the file and forwards it.
8. **Run log**: SQLite table `corp_sku_review_runs` (run_date, trigger schedule/manual,
   status running/done/error, phase, file, saved path, job_id, summary_json, error). A
   scheduled run counts as done for the day only when status = done; failures retry every
   15 min, up to 6 times.

### API

| Method | Path | What |
|---|---|---|
| GET | `/api/corp-sku-review/status` | scheduler status + last 10 runs |
| POST | `/api/corp-sku-review/run?send=true` | run now in the background (send=false: no Teams card) |
| GET | `/api/corp-sku-review/latest/download` | latest workbook |

Settings > Tasks Running shows the scheduler card (with a **Run now** button) and the last runs.

### Env

| Variable | Default | |
|---|---|---|
| `CORP_REVIEW_OUTPUT_DIR` | (none) | folder for the .xlsx (Lalita\CORP) |
| `CORP_REVIEW_TEAMS_WEBHOOK_URL` | (none) | Teams card target |
| `MONDAY_API_TOKEN` | (none) | **needed** to read the board (shared with Match Reports) |
| `CORP_REVIEW_BOARD_ID` | 7472049249 | board for the API |
| `CORP_REVIEW_BOARD_NAME` / `CORP_REVIEW_GROUP` / `CORP_REVIEW_DISPOSITION` | see above | board overrides |

Needs the data sources the app already uses: Azure SQL, Keepa, SP-API.

## Changelog

**2026-12-07** — Feature created.
- User (Dina, for Ryan): automate the weekly CORP SKU Review end to end, since Ryan's own
  Monday→Teams Workflow stops when he is on vacation; the app keeps running on his PC.
- Manual process it reproduces: copy the offer analytics template, paste the Teams list into
  `offer`, look up Vendor title / main SKU / FBA SKU in SellerCloud, search Amazon for the
  rest, Keepa + RevSeller, Ryan's filler formulas, sort ASIN rows on top, save to Lalita\CORP.
- Built `services/corp_sku_review.py`, `routers/corp_sku_review.py`, wired into `main.py`
  (staggered start +810s) and `routers/settings.py` (scheduler card + recent runs), plus a
  generic "Run now" button on scheduler cards that expose `run_now_url` (`static/app.js`).
- Verified offline: title parsing (Case of 1,000 → 1000; (Each) → 1; Box of 10 → 10), next-run
  time (Mon 07:00 → same day 08:00; Tue → next Mon), workbook build with the 12/07 items.
  **Not yet verified live**: the Monday-mirror query (column/group titles), SellerCloud
  matches, the Offer Analysis run, Keepa/SP-API enrichment — Azure SQL was unreachable from
  the developer laptop. First live check = "Run now" (send=false) on Ryan's PC, compared with
  the hand-made `CORP SKU Review 12.07.2026.xlsx`. **Needs a backend restart.**

**2026-12-08** — Monday via API; first live test.
- Azure SQL reachable from the developer laptop today. The Monday mirror has the board's name
  but no groups/items/columns for it (Fivetran syncs 24 other boards), so the mirror read gave
  0 items. Nobody on the team manages Fivetran, so the board is now read with the Monday API
  (`MONDAY_API_TOKEN`), with the mirror kept as a fallback. Status card warns when no token.
- Live test with the 12/07 items (Monday read mocked, Amazon search skipped, no Keepa/SP-API
  keys on that laptop): SellerCloud vendor titles, main SKUs, the FBA SKU
  `MMM2670-5_QY100-FBA` → B0058INSA8, amz pack 100, qty/case for all 7 rows match the
  hand-made file. Rows without an ASIN now keep board order (as done by hand), not SKU order.
- API reader tested offline with a mocked response (group by title, paging, Disposition filter,
  board order). Not yet tested against the real Monday API (no token on the developer laptop).
