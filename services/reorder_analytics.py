"""
Reorder Analytics (Toolbox) -- what to buy again, how much and how soon, for one
SKU prefix ("MKS") or one or more brands. See docs/features/reorder_analytics.md.

One row per MAIN SKU, because that is what a purchase order buys. Everything is in
main-SKU units: a 6-pack sold or sitting at FBA counts as 6. Our own Azure data only,
so a run costs no Keepa tokens and no AI.

    daily sales   = 30d rate, 90d rate, or the average of the two
    usable stock  = OR33 available + FBA (sellable + reserved + inbound) + on order
    days of cover = usable stock / daily sales
    suggested     = daily sales x (lead time + days to hold) - usable stock, up to full cases
"""
from __future__ import annotations

import datetime as dt
import io
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from services.vendor_offers_template_export import _azure_rows, _chunks, _inlist, _last_po_by_sku

log = logging.getLogger(__name__)

DEFAULT_LEAD_DAYS = 14     # both defaults = what the purchasing team's own sheet uses
DEFAULT_HOLD_DAYS = 45     # (analytics.OR33InventoryPurchaseEngine ExcelSheets.*)
OVERSTOCK_DAYS = 180
OLD_PO_DAYS = 60
US_MARKETPLACE = "ATVPDKIKX0DER"

ORDER_NOW, ORDER_SOON, OK = "Order now", "Order soon", "OK"
LOSING, OVERSTOCKED, NO_SALES = "Losing money", "Overstocked", "No recent sales"
STATUSES = (ORDER_NOW, ORDER_SOON, LOSING, OK, OVERSTOCKED, NO_SALES)

_PREFIX_RE = re.compile(r"^[A-Z0-9&]{2,10}$")
_SUFFIX_RE = re.compile(r"(-FB[AM]\w*|-WMM\w*|-WFS\w*|_QY[\d.]+)+$", re.I)
_QY_RE = re.compile(r"_QY([\d.]+)", re.I)
_BASE = "FROM analytics.sku_data_extended_view WHERE CompanyName IN ('Ford Medical, LLC','Turba')"


