"""
Live SellerCloud catalog via Azure SQL — READ-ONLY reference source.

Reads FordMed's `[analytics].[sku_data_extended_view]` (a live mirror of the
SellerCloud catalog, ~176k rows) and turns it into the same shapes Create SKUs
already consumes:
  * a `CatalogIndex` (existence by UPC/MPN, shadows by ASIN, per-brand prefix)
  * a brand map  { brand_lower: {brand, manufacturer, purchaser, sourcer} }

This is reference-only: we PULL data to check/derive SKUs — we never write to
SellerCloud from here. Rows are cached in memory and refreshed hourly in the
background; each good pull is also saved to disk so the first minutes after a
restart can use the last copy (opt-in via `allow_saved`, see "saved copy" below).

Connection: pure-Python pytds + an AAD token from a service principal
(ClientSecretCredential). No ODBC driver needed. `urllib3` IPv6 is disabled just
before the token call to avoid the known login.microsoftonline.com IPv6 stall.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

from services.brand_map import fordmed_email
from services.sellercloud.catalog_index import CatalogIndex, build_from_rows

log = logging.getLogger(__name__)

_VIEW = "[analytics].[sku_data_extended_view]"
_COLS = [
    "ProductID", "UPC", "ManufacturerSKU", "Manufacturer", "BrandName", "ASIN",
    "ShadowOf", "QtyPerCase", "CostPerCase", "FulfilledBy", "ProductGroupName",
    "Purchaser", "SOURCE_LEAD", "CompanyName", "Status",
]
# Columns that MAY exist in the view — pulled when present, skipped via a graceful
# retry when the SELECT rejects them, so a wrong column name can never break the pull.
_OPTIONAL_COLS = ["ProductName"]

# Create SKUs must only consider the user's OWN company's catalog — a brand/SKU that
# lives only under another company (or none) is treated as new. The wizard's company
# label maps to the CompanyName stored in the view.
_COMPANY_NAME = {"Ford Medical": "Ford Medical, LLC", "Turba": "Turba"}

# Turba's catalog is mostly an ADDITIVE OVERLAY on top of Ford Medical's, not a fully
# separate one: confirmed live (2026-10-08) that most of a shared product's real MAIN
# SKU lives under CompanyName='Ford Medical, LLC', while only Turba's OWN listings --
# notably its '-FBATRB'/'-FBMTRB' shadows -- are tagged CompanyName='Turba' (only 33 of
# Turba's 1,417 rows are genuinely standalone Turba-only mains). A Turba batch scoped
# to 'Turba' alone therefore can't see either its own shared main (wrongly flagged
# "new") or, if scoped to 'Ford Medical' alone instead, its own already-existing
# -FBATRB/-FBMTRB shadows (the actual bug found: the collision-avoidance ladder
# silently minted FBA SKU names that were already assigned to a DIFFERENT ASIN,
# because that existing shadow lives under CompanyName='Turba', invisible to a
# Ford-Medical-only pull). A Turba batch needs the UNION of both scopes. Ford Medical
# itself stays scoped to its own company only, by the original design intent (a
# brand that lives only under Turba should still be "new" for a Ford Medical batch).
_COMPANY_UNION = {"Turba": ("Ford Medical, LLC", "Turba")}


def _co_key(s) -> str:
    return "".join(c for c in str(s or "").lower() if c.isalnum())


def _rows_for_company(rows: list[dict], company: str) -> list[dict]:
    if company in _COMPANY_UNION:
        targets = {_co_key(c) for c in _COMPANY_UNION[company]}
        return [r for r in rows if _co_key(r.get("CompanyName")) in targets]
    target = _co_key(_COMPANY_NAME.get(company, company))
    if not target:
        return rows
    return [r for r in rows if _co_key(r.get("CompanyName")) == target]

# The hourly scheduler below is what refreshes the rows; readers keep using the
# current copy meanwhile. This is only the ceiling for when that refresh keeps
# failing: past it a reader pulls inline, so an Azure outage surfaces as an error
# instead of silently serving old data. (Was a 30-min TTL until 2026-12-24, which
# expired halfway between hourly refreshes and made a user wait ~4 min.)
_MAX_LIVE_AGE = 3 * 3600.0
_LOCK = threading.Lock()
# live=False means the rows came from the saved copy on disk, not from Azure.
_CACHE: dict = {"at": 0.0, "rows": None, "live": False}
_PULL_LOCK = threading.Lock()   # serializes the expensive view pull itself (fetch_rows)

_ENV_KEYS = ("AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_TENANT_ID",
             "AZURE_SQL_SERVER_HOST", "AZURE_SQL_SERVER_DATABASE")


def is_configured() -> bool:
    return all(os.getenv(k) for k in _ENV_KEYS)


def _s(v) -> str:
    return "" if v is None else str(v).strip()


_CRED = None   # one credential for the process, so its token (~1 h) is reused instead of re-fetched per connect


def _connect():
    global _CRED
    import urllib3.util.connection as uc
    uc.HAS_IPV6 = False   # else azure-identity stalls on login.microsoftonline.com
    import certifi
    import pytds
    from azure.identity import ClientSecretCredential

    if _CRED is None:
        _CRED = ClientSecretCredential(
            os.getenv("AZURE_TENANT_ID"), os.getenv("AZURE_CLIENT_ID"),
            os.getenv("AZURE_CLIENT_SECRET"),
        )
    cred = _CRED
    return pytds.connect(
        server=os.getenv("AZURE_SQL_SERVER_HOST"), port=1433,
        database=os.getenv("AZURE_SQL_SERVER_DATABASE"),
        access_token_callable=lambda: cred.get_token(
            "https://database.windows.net/.default").token,
        cafile=certifi.where(), validate_host=False,
        login_timeout=30, timeout=180,
    )


# ── saved copy (2026-12-24) ──────────────────────────────────────────────────
# A cold pull takes ~4 min. The last good pull is kept on disk so a restarted app
# can show Create SKUs right away. It is OPT-IN (`allow_saved=True`): every other
# caller still waits for live rows, because silently using an old snapshot caused
# real bugs before (docs/features/create_skus.md, 2026-10-07e).
_SAVED_PATH = Path(__file__).resolve().parent.parent / "data" / "sellercloud_catalog.json.gz"
_SAVED_MAX_AGE = 7 * 86400.0
_SAVED_VERSION = 1
_saved_tried = False


def _save_rows(rows: list[dict], at: float) -> None:
    """Best effort: a failed save must never break a good pull."""
    if not rows:
        return
    tmp = _SAVED_PATH.with_name(_SAVED_PATH.name + ".tmp")
    try:
        _SAVED_PATH.parent.mkdir(parents=True, exist_ok=True)
        keys = list(rows[0])
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) as fh:
            json.dump({"version": _SAVED_VERSION, "at": at, "keys": keys,
                       "rows": [[r[k] for k in keys] for r in rows]}, fh)
        os.replace(tmp, _SAVED_PATH)   # atomic: a crash mid-write keeps the old copy
    except Exception:  # noqa: BLE001
        log.exception("[azure_sql] could not save the catalog copy")


def _load_saved() -> None:
    """Fill an EMPTY cache from disk, once per process. Never replaces live rows."""
    global _saved_tried
    with _LOCK:
        if _saved_tried or _CACHE["rows"] is not None:
            return
        _saved_tried = True
        try:
            with gzip.open(_SAVED_PATH, "rt", encoding="utf-8") as fh:
                d = json.load(fh)
            if d["version"] != _SAVED_VERSION or time.time() - d["at"] > _SAVED_MAX_AGE:
                return
            keys = d["keys"]
            rows = [dict(zip(keys, r)) for r in d["rows"]]
            if rows:
                _CACHE.update(rows=rows, at=d["at"], live=False)
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("[azure_sql] saved catalog copy is unreadable, ignoring it")


def _cached(allow_saved: bool) -> tuple[list[dict], bool, float] | None:
    with _LOCK:
        rows, live, at = _CACHE["rows"], _CACHE["live"], _CACHE["at"]
    if rows is None:
        return None
    live = live and (time.time() - at) < _MAX_LIVE_AGE
    return (rows, live, at) if live or allow_saved else None


def fetch_rows_info(allow_saved: bool = False) -> tuple[list[dict], bool, float]:
    """(rows, live, as-of time), all describing the same copy."""
    if allow_saved:
        _load_saved()
    hit = _cached(allow_saved)
    if hit:
        if not hit[1]:
            refresh_in_background()
        return hit
    rows = fetch_rows()
    with _LOCK:
        at = _CACHE["at"]
    return rows, True, at


def fetch_rows(force: bool = False) -> list[dict]:
    """LIVE view rows (pulls when there are none). Keys match `build_from_rows`
    inputs plus `_purchaser` / `_sourcer` for the brand map."""
    if not force and (hit := _cached(False)):
        return hit[0]
    # One pull at a time (2026-10-30): _LOCK only guards the cache read, so
    # every caller arriving during the ~165s cold pull at startup used to start
    # its OWN full pull in parallel (a PO P&L load right after a restart took
    # 240s). Now they wait for the pull in flight and reuse it.
    with _PULL_LOCK:
        if not force and (hit := _cached(False)):
            return hit[0]
        return _pull_rows()


def is_warm() -> bool:
    """True once the LIVE view has been pulled at least once (any age)."""
    return _CACHE["rows"] is not None and _CACHE["live"]


def is_live() -> bool:
    """True when fetch_rows() would return at once, without pulling."""
    return _cached(False) is not None


def refresh_in_background() -> None:
    """Make sure a live pull is under way (no-op if one is, or if already live)."""
    if is_live() or _PULL_LOCK.locked():
        return

    def run() -> None:
        try:
            _last_refresh["error"] = None
            rows = fetch_rows()
            _last_refresh["at"], _last_refresh["rows"] = time.time(), len(rows)
        except Exception as exc:  # noqa: BLE001
            _last_refresh["error"] = str(exc)[:300]
            log.exception("[azure_sql] on-demand catalog refresh failed")

    threading.Thread(target=run, name="azure-sql-ondemand", daemon=True).start()


def catalog_status() -> dict:
    """What the Create SKUs screen shows about the catalog's age."""
    with _LOCK:
        rows, live, at = _CACHE["rows"], _CACHE["live"], _CACHE["at"]
    return {"live": is_live(), "source": None if rows is None else ("live" if live else "saved"),
            "at": at or None, "loading": _PULL_LOCK.locked(), "error": _last_refresh["error"]}


