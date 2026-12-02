"""
Save one Offer Analysis run to a JSON file, so it can be replayed and tested offline (read-only: changes nothing).

    python scripts/dump_run.py                 # lists the latest runs with their id
    python scripts/dump_run.py 123             # saves run 123 to data/run_123.json
    python scripts/dump_run.py 123 --out x.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import database  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_id", nargs="?", type=int)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    with closing(database._connect()) as conn:
        conn.row_factory = sqlite3.Row
        if args.run_id is None:
            print("Latest runs (id | name | rows | created):")
            for r in conn.execute("SELECT id, name, created_at FROM analytics_runs ORDER BY id DESC LIMIT 15"):
                n = conn.execute("SELECT COUNT(*) FROM analytics_catalog_rows WHERE run_id=?", (r["id"],)).fetchone()[0]
                print(f"  {r['id']:5} | {r['name']} | {n} rows | {r['created_at']}")
            print("\nThen: python scripts/dump_run.py <id>")
            return
        run = conn.execute("SELECT * FROM analytics_runs WHERE id=?", (args.run_id,)).fetchone()
        if not run:
            sys.exit(f"No run with id {args.run_id}.")
        catalog = []
        for r in conn.execute("SELECT row_idx, data_json, extracted_json, query_agent_json "
                              "FROM analytics_catalog_rows WHERE run_id=? ORDER BY row_idx", (args.run_id,)):
            entry = {"row_idx": r["row_idx"], "data": json.loads(r["data_json"] or "{}")}
            for col, key in (("extracted_json", "extracted"), ("query_agent_json", "query_agent")):
                try:
                    entry[key] = json.loads(r[col] or "null")
                except Exception:  # noqa: BLE001
                    entry[key] = None
            catalog.append(entry)
        cand_cols = [c[1] for c in conn.execute("PRAGMA table_info(analytics_candidates)")]
        candidates = []
        for r in conn.execute("SELECT * FROM analytics_candidates WHERE run_id=? ORDER BY row_idx, asin", (args.run_id,)):
            d = {k: r[k] for k in cand_cols if k != "data_json"}
            d["data"] = json.loads(r["data_json"] or "{}")
            candidates.append(d)

    out = args.out or ROOT / "data" / f"run_{args.run_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"run": dict(run), "catalog_rows": catalog, "candidates": candidates},
                              default=str, ensure_ascii=False), encoding="utf-8")
    print(f"Saved run {args.run_id} ({run['name']}): {len(catalog)} vendor rows, {len(candidates)} candidates -> {out}")


if __name__ == "__main__":
    main()