"""
CORP SKU Review -- the weekly Monday workbook for Lalita (Corporate Returns).

Every Monday (08:00 America/New_York) this builds what was done by hand:

1. Monday board "Corporate Returns - DMs and extra product", group "Require
   Review", Disposition = "ECOM Review" -> one row per item (Item = MPN, Our sku
   = CORP SKU ending in "-C", Units, Unit Price). Read with the Monday API
   (MONDAY_API_TOKEN): the Azure Monday mirror does not sync this board, it is
   only a fallback when no token is set.
2. SellerCloud (services/azure_sql.py catalog view): Vendor title of the CORP
   SKU, the main SKU (CORP SKU without "-C"), and the main SKU's FBA SKUs with
   their ASIN.
3. Still no ASIN -> the Pair Library (Pair Manager's confirmed pairs) by UPC, then MPN.
   Still nothing -> an Offer Analysis run (services/analytics/runner.py,
   UPC + Item ID + Title search, medical mode). Only 'verified' matches go into
   the Analytics sheet; 'review' matches go to a "Check ASINs" sheet for a person.
   The run also shows up in the Offer Analysis tab, so it can be reviewed there.
4. Keepa live data (services/keepa.py) + Approved / Storage fee from SP-API
   (vendor_offers_template_export.enrich_asins, the RevSeller replacement).
5. Workbook: sheets Analytics (the manual CORP layout), Order (empty, template
   layout), Keepa, offer (the Monday list), and Check ASINs when needed.
   Formulas follow Ryan's "analytics-final-filler" skill (BB fallback colours,
   referral 8%/15%, prep 0.25, net profit / margin / ROI).
6. Saved to Settings > Saved files and emailed (services/graph_mail.py, from
   datateamautomations@fordmed.com) to CORP_REVIEW_EMAIL_TO. Testing: Dina + Ryan;
   later Lalita. Copying it to the Lalita\\CORP folder is done by hand (no local
   folders: the app is meant to move to Azure).

Env (all optional except the data sources the app already uses):
  MONDAY_API_TOKEN               reads the board (shared with Match Reports)
  CORP_REVIEW_EMAIL_TO / _CC     recipients, comma separated
  CORP_REVIEW_EMAIL_DETAILS      1 (default) adds run details under the greeting; 0 for Lalita
  CORP_REVIEW_BOARD_ID / _BOARD_NAME / _GROUP / _DISPOSITION  overrides
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import re
import threading
import time
from zoneinfo import ZoneInfo

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from services import azure_sql, database

log = logging.getLogger(__name__)

_TZ = ZoneInfo("America/New_York")
RUN_WEEKDAY = 0          # Monday
RUN_HOUR = 8             # 08:00 ET -- Lalita needs it by 12:00
CATCH_UP_UNTIL_HOUR = 12  # app (re)started late on a Monday: still run until noon
_RETRY_EVERY_S = 900
_RETRY_MAX = 6
_SEARCH_TIMEOUT_S = 40 * 60

FEATURE = "CORP SKU Review"


def _board_name() -> str:
    return os.getenv("CORP_REVIEW_BOARD_NAME", "Corporate Returns - DMs and extra product").strip()


def _group_title() -> str:
    return os.getenv("CORP_REVIEW_GROUP", "Require Review").strip()


def _disposition() -> str:
    return os.getenv("CORP_REVIEW_DISPOSITION", "ECOM Review").strip()


# Board column titles we read (matched case-insensitively against monday.columns.title).
_COL_TITLES = {
    "sku": "Our sku",
    "units": "Units",
    "unit_price": "Unit Price",
    "disposition": "Disposition",
    "reason": "Debit Memo Reason",
}


# --------------------------------------------------------------------------- #
# 1. Monday (Azure mirror)
# --------------------------------------------------------------------------- #

def _num(text) -> float | None:
    s = re.sub(r"[^0-9.\-]", "", str(text or ""))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


_MONDAY_API_URL = "https://api.monday.com/v2"
# The Fivetran mirror in Azure does not sync this board (checked 2026-12-08: only its name is
# there, no groups/items), so the Monday API is the main source and the mirror only a fallback.
_DEFAULT_BOARD_ID = "7472049249"


def _monday_token() -> str:
    return os.getenv("MONDAY_API_TOKEN", "").strip()


def _board_id() -> str:
    return os.getenv("CORP_REVIEW_BOARD_ID", _DEFAULT_BOARD_ID).strip()


def _monday_gql(query: str, variables: dict) -> dict:
    r = requests.post(
        _MONDAY_API_URL,
        json={"query": query, "variables": variables},
        headers={"Authorization": _monday_token(), "Content-Type": "application/json",
                 "API-Version": os.getenv("MONDAY_API_VERSION", "2026-10").strip() or "2026-10"},
        timeout=60,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("errors") or body.get("error_message"):
        raise RuntimeError(f"Monday API: {str(body.get('errors') or body.get('error_message'))[:300]}")
    return body.get("data") or {}


_ITEMS_FIELDS = "cursor items { id name created_at column_values { text column { title } } }"


def _raw_items_from_api() -> list[tuple]:
    """(item_id, name, created_at, column_title, text) rows, same shape as the mirror query."""
    data = _monday_gql("query ($b: [ID!]) { boards(ids: $b) { name groups { id title } } }",
                       {"b": [_board_id()]})
    boards = data.get("boards") or []
    if not boards:
        raise RuntimeError(f"Monday API: board {_board_id()} not found or not visible to this token")
    want = _group_title().lower()
    gid = next((g["id"] for g in boards[0].get("groups") or []
                if str(g.get("title") or "").strip().lower() == want), None)
    if not gid:
        raise RuntimeError(f"Monday API: group '{_group_title()}' not found on board '{boards[0].get('name')}'")
    page = (_monday_gql(
        "query ($b: [ID!], $g: [String]) { boards(ids: $b) { groups(ids: $g) { items_page(limit: 500) { "
        + _ITEMS_FIELDS + " } } } }", {"b": [_board_id()], "g": [gid]})
        ["boards"][0]["groups"][0]["items_page"])
    items = list(page.get("items") or [])
    cursor = page.get("cursor")
    while cursor:
        page = _monday_gql("query ($c: String!) { next_items_page(limit: 500, cursor: $c) { "
                           + _ITEMS_FIELDS + " } }", {"c": cursor})["next_items_page"]
        items += page.get("items") or []
        cursor = page.get("cursor")
    rows = []
    for it in items:
        created = None
        try:
            created = dt.datetime.fromisoformat(str(it.get("created_at") or "").replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            pass
        iid = int(it["id"])
        rows.append((iid, it.get("name"), created, None, None))
        for cv in it.get("column_values") or []:
            rows.append((iid, it.get("name"), created, (cv.get("column") or {}).get("title"), cv.get("text")))
    return rows


def fetch_review_items() -> list[dict]:
    """Items in the board's review group whose Disposition is ECOM Review, in board order.
    Monday API when MONDAY_API_TOKEN is set, else the Azure mirror. Raises on any problem
    (the scheduler retries)."""
    rows = _raw_items_from_api() if _monday_token() else _raw_items_from_mirror()
    return _review_items(rows)


def _raw_items_from_mirror() -> list[tuple]:
    conn = azure_sql._connect()
    try:
        cur = conn.cursor()
        titles = list(_COL_TITLES.values())
        cur.execute(
            """
            SELECT i.id, i.name, i.created_at, c.title, cv.text
            FROM monday.boards b
            JOIN monday.groups g  ON g.board_id = b.id
            JOIN monday.items i   ON i.board_id = b.id AND i.group_id = g.id
            LEFT JOIN monday.column_values cv ON cv.item_id = i.id
            LEFT JOIN monday.columns c ON c.id = cv.column_id
            WHERE b.name = %s AND g.title = %s
              AND ISNULL(g.deleted, 0) = 0 AND ISNULL(g.archived, 0) = 0
              AND i.state = 'active'
              AND (c.title IS NULL OR c.title IN (""" + ", ".join(["%s"] * len(titles)) + """))
            """,
            (_board_name(), _group_title(), *titles),
        )
        return cur.fetchall()
    finally:
        conn.close()


def _review_items(rows: list[tuple]) -> list[dict]:
    if not rows:
        return []
    by_title = {v.lower(): k for k, v in _COL_TITLES.items()}
    items: dict[int, dict] = {}
    for item_id, name, created_at, title, text in rows:
        d = items.setdefault(item_id, {"monday_item_id": item_id, "item": (name or "").strip(),
                                       "created_at": created_at})
        key = by_title.get(str(title or "").strip().lower())
        if key:
            d[key] = (text or "").strip()
    out = []
    want = _disposition().lower()
    for d in sorted(items.values(), key=lambda x: (x.get("created_at") or dt.datetime.min, x["monday_item_id"])):
        if str(d.get("disposition") or "").strip().lower() != want:
            continue
        out.append({
            "monday_item_id": d["monday_item_id"],
            "item": d["item"],
            "sku": (d.get("sku") or "").strip().upper(),
            "units": _num(d.get("units")),
            "unit_price": _num(d.get("unit_price")),
            "reason": d.get("reason") or "",
        })
    return out


# --------------------------------------------------------------------------- #
# 2. SellerCloud (Azure catalog view)
# --------------------------------------------------------------------------- #

_FBA_RE_TMPL = r"^{main}(?:_QY(?P<qty>\d+))?-FBA\d*$"
# "(Case of 1,000)", "(Box of 10)", "(Each)", "Case of 20", "Pack of 12" ...
_UOM_RE = re.compile(
    r"\b(case|box|pack|bag|carton|ctn|bottle|tube|roll|kit|dozen|tray|pkg|package)\s+of\s+([\d,]+)\b", re.I)
_EACH_RE = re.compile(r"\(\s*(each|ea)\s*\)", re.I)


def title_qty(title: str) -> tuple[int | None, str | None]:
    """Units per vendor UOM read from the vendor title, and the UOM word."""
    t = str(title or "")
    m = None
    for m in _UOM_RE.finditer(t):   # last one wins: "(Case of 1,000)" sits at the end
        pass
    if m:
        try:
            return int(m.group(2).replace(",", "")), m.group(1).capitalize()
        except ValueError:
            pass
    if _EACH_RE.search(t):
        return 1, "Each"
    return None, None


def sellercloud_lookup(skus: list[str]) -> dict[str, dict]:
    """{CORP SKU: {vendor_title, manufacturer, brand, upc, qty_per_case, main_sku, fba: [{sku, asin, qy}]}}"""
    rows = azure_sql.fetch_rows()
    by_id: dict[str, dict] = {}
    for r in rows:
        pid = (r.get("ProductID") or "").strip().upper()
        if pid:
            by_id[pid] = r
    out: dict[str, dict] = {}
    for sku in skus:
        corp = by_id.get(sku.upper(), {})
        main = sku[:-2] if sku.upper().endswith("-C") else sku
        main_row = by_id.get(main.upper())
        fba: list[dict] = []
        if main_row:
            rx = re.compile(_FBA_RE_TMPL.format(main=re.escape(main.upper())), re.I)
            for pid, r in by_id.items():
                m = rx.match(pid)
                if not m or (r.get("Status") or "").lower() == "disabled":
                    continue
                fba.append({"sku": r.get("ProductID"), "asin": (r.get("ASIN") or "").strip().upper(),
                            "qy": int(m.group("qty")) if m.group("qty") else None})
            fba.sort(key=lambda f: (not f["asin"], f["qy"] or 1, f["sku"]))
        out[sku] = {
            "vendor_title": corp.get("ProductName") or (main_row or {}).get("ProductName") or "",
            "manufacturer": corp.get("ManufacturerName") or (main_row or {}).get("ManufacturerName") or "",
            "brand": corp.get("BrandName") or (main_row or {}).get("BrandName") or "",
            "upc": corp.get("UPC") or (main_row or {}).get("UPC") or "",
            "sc_mpn": corp.get("ManufacturerSKU") or (main_row or {}).get("ManufacturerSKU") or "",
            "qty_per_case": corp.get("QtyPerCase") or "",
            "main_sku": main_row.get("ProductID") if main_row else "",
            "main_asin": ((main_row or {}).get("ASIN") or "").strip().upper(),
            "fba": fba,
        }
    return out


# --------------------------------------------------------------------------- #
# 3. Pair Library (Pair Manager): confirmed identifier -> ASIN pairs in the app's DB
# --------------------------------------------------------------------------- #

def _brand_words(*names) -> set[str]:
    stop = {"inc", "llc", "co", "corp", "corporation", "company", "industries", "the", "medical", "&"}
    out: set[str] = set()
    for n in names:
        out |= {w for w in re.findall(r"[a-z0-9]+", str(n or "").lower()) if w not in stop and len(w) > 1}
    return out


def pair_library_lookup(rows: list[dict]) -> dict[str, list[dict]]:
    """{CORP SKU: [{asin, amz_pack, brand, by}]} from the Pair Library, checked before any
    Amazon search. UPC/EAN match first (every barcode form), then MPN. An MPN match only
    counts when the library brand is empty or shares a word with the SellerCloud
    brand/manufacturer (short MPNs like "3065" exist at many brands)."""
    id_map = database.load_pair_library_map()
    if not id_map:
        return {}
    with database._connect() as conn:
        lib = {r["asin"].upper(): dict(r) for r in conn.execute(
            "SELECT asin, brand, manufacturer, amz_pack FROM pair_library").fetchall()}
    out: dict[str, list[dict]] = {}
    for r in rows:
        hits: dict[str, str] = {}
        upc = re.sub(r"\D", "", str(r.get("upc") or ""))
        if upc:
            if len(upc) == 11:
                upc = "0" + upc
            for f in database._upc_mirror_forms(upc):
                for t in ("upc", "ean"):
                    for a in id_map.get((t, f), ()):
                        hits.setdefault(a, "UPC")
        want = _brand_words(r.get("brand"), r.get("manufacturer"))
        for mpn in {str(r.get("mpn") or "").strip().upper(), str(r.get("sc_mpn") or "").strip().upper()}:
            if not mpn:
                continue
            for a in id_map.get(("mpn", mpn), ()):
                lb = lib.get(a, {})
                have = _brand_words(lb.get("brand"), lb.get("manufacturer"))
                if not have or not want or have & want:
                    hits.setdefault(a, "MPN")
        if hits:
            out[r["sku"]] = [{"asin": a, "by": by, "amz_pack": (lib.get(a) or {}).get("amz_pack") or "",
                              "brand": (lib.get(a) or {}).get("brand") or ""}
                             for a, by in sorted(hits.items(), key=lambda kv: (kv[1] != "UPC", kv[0]))]
    return out


# --------------------------------------------------------------------------- #
# 4. Amazon search for items still without an ASIN (Offer Analysis run)
# --------------------------------------------------------------------------- #

def _search_asins(rows: list[dict], label: str, should_stop=None) -> dict[int, dict]:
    """rows: [{idx, mpn, title, brand, upc}] -> {idx: {"verified": cand|None, "review": [cand...]}}
    cand = {asin, title, confidence, verdict}. Empty dict when SP-API isn't set up."""
    if not rows:
        return {}
    from services.analytics.parser import SourceRow
    from services.analytics.runner import start_analytics_run

    src = [SourceRow(row_idx=i, upc=str(r.get("upc") or ""), upc_original=str(r.get("upc") or ""),
                     itemid=r["mpn"], title=r.get("vendor_title") or r["mpn"], brand=r.get("brand") or "",
                     raw={"Item ID": r["mpn"], "Vendor Title": r.get("vendor_title") or "", "CORP SKU": r["sku"]})
           for i, r in enumerate(rows)]
    run_id = start_analytics_run(
        name=label, marketplace="US", search_methods=["UPC", "ItemID", "Title"],
        pages_per_title=2, ai_clean_titles=False, source_rows=src, mode="medical",
        scoring_method="weighted",
    )
    log.info("[corp_sku_review] Offer Analysis run %s started for %d items", run_id, len(src))
    deadline = time.time() + _SEARCH_TIMEOUT_S
    status = ""
    while time.time() < deadline:
        with database._connect() as conn:
            r = conn.execute("SELECT status FROM analytics_runs WHERE id=?", (run_id,)).fetchone()
        status = (r[0] if r else "") or ""
        if status in ("Complete", "Error", "Stopped"):
            break
        if should_stop and should_stop():
            break
        time.sleep(10)
    if status != "Complete":
        log.warning("[corp_sku_review] run %s ended with status %r", run_id, status)
    with database._connect() as conn:
        cands = conn.execute(
            "SELECT row_idx, asin, confidence, verdict, data_json FROM analytics_candidates "
            "WHERE run_id=? AND verdict IN ('verified','review') ORDER BY confidence DESC",
            (run_id,)).fetchall()
    out: dict[int, dict] = {}
    for row_idx, asin, conf, verdict, data_json in cands:
        try:
            data = json.loads(data_json or "{}")
        except ValueError:
            data = {}
        amz = data.get("amazon") if isinstance(data.get("amazon"), dict) else data
        cand = {"asin": asin, "confidence": conf, "verdict": verdict,
                "title": (amz or {}).get("title") or data.get("title") or ""}
        slot = out.setdefault(row_idx, {"verified": None, "review": [], "run_id": run_id})
        if verdict == "verified" and slot["verified"] is None:
            slot["verified"] = cand
        else:
            slot["review"].append(cand)
    for slot in out.values():
        slot["run_id"] = run_id
    out["_run_id"] = run_id  # type: ignore[index]
    return out