def _pull_rows() -> list[dict]:
    def _pull(cols: list[str]) -> list[dict]:
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {', '.join(cols)} FROM {_VIEW}")
            pos = {d[0]: i for i, d in enumerate(cur.description)}

            def g(row, name):
                i = pos.get(name)
                return row[i] if i is not None else None

            return [{
                "ProductID": _s(g(r, "ProductID")), "UPC": _s(g(r, "UPC")),
                "ManufacturerSKU": _s(g(r, "ManufacturerSKU")),
                "ManufacturerName": _s(g(r, "Manufacturer")),
                "BrandName": _s(g(r, "BrandName")), "ASIN": _s(g(r, "ASIN")),
                "ShadowOf": _s(g(r, "ShadowOf")), "QtyPerCase": _s(g(r, "QtyPerCase")),
                "CostPerCase": _s(g(r, "CostPerCase")), "FulfilledBy": _s(g(r, "FulfilledBy")),
                "ProductGroupName": _s(g(r, "ProductGroupName")),
                "ProductName": _s(g(r, "ProductName")),   # "" when the column isn't pulled
                "CompanyName": _s(g(r, "CompanyName")),
                "Status": _s(g(r, "Status")),   # "Active" / "Disabled" -- a Disabled row
                                                 # is never a real reference match (2026-10-07)

                "_purchaser": _s(g(r, "Purchaser")), "_sourcer": _s(g(r, "SOURCE_LEAD")),
            } for r in cur.fetchall()]
        finally:
            conn.close()

    try:
        rows = _pull(_COLS + _OPTIONAL_COLS)
    except Exception as exc:
        log.warning("[azure_sql] optional columns rejected (%s) — retrying without them",
                    str(exc)[:120])
        rows = _pull(_COLS)

    at = time.time()
    with _LOCK:
        _CACHE.update(rows=rows, at=at, live=True)
    _save_rows(rows, at)
    return rows


