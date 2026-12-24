<!-- doc-check: reorder-analytics-7c1e -->
# Reorder Analytics (Toolbox > Reorder)

## What this does

For a SKU prefix (`MKS`) or one or more brands (`;`-separated): what to buy again, how much and how soon. One row per **main SKU**, in main-SKU units. Our own Azure data only: no Keepa, no AI, ~25-30 s.

## Architecture

- `services/reorder_analytics.py` — `run()`; `plan()` (pure maths) and `resolve()` (pack conversion) are unit-tested.
  - Suggested = daily sales x (lead + hold) - (OR33 available + FBA usable + on order), rounded up to `QtyPerCase`. Daily sales = average of the 30d and 90d rates by default, or either one.
  - Defaults 14 / 45 days are what purchasing's own sheet uses (`analytics.OR33InventoryPurchaseEngine`).
  - Status: Order now (cover < lead), Order soon (something to order), Losing money (90d profit < 0: nothing suggested), Overstocked (> 180 days), No recent sales, OK.
- Sources: sales and profit `analytics.pbpd_light_view_byorderdate` (all channels, already in main-SKU units); stock `analytics.sku_data_extended_view` (`AggregateQty` = available, not `InventoryPhysicalQty`, which still counts units reserved for orders); FBA `amazon.amazon_fulfilled_by_amazon_manage_inventory`, latest snapshot per store, US only, total minus unsellable; cost = latest PO since 2025, else `LastCost`.
- FBA pack size comes from `sellercloud.bvc_Product_Bundle.Qty` first, the `_QY<n>` name last: some names count packets while the PO buys boxes (`MKS16-8942_QY288`).
- A failed sales/stock/PO query fails the report. Do not make these best-effort: missing stock would suggest over-ordering.
- `routers/reorder_analytics.py` (synchronous, max 2 at once; file kept 14 days by `job_results`), `static/reorder.js`, markup `#tools-tab-reorder`.
- The app's login has no SELECT on `marketing.internal_sales_daily`.

**Known limits:** a one-off bulk order raises the rate; out-of-stock periods lower it; Walmart WFS stock is not counted; FPS has its own purchasing plan with a different model, so numbers can differ.

## Changelog

**2026-12-24** — Built. User: "could we add the reorder analytics by the brand or 3 letter prefix as a feature in our toolbox please?"
- Verified on live data: sales for 5 MKS FBA SKUs equal `order_pl_transaction_items` (one off by 1 unit) and are within ~7% of Amazon's own report on 4 of them; "On order" equals the open PO lines for 59 of 60 MKS SKUs. MKS 174 SKUs / 5 to order, P&G 115 / 19, Dove 44 / 12, no unmatched FBA SKUs.
- Tests: `tests/test_reorder_analytics.py`. `reorder.js` added to `scripts/build_dark_css.py` sources. Needs a restart + page refresh.