# --------------------------------------------------------------------------- #
# 4/5. Build the workbook
# --------------------------------------------------------------------------- #

ANALYTICS_COLS = [
    "CORP SKU", "main SKU", "FBA sku", "ASIN", "Link", "Approved", "MPN", "Vendor Title",
    "Amazon title", "qty", "qty/case", "Estimated Monthly Units Sold", "amz pack", "Case cost",
    "Product Cost", "Product cost * amz pack", "Buy Box Price current", "BB Price 30d",
    "BB Price 90d", "Net Profit", "Net Margin", "ROI", "FBA Fee", "Referral Fee", "Storage Fee",
    "Prep & Out fee", "Rank (current)", "Rank 30d", "BB seller", "BB share 30d", "BB share 90d",
    "Amazon 30d %", "Amazon 90d %", "FBM sellers", "FBA sellers", "Brand", "Category",
    "Total Ratings Count", "Variation Parent",
]
KEEPA_COLS = [
    "ASIN", "Title", "Monthly Sales Trends: Bought in past month", "Buy Box: Current",
    "Buy Box: 30 days avg.", "Buy Box: 90 days avg.", "FBA Pick&Pack Fee", "Sales Rank: Current",
    "Sales Rank: 30 days avg.", "Buy Box: Buy Box Seller", "Buy Box: % Top Seller 30 days",
    "Buy Box: % Top Seller 90 days", "Buy Box: % Amazon 30 days", "Buy Box: % Amazon 90 days",
    "Buy Box Eligible Offer Counts: New FBM", "Buy Box Eligible Offer Counts: New FBA", "Brand",
    "Categories: Root", "Reviews: Rating Count", "Parent ASIN", "Package: Quantity",
]
ORDER_COLS = ["UPC", "MPN", "Description", "qty/case", "Total Units", "Unit price", "Case qty",
              "Case price", "EXT", "Total"]