# ── hourly background refresh ────────────────────────────────────────────────
# Forces a real pull once an hour regardless of demand, so any caller (PO
# Analytics, Create SKUs, sc_reference) finds an already-warm cache instead of
# paying the pull (165 s when first measured, ~4 min in 2026-12) inline. Mirrors services/vendor_offers_db_sync.py's
# exact hourly-scheduler shape.
INTERVAL_SECONDS = 3600
RETRY_SECONDS = 300   # after a failed pull
_sched_thread: threading.Thread | None = None
_sched_stop = threading.Event()
_sched_running = threading.Event()
_last_refresh: dict = {"at": None, "rows": None, "error": None}


def _sched_loop() -> None:
    _load_saved()
    while not _sched_stop.is_set():
        _sched_running.set()
        try:
            rows = fetch_rows(force=True)
            _last_refresh["at"], _last_refresh["rows"], _last_refresh["error"] = time.time(), len(rows), None
            # Keep the brand-prefix/manufacturer reference tables (Create SKUs,
            # PO Analytics' brand-label resolution) current too -- force=False
            # here reuses the rows just pulled above rather than a 2nd full pull.
            try:
                from services import sc_reference
                sc_reference.build_reference(force=False)
            except Exception:  # noqa: BLE001
                log.exception("[azure_sql] sc_reference refresh failed")
        except Exception as exc:  # noqa: BLE001
            _last_refresh["error"] = str(exc)[:300]
            log.exception("[azure_sql] scheduled catalog refresh failed")
        finally:
            _sched_running.clear()
        if _sched_stop.wait(RETRY_SECONDS if _last_refresh["error"] else INTERVAL_SECONDS):
            return


