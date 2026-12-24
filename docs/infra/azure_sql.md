<!-- doc-check: azure-sql-4047 -->
# Azure SQL (`services/azure_sql.py`)

## What this does

Read-only mirror of the live SellerCloud catalog (and, separately, a Monday.com board mirror used by PO Analytics — see `docs/features/po_analytics.md`'s `services/monday_eta.py`) held in Azure SQL. The primary consumer is Create SKUs (catalog existence/prefix lookups) and PO Analytics (Main SKU → FBA/FBM child resolution); both prefer this live source over the older local xlsx snapshot, which repeatedly caused staleness bugs.

## Architecture

- `fetch_rows()` — pulls `[analytics].[sku_data_extended_view]` (~180k rows across all companies), cached in-process and refreshed by the hourly scheduler below; readers keep the current copy during a refresh. Rows older than 3 h (refresh keeps failing) are not served: the caller pulls inline, so an outage surfaces. Always LIVE rows. `fetch_rows_info(allow_saved=True)` / `catalog_source(company, allow_saved=True)` may instead return the copy saved on disk by the last good pull (`data/sellercloud_catalog.json.gz`, git-ignored, ignored after 7 days) and say so via `live=False`; only Create SKUs' review steps opt in. Columns include `Status` (Active/Disabled — added 2026-10-07f) and `CompanyName`.
- `catalog_index(company)` / `brand_map(company)` / `catalog_source(company)` — company-scoped views over the cached rows, used by Create SKUs. `_rows_for_company(company)` filters by `CompanyName`, with a `_COMPANY_UNION` override: `"Turba"` returns the UNION of `"Ford Medical, LLC"` and `"Turba"` rows, since the vast majority of Turba's catalog is Amazon/Merchant shadow listings of a shared Ford Medical main (a pure Turba-only scope would wrongly treat that shared main as "new" for a Turba batch) — see `docs/features/create_skus.md`, 2026-10-08b.
- `start_scheduler()` / `stop_scheduler()` / `scheduler_status()` — hourly daemon thread (mirrors `services/vendor_offers_db_sync.py`'s pattern) that force-refreshes `fetch_rows()` every hour regardless of demand, then refreshes `sc_reference`'s brand-prefix/manufacturer tables from the same pull. Wired into `main.py`'s lifespan (replaced an earlier one-shot startup-only warm thread). A failed pull is logged and retried next cycle, never crashes the thread.
- `is_configured()` — used by callers (e.g. PO Analytics' `gather()`) to raise a clear error instead of silently degrading to a stale fallback when Azure isn't reachable (see 2026-10-07e in `docs/features/create_skus.md` — the local-snapshot fallback was removed project-wide per explicit user instruction).

**Not the only Azure SQL user:** the Marketplace Blacklist (`services/marketplace_blacklist/sql_repository.py`) uses the same `AZURE_*` service principal with its own pooled connections and **writes** `analytics.blacklist_listings`; see `docs/features/blacklist.md`. A firewall or credential failure here hits it too.

**Honest ceiling**: an hourly refresh closes the gap between "Azure's own mirror updated" and "we noticed" — it does NOT speed up how fast Ford Medical's own Azure ETL reflects a change made directly in SellerCloud's UI, which is outside this codebase and unverified from here.

## Changelog

**2026-12-24 — Saved copy for a fast start; no more 30-min expiry:**
- User: the first Create SKUs use after every restart is slow; can everything load at startup, or would that crash the app? Loading everything at once is what caused the 2026-10-26 freeze, so the stagger stays. The catalog already loaded first, but that pull took ~4 min that morning (190,805 rows).
- Second cause: the cache expired after 30 min but was refreshed hourly, so the first caller in the second half of each hour paid a full pull. Now `_MAX_LIVE_AGE` = 3 h.
- Each good pull is saved to disk (atomic replace; an empty pull never overwrites it) and loaded at startup. Opt-in, because silent stale snapshots caused real bugs (2026-10-07e): PO Analytics, PO P&L, CORP SKU Review and `sc_reference` still wait for live rows, and `is_warm()` still means live.
- A failed scheduled pull is retried after 5 min instead of an hour. New `is_live()`, `refresh_in_background()`, `catalog_status()`.
- Tests: `tests/test_catalog_saved_copy.py`. Export behaviour: see `docs/features/create_skus.md`, same date. Needs a restart.

**2026-11-27** — `_connect()` reuses one module-level `ClientSecretCredential` (`_CRED`) instead of building a new one per connect, so azure-identity's cached token (~1 h) is reused: connect 2.8 s cold -> ~1.3-1.6 s warm, for every Azure caller. Found while speeding up PO Analytics' add-PO (see `docs/features/po_analytics.md` 2026-11-27b). A changed `AZURE_CLIENT_SECRET` now needs a restart to take effect (it already did, since `.env` is read at startup).

**2026-10-30 — `fetch_rows()` is single-flight; new `is_warm()`:**
- Found via a PO P&L dashboard load right after a restart taking 240 s: `_LOCK` only guarded the cache read, so every caller arriving during the startup scheduler's ~165 s cold pull started its OWN full pull of the catalog view in parallel. New `_PULL_LOCK` serializes the pull itself; a caller that was waiting re-checks the cache and reuses the fresh rows instead of pulling again (`force=True` still always pulls). Pull body moved to `_pull_rows()`, unchanged.
- `is_warm()` -- True once the view has been pulled at least once; lets latency-sensitive callers (PO P&L, `docs/features/reports.md` 2026-10-30) skip optional catalog enrichment instead of blocking on a cold pull.
- Tested with a mocked pull: 3 concurrent cold callers -> 1 pull.

**Changes this session (2026-10-07c) — Azure catalog mirror: hourly background refresh instead of a 30-min lazy TTL:**
- Follow-on to 2026-10-07b's live-Azure switch for PO Analytics. User: "why dont we jst constantly update it? ... have it run every once an hour" — the existing 30-min in-process cache (`services/azure_sql.py fetch_rows`) only refreshes WHEN something happens to call it again after the TTL expires; between on-demand PO Analytics/Create SKUs runs nothing was proactively refreshing it, which is exactly how the local xlsx snapshot (a different, older data path) sat 56 days stale earlier today with nobody noticing — the same silent-staleness risk existed here too, just bounded to 30 min instead of indefinitely.
- **New `azure_sql.start_scheduler()`/`stop_scheduler()`/`scheduler_status()`**, mirroring `services/vendor_offers_db_sync.py`'s exact hourly-scheduler shape (daemon thread, `threading.Event`s for stop/running, `INTERVAL_SECONDS=3600`): force-refreshes `fetch_rows()` every hour regardless of demand, then also refreshes `sc_reference`'s brand-prefix/manufacturer tables from the SAME pull (`force=False` — reuses the rows just pulled instead of a 2nd full query). Best-effort: a failed pull is logged and retried next cycle, never crashes the thread.
- **`main.py`'s lifespan** now calls `azure_sql.start_scheduler()` in place of the one-shot startup-only warm thread it had before — the scheduler's own first loop iteration runs immediately (not after the first hour), so startup behavior is unchanged (still warms the cache right at boot) but now also recurs hourly afterward, so **any caller (PO Analytics, Create SKUs, sc_reference) almost always finds an already-warm (<1h) cache** instead of paying the ~165s pull cost inline.
- **Verified live**: started the scheduler directly, confirmed it connects to Azure and begins a real pull without crashing (`scheduler_status()["running_now"]` flips `True` during the pull, `scheduler_alive` stays `True`).
- **Honest ceiling, explained to the user**: this closes the gap between "the upstream Azure view updated" and "we noticed" — it does NOT change how fast Ford Medical's own Azure ETL itself reflects a change made directly in SellerCloud's UI, which is outside this codebase and unverified from here. An hourly refresh means a SellerCloud-side change is visible here within ~1 hour of whenever Azure's own mirror picks it up, not ~1 hour of the SellerCloud edit itself.
- Scope: `services/azure_sql.py` (scheduler added), `main.py` (one-shot warm thread replaced with the scheduler call). **Needs a backend restart.**
