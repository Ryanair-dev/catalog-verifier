"""
Probe upcitemdb.com: how much does the public UPC database know about OUR products?

    python scripts/probe_upc_db.py 039278315417 854065002857 ...
    python scripts/probe_upc_db.py --offer "Offer.xlsx"          every UPC from an offer file
    python scripts/probe_upc_db.py --run data/run_207.json       every UPC from a saved run

Free trial endpoint: ~100 lookups/day, 6 per minute - the script waits between calls.
Prints per UPC: known or not, title, brand, size, number of photos.  At the end: coverage.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

API = "https://api.upcitemdb.com/prod/trial/lookup?upc={upc}"
PAUSE = 11          # trial burst limit is 6/min; 11s between calls stays safely under it


def digits(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def to_ean13(upc: str) -> str:
    """The API wants 12 (UPC-A) or 13 (EAN) digits; vendor files often drop leading zeros."""
    d = digits(upc)
    return d.zfill(12) if len(d) <= 12 else d


def lookup(upc: str) -> dict:
    req = urllib.request.Request(API.format(upc=to_ean13(upc)),
                                 headers={"User-Agent": "catalog-verifier-probe/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upcs_from_offer(path: Path) -> list[str]:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    found: list[str] = []
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True, max_row=2000))
        for i, r in enumerate(rows[:10]):
            cols = [str(h or "").strip().lower() for h in r]
            iu = next((j for j, h in enumerate(cols) if any(w in h for w in ("upc", "ean", "gtin"))), None)
            if iu is None:
                continue
            for row in rows[i + 1:]:
                d = digits(row[iu] if iu < len(row) else "")
                if 10 <= len(d) <= 14 and d not in found:
                    found.append(d)
            if found:
                return found
    sys.exit(f"{path.name}: no UPC/EAN column found")


def upcs_from_run(path: Path) -> list[str]:
    run = json.loads(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for r in run.get("catalog_rows", []):
        d = digits((r.get("data") or {}).get("upc"))
        if d and d not in found:
            found.append(d)
    return found


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("upcs", nargs="*", help="barcodes to look up")
    ap.add_argument("--offer", type=Path, help="offer .xlsx: probe every UPC in it")
    ap.add_argument("--run", type=Path, help="a run saved by dump_run.py: probe every row's UPC")
    args = ap.parse_args()

    upcs = list(args.upcs)
    if args.offer:
        upcs += upcs_from_offer(args.offer)
    if args.run:
        upcs += upcs_from_run(args.run)
    upcs = list(dict.fromkeys(digits(u) for u in upcs if digits(u)))
    if not upcs:
        ap.error("give UPCs, --offer or --run")
    print(f"Probing {len(upcs)} barcodes against upcitemdb (trial: ~{PAUSE}s pause between calls)\n")

    known = with_photo = 0
    for n, upc in enumerate(upcs):
        if n:
            time.sleep(PAUSE)
        try:
            data = lookup(upc)
        except Exception as exc:  # noqa: BLE001 - rate limit / network: show and carry on
            print(f"[??] {upc:>14}  ERROR: {exc}")
            continue
        items = data.get("items") or []
        if data.get("code") != "OK" or not items:
            print(f"[--] {upc:>14}  not in the database ({data.get('code') or 'no items'})")
            continue
        it = items[0]
        images = [u for u in (it.get("images") or []) if u]
        known += 1
        with_photo += bool(images)
        size = it.get("size") or it.get("weight") or "-"
        print(f"[OK] {upc:>14}  {str(it.get('brand') or '-'):<18.18} | {str(it.get('title') or '')[:58]:<58} "
              f"| size: {str(size)[:14]:<14} | photos: {len(images)}")

    total = len(upcs)
    print(f"\nCOVERAGE: {known}/{total} known ({known / total:.0%}), "
          f"{with_photo} with photos ({with_photo / total:.0%})")
    print("Worth it if known >= ~80% on our kind of products; the photos number says "
          "whether the vision-reference idea has legs.")


if __name__ == "__main__":
    main()