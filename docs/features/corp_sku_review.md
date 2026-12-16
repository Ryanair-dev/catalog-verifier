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
3. **Pair Library** (Pair Manager's confirmed pairs, `pair_library` / `pair_library_ids`) for
   items with no FBA ASIN: SellerCloud UPC first (every barcode form, UPC↔EAN), then the MPN
   (Monday item and SellerCloud ManufacturerSKU). An MPN hit only counts when the library
   brand is empty or shares a word with the SellerCloud brand/manufacturer (short MPNs repeat
   across brands). First hit (UPC before MPN) goes into Analytics, with its library `amz_pack`
   when set; other hits go to "Check ASINs".
   **Amazon search** for items still without an ASIN: one Offer Analysis run (`start_analytics_run`,
   UPC + ItemID + Title, medical mode, 2 pages), named "CORP SKU Review MM.DD.YYYY", so it is
   also visible/reviewable in the Offer Analysis tab. Waits up to 40 min. Only the best
   **verified** candidate goes into Analytics. Review candidates (up to 5 per item) go to the
   "Check ASINs" sheet. A failed search never stops the file.
   The same CORP SKU twice on the board (two lots) is searched once.
4. **Keepa** `fetch_products` (2-day cache) for every ASIN. An **Amazon-search** pick whose brand
   shares no word with the vendor's (SellerCloud brand/manufacturer + the vendor title's first word
   vs Keepa brand + the Amazon title's first two words) is moved to "Check ASINs" with the reason
   (CT0302-1: Cardinal vs a Covidien listing). FBA-sku and Pair Library ASINs are never moved.
   Then **Approved + Storage fee** from `vendor_offers_template_export.enrich_asins` (SP-API
   restrictions + catalog dimensions; replaces RevSeller). Approved is the tool's own status
   as is (CAN_SELL / NEEDS_APPROVAL / RESTRICTED / DOG): Dina said the RevSeller words
   (Sell/Appr) are not needed when the status comes from the app.
   Storage = the **Q4 peak** fee in Oct-Dec (Amazon's rate is ~3x then), off-peak otherwise; the
   Keepa-volume estimate is the fallback (x 2.40/0.78 in Q4).
5. **One row per CORP SKU**: several board lines of the same SKU (lots) become one Analytics row
   with the units added up (a cell note when their unit prices differ); the `offer` sheet keeps
   every board line. **qty/case and amz pack in the same unit** (`case_and_pack`): the vendor
   title gives "inner x case" ("100/pk (Case of 10)", `inner_qty` + `title_qty`), the listing's
   piece count comes from `pack_multiplier.listing_units` on the Amazon title, else Keepa
   Unit Value. Listing count known → the case is counted in pieces (100 x 10 = 1000, pack = 100);
   no inner pack → qty/case = "Case of N", pack = listing count. Listing count unknown and an
   inner pack exists → decided **by price** like a person does (cost of one listing vs Buy Box
   between 5% and 100%); still undecided → pieces, yellow, with a note saying both options.
   A Pair Library pack wins. Rows without an ASIN keep the vendor's "Case of N", pack 1.
   Yellow (`FFF2CC`) + a cell note = check it.
6. **Workbook, built from the team's template** `templates/offer_analytics_template.xlsx` (a copy
   of `Ecom Analytics\Ryan\Offer Analytics Requests offer analytics template.xlsx`; update the
   copy when the template changes). The Analytics sheet is rebuilt in the CORP order with each
   header's template style, width and conditional formatting (matched by header text; UPC/EAN →
   CORP SKU, Item ID → MPN; the added main SKU / FBA sku / qty/case / Case cost copy a neighbour's
   style); freeze at F2. Filled like the `analytics-final-filler` skill: Keepa columns with 0
   when Keepa has nothing (BB seller "-"), BB current → 30d → 90d coloured green/yellow/pink,
   Referral `=BB*0.08` under $10 else `*0.15`, Prep 0.25, Product Cost `=Case cost/qty per case`,
   Net Profit / Margin / ROI. Link = a plain hyperlink (formula links show nothing in Protected
   View, so nothing was clickable in the emailed file). Numeric MPNs are numbers. "Currently
   unavailable" note on amz pack when Keepa shows no Buy Box and no offers.
   - `Order`: the template's own sheet (Table1) untouched.
   - `Keepa`: Keepa-export headers incl. Size, PartNumber, Model, UPC, Unit Value.
   - `offer`: Item, Our sku, Unit price, Units (every board line).
   - `Check ASINs`: only while `CORP_REVIEW_EMAIL_DETAILS` is on (testing) and there are
     candidates; Lalita's copy has no such sheet.
   Without the template file the old plain layout is used.