def start_scheduler() -> None:
    """Start the hourly Azure catalog refresh thread (idempotent)."""
    global _sched_thread
    if _sched_thread is not None and _sched_thread.is_alive():
        return
    _sched_stop.clear()
    _sched_thread = threading.Thread(target=_sched_loop, name="azure-sql-refresh", daemon=True)
    _sched_thread.start()
    log.info("[azure_sql] hourly catalog refresh scheduler started")


def stop_scheduler() -> None:
    _sched_stop.set()


def scheduler_status() -> dict:
    next_run = (_last_refresh["at"] + INTERVAL_SECONDS) if _last_refresh["at"] else None
    return {
        "running_now": _sched_running.is_set(),
        "scheduler_alive": bool(_sched_thread and _sched_thread.is_alive()),
        "interval_seconds": INTERVAL_SECONDS,
        "last_refresh_at": _last_refresh["at"],
        "last_refresh_rows": _last_refresh["rows"],
        "last_refresh_error": _last_refresh["error"],
        "next_run": next_run,
        "cache_age_seconds": (time.time() - _CACHE["at"]) if _CACHE["at"] else None,
    }


def catalog_index(company: str = "Ford Medical", rows: list[dict] | None = None) -> CatalogIndex:
    rows = fetch_rows() if rows is None else rows
    return build_from_rows(_rows_for_company(rows, company), built_at=time.time())