def _n(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _query(sql: str) -> list[dict]:
    """Unlike the exports' best-effort lookups this raises: a report with silently
    missing stock or sales would suggest buying the wrong quantity."""
    rows, cols = _azure_rows(sql)
    return [dict(zip(cols, r)) for r in rows]


def parse_scope(mode: str, value: str) -> tuple[str, list[str]]:
    if mode == "prefix":
        p = (value or "").strip().upper()
        if not _PREFIX_RE.match(p):
            raise ValueError("Enter a SKU prefix of 2 to 10 letters or numbers, for example MKS.")
        return mode, [p]
    if mode == "brand":
        brands = list(dict.fromkeys(b.strip() for b in (value or "").split(";") if b.strip()))
        if not brands:
            raise ValueError("Enter a brand.")
        return mode, brands[:20]
    raise ValueError("Choose a prefix or a brand.")


# ── pure calculation (unit-tested) ───────────────────────────────────────────

def resolve(sku: str, kits: dict, shadow_of: dict, mains: set, _depth: int = 0) -> list[tuple[str, float]]:
    """[(main SKU, units per one `sku`)]. Kit contents first (they carry the real
    quantity), then the shadow's parent, then the SKU's own name."""
    s = (sku or "").strip().upper()
    if s in mains:
        return [(s, 1.0)]
    if not s or _depth > 4:
        return []
    if s in kits:
        return [(m, q * qty) for child, qty in kits[s]
                for m, q in resolve(child, kits, shadow_of, mains, _depth + 1)]
    parent = shadow_of.get(s)
    if parent and parent != s:
        found = resolve(parent, kits, shadow_of, mains, _depth + 1)
        if found:
            return found
    base = _SUFFIX_RE.sub("", s)
    if base != s and base in mains:
        m = _QY_RE.search(s)
        return [(base, float(m.group(1)) if m else 1.0)]
    return []


def plan(*, d30: float, d90: float, profit90: float, stock: float, case: int,
         lead: int, hold: int, basis: str = "avg") -> dict:
    r30, r90 = max(d30, 0) / 30, max(d90, 0) / 90
    rate = {"30": r30, "90": r90}.get(basis, (r30 + r90) / 2)
    if rate <= 0:
        return {"rate": 0.0, "cover": None, "units": 0, "cases": 0, "status": NO_SALES}
    stock = max(stock, 0)
    cover = stock / rate
    if profit90 < 0:
        return {"rate": rate, "cover": cover, "units": 0, "cases": 0, "status": LOSING}
    # round() first: 59 days x a rate that divides evenly must not become one extra case
    need = round(rate * (lead + hold) - stock, 6)
    cases = math.ceil(need / case) if need > 0 else 0
    if cover < lead:
        status = ORDER_NOW
    elif cases:
        status = ORDER_SOON
    else:
        status = OVERSTOCKED if cover > OVERSTOCK_DAYS else OK
    return {"rate": rate, "cover": cover, "units": cases * case, "cases": cases, "status": status}


# ── data ─────────────────────────────────────────────────────────────────────

def _family(mode: str, values: list[str]) -> list[dict]:
    """Every active SKU in scope, incl. shadows and kits."""
    if mode == "prefix":
        where = f"ProductID LIKE '{values[0]}%'"        # validated: letters, digits, & only
    else:
        where = f"LTRIM(RTRIM(BrandName)) IN ({_inlist(values)})"
    return _query(
        "SELECT LTRIM(RTRIM(ProductID)) sku, LTRIM(RTRIM(ShadowOf)) parent, CompanyName company, "
        "ProductName name, BrandName brand, UPC upc, ManufacturerSKU mpn, QtyPerCase qpc, OnOrder on_order, "
        "InventoryPhysicalQty physical, AggregateQty available, LastCost last_cost, "
        f"LastVendorNamePurchasedFrom vendor, Purchaser purchaser {_BASE} AND Status='Active' AND {where}")


def _kits(skus: list[str]) -> dict:
    out: dict = {}
    for chunk in _chunks(skus):
        for r in _query("SELECT LTRIM(RTRIM(ProductId)) kit, LTRIM(RTRIM(ChildProductId)) part, Qty qty "
                        f"FROM sellercloud.bvc_Product_Bundle WHERE ProductId IN ({_inlist(chunk)})"):
            if r["part"] and _n(r["qty"]) > 0:
                out.setdefault(r["kit"].upper(), []).append((r["part"].upper(), _n(r["qty"])))
    return out


def _sales(mains: list[str]) -> dict:
    """{main: units and profit, 30 / 90 days through yesterday}, all channels."""
    out: dict = {}
    for chunk in _chunks(mains):
        for r in _query(
                "SELECT UPPER(LTRIM(RTRIM([Main SKU]))) m, "
                "SUM(CASE WHEN OrderDate >= DATEADD(day,-30,CAST(GETDATE() AS date)) THEN MainSkuQtySold ELSE 0 END) d30, "
                "SUM(CASE WHEN OrderDate >= DATEADD(day,-30,CAST(GETDATE() AS date)) AND Channel='FBA' THEN MainSkuQtySold ELSE 0 END) fba30, "
                "SUM(MainSkuQtySold) d90, SUM(Profit) profit90 "
                "FROM analytics.pbpd_light_view_byorderdate "
                "WHERE OrderDate >= DATEADD(day,-90,CAST(GETDATE() AS date)) AND OrderDate < CAST(GETDATE() AS date) "
                f"AND [Main SKU] IN ({_inlist(chunk)}) GROUP BY UPPER(LTRIM(RTRIM([Main SKU])))"):
            out[r["m"]] = r
    return out


def _fba(skus: list[str]) -> tuple[list[dict], str | None]:
    """FBA stock per seller SKU from each store's latest daily snapshot (US only)."""
    t = "amazon.amazon_fulfilled_by_amazon_manage_inventory"
    snaps = {r["store_name"]: str(r["d"])[:10] for r in _query(
        f"SELECT store_name, MAX(dte) d FROM {t} WHERE dte >= DATEADD(day,-14,CAST(GETDATE() AS date)) GROUP BY store_name")}
    if not snaps:
        raise RuntimeError("No FBA inventory snapshot from the last 14 days, so stock can't be counted.")
    latest = " OR ".join(f"(store_name = {_inlist([s])} AND dte = '{d}')" for s, d in snaps.items())
    out: list[dict] = []
    for chunk in _chunks(skus):
        out += _query(
            "SELECT UPPER(LTRIM(RTRIM(seller_sku))) sku, "
            "SUM(ISNULL(fulfilled_by_amazon_total_quantity,0) - ISNULL(fulfilled_by_amazon_unsellable_quantity,0)) usable, "
            "SUM(ISNULL(fulfilled_by_amazon_inbound_working_quantity,0) + ISNULL(fulfilled_by_amazon_inbound_shipped_quantity,0) "
            "+ ISNULL(fulfilled_by_amazon_inbound_receiving_quantity,0)) inbound "
            f"FROM {t} WHERE ({latest}) AND marketplace_id = '{US_MARKETPLACE}' "
            f"AND seller_sku IN ({_inlist(chunk)}) GROUP BY UPPER(LTRIM(RTRIM(seller_sku)))")
    return out, min(snaps.values())


def _oldest_open_po(skus: list[str]) -> dict:
    """{SKU: date of its oldest PO still waiting for units} -- an old one may never
    arrive, yet its units count as "On order"."""
    out: dict = {}
    for chunk in _chunks(skus):
        for r in _query(
                "SELECT UPPER(LTRIM(RTRIM(ProductID))) s, MIN(COALESCE([Split POdate], PODate)) d "
                f"FROM analytics.purchases_view WHERE ProductID IN ({_inlist(chunk)}) "
                "AND POsStatus NOT IN ('Cancelled','Completed') AND ReceivingStatus <> 'Fully Received' "
                "AND QuantityOrdered > ISNULL(QuantityReceived,0) GROUP BY UPPER(LTRIM(RTRIM(ProductID)))"):
            out[r["s"]] = str(r["d"])[:10] if r["d"] else None
    return out


def build_rows(mode: str, values: list[str], lead: int, hold: int, basis: str) -> tuple[list[dict], dict]:
    fam = _family(mode, values)
    if not fam:
        what = f"SKUs starting with {values[0]}" if mode == "prefix" else f"SKUs for {', '.join(values)}"
        raise ValueError(f"No active {what} in SellerCloud.")
    skus = sorted({r["sku"].upper() for r in fam})
    kits = _kits(skus)
    shadow_of = {r["sku"].upper(): r["parent"].upper() for r in fam if r["parent"]}
    main_rows: dict = {}
    for r in sorted(fam, key=lambda r: r["company"] != "Ford Medical, LLC"):
        s = r["sku"].upper()
        if s not in shadow_of and s not in kits and not _SUFFIX_RE.search(s):
            main_rows.setdefault(s, r)
    if not main_rows:
        raise ValueError("Only shadows or kits were found, no main SKU to reorder.")
    mains = sorted(main_rows)
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_sales, f_fba = ex.submit(_sales, mains), ex.submit(_fba, skus)
        f_po = ex.submit(_last_po_by_sku, [main_rows[m]["sku"] for m in mains])
        f_open = ex.submit(_oldest_open_po, [main_rows[m]["sku"] for m in mains])
        sales, (fba, snapshot), po = f_sales.result(), f_fba.result(), f_po.result()
        open_po = f_open.result()

    stock: dict = {}
    unmatched = []
    for r in fba:
        parts = resolve(r["sku"], kits, shadow_of, set(main_rows))
        if not parts and _n(r["usable"]):
            unmatched.append(r["sku"])
        for m, q in parts:
            e = stock.setdefault(m, [0.0, 0.0])
            e[0] += _n(r["usable"]) * q
            e[1] += _n(r["inbound"]) * q

    rows = []
    for m in mains:
        r, s = main_rows[m], sales.get(m, {})
        usable, inbound = stock.get(m, (0.0, 0.0))
        available, on_order = max(_n(r["available"]), 0), max(_n(r["on_order"]), 0)
        case = int(_n(r["qpc"])) if _n(r["qpc"]) >= 1 else 1
        d30, d90, profit90 = _n(s.get("d30")), _n(s.get("d90")), _n(s.get("profit90"))
        total = available + usable + on_order
        if not (d90 or total):
            continue                       # nothing sold, nothing held: not a reorder question
        cost, vendor = po.get(r["sku"]) or (None, None)
        cost = cost or (_n(r["last_cost"]) or None)
        p = plan(d30=d30, d90=d90, profit90=profit90, stock=total, case=case, lead=lead, hold=hold, basis=basis)
        rows.append({
            "status": p["status"], "sku": r["sku"], "name": r["name"], "brand": r["brand"], "upc": r["upc"],
            "mpn": r["mpn"], "d30": d30, "fba30": _n(s.get("fba30")), "d90": d90, "rate": p["rate"],
            "physical": _n(r["physical"]), "available": available, "fba": usable, "inbound": inbound,
            "on_order": on_order, "open_po": open_po.get(m) if on_order else None, "stock": total, "cover": p["cover"], "case": case,
            "cases": p["cases"], "units": p["units"], "cost": cost,
            "order_cost": round(p["units"] * cost, 2) if cost else None,
            "vendor": vendor or r["vendor"], "purchaser": r["purchaser"], "profit90": profit90,
        })
    rows.sort(key=lambda x: (STATUSES.index(x["status"]), -(x["order_cost"] or 0), -x["d90"], x["sku"]))
    return rows, {"fba_snapshot": snapshot, "unmatched": sorted(unmatched)}


# ── workbook ─────────────────────────────────────────────────────────────────

_COLS = [   # header, key, number format, width
    ("Status", "status", None, 16), ("SKU", "sku", None, 20), ("Product", "name", None, 48),
    ("Brand", "brand", None, 18), ("UPC", "upc", None, 16), ("Item ID", "mpn", None, 16),
    ("30d sales (units)", "d30", "#,##0", 11), ("of which FBA", "fba30", "#,##0", 11),
    ("90d sales (units)", "d90", "#,##0", 11), ("Daily sales", "rate", "#,##0.0", 10),
    ("OR33 physical", "physical", "#,##0", 11), ("OR33 available", "available", "#,##0", 11),
    ("FBA usable", "fba", "#,##0", 11), ("of which inbound", "inbound", "#,##0", 11),
    ("On order", "on_order", "#,##0", 11), ("Oldest open PO", "open_po", "yyyy-mm-dd", 12), ("Total stock", "stock", "#,##0", 11),
    ("Days of cover", "cover", "#,##0", 10), ("Runs out", "runs_out", "yyyy-mm-dd", 12),
    ("Qty/case", "case", "#,##0", 9), ("Suggested cases", "cases", "#,##0", 11),
    ("Suggested units", "units", "#,##0", 11), ("Unit cost", "cost", '"$"#,##0.00##', 10),
    ("Order cost", "order_cost", '"$"#,##0.00', 13), ("Vendor", "vendor", None, 26),
    ("Purchaser", "purchaser", None, 16), ("90d profit", "profit90", '"$"#,##0.00;[Red]-"$"#,##0.00', 13),
]
_FILL = {ORDER_NOW: "FFC7CE", ORDER_SOON: "FFEB9C", LOSING: "F4B084", OK: "C6EFCE",
         OVERSTOCKED: "BDD7EE", NO_SALES: "E7E6E6"}


def to_xlsx(rows: list[dict], info: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Reorder"
    col = {k: get_column_letter(i) for i, (_h, k, _f, _w) in enumerate(_COLS, 1)}
    for i, (h, _k, _f, w) in enumerate(_COLS, 1):
        c = ws.cell(1, i, h)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3864")
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 32
    today = dt.date.today()
    for r, d in enumerate(rows, 2):
        cover = d["cover"]
        vals = {**d, "runs_out": today + dt.timedelta(days=int(cover)) if cover is not None and cover < 3650 else None}
        if d["open_po"]:
            vals["open_po"] = dt.date.fromisoformat(d["open_po"])
        # formulas, so changing the cases by hand updates units and cost
        vals["units"] = f"={col['cases']}{r}*{col['case']}{r}"
        vals["order_cost"] = f"={col['units']}{r}*{col['cost']}{r}" if d["cost"] else None
        for i, (_h, k, f, _w) in enumerate(_COLS, 1):
            v = vals.get(k)
            if isinstance(v, str) and v[:1] in "=+-@" and k not in ("units", "order_cost"):
                v = "'" + v                # vendor text must never run as a formula
            c = ws.cell(r, i, v)
            if f:
                c.number_format = f
        ws.cell(r, 1).fill = PatternFill("solid", fgColor=_FILL[d["status"]])
        if d["open_po"] and (today - vals["open_po"]).days > OLD_PO_DAYS:
            ws[f"{col['open_po']}{r}"].fill = PatternFill("solid", fgColor="FFFF00")
        for k in ("cases", "units", "order_cost"):
            ws[f"{col[k]}{r}"].font = Font(bold=True)
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_COLS))}{max(len(rows) + 1, 1)}"

    n = wb.create_sheet("How it works")
    n.column_dimensions["A"].width, n.column_dimensions["B"].width = 26, 105
    for a, b in [
        ("Scope", info["label"]), ("Run", dt.datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Lead time", f"{info['lead']} days"), ("Stock to hold", f"{info['hold']} days"),
        ("Daily sales based on", {"30": "last 30 days", "90": "last 90 days"}.get(info["basis"], "average of the 30-day and 90-day rates")),
        ("FBA stock as of", info.get("fba_snapshot") or ""), ("", ""),
        ("Units", "Everything is in single main-SKU units: a 6-pack sold or in FBA counts as 6."),
        ("Sales", "All channels (FBA, FBM, Walmart, corporate...), by order date, through yesterday. A one-off bulk order raises the rate."),
        ("Total stock", "OR33 available + FBA usable + on order. FBA usable = everything Amazon holds or is receiving, except unsellable units."),
        ("Oldest open PO", f"Yellow when older than {OLD_PO_DAYS} days: check it is still coming, because its units count as on order."),
        ("Suggested", "Daily sales x (lead time + stock to hold) - total stock, rounded up to full cases."),
        (ORDER_NOW, "Total stock runs out before a new order would arrive."),
        (ORDER_SOON, "Covers the lead time, but not the stock you want to hold."),
        (LOSING, "Lost money over the last 90 days, so no order is suggested. Check price and cost first."),
        (OVERSTOCKED, f"More than {OVERSTOCK_DAYS} days of stock."), (NO_SALES, "In stock or on order, but nothing sold in the period."),
        ("Watch out for", "Items that were out of stock sold less than they could have, so their real need may be higher."),
        ("Not matched", ", ".join(info.get("unmatched") or []) or "None: every FBA SKU was matched to a main SKU."),
    ]:
        n.append([a, b])
        n.cell(n.max_row, 1).font = Font(bold=True)
        n.cell(n.max_row, 2).alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def run(mode: str, value: str, lead: int = DEFAULT_LEAD_DAYS, hold: int = DEFAULT_HOLD_DAYS,
        basis: str = "avg") -> dict:
    mode, values = parse_scope(mode, value)
    if not (0 <= lead <= 365 and 1 <= hold <= 365):
        raise ValueError("Lead time must be 0 to 365 days, and stock to hold 1 to 365 days.")
    if basis not in ("avg", "30", "90"):
        raise ValueError("Unknown sales period.")
    rows, meta = build_rows(mode, values, lead, hold, basis)
    label = f"Prefix {values[0]}" if mode == "prefix" else ", ".join(values)
    blob = to_xlsx(rows, {**meta, "label": label, "lead": lead, "hold": hold, "basis": basis})
    name = re.sub(r"[^A-Za-z0-9 &_-]", "", values[0] if len(values) == 1 else f"{values[0]} +{len(values) - 1}").strip() or "SKUs"
    return {
        "blob": blob, "filename": f"Reorder {name} {dt.date.today().isoformat()}.xlsx", "label": label,
        "fba_snapshot": meta["fba_snapshot"], "unmatched": meta["unmatched"], "sku_count": len(rows),
        "counts": {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES},
        "order_cost": round(sum(r["order_cost"] or 0 for r in rows), 2),
        "no_cost": sum(1 for r in rows if r["units"] and not r["cost"]),
        "rows": [r for r in rows if r["units"]][:100],
        "to_order": sum(1 for r in rows if r["units"]),
    }