7. **Output**: saved to Settings > Saved files (`job_results`, 14 days) and emailed with
   `services/graph_mail.py` (from datateamautomations@fordmed.com, `OUTLOOK_*` vars) to
   `CORP_REVIEW_EMAIL_TO` (+ `_CC`), subject "CORP SKU Review MM.DD.YYYY", body "Hi, Lalita!
   Sending you weekly corporate sku review", file attached. With `CORP_REVIEW_EMAIL_DETAILS=1`
   (default) run notes + the item list are added under the greeting. Plan (Ryan): test with
   Dina + Ryan as recipients, then switch to Lalita with `_DETAILS=0`. No local folder output:
   the app is meant to move to Azure, so saving into Lalita\CORP is done by hand.
8. **Run log**: SQLite table `corp_sku_review_runs` (run_date, trigger schedule/manual,
   status running/done/error, phase, file, saved path, job_id, summary_json, error). A
   scheduled run counts as done for the day only when status = done; failures retry every
   15 min, up to 6 times.

### API

| Method | Path | What |
|---|---|---|
| GET | `/api/corp-sku-review/status` | scheduler status + last 10 runs |
| POST | `/api/corp-sku-review/run?send=true` | run now in the background (send=false: no email) |
| GET | `/api/corp-sku-review/latest/download` | latest workbook |

Settings > Tasks Running shows the scheduler card (with a **Run now** button) and the last runs.

### Env

| Variable | Default | |
|---|---|---|
| `CORP_REVIEW_EMAIL_TO` / `CORP_REVIEW_EMAIL_CC` | (none) | recipients, comma separated; empty = no email |
| `CORP_REVIEW_EMAIL_DETAILS` | 1 | 0 = greeting + file only (for Lalita) |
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

**2026-12-08** — Email instead of Teams, no local folder, Pair Library first (Ryan's review).
- Ryan: saving into Lalita's folder stays manual (the app will move to Azure, local paths won't
  exist) → `CORP_REVIEW_OUTPUT_DIR` removed; file only in Saved files.
- Ryan: email instead of Teams, first to Dina + Ryan, later Lalita → `send_email` via
  `graph_mail`; `CORP_REVIEW_TEAMS_WEBHOOK_URL` removed.
- Ryan: look up ASINs in the app's own Pair Library before searching Amazon → step 3.

**2026-12-16** — Built from the team template, filled like the filler skill (Dina's review of 12/14).
- Dina compared the emailed 12/14 file with the one she fixed and sent to Lalita. Found: qty/case
  in the wrong unit when the vendor title has an inner pack (364992 "100/pk (Case of 10)" → 10,
  should be 1000 with a Pack-of-100 listing; 364953 4 → 200; RTP06 5 → 720), so the cost per
  listing was 100x off; repeated CORP SKUs not merged; 
  links not clickable (HYPERLINK formulas have no cached value, Protected View shows nothing);
  Storage Fee ~3x too low (off-peak rate in December; her values are the Q4 peak ones); Keepa
  sheet missing Size/PartNumber/Model/UPC/Unit Value; blanks where the filler gives 0; the
  Amazon search picked a Covidien listing for a Cardinal item (CT0302-1 → B01BQA4TBI).
- Dina asked for the file to start from her template and be filled exactly like the
  analytics-final-filler skill. Changed: steps 4-6 above. `services/keepa.py` `_flatten_product`
  now also returns size / part_number / model / unit_value / unit_type (additive).
- Approved keeps using the app's own eligibility check (the Toolbox one, cached 14 days), not
  RevSeller, and keeps its own words (CAN_SELL / NEEDS_APPROVAL ...). Dina used RevSeller in
  12/14 only because the tool had nothing for some ASINs; she does not need Sell/Appr.
- Verified offline (no live calls): the 12/14 run rebuilt from the emailed file's inputs
  (Monday list, search picks, Keepa) and compared with Dina's file, see the PR text.
- **Needs a backend restart.** Not changed: the Amazon search itself; it still misses brand-new
  listings (12/14: RTP06, DS48-11, 31319281, 441400 were found by hand).

