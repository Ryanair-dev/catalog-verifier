"""
Add one run's pairs to the eval set, labeled by an answer sheet (e.g. the team's Biofreeze analytics file).

    python scripts/add_run_to_eval_set.py data/run_163.json Biofreeze_Analytics_11_25_2026.xlsx --source biofreeze_live
    ... --dry-run           only print what would be added
    ... --skip ASIN,ASIN    pairs to leave out (uncertain labels)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AMAZON_ATTRS = ("summary_color", "summary_size", "scent", "flavor", "item_form", "style", "model_name",
                "unit_count", "unit_count_type", "number_of_items", "item_package_quantity", "pack_count",
                "variation_theme")

def digits(v) -> str:
    return re.sub(r"\D", "", str(v or "")).lstrip("0")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_json", type=Path, help="a run saved by scripts/dump_run.py")
    ap.add_argument("answers", type=Path, help="the answer sheet (.xlsx)")
    ap.add_argument("--source", required=True, help='label for these rows, e.g. "biofreeze_live"')
    ap.add_argument("--eval-set", type=Path, default=ROOT / "data" / "labeled" / "eval_set.json")
    ap.add_argument("--answers-sheet", default="Analytics")
    ap.add_argument("--answers-upc", default="UPC")
    ap.add_argument("--answers-asin", default="ASIN")
    ap.add_argument("--skip", default="", help="comma-separated ASINs to leave out (labels in doubt)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from openpyxl import load_workbook
    wb = load_workbook(args.answers, read_only=True, data_only=True)
    ws = wb[args.answers_sheet] if args.answers_sheet in wb.sheetnames else wb.worksheets[0]
    rows = [r for r in ws.iter_rows(values_only=True) if any(c not in (None, "") for c in r)]
    ix = {str(h or "").strip(): i for i, h in enumerate(rows[0])}
    good = {(digits(r[ix[args.answers_upc]]), str(r[ix[args.answers_asin]]).strip())
            for r in rows[1:] if r[ix[args.answers_asin]]}
    covered_upcs = {u for u, _ in good}
    skip = {a.strip() for a in args.skip.split(",") if a.strip()}

    run = json.loads(args.run_json.read_text(encoding="utf-8"))
    cat = {r["row_idx"]: r["data"] for r in run["catalog_rows"]}
    existing = json.loads(args.eval_set.read_text(encoding="utf-8"))
    seen = {(digits(r["offer"].get("upc")) or r["offer"].get("mpn"), r["candidate"].get("asin")) for r in existing}

    added, out, counts = set(), [], {"true": 0, "false": 0, "skipped": 0, "uncovered": 0, "dup": 0}
    for c in run["candidates"]:
        s = cat[c["row_idx"]]
        upc = digits(s.get("upc"))
        if upc not in covered_upcs:
            counts["uncovered"] += 1
            continue
        if c["asin"] in skip:
            counts["skipped"] += 1
            continue
        pair_key = (upc, c["asin"])
        if pair_key in added or (upc or s.get("itemid"), c["asin"]) in seen:
            counts["dup"] += 1
            continue
        added.add(pair_key)
        am = c["data"]["amazon"]
        attrs = {k: (am[k] if isinstance(am[k], list) else [str(am[k])])
                 for k in AMAZON_ATTRS if am.get(k) not in (None, "", [])}
        is_match = pair_key in good
        out.append({
            "offer": {"offer_id": f"{args.source}_{s.get('itemid') or upc or c['row_idx']}",
                      "upc": s.get("upc") or "", "mpn": s.get("itemid") or "",
                      "title": s.get("title") or "", "brand": s.get("brand") or ""},
            "candidate": {"asin": c["asin"], "upc": am.get("upc") or "", "mpn": am.get("mpn") or "",
                          "title": am.get("title") or "", "brand": am.get("brand") or "",
                          "attributes": attrs},
            "is_match": is_match,
            "_source": args.source,
            "_confidence_in_label": "answer_sheet",
            "_found_via": "run",
        })
        counts["true" if is_match else "false"] += 1

    in_run = {(digits(cat[c["row_idx"]].get("upc")), c["asin"]) for c in run["candidates"]}
    missing = sorted(a for pair in good - in_run for a in [pair[1]])
    print(f"To add: {counts['true']} matches + {counts['false']} non-matches "
          f"(skipped {counts['skipped']}, rows without answers {counts['uncovered']}, already present {counts['dup']})")
    if missing:
        print(f"Answer-sheet pairs NOT in the run (cannot be added, no Amazon data): {', '.join(missing)}")
    if args.dry_run:
        return
    backup = args.eval_set.with_name(args.eval_set.stem + f".backup-{dt.date.today()}.json")
    backup.write_text(json.dumps(existing, ensure_ascii=False, indent=1), encoding="utf-8")
    args.eval_set.write_text(json.dumps(existing + out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Eval set: {len(existing)} -> {len(existing) + len(out)} pairs. Old file kept as {backup.name}")


if __name__ == "__main__":
    main()