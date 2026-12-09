"""
Compare manually-found pairs (an answer sheet) with an offer and/or a tool export — any offer.

It replaces check_export_against_asins.py (which was written around the Biofreeze sheet):
the columns and the sheet are found automatically, so any vendor's answer sheet works.

    # before a run: which offer items have a manual answer, and do the files belong together?
    python scripts/check_answers.py <answer sheet .xlsx> --offer <offer .xlsx>

    # after a run: where did every manual pair land in the tool's export?
    python scripts/check_answers.py <answer sheet .xlsx> --export <tool export .xlsx>

    # both at once, plus a per-pair CSV:
    python scripts/check_answers.py answers.xlsx --offer offer.xlsx --export export.xlsx --csv report.csv
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter
from pathlib import Path

EXPORT_SHEETS = ("Approved", "Review", "Not Approved")


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or "")).lstrip("0")


def norm(h) -> str:
    return re.sub(r"\s+", " ", str(h or "")).strip().lower()


# --------------------------------------------------------------------------- #
# Finding the header row and the columns in ANY sheet
# --------------------------------------------------------------------------- #

_ASIN = re.compile(r"^asin\b")
_UPC = ("upc", "ean", "gtin")
_ITEM = ("cencora item id", "item id", "item #", "item#", "abc 8-digit", "abc\n8-digit",
         "8-digit", "product number", "reorder", "mpn", "sku")
_TITLE = ("vendor title", "item description", "description", "title")
_PACK = ("amz pack", "pack")
_STATUS = ("approved", "status", "decision")


def _find(headers: list[str], names, exact=False):
    low = [norm(h) for h in headers]
    for want in names:
        for i, h in enumerate(low):
            if (h == want) if exact else (want in h):
                return i
    return None


def load_table(path: Path, want_asin: bool, sheet: str | None = None):
    """(sheet name, header row list, data rows). The sheet and header row are found by content:
    the first row in the first 10 that carries an ASIN column (or UPC+description for an offer)."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    sheets = [wb[sheet]] if sheet else wb.worksheets
    for ws in sheets:
        rows = []
        for r in ws.iter_rows(values_only=True):
            rows.append(r)
            if len(rows) >= 2000:
                break
        for i, r in enumerate(rows[:10]):
            headers = [str(h or "").strip() for h in r]
            if want_asin:
                hit = any(_ASIN.match(norm(h)) for h in headers)
            else:
                hit = _find(headers, _UPC) is not None and _find(headers, _TITLE) is not None
            if hit:
                data = [x for x in rows[i + 1:] if any(c not in (None, "") for c in x)]
                return ws.title, headers, data
    sys.exit(f"Could not find a {'sheet with an ASIN column' if want_asin else 'sheet with UPC + description columns'} "
             f"in {path.name}. Sheets: {', '.join(wb.sheetnames)}")


def read_answers(path: Path, sheet: str | None):
    name, h, rows = load_table(path, want_asin=True, sheet=sheet)
    ia = _find(h, ("asin",), exact=True)
    if ia is None:
        ia = next(i for i, x in enumerate(h) if _ASIN.match(norm(x)))
    iu, ii = _find(h, _UPC), _find(h, _ITEM)
    it, ip, ist = _find(h, _TITLE), _find(h, _PACK, exact=True), _find(h, _STATUS)
    if iu is None and ii is None:
        sys.exit(f"{path.name}: found the ASIN column but neither a UPC/EAN nor an item-id column.")
    answers = {}
    for r in rows:
        asin = str(r[ia] or "").strip() if ia < len(r) else ""
        if not re.fullmatch(r"B[0-9A-Z]{9}", asin):
            continue
        upc = digits(r[iu]) if iu is not None and iu < len(r) else ""
        item = digits(r[ii]) if ii is not None and ii < len(r) else ""
        answers[(upc, item, asin)] = {
            "upc": upc, "item": item, "asin": asin,
            "title": str(r[it] or "").strip() if it is not None and it < len(r) else "",
            "pack": r[ip] if ip is not None and ip < len(r) else "",
            "status": str(r[ist] or "").strip() if ist is not None and ist < len(r) else "",
        }
    if not answers:
        sys.exit(f"No ASIN rows found on sheet {name!r} of {path.name}.")
    print(f"Answer sheet: {len(answers)} manual pairs on sheet {name!r} "
          f"({sum(1 for a in answers.values() if a['upc'])} with a UPC, "
          f"{sum(1 for a in answers.values() if a['item'])} with an item id)")
    st = Counter(a["status"] for a in answers.values() if a["status"])
    if st:
        print("  statuses: " + ", ".join(f"{k} {v}" for k, v in st.most_common()))
    return list(answers.values())


# --------------------------------------------------------------------------- #
# Answers vs the OFFER: do these two files belong together, and what is covered?
# --------------------------------------------------------------------------- #