_HDR_FONT = Font(name="Roboto", size=12, bold=True)
_HDR_FILL = PatternFill("solid", fgColor="FFE9E9E9")
_HDR_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
_GREEN = PatternFill("solid", fgColor="A9D08E")
_YELLOW = PatternFill("solid", fgColor="FFFF00")
_PINK = PatternFill("solid", fgColor="FCE4D6")
_CHECK = PatternFill("solid", fgColor="FFF2CC")
_CUR = '"$"#,##0.00'
_ACCT = '_("$"* #,##0.00_);_("$"* \\(#,##0.00\\);_("$"* "-"??_);_(@_)'


def _header(ws, cols: list[str]) -> None:
    for i, h in enumerate(cols, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font, c.fill, c.alignment = _HDR_FONT, _HDR_FILL, _HDR_ALIGN
    ws.freeze_panes = "A2"


def _f(v):
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return None if f < 0 else f
    except (TypeError, ValueError):
        return None


def _pct(v):
    f = _f(v)
    return round(f / 100, 4) if f is not None else None


def _seller_label(k: dict) -> str:
    name, sid = k.get("buybox_seller_name"), k.get("buybox_seller_id")
    if name and sid:
        return f"{name} / {sid}"
    return name or sid or ""


def build_workbook(items: list[dict], rows: list[dict], keepa: dict, review: list[dict]) -> bytes:
    """items = the Monday list (offer sheet); rows = one dict per Analytics row (built by run_review)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Analytics"
    _header(ws, ANALYTICS_COLS)
    C = {h: get_column_letter(i + 1) for i, h in enumerate(ANALYTICS_COLS)}
    col = {h: i + 1 for i, h in enumerate(ANALYTICS_COLS)}

    for r_i, d in enumerate(rows, start=2):
        def put(h, v, fmt=None, fill=None):
            c = ws.cell(row=r_i, column=col[h], value=v)
            if fmt:
                c.number_format = fmt
            if fill:
                c.fill = fill
            return c

        asin = d.get("asin") or ""
        k = keepa.get(asin, {}) if asin else {}
        put("CORP SKU", d["sku"])
        put("main SKU", d.get("main_sku") or None)
        put("FBA sku", d.get("fba_sku") or None)
        put("MPN", d["mpn"])
        put("Vendor Title", d.get("vendor_title") or None)
        put("qty", d.get("units"))
        put("qty/case", d.get("qty_case"), fill=None if d.get("qty_case") else _CHECK)
        put("amz pack", d.get("amz_pack") or 1, fill=_CHECK if d.get("pack_unsure") else None)
        put("Case cost", d.get("unit_price"), _ACCT)
        r = r_i
        put("Product Cost", f"=IFERROR({C['Case cost']}{r}/{C['qty/case']}{r},\"\")", _ACCT)
        put("Product cost * amz pack", f"=IFERROR({C['Product Cost']}{r}*{C['amz pack']}{r},\"\")", _ACCT)
        if not asin:
            continue
        put("ASIN", asin)
        put("Link", f'=HYPERLINK("https://www.amazon.com/dp/"&{C["ASIN"]}{r})')
        put("Approved", d.get("approved") or None)
        put("Amazon title", k.get("title"))
        put("Estimated Monthly Units Sold", k.get("monthly_sold_quantity"))
        # Buy Box current with the 30d -> 90d fallback (Ryan's filler skill, step 3)
        bb, bb30, bb90 = _f(k.get("current_buybox_usd")), _f(k.get("buybox_30d")), _f(k.get("buybox_90d"))
        if bb:
            put("Buy Box Price current", bb, _CUR, _GREEN)
        elif bb30:
            put("Buy Box Price current", bb30, _CUR, _YELLOW)
        elif bb90:
            put("Buy Box Price current", bb90, _CUR, _PINK)
        else:
            put("Buy Box Price current", 0, _CUR, _GREEN)
        put("BB Price 30d", bb30, _CUR)
        put("BB Price 90d", bb90, _CUR)
        put("FBA Fee", _f(k.get("fba_fees_usd")), _CUR)
        bbc = f"{C['Buy Box Price current']}{r}"
        put("Referral Fee", f"=IF({bbc}<10,{bbc}*0.08,{bbc}*0.15)", _ACCT)
        put("Storage Fee", d.get("storage"), _ACCT)
        put("Prep & Out fee", 0.25)
        put("Net Profit", f"={bbc}-{C['Product cost * amz pack']}{r}-{C['FBA Fee']}{r}"
                          f"-{C['Referral Fee']}{r}-{C['Storage Fee']}{r}-{C['Prep & Out fee']}{r}", "0.00")
        put("Net Margin", f"=IFERROR({C['Net Profit']}{r}/{bbc},\"\")", "0%")
        put("ROI", f"=IFERROR({C['Net Profit']}{r}/{C['Product cost * amz pack']}{r},\"\")", "0%")
        put("Rank (current)", k.get("sales_rank_current"))
        put("Rank 30d", k.get("sales_rank_30d"))
        put("BB seller", _seller_label(k) or None)
        put("BB share 30d", _pct(k.get("top_seller_30d_percentage")), "0%")
        put("BB share 90d", _pct(k.get("top_seller_90d_percentage")), "0%")
        put("Amazon 30d %", _pct(k.get("amazon_bb_30d_percentage")), "0%")
        put("Amazon 90d %", _pct(k.get("amazon_bb_90d_percentage")), "0%")
        put("FBM sellers", k.get("offer_count_fbm"))
        put("FBA sellers", k.get("offer_count_fba"))
        put("Brand", k.get("brand"))
        put("Category", k.get("category"))
        put("Total Ratings Count", k.get("reviews_rating_count"))
        put("Variation Parent", k.get("parent_asin") or 0)
    for i, h in enumerate(ANALYTICS_COLS, 1):
        ws.column_dimensions[get_column_letter(i)].width = 45 if h in ("Vendor Title", "Amazon title") else 15

    # Order: empty, template layout (filled by whoever needs it)
    wo = wb.create_sheet("Order")
    _header(wo, ORDER_COLS)
    wo["I2"] = "=H2*G2"
    wo["J2"] = "=SUM(I2:I1048576)"

    # Keepa: same headers as a Keepa export, only the ASINs in this review
    wk = wb.create_sheet("Keepa")
    _header(wk, KEEPA_COLS)
    for r_i, (asin, k) in enumerate(sorted(keepa.items()), start=2):
        vals = [asin, k.get("title"), k.get("monthly_sold_quantity"), _f(k.get("current_buybox_usd")),
                _f(k.get("buybox_30d")), _f(k.get("buybox_90d")), _f(k.get("fba_fees_usd")),
                k.get("sales_rank_current"), k.get("sales_rank_30d"), _seller_label(k) or None,
                _pct(k.get("top_seller_30d_percentage")), _pct(k.get("top_seller_90d_percentage")),
                _pct(k.get("amazon_bb_30d_percentage")), _pct(k.get("amazon_bb_90d_percentage")),
                k.get("offer_count_fbm"), k.get("offer_count_fba"), k.get("brand"), k.get("category"),
                k.get("reviews_rating_count"), k.get("parent_asin"), k.get("package_qty")]
        for c_i, v in enumerate(vals, 1):
            wk.cell(row=r_i, column=c_i, value=v)

    # offer: the Monday list as it arrived
    wf = wb.create_sheet("offer")
    _header(wf, ["Item", "Our sku", "Unit price", "Units", "Debit Memo Reason"])
    for r_i, it in enumerate(items, start=2):
        wf.cell(row=r_i, column=1, value=it["item"])
        wf.cell(row=r_i, column=2, value=it["sku"])
        wf.cell(row=r_i, column=3, value=it["unit_price"]).number_format = _CUR
        wf.cell(row=r_i, column=4, value=it["units"])
        wf.cell(row=r_i, column=5, value=it.get("reason") or None)

    if review:
        wr = wb.create_sheet("Check ASINs")
        _header(wr, ["CORP SKU", "MPN", "Vendor Title", "Candidate ASIN", "Link", "Amazon title",
                     "Confidence", "Why it is here"])
        for r_i, c in enumerate(review, start=2):
            wr.cell(row=r_i, column=1, value=c["sku"])
            wr.cell(row=r_i, column=2, value=c["mpn"])
            wr.cell(row=r_i, column=3, value=c["vendor_title"])
            wr.cell(row=r_i, column=4, value=c["asin"])
            wr.cell(row=r_i, column=5, value=f'=HYPERLINK("https://www.amazon.com/dp/{c["asin"]}")')
            wr.cell(row=r_i, column=6, value=c.get("title"))
            wr.cell(row=r_i, column=7, value=c.get("confidence"))
            wr.cell(row=r_i, column=8, value=c["why"])
        wr.column_dimensions["C"].width = 45
        wr.column_dimensions["F"].width = 45

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# The whole review
# --------------------------------------------------------------------------- #

def _amz_pack(amazon_title: str, qty_case: int | None, sku_qy: int | None, keepa_pack) -> tuple[int, bool]:
    """amz pack in the same unit as qty/case. Returns (pack, unsure)."""
    from services.analytics.pack_multiplier import listing_units
    units = listing_units({"title": amazon_title or ""}) if amazon_title else None
    if qty_case and qty_case > 1 and units:          # qty/case counts pieces -> pack = pieces per listing
        return int(units), False
    if sku_qy:
        return int(sku_qy), qty_case not in (None, 1)
    kp = _f(keepa_pack)
    if kp and kp >= 1:
        return int(kp), True
    return 1, True


def filename_for(day: dt.date) -> str:
    return f"CORP SKU Review {day.strftime('%m.%d.%Y')}.xlsx"


def run_review(day: dt.date | None = None, should_stop=None, progress=None) -> dict:
    """Build the review. Returns {filename, blob, summary}. Raises when Monday/Azure can't be read."""
    from services import keepa as keepa_api
    day = day or dt.datetime.now(_TZ).date()

    def step(msg):
        log.info("[corp_sku_review] %s", msg)
        if progress:
            progress(msg)

    step("reading the Monday board")
    items = fetch_review_items()
    summary = {"items": len(items), "date": day.isoformat()}
    if not items:
        summary["empty"] = True
        return {"filename": None, "blob": None, "summary": summary, "items": []}

    step("SellerCloud lookup")
    sc = sellercloud_lookup(sorted({it["sku"] for it in items if it["sku"]}))

    rows: list[dict] = []
    for it in items:
        s = sc.get(it["sku"], {})
        qty_case, uom = title_qty(s.get("vendor_title", ""))
        if qty_case is None:
            qty_case = int(_f(s.get("qty_per_case")) or 0) or None
        fba = next((f for f in s.get("fba", []) if f["asin"]), None)
        rows.append({
            "sku": it["sku"], "mpn": it["item"], "units": it["units"], "unit_price": it["unit_price"],
            "vendor_title": s.get("vendor_title", ""), "brand": s.get("brand") or s.get("manufacturer"),
            "upc": s.get("upc", ""), "sc_mpn": s.get("sc_mpn", ""),
            "manufacturer": s.get("manufacturer", ""), "qty_case": qty_case, "uom": uom,
            "main_sku": s.get("main_sku", ""), "fba_sku": fba["sku"] if fba else "",
            "asin": fba["asin"] if fba else "", "sku_qy": fba["qy"] if fba else None,
            "asin_source": "FBA sku" if fba else "",
        })

    # Pair Library (confirmed pairs in the app) before any Amazon search.
    review: list[dict] = []
    lib_rows = [r for r in rows if not r["asin"]]
    if lib_rows:
        step("Pair Library lookup")
        try:
            lib = pair_library_lookup(lib_rows)
        except Exception as exc:  # noqa: BLE001 -- fall through to the Amazon search
            log.exception("[corp_sku_review] Pair Library lookup failed")
            summary["pair_library_error"] = str(exc)[:200]
            lib = {}
        for r in lib_rows:
            hits = lib.get(r["sku"])
            if not hits:
                continue
            first = hits[0]
            r["asin"], r["asin_source"] = first["asin"], f"Pair Library ({first['by']})"
            r["lib_pack"] = first["amz_pack"]
            for h in hits[1:]:
                if any(x["sku"] == r["sku"] and x["asin"] == h["asin"] for x in review):
                    continue
                review.append({"sku": r["sku"], "mpn": r["mpn"], "vendor_title": r["vendor_title"],
                               "asin": h["asin"], "title": "", "confidence": None,
                               "why": f"also in Pair Library ({h['by']}); used {first['asin']}"})

    # Same CORP SKU twice on the board (two lots) -> search once.
    need = {}
    for r in rows:
        if not r["asin"] and r["sku"] not in need:
            need[r["sku"]] = r
    search_info = {"searched": len(need)}
    if need:
        step(f"searching Amazon for {len(need)} items without an FBA ASIN")
        try:
            lst = list(need.values())
            found = _search_asins(lst, f"CORP SKU Review {day.strftime('%m.%d.%Y')}", should_stop)
            search_info["offer_analysis_run_id"] = found.pop("_run_id", None)
            for i, r in enumerate(lst):
                slot = found.get(i) or {}
                v = slot.get("verified")
                if v:
                    for rr in rows:
                        if rr["sku"] == r["sku"] and not rr["asin"]:
                            rr["asin"], rr["asin_source"] = v["asin"], "Amazon search (verified)"
                            rr["search_title"] = v.get("title")
                for c in (slot.get("review") or [])[:5]:
                    review.append({"sku": r["sku"], "mpn": r["mpn"], "vendor_title": r["vendor_title"],
                                   "asin": c["asin"], "title": c.get("title"),
                                   "confidence": c.get("confidence"),
                                   "why": "possible match, needs a person" if not v
                                   else f"other candidate (verified pick: {v['asin']})"})
        except Exception as exc:  # noqa: BLE001 -- the file still goes out with the FBA ASINs
            log.exception("[corp_sku_review] Amazon search failed")
            search_info["error"] = str(exc)[:200]

    asins = sorted({r["asin"] for r in rows if r["asin"]})
    keepa: dict = {}
    if asins:
        step(f"Keepa for {len(asins)} ASINs")
        try:
            keepa = {a.upper(): v for a, v in (keepa_api.fetch_products(asins) or {}).items()}
        except Exception as exc:  # noqa: BLE001
            log.exception("[corp_sku_review] Keepa failed")
            summary["keepa_error"] = str(exc)[:200]
        step("Approved + storage fee")
        try:
            from services.vendor_offers_template_export import enrich_asins, _storage_est
            elig, storage, _g, _peak = enrich_asins(asins)
        except Exception as exc:  # noqa: BLE001
            log.exception("[corp_sku_review] eligibility/storage failed")
            summary["eligibility_error"] = str(exc)[:200]
            elig, storage, _storage_est = {}, {}, None
        for r in rows:
            if not r["asin"]:
                continue
            k = keepa.get(r["asin"], {})
            r["approved"] = elig.get(r["asin"])
            st = storage.get(r["asin"])
            if st is None and _storage_est:
                st = _storage_est(k.get("height"), k.get("length"), k.get("width"))
            r["storage"] = st
            lib_pack = int(_f(r.get("lib_pack")) or 0)
            if lib_pack > 0:
                r["amz_pack"], r["pack_unsure"] = lib_pack, False
            else:
                r["amz_pack"], r["pack_unsure"] = _amz_pack(
                    k.get("title") or r.get("search_title") or "", r["qty_case"], r.get("sku_qy"),
                    k.get("package_qty"))

    # ASIN rows on top (A-Z), the rest after in board order, as done by hand (sort is stable).
    rows.sort(key=lambda r: (not r["asin"], r["asin"] or ""))
    step("building the workbook")
    blob = build_workbook(items, rows, keepa, review)
    summary.update({
        "asins_found": len(asins), "from_fba": sum(1 for r in rows if r["asin_source"] == "FBA sku"),
        "from_pair_library": sum(1 for r in rows if r["asin_source"].startswith("Pair Library")),
        "from_search": sum(1 for r in rows if r["asin_source"].startswith("Amazon")),
        "to_check": len(review), "pack_unsure": sum(1 for r in rows if r.get("pack_unsure")),
        "no_vendor_title": sum(1 for r in rows if not r["vendor_title"]),
        **search_info,
    })
    return {"filename": filename_for(day), "blob": blob, "summary": summary, "items": items}


# --------------------------------------------------------------------------- #
# Saving + email
# --------------------------------------------------------------------------- #

def save_output(filename: str, blob: bytes, job_id: str) -> None:
    """Settings > Saved files only. Copying the file to Lalita's CORP folder is done by hand
    (local folders won't exist once the app moves to Azure)."""
    from services import job_results
    job_results.save(job_id, "xlsx", FEATURE, filename, blob)


def _addresses(var: str) -> list[str]:
    return [a.strip() for a in re.split(r"[,;\s]+", os.getenv(var, "")) if "@" in a]


def _email_details() -> bool:
    return os.getenv("CORP_REVIEW_EMAIL_DETAILS", "1").strip().lower() not in ("0", "false", "no", "off")


def _esc(v) -> str:
    import html
    return html.escape(str(v if v is not None else ""))


def send_email(result: dict) -> None:
    """Email the workbook (as datateamautomations@fordmed.com, services/graph_mail.py) to
    CORP_REVIEW_EMAIL_TO. While testing that is Dina + Ryan; later Lalita, with
    CORP_REVIEW_EMAIL_DETAILS=0 so she only gets the greeting + file."""
    from services import graph_mail
    to = _addresses("CORP_REVIEW_EMAIL_TO")
    if not to:
        return
    s = result["summary"]
    day = dt.date.fromisoformat(s["date"])
    subject = f"{FEATURE} {day.strftime('%m.%d.%Y')}"
    parts = ["<p>Hi, Lalita!<br>Sending you weekly corporate sku review</p>"]
    if s.get("empty"):
        subject += " - no items"
        parts = [f"<p>No items in '{_esc(_group_title())}' with Disposition = {_esc(_disposition())} "
                 f"on the Monday board today. No file made.</p>"]
    elif _email_details():
        parts.append("<hr><p style='color:#666'><b>Run details (for checking, remove before forwarding)</b><br>"
                     f"{s['items']} item(s). ASIN found: {s.get('asins_found', 0)} "
                     f"(FBA sku {s.get('from_fba', 0)}, Pair Library {s.get('from_pair_library', 0)}, "
                     f"Amazon search {s.get('from_search', 0)}). To check: {s.get('to_check', 0)} candidate "
                     f"ASIN(s) on the 'Check ASINs' sheet, {s.get('pack_unsure', 0)} amz pack(s) in yellow.</p>")
        rows = "".join(f"<tr><td>{_esc(it['item'])}</td><td>{_esc(it['sku'])}</td>"
                       f"<td>{_esc(it['units'])}</td><td>{_esc(it['unit_price'])}</td></tr>"
                       for it in result.get("items") or [])
        parts.append("<table border='1' cellpadding='4' style='border-collapse:collapse;color:#666'>"
                     "<tr><th>Item</th><th>Our sku</th><th>Units</th><th>Unit Price</th></tr>"
                     f"{rows}</table>")
        errs = [f"{k}: {_esc(s[k])}" for k in ("pair_library_error", "keepa_error", "eligibility_error", "error")
                if s.get(k)]
        if errs:
            parts.append("<p style='color:#b00'>" + "<br>".join(errs) + "</p>")
    graph_mail.send_mail(
        to=to, cc=_addresses("CORP_REVIEW_EMAIL_CC") or None, subject=subject, body_html="".join(parts),
        attachments=[(result["filename"], result["blob"])] if result.get("blob") else None)


# --------------------------------------------------------------------------- #
# Run log + scheduler
# --------------------------------------------------------------------------- #

def init_schema() -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS corp_sku_review_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date TEXT NOT NULL,
                trigger TEXT,
                status TEXT,
                phase TEXT,
                started_at TEXT,
                finished_at TEXT,
                filename TEXT,
                saved_path TEXT,
                job_id TEXT,
                summary_json TEXT,
                error TEXT
            )""")
        conn.commit()


def _log_start(run_date: str, trigger: str) -> int:
    with database._LOCK, database._connect() as conn:
        cur = conn.execute(
            "INSERT INTO corp_sku_review_runs (run_date, trigger, status, phase, started_at) VALUES (?,?,?,?,?)",
            (run_date, trigger, "running", "starting", dt.datetime.now(_TZ).isoformat(timespec="seconds")))
        conn.commit()
        return int(cur.lastrowid)


def _log_update(run_id: int, **fields) -> None:
    if not fields:
        return
    keys = ", ".join(f"{k}=?" for k in fields)
    with database._LOCK, database._connect() as conn:
        conn.execute(f"UPDATE corp_sku_review_runs SET {keys} WHERE id=?", (*fields.values(), run_id))
        conn.commit()


def recent_runs(limit: int = 10) -> list[dict]:
    with database._connect() as conn:
        cur = conn.execute(
            "SELECT id, run_date, trigger, status, phase, started_at, finished_at, filename, saved_path, "
            "job_id, summary_json, error FROM corp_sku_review_runs ORDER BY id DESC LIMIT ?", (limit,))
        cols = [d[0] for d in cur.description]
        out = []
        for r in cur.fetchall():
            d = dict(zip(cols, r))
            try:
                d["summary"] = json.loads(d.pop("summary_json") or "null")
            except ValueError:
                d["summary"] = None
            out.append(d)
        return out


def _done_for(day: dt.date) -> bool:
    with database._connect() as conn:
        r = conn.execute("SELECT 1 FROM corp_sku_review_runs WHERE run_date=? AND trigger='schedule' "
                         "AND status='done' LIMIT 1", (day.isoformat(),)).fetchone()
    return bool(r)


_run_lock = threading.Lock()
_running = threading.Event()
_current: dict = {}


def run_once(trigger: str = "manual", send: bool = True) -> dict:
    """Run the whole review now (one at a time). Returns the run-log row."""
    if not _run_lock.acquire(blocking=False):
        raise RuntimeError("A CORP SKU Review is already running.")
    day = dt.datetime.now(_TZ).date()
    run_id = _log_start(day.isoformat(), trigger)
    _running.set()
    _current.clear()
    _current.update({"run_id": run_id, "started_at": time.time(), "phase": "starting"})

    def progress(msg):
        _current["phase"] = msg
        _log_update(run_id, phase=msg)

    try:
        result = run_review(day, progress=progress)
        job_id = f"corp-sku-review-{run_id}"
        if result["blob"]:
            save_output(result["filename"], result["blob"], job_id)
        s = dict(result["summary"])
        if send:
            progress("sending the email")
            try:
                send_email(result)
                s["emailed_to"] = _addresses("CORP_REVIEW_EMAIL_TO")
            except Exception as exc:  # noqa: BLE001 -- the file is saved; a failed email is only reported
                log.exception("[corp_sku_review] email failed")
                s["email_error"] = str(exc)[:200]
        _log_update(run_id, status="done", phase="done", filename=result["filename"], saved_path=None,
                    job_id=job_id if result["blob"] else None, summary_json=json.dumps(s, default=str),
                    finished_at=dt.datetime.now(_TZ).isoformat(timespec="seconds"))
    except Exception as exc:
        log.exception("[corp_sku_review] run failed")
        _log_update(run_id, status="error", phase="failed", error=str(exc)[:500],
                    finished_at=dt.datetime.now(_TZ).isoformat(timespec="seconds"))
        raise
    finally:
        _running.clear()
        _run_lock.release()
    return recent_runs(1)[0]


def next_run_time(now: dt.datetime | None = None) -> dt.datetime:
    now = now or dt.datetime.now(_TZ)
    target = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
    target += dt.timedelta(days=(RUN_WEEKDAY - now.weekday()) % 7)
    if target <= now:
        # Catch-up: it's Monday between 08:00 and noon and today's run hasn't happened yet.
        if (now.weekday() == RUN_WEEKDAY and now.hour < CATCH_UP_UNTIL_HOUR
                and not _done_for(now.date())):
            return now
        target += dt.timedelta(days=7)
    return target


_stop = threading.Event()
_thread: threading.Thread | None = None
_last_cycle: dict = {}


def _loop() -> None:
    while not _stop.is_set():
        target = next_run_time()
        log.info("[corp_sku_review] next scheduled run: %s", target.isoformat())
        while not _stop.is_set():
            remaining = (target - dt.datetime.now(_TZ)).total_seconds()
            if remaining <= 0:
                break
            if _stop.wait(min(remaining, 300)):
                return
        for attempt in range(_RETRY_MAX + 1):
            if _stop.is_set():
                return
            try:
                row = run_once("schedule")
                _last_cycle.update({"at": row.get("finished_at"), "ok": True, "error": None})
                break
            except Exception as exc:  # noqa: BLE001
                _last_cycle.update({"at": dt.datetime.now(_TZ).isoformat(timespec="seconds"),
                                    "ok": False, "error": str(exc)[:300]})
                if attempt == _RETRY_MAX or _stop.wait(_RETRY_EVERY_S):
                    break
        _stop.wait(120)


def start_scheduler() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    init_schema()
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="corp-sku-review", daemon=True)
    _thread.start()
    log.info("[corp_sku_review] weekly scheduler started (Mondays %02d:00 America/New_York)", RUN_HOUR)


def stop_scheduler() -> None:
    _stop.set()


def scheduler_status() -> dict:
    try:
        last = recent_runs(1)
    except Exception:  # noqa: BLE001 -- table not created yet
        last = []
    lr = last[0] if last else None
    if _running.is_set():
        summary = f"running: {_current.get('phase') or ''}"
    elif lr:
        s = lr.get("summary") or {}
        summary = (f"Last ({lr['trigger']}, {str(lr.get('finished_at') or lr.get('started_at'))[:16]}): "
                   + (f"error - {lr.get('error')}" if lr["status"] == "error" else
                      "no items" if s.get("empty") else
                      f"{s.get('items', 0)} items, {s.get('asins_found', 0)} ASINs, {s.get('to_check', 0)} to check"))
    else:
        summary = "no runs yet"
    for key, label in (("error", "Amazon search failed"), ("pair_library_error", "Pair Library failed"),
                       ("keepa_error", "Keepa failed"), ("eligibility_error", "Approved/storage failed"),
                       ("email_error", "email failed")):
        if lr and (lr.get("summary") or {}).get(key):
            summary += f" | {label}: {lr['summary'][key]}"
    if not _monday_token():
        summary += " | MONDAY_API_TOKEN not set (Monday board can't be read; the Azure mirror does not sync it)"
    if not _addresses("CORP_REVIEW_EMAIL_TO"):
        summary += " | CORP_REVIEW_EMAIL_TO not set (no email; file only in Saved files)"
    return {
        "summary": summary,
        "run_now_url": "/api/corp-sku-review/run",
        "running_now": _running.is_set(),
        "scheduler_alive": bool(_thread and _thread.is_alive()),
        "next_run": next_run_time().isoformat() if _thread else None,
        "timezone": "America/New_York",
        "phase": _current.get("phase") if _running.is_set() else None,
        "run_started_at": _current.get("started_at") if _running.is_set() else None,
        "last_corp_run": lr,
        "last_cycle": dict(_last_cycle) or None,
        "email_to": _addresses("CORP_REVIEW_EMAIL_TO"),
        "monday_source": "api" if _monday_token() else "azure mirror",
    }
