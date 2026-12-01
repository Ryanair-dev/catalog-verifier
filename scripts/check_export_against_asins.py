"""
Check a tool export against a list of correct ASINs (e.g. the team's Biofreeze analytics sheet).

    python scripts/check_export_against_asins.py <tool export .xlsx> <correct ASINs .xlsx>
    python scripts/check_export_against_asins.py export.xlsx Biofreeze_Analytics_11_25_2026.xlsx --csv report.csv
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

SHEETS = ("Approved", "Review", "Not Approved")


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or "")).lstrip("0")


def read_sheet(path: Path, sheet: str | None):
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet] if sheet else wb.worksheets[0]
    rows = [r for r in ws.iter_rows(values_only=True) if any(c not in (None, "") for c in r)]
    return [str(h or "").strip() for h in rows[0]], rows[1:]


def col(headers: list[str], name: str, file: Path) -> int:
    for i, h in enumerate(headers):
        if h.lower() == name.lower():
            return i
    sys.exit(f'Column "{name}" not found in {file.name}. Columns: {", ".join(h for h in headers if h)}')


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export", type=Path, help="the tool's export (.xlsx with Approved / Review / Not Approved)")
    ap.add_argument("answers", type=Path, help="the list of correct ASINs (.xlsx)")
    ap.add_argument("--answers-sheet", default="Analytics", help='sheet with the correct ASINs (default "Analytics")')
    ap.add_argument("--answers-upc", default="UPC", help='vendor UPC column in the list (default "UPC")')
    ap.add_argument("--answers-asin", default="ASIN")
    ap.add_argument("--answers-title", default="Vendor Title")
    ap.add_argument("--answers-pack", default="amz pack", help="pack size column; leave empty if there is none")
    ap.add_argument("--csv", type=Path, help="also write every correct pair and its result to this CSV file")
    args = ap.parse_args()

    # --- the correct answers ---
    from openpyxl import load_workbook
    sheet = args.answers_sheet if args.answers_sheet in load_workbook(args.answers, read_only=True).sheetnames else None
    h, rows = read_sheet(args.answers, sheet)
    iu, ia = col(h, args.answers_upc, args.answers), col(h, args.answers_asin, args.answers)
    it = col(h, args.answers_title, args.answers) if args.answers_title in h else None
    ip = col(h, args.answers_pack, args.answers) if args.answers_pack and args.answers_pack in h else None
    answers = {}
    for r in rows:
        if r[ia]:
            answers[(digits(r[iu]), str(r[ia]).strip())] = {
                "title": r[it] if it is not None else "", "pack": r[ip] if ip is not None else ""}
    if not answers:
        sys.exit(f"No ASINs found in {args.answers.name}.")

    # --- the tool's export ---
    tool: dict[tuple[str, str], dict] = {}
    asin_rows: dict[str, set[str]] = defaultdict(set)
    approved_not_listed = []
    upcs_in_export = set()
    for name in SHEETS:
        try:
            eh, erows = read_sheet(args.export, name)
        except KeyError:
            continue
        eu, ea, et = col(eh, "Source UPC", args.export), col(eh, "ASIN", args.export), col(eh, "Amazon Title", args.export)
        es = eh.index("Source Title") if "Source Title" in eh else None
        ec = eh.index("Confidence") if "Confidence" in eh else None
        ex = eh.index("Scoring explanation") if "Scoring explanation" in eh else None
        for r in erows:
            upc, asin = digits(r[eu]), str(r[ea] or "").strip()
            if not asin:
                continue
            upcs_in_export.add(upc)
            asin_rows[asin].add(upc)
            tool[(upc, asin)] = {"sheet": name, "conf": r[ec] if ec is not None else "",
                                 "why": str(r[ex] or "") if ex is not None else "", "amazon": r[et]}
            if name == "Approved" and (upc, asin) not in answers:
                approved_not_listed.append((r[es] if es is not None else upc, asin, r[et]))

    # --- compare ---
    results = []
    for (upc, asin), info in answers.items():
        if (upc, asin) in tool:
            where = tool[(upc, asin)]["sheet"]
        elif asin in asin_rows:
            where = "found under another row"
        elif upc not in upcs_in_export:
            where = "vendor item not in export"
        else:
            where = "not found"
        results.append({"upc": upc, "asin": asin, "where": where, **info, **tool.get((upc, asin), {})})

    total = len(results)
    count = Counter(r["where"] for r in results)
    print(f"\nCorrect pairs in the list: {total}  ({len({r['upc'] for r in results})} vendor items)\n")
    order = ["Approved", "Review", "Not Approved", "found under another row", "not found", "vendor item not in export"]
    labels = {"Approved": "matched correctly (Approved)", "Review": "found, in Review",
              "Not Approved": "found, but rejected", "found under another row": "found under another vendor row",
              "not found": "never found by the search", "vendor item not in export": "vendor item not in this export"}
    for k in order:
        if count[k]:
            print(f"  {count[k]:4}  {count[k] / total:5.0%}   {labels[k]}")

    if ip is not None:
        print("\nBy pack size (1 = single item, 2+ = multipack):")
        packs = sorted({r["pack"] for r in results}, key=lambda p: (str(type(p)), p))
        for p in packs:
            rs = [r for r in results if r["pack"] == p]
            c = Counter(r["where"] for r in rs)
            print(f"  pack {str(p):>4}: {len(rs):3} pairs | approved {c['Approved']:3} | review {c['Review']:3} | "
                  f"rejected {c['Not Approved']:3} | other {len(rs) - c['Approved'] - c['Review'] - c['Not Approved']:3}")

    misses = [r for r in results if r["where"] != "Approved"]
    if misses:
        print(f"\nNot matched correctly ({len(misses)}):")
        for r in sorted(misses, key=lambda r: order.index(r["where"])):
            line = f"  [{r['where']}] {str(r['title'])[:48]:48} | {r['asin']} | pack {r['pack']}"
            if r.get("conf") not in (None, ""):
                line += f" | conf {r['conf']}"
            print(line)
            if r.get("why"):
                print(f"        why: {r['why'][:160]}")

    print(f"\nApproved by the tool but NOT in the list ({len(approved_not_listed)}): check by hand "
          f"(wrong approvals, or correct listings the list does not have)")
    for title, asin, amazon in approved_not_listed[:25]:
        print(f"  {str(title)[:48]:48} | {asin} | {str(amazon)[:60]}")
    if len(approved_not_listed) > 25:
        print(f"  ... and {len(approved_not_listed) - 25} more")

    print(f"\nRESULT: {count['Approved']} of {total} correct ASINs matched ({count['Approved'] / total:.0%}); "
          f"{count['Approved'] + count['Review']} of {total} approved or in Review "
          f"({(count['Approved'] + count['Review']) / total:.0%}).")

    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Vendor UPC", "Vendor title", "ASIN", "Pack", "Result", "Confidence", "Tool reason"])
            for r in results:
                w.writerow([r["upc"], r["title"], r["asin"], r["pack"], r["where"], r.get("conf", ""), r.get("why", "")])
        print(f"Details written to {args.csv}")


if __name__ == "__main__":
    main()