def against_offer(answers: list[dict], path: Path) -> None:
    name, h, rows = load_table(path, want_asin=False)
    iu, ii = _find(h, _UPC), _find(h, _ITEM)
    it = _find(h, _TITLE)
    offer_upcs, offer_items, titles = set(), set(), {}
    n = 0
    for r in rows:
        upc = digits(r[iu]) if iu is not None and iu < len(r) else ""
        item = digits(r[ii]) if ii is not None and ii < len(r) else ""
        if not upc and not item:
            continue
        n += 1
        if upc:
            offer_upcs.add(upc)
        if item:
            offer_items.add(item)
        title = str(r[it] or "").strip() if it is not None and it < len(r) else ""
        for k in (upc, item):
            if k:
                titles[k] = title
    covered_keys = set()
    orphans = []
    for a in answers:
        if (a["upc"] and a["upc"] in offer_upcs) or (a["item"] and a["item"] in offer_items):
            covered_keys.add(a["upc"] or a["item"])
        else:
            orphans.append(a)
    answered_products = {a["upc"] or a["item"] for a in answers}
    print(f"\nOffer: {n} items on sheet {name!r} of {path.name}")
    print(f"  {len(covered_keys)} of {len(answered_products)} answered products are in the offer")
    if orphans:
        print(f"  {len(orphans)} answer rows do NOT match any offer item (wrong file, or ids spelled differently):")
        for a in orphans[:10]:
            print(f"    {a['upc'] or a['item'] or '?'} | {a['asin']} | {a['title'][:60]}")
        if len(orphans) > 10:
            print(f"    ... and {len(orphans) - 10} more")
    uncovered = (offer_upcs | offer_items) - {a['upc'] for a in answers} - {a['item'] for a in answers}
    # count offer ITEMS with no manual answer (an item carries up to two keys; count by row)
    no_answer = 0
    for r in rows:
        upc = digits(r[iu]) if iu is not None and iu < len(r) else ""
        item = digits(r[ii]) if ii is not None and ii < len(r) else ""
        if not upc and not item:
            continue
        if upc not in {a['upc'] for a in answers} and item not in {a['item'] for a in answers if a['item']}:
            no_answer += 1
    print(f"  {no_answer} offer items have no manual answer (nothing to compare for them)")


# --------------------------------------------------------------------------- #
# Answers vs the tool EXPORT: the goal metric
# --------------------------------------------------------------------------- #

def against_export(answers: list[dict], path: Path, csv_path: Path | None) -> None:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    tool = {}            # (source upc digits, source item digits, asin) rows seen, per sheet
    by_source = {}       # every source key seen anywhere in the export
    for sheet in EXPORT_SHEETS:
        if sheet not in wb.sheetnames:
            continue
        ws = wb[sheet]
        rows = [r for r in ws.iter_rows(values_only=True) if any(c not in (None, "") for c in r)]
        if not rows:
            continue
        h = [str(x or "").strip() for x in rows[0]]
        iu, ii = _find(h, ("source upc",)), _find(h, ("source item id",))
        ia, ic = _find(h, ("asin",), exact=True), _find(h, ("confidence",))
        ir = _find(h, ("why", "reason", "rule"))
        for r in rows[1:]:
            upc = digits(r[iu]) if iu is not None else ""
            item = digits(r[ii]) if ii is not None else ""
            asin = str(r[ia] or "").strip() if ia is not None else ""
            rec = {"sheet": sheet, "conf": r[ic] if ic is not None else "",
                   "reason": str(r[ir] or "")[:120] if ir is not None else ""}
            for k in {upc, item} - {""}:
                tool[(k, asin)] = rec
                by_source.setdefault(k, []).append((asin, sheet))
    if not tool:
        sys.exit(f"{path.name} has none of the export sheets ({', '.join(EXPORT_SHEETS)}) with rows.")

    count = Counter()
    lines = []
    for a in answers:
        keys = [k for k in (a["upc"], a["item"]) if k]
        rec = next((tool[(k, a["asin"])] for k in keys if (k, a["asin"]) in tool), None)
        if rec:
            result = rec["sheet"]
            detail = f"confidence {rec['conf']}" + (f" | {rec['reason']}" if rec["reason"] else "")
        elif any(k in by_source for k in keys):
            result = "ASIN not found"
            seen = next(by_source[k] for k in keys if k in by_source)
            detail = f"item searched; tool saw {len(seen)} other candidates"
        else:
            result = "item not in export"
            detail = "the vendor row is missing from the export (not in the run?)"
        count[result] += 1
        lines.append((a, result, detail))
        mark = {"Approved": "OK ", "Review": "REV", "Not Approved": "REJ",
                "ASIN not found": "MISS", "item not in export": "----"}.get(result, "?")
        print(f"  [{mark}] {a['upc'] or a['item']:>14} {a['asin']} | {result:<18} | {a['title'][:48]:<48} | {detail}")

    total = len(answers)
    good = count["Approved"] + count["Review"]
    print(f"\nRESULT: {count['Approved']} of {total} manual pairs Approved ({count['Approved'] / total:.0%}); "
          f"with Review: {good} ({good / total:.0%})")
    for k in ("Not Approved", "ASIN not found", "item not in export"):
        if count[k]:
            print(f"  {k}: {count[k]}")
    if csv_path:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Vendor UPC", "Item id", "ASIN", "Vendor title", "Pack", "Answer status", "Result", "Detail"])
            for a, result, detail in lines:
                w.writerow([a["upc"], a["item"], a["asin"], a["title"], a["pack"], a["status"], result, detail])
        print(f"Per-pair report: {csv_path}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("answers", type=Path, help="the answer sheet (.xlsx with manually found ASINs)")
    ap.add_argument("--answers-sheet", default=None, help="sheet name, when the automatic pick is wrong")
    ap.add_argument("--offer", type=Path, help="the offer (.xlsx): checks the two files belong together")
    ap.add_argument("--export", type=Path, help="the tool's export (.xlsx): where every manual pair landed")
    ap.add_argument("--csv", type=Path, help="with --export: write every pair and its result to this CSV")
    args = ap.parse_args()
    if not args.offer and not args.export:
        ap.error("give --offer, --export or both — alone the answer sheet has nothing to compare against")
    answers = read_answers(args.answers, args.answers_sheet)
    if args.offer:
        against_offer(answers, args.offer)
    if args.export:
        print()
        against_export(answers, args.export, args.csv)


if __name__ == "__main__":
    main()