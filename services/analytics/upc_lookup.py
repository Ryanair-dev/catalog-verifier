"""
What does the vendor's barcode name in the real world?  (public UPC database lookup)

The vendor row is an abbreviated string; the barcode is the one thing on it that points OUTSIDE
the offer.  This module asks a public UPC database (upcitemdb.com, free tier) what product the
code belongs to - full title, brand, photos - and remembers every answer in upc_db_cache, so a
barcode is ever looked up ONCE across all runs and offers.

The database is a WITNESS, never a judge: nothing here changes a verdict or a score.  Its data
is shown to a person and compared into colored hints (services decide nothing on it alone).

Free-tier limits (trial endpoint): ~100 lookups/day, burst ~6/minute - the module throttles
itself and stops at a daily budget; what was not fetched today is fetched on the next run.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Iterable

from services import database

log = logging.getLogger(__name__)

API_URL = "https://api.upcitemdb.com/prod/trial/lookup"
SOURCE = "upcitemdb"
MIN_INTERVAL = 10.5          # seconds between network calls (burst limit is 6/minute)
DAILY_BUDGET = 90            # network lookups per day (free tier gives ~100)
MAX_IMAGES = 4

_net_lock = threading.Lock()
_last_call = 0.0

_DDL = """
CREATE TABLE IF NOT EXISTS upc_db_cache (
    upc TEXT PRIMARY KEY,            -- normalized to 12+ digits (to_key)
    found INTEGER NOT NULL,          -- 1 = the database knows this code
    title TEXT, brand TEXT,
    images_json TEXT,
    source TEXT,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    last_error TEXT
)
"""


def _ensure_table() -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute(_DDL)


def to_key(upc: Any) -> str:
    """Vendor files drop leading zeros; the bases want 12 (UPC-A) or 13 (EAN) digits."""
    d = re.sub(r"\D", "", str(upc or ""))
    if not d:
        return ""
    return d.zfill(12) if len(d) <= 12 else d


def get_cached(upc: Any) -> dict[str, Any] | None:
    key = to_key(upc)
    if not key:
        return None
    _ensure_table()
    with database._connect() as conn:
        row = conn.execute(
            "SELECT found, title, brand, images_json, source, fetched_at "
            "FROM upc_db_cache WHERE upc=?", (key,),
        ).fetchone()
    if row is None:
        return None
    return {
        "state": "found" if row[0] else "unknown",
        "title": row[1] or "", "brand": row[2] or "",
        "images": json.loads(row[3] or "[]"),
        "source": row[4] or SOURCE, "fetched_at": row[5] or "",
    }


def _store(key: str, found: bool, title: str = "", brand: str = "",
           images: list[str] | None = None, error: str = "") -> None:
    _ensure_table()
    with database._LOCK, database._connect() as conn:
        conn.execute(
            "INSERT INTO upc_db_cache(upc, found, title, brand, images_json, source, last_error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(upc) DO UPDATE SET found=excluded.found, title=excluded.title, "
            "brand=excluded.brand, images_json=excluded.images_json, source=excluded.source, "
            "fetched_at=CURRENT_TIMESTAMP, last_error=excluded.last_error",
            (key, int(found), title, brand, json.dumps(images or []), SOURCE, error),
        )


def _budget_left() -> int:
    _ensure_table()
    with database._connect() as conn:
        used = conn.execute(
            "SELECT COUNT(*) FROM upc_db_cache WHERE fetched_at >= date('now')",
        ).fetchone()[0]
    return max(0, DAILY_BUDGET - int(used or 0))


def _fetch(key: str) -> dict[str, Any]:
    """One network lookup, throttled.  Raises nothing: errors come back as state 'error'."""
    global _last_call
    import requests

    with _net_lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            resp = requests.get(API_URL, params={"upc": key},
                                headers={"User-Agent": "catalog-verifier/1.0"}, timeout=30)
        except Exception as exc:  # noqa: BLE001
            log.info("[upc_lookup] network error for %s: %s", key, exc)
            return {"state": "error", "error": f"{type(exc).__name__}: {exc}"}
    if resp.status_code == 429:
        return {"state": "error", "error": "rate limited (HTTP 429)"}
    try:
        data = resp.json()
    except ValueError:
        return {"state": "error", "error": f"HTTP {resp.status_code}, not JSON"}
    items = data.get("items") or []
    if data.get("code") != "OK" or not items:
        _store(key, found=False, error=str(data.get("code") or "no items"))
        return {"state": "unknown", "title": "", "brand": "", "images": []}
    it = items[0]
    images = [u for u in (it.get("images") or []) if u][:MAX_IMAGES]
    title = str(it.get("title") or "").strip()
    brand = str(it.get("brand") or "").strip()
    _store(key, found=True, title=title, brand=brand, images=images)
    return {"state": "found", "title": title, "brand": brand, "images": images}


def lookup(upc: Any, allow_network: bool = False) -> dict[str, Any]:
    """The cache's answer for one barcode; with allow_network also asks the database once.
    States: found / unknown (the base does not know the code) / not_fetched / error."""
    key = to_key(upc)
    if not key:
        return {"state": "not_fetched", "error": "no barcode on this row"}
    cached = get_cached(key)
    if cached is not None:
        return cached
    if not allow_network:
        return {"state": "not_fetched"}
    if _budget_left() <= 0:
        return {"state": "not_fetched", "error": "daily lookup budget spent; will fetch on a later run"}
    return _fetch(key)


def warm_cache_async(upcs: Iterable[Any], run_id: int | None = None) -> None:
    """Background cache warming for a run: every UNIQUE uncached barcode, one network call each,
    throttled, until done or the daily budget runs out.  Never blocks or breaks the run."""
    keys: list[str] = []
    seen: set[str] = set()
    for u in upcs:
        k = to_key(u)
        if k and k not in seen:
            seen.add(k)
            keys.append(k)

    def _work() -> None:
        fetched = 0
        try:
            todo = [k for k in keys if get_cached(k) is None]
            for k in todo:
                if _budget_left() <= 0:
                    log.info("[upc_lookup] run %s: daily budget spent, %d codes wait for a later run",
                             run_id, len(todo) - fetched)
                    break
                _fetch(k)
                fetched += 1
            log.info("[upc_lookup] run %s: %d codes cached (%d already known)",
                     run_id, fetched, len(keys) - len(todo))
        except Exception:  # noqa: BLE001 - warming must never hurt a run
            log.exception("[upc_lookup] cache warming failed")

    if keys:
        threading.Thread(target=_work, name=f"upc-warm-{run_id}", daemon=True).start()


_STOP_WORDS = {"the", "and", "with", "for", "of", "a", "an", "by", "new", "pack", "count", "ct",
               "oz", "ounce", "ounces", "ml", "g", "gm", "gram", "grams", "fl", "pc", "pcs"}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(t) >= 2 and t not in _STOP_WORDS}


# What the product IS - its form.  Two titles that name DIFFERENT forms are different products,
# however many other words they share ("Serial Blonde Restoring Shampoo" vs "... Conditioner").
# A duo/bundle naming BOTH forms still intersects a single form, so bundles are not vetoed.
_FORM_WORDS = {
    "shampoo", "conditioner", "lotion", "cream", "gel", "serum", "spray", "ointment", "balm",
    "wax", "paste", "oil", "soap", "wash", "scrub", "mask", "powder", "mousse", "foam",
    "drop", "lozenge", "patch", "wipe", "chew", "gummy", "gummie", "capsule", "tablet", "softgel",
    "toothpaste", "mouthwash", "floss", "deodorant", "antiperspirant", "cologne", "perfume",
    "razor", "blade", "brush", "strip",
}


def _forms(tokens: set[str]) -> set[str]:
    return {t[:-2] if t.endswith("es") else t[:-1] if t.endswith("s") else t
            for t in tokens} & _FORM_WORDS


def titles_agree(db_title: str, other: str) -> str:
    """'ok' / 'conflict' / 'unknown' - a HINT for a person, decides nothing.

    Two layers: the scorer's own attribute boxes as a VETO first (a shampoo and a conditioner
    share most words, but their TYPE differs - that is a conflict however similar the rest is),
    then word overlap for plain sameness."""
    a, b = _tokens(db_title), _tokens(other)
    if not a or not b:
        return "unknown"
    fa, fb = _forms(a), _forms(b)
    if fa and fb and not (fa & fb):
        return "conflict"
    try:        # the matcher's attribute extraction: type / flavor / scent / size read from titles
        from services.analytics.matching_core.matching.attr_extract import extract_amazon
        from services.analytics.matching_core.matching.variation import compare_boxes
        boxes = compare_boxes(extract_amazon({"title": db_title})["fields"],
                              extract_amazon({"title": other})["fields"])
        if any(boxes.get(k) == "mismatch" for k in
               ("type", "flavor", "scent", "color", "gender", "size", "volume_ml", "weight_g")):
            return "conflict"
    except Exception:  # noqa: BLE001 - the veto is best-effort; overlap still answers
        pass
    overlap = len(a & b) / len(a)
    if overlap >= 0.45:
        return "ok"
    if overlap <= 0.15:
        return "conflict"
    return "unknown"