def brand_map(company: str = "Ford Medical", rows: list[dict] | None = None) -> dict[str, dict]:
    """brand_lower -> {brand, manufacturer, purchaser, sourcer} (most-common
    non-blank value per brand), restricted to `company`'s SKUs."""
    agg: dict = defaultdict(lambda: {"brand": "", "mfr": Counter(), "pur": Counter(), "src": Counter()})
    for r in _rows_for_company(fetch_rows() if rows is None else rows, company):
        b = r["BrandName"]
        if not b:
            continue
        e = agg[b.strip().lower()]
        if not e["brand"]:
            e["brand"] = b
        if r["ManufacturerName"]:
            e["mfr"][r["ManufacturerName"]] += 1
        # "Other" is a real SellerCloud placeholder (unassigned), not a person --
        # exclude it from the vote like "0" so it can never outvote an actual
        # purchaser/sourcer name just because more legacy rows were left unassigned.
        if r["_purchaser"] and r["_purchaser"] != "0" and r["_purchaser"].strip().lower() != "other":
            e["pur"][r["_purchaser"]] += 1
        if r["_sourcer"] and r["_sourcer"] != "0" and r["_sourcer"].strip().lower() != "other":
            e["src"][r["_sourcer"]] += 1

    def top(c: Counter) -> str:
        return c.most_common(1)[0][0] if c else ""

    return {k: {"brand": e["brand"], "manufacturer": top(e["mfr"]),
                "purchaser": fordmed_email(top(e["pur"])),
                "sourcer": fordmed_email(top(e["src"]))}
            for k, e in agg.items()}


def catalog_source(company: str = "Ford Medical",
                   allow_saved: bool = False) -> tuple[CatalogIndex, dict, bool]:
    """(CatalogIndex, brand_map, live) restricted to `company`'s SKUs, both built
    from the same rows. Raises on any connection/query failure."""
    rows, live, _at = fetch_rows_info(allow_saved)
    return catalog_index(company, rows), brand_map(company, rows), live


def find_split_children(po_ids: list[int]) -> dict[int, list[int]]:
    """{parent PO: [POs split off from it]} for many POs in ONE query (same
    `SplittedFromPOId` link as find_split_pos). Used by the PO Analytics
    watchlist so a watched PO's split gets tracked on its own Monday ETA."""
    ids = sorted({int(p) for p in po_ids if p})
    if not ids:
        return {}
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT SplittedFromPOId, ID FROM sellercloud.Purchase WHERE SplittedFromPOId IN ("
            + ", ".join(["%s"] * len(ids)) + ")", tuple(ids))
        out: dict[int, list[int]] = {}
        for parent, child in cur.fetchall():
            out.setdefault(int(parent), []).append(int(child))
        return out
    finally:
        conn.close()


def find_split_pos(po_id: int) -> list[int]:
    """PO IDs that were split off FROM `po_id` -- i.e. every row in the live
    `sellercloud.Purchase` mirror whose `SplittedFromPOId` equals it. Confirmed
    live (2026-10-08, user-identified table): a cancelled "main" PO's real
    replacement/split PO records this parent link in `SplittedFromPOId` -- it's
    NOT exposed anywhere in the SellerCloud REST API's PO payload (checked:
    `RelatedItems`/`RelatedFbaId`/`RelatedPOFBAPlanningId` are all empty/zero
    even on a confirmed real split pair), so this direct SQL table is the only
    way to discover it. A small, uncached, on-demand query (not the big
    sku_data_extended_view pull) -- never raises; callers should catch and
    degrade (e.g. treat as "no splits found") on any connection problem, same
    as `catalog_source`."""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT ID FROM sellercloud.Purchase WHERE SplittedFromPOId = %s", (int(po_id),)
        )
        return [int(r[0]) for r in cur.fetchall()]
    finally:
        conn.close()
