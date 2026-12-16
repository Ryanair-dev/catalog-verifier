"""
build_ner_dataset.py: turn product titles into a labeled NER dataset (BIO tags).

Put it at scripts/ner/build_ner_dataset.py and run it from the repo root.

What it does
  1. Reads titles from run exports (.xlsx / .csv). Every column with "title" in its
     name is used, unless you pass --title-cols. Duplicates are dropped.
  2. Asks Haiku to mark the EXACT pieces of text in each title (SIZE, PACK, ...).
     Answers are cached in <out>/haiku_cache.jsonl, so a rerun never pays twice.
  3. Finds each piece in the title and turns it into BIO tags per word.
  4. Optional: compares with your current extractor (--extractor). Where they
     disagree, the title goes to the review queue instead of the training data.
  5. Splits BY VENDOR: whole vendors go to test, so the test shows how the model
     does on a vendor it never saw. Test titles are written to test_candidates.csv
     for you to check by hand. Never train on them.

Vendor = the "vendor" column if you pass --vendor-col, otherwise the file name
(one run export = one vendor offer).

Examples
  # 1) no API calls: fake labeler, checks the whole pipeline on your files
  python scripts/ner/build_ner_dataset.py exports/*.xlsx --fake --limit 200

  # or read every run's titles straight from the app's database (vendor = run name):
  python scripts/ner/build_ner_dataset.py catalog_verifier.db --fake

  # 2) see the exact prompt Haiku would get, no API calls
  python scripts/ner/build_ner_dataset.py exports/*.xlsx --dry-run

  # 3) small real run first, then the full one
  python scripts/ner/build_ner_dataset.py exports/*.xlsx --limit 100
  python scripts/ner/build_ner_dataset.py exports/*.xlsx

  # 4) also compare with the current extractor (attr_extract), via extractor_adapter.py
  python scripts/ner/build_ner_dataset.py exports/*.xlsx \
      --extractor scripts.ner.extractor_adapter:extract_for_ner

Needs: pip install anthropic pandas openpyxl ; ANTHROPIC_API_KEY in the environment or .env

Outputs in --out (default data/ner/):
  haiku_cache.jsonl     raw Haiku answers (cache)
  all_labeled.jsonl     every title: words, tags, spans, status
  train.jsonl/val.jsonl training data (only titles with status ok)
  test_candidates.csv   held-out vendors, pre-filled with Haiku's spans, for hand-checking
  review_queue.csv      titles with problems: span not found, overlap, extractor disagrees
  summary.json          counts, tag statistics, token usage
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import importlib
import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

# --------------------------------------------------------------------------- #
# Label set and rules. Change them here; bump PROMPT_VERSION when you do, so the
# cache does not mix answers from different rules.
#
# COLOR / FLAVOR / SCENT are kept separate on purpose: merging them into one
# VARIANT label later is free, splitting VARIANT later means relabeling.
# --------------------------------------------------------------------------- #

PROMPT_VERSION = "v1"
LABELS = ["BRAND", "SIZE", "PACK", "COUNT", "COLOR", "FLAVOR", "SCENT"]

RULES = """\
Labels:
- BRAND: the brand or sub-brand as written ("Boost", "JOBST", "Nestle").
- SIZE: the size of ONE unit, with its unit: "8 fl oz", "500 mL", "3.4 oz", "2 lb", "Medium", "XL".
- PACK: how many sellable units the listing contains: "Pack of 24", "24 x", "Case of 6", "2-Pack", "Set of 3".
- COUNT: how many pieces are inside one unit: "100 Tablets", "14 Packets", "200 ct".
  If "ct"/"count" could mean either, use COUNT unless the title says pack/case/set/"x".
- COLOR, FLAVOR, SCENT: label a word by what it does in THIS title.
  "Orange" in a drink is FLAVOR, on socks it is COLOR.

Do NOT label:
- nutrition, strength or dosage numbers: "1.5 kcal/mL", "500 mg", "20 g protein", "SPF 30", "50%".
- model numbers, part numbers, marketing words ("New", "Value Size", "Fresh").

Copy each span EXACTLY as it appears in the title (same spelling, same spacing).
Never rewrite or convert values. If a label appears twice, return both spans.
If nothing fits a label, leave it out."""

SYSTEM = ("You label product titles for a named-entity recognition dataset. "
          "Follow the rules exactly and copy spans verbatim from the title.\n\n" + RULES)

TOOL = {
    "name": "record_spans",
    "description": "Record the labeled spans for every title, by its index.",
    "input_schema": {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "i": {"type": "integer"},
                        "spans": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string", "enum": LABELS},
                                    "text": {"type": "string"},
                                },
                                "required": ["label", "text"],
                            },
                        },
                    },
                    "required": ["i", "spans"],
                },
            }
        },
        "required": ["items"],
    },
}

# Fields of your current extractor -> our labels, for --extractor.
# Only map fields that keep the numbers as written in the title
# (a field already converted to ml or grams would always look like a disagreement).
FIELD_MAP = {
    "brand": "BRAND",
    "size": "SIZE",
    "pack": "PACK",
    "count": "COUNT",
    "color": "COLOR",
    "flavor": "FLAVOR",
    "scent": "SCENT",
}
NUMERIC_LABELS = {"SIZE", "PACK", "COUNT"}

# Words: numbers ("8", "1.5", "1,000"), letter runs (any language), single symbols.
# "24ct" -> "24", "ct" ; "8oz" -> "8", "oz"
TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+(?:['’][^\W\d_]+)*|[^\w\s]|_")


# --------------------------------------------------------------------------- #
# reading titles
# --------------------------------------------------------------------------- #


# Run names are messy ("BIOFREEZE OFFER packs fix 2", "file_1_injinji_offer_fam_test"), and the
# train/test split holds out whole vendors, so the same vendor must map to ONE key or it leaks
# between train and test. Letters only, drop tool words, first word = vendor ("oral b" -> "oralb").
VENDOR_STOP = {"offer","offers","line","fix","fixed","fixes","test","tests","vendor","main","page",
               "pages","patch","check","image","images","agent","prompt","llm","query","pack","packs",
               "multipack","classifier","fam","family","review","thing","feedback","feature","grouping",
               "attr","extr","upc","lookup","fallback","fallbacks","bundles","bundle","change","size",
               "cost","ledger","no","ids","pr","demand","and","in","stock","file"}


def normalize_vendor(name: str) -> str:
    s = re.sub(r"\bfile[_ ]?\d+[_ ]?", " ", str(name or "").lower())
    toks = [t for t in re.findall(r"[a-z]+", s) if t not in VENDOR_STOP]
    if not toks:
        return str(name or "unknown").strip().lower() or "unknown"
    return toks[0] + (toks[1] if len(toks) > 1 and len(toks[1]) == 1 else "")


def read_titles(paths: list[str], title_cols: list[str] | None, vendor_col: str | None) -> list[dict]:
    rows, seen = [], set()
    for p in paths:
        path = Path(p)
        if path.suffix.lower() in (".xlsx", ".xlsm", ".xls"):
            sheets = pd.read_excel(path, sheet_name=None, dtype=str)
        elif path.suffix.lower() == ".csv":
            sheets = {"csv": pd.read_csv(path, dtype=str)}
        else:
            print(f"  skip {path.name}: not .xlsx or .csv")
            continue
        for sheet, df in sheets.items():
            cols = title_cols or [c for c in df.columns if "title" in str(c).lower()]
            cols = [c for c in cols if c in df.columns]
            if not cols:
                continue
            for _, r in df.iterrows():
                vendor = normalize_vendor(r.get(vendor_col) if vendor_col else path.stem)
                for c in cols:
                    t = r.get(c)
                    if not isinstance(t, str):
                        continue
                    t = " ".join(t.split())
                    if len(t) < 3 or t.lower() in seen:
                        continue
                    seen.add(t.lower())
                    rows.append({"title": t, "vendor": vendor, "file": path.name, "column": str(c)})
        print(f"  {path.name}: {len(rows)} unique titles so far")
    return rows


# --------------------------------------------------------------------------- #
# labelers
# --------------------------------------------------------------------------- #


def read_titles_db(db_path: str, vendor_col_unused=None) -> list[dict]:
    """Titles straight from the app's SQLite database: vendor rows + Amazon candidate titles
    of every finished run. Vendor = the run's name, so name runs after their vendor."""
    import sqlite3
    conn = sqlite3.connect(db_path)
    q = """
    SELECT r.name, 'vendor', json_extract(c.data_json,'$.title')
      FROM analytics_catalog_rows c JOIN analytics_runs r ON r.id = c.run_id
    UNION ALL
    SELECT r.name, 'amazon', COALESCE(json_extract(c.data_json,'$.amazon.title'),
                                      json_extract(c.data_json,'$.title'))
      FROM analytics_candidates c JOIN analytics_runs r ON r.id = c.run_id
    """
    rows, seen = [], set()
    for vendor, side, title in conn.execute(q):
        if not isinstance(title, str):
            continue
        t = " ".join(title.split())
        if len(t) < 3 or t.lower() in seen:
            continue
        seen.add(t.lower())
        rows.append({"title": t, "vendor": normalize_vendor(vendor), "run_name": str(vendor or ""),
                     "file": db_path, "column": side})
    conn.close()
    print(f"  {db_path}: {len(rows)} unique titles "
          f"({sum(r['column']=='vendor' for r in rows)} vendor, {sum(r['column']=='amazon' for r in rows)} amazon)")
    return rows


def cache_key(title: str) -> str:
    return hashlib.sha1(f"{PROMPT_VERSION}|{title}".encode()).hexdigest()


def load_cache(path: Path) -> dict[str, list]:
    cache = {}
    if path.exists():
        for line in path.open(encoding="utf-8"):
            try:
                d = json.loads(line)
                cache[d["key"]] = d["spans"]
            except (json.JSONDecodeError, KeyError):
                continue
    return cache


def build_user_message(titles: list[str]) -> str:
    lines = "\n".join(f"{i}: {t}" for i, t in enumerate(titles))
    return f"Label these {len(titles)} titles. Return one item per index.\n\n{lines}"


class HaikuLabeler:
    def __init__(self, model: str):
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        import anthropic
        self.client = anthropic.Anthropic()
        self.model = model
        self.usage = Counter()

    def label_batch(self, titles: list[str]) -> list[list[dict]]:
        for attempt in range(4):
            try:
                resp = self.client.messages.create(
                    model=self.model, max_tokens=4000, temperature=0,
                    system=SYSTEM, tools=[TOOL],
                    tool_choice={"type": "tool", "name": "record_spans"},
                    messages=[{"role": "user", "content": build_user_message(titles)}],
                    timeout=90.0,
                )
                self.usage["input_tokens"] += resp.usage.input_tokens
                self.usage["output_tokens"] += resp.usage.output_tokens
                return parse_tool_answer(resp, len(titles))
            except Exception as e:  # network, rate limit, bad answer: retry with backoff
                if attempt == 3:
                    print(f"  batch failed after 4 tries: {e}")
                    return [None] * len(titles)
                time.sleep(2 ** attempt * 2)


def parse_tool_answer(resp, n: int) -> list[list[dict] | None]:
    out: list = [None] * n
    for block in resp.content:
        if getattr(block, "type", "") == "tool_use":
            for item in block.input.get("items", []):
                i = item.get("i")
                if isinstance(i, int) and 0 <= i < n:
                    out[i] = [s for s in item.get("spans", [])
                              if s.get("label") in LABELS and str(s.get("text", "")).strip()]
    return out


class FakeLabeler:
    """Regex stand-in so the pipeline can be tested without an API key. Not for training."""
    usage = Counter()
    PATTERNS = [
        ("PACK", r"\b(?:pack|case|set) of \d+\b|\b\d+\s?-?\s?pack\b|\b\d+\s?x\b"),
        ("SIZE", r"\b\d+(?:\.\d+)?\s?(?:fl\.? oz|oz|ml|mL|l|g|kg|lb|lbs)\b"),
        ("COUNT", r"\b\d+\s?(?:ct|count|tablets|capsules|packets)\b"),
        ("COLOR", r"\b(?:black|white|red|blue|green|gray|grey|navy|pink)\b"),
        ("FLAVOR", r"\b(?:vanilla|chocolate|strawberry|orange|cherry)\b"),
    ]

    def label_batch(self, titles: list[str]) -> list[list[dict]]:
        out = []
        for t in titles:
            spans, used = [], []
            for label, pat in self.PATTERNS:
                for m in re.finditer(pat, t, flags=re.I):
                    if any(m.start() < e and s < m.end() for s, e in used):
                        continue
                    used.append((m.start(), m.end()))
                    spans.append({"label": label, "text": m.group(0)})
            out.append(spans)
        return out


# --------------------------------------------------------------------------- #
# spans -> BIO tags
# --------------------------------------------------------------------------- #

def tokenize(title: str) -> list[tuple[str, int, int]]:
    return [(m.group(0), m.start(), m.end()) for m in TOKEN_RE.finditer(title)]


def find_span(title: str, text: str, taken: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Case-insensitive, tolerant of spacing and hyphens between words.
    Returns the first occurrence that does not overlap an already placed span."""
    parts = [re.escape(p) for p in TOKEN_RE.findall(text)]
    if not parts:
        return None
    pattern = r"[\s\-]*".join(parts)
    for m in re.finditer(pattern, title, flags=re.I):
        if not any(m.start() < e and s < m.end() for s, e in taken):
            return m.start(), m.end()
    return None


def to_bio(title: str, spans: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """Returns (words, tags, problems)."""
    toks = tokenize(title)
    tags = ["O"] * len(toks)
    problems, taken = [], []
    # longer spans first, so "24 x 8 fl oz" style overlaps are visible as conflicts
    for sp in sorted(spans, key=lambda s: -len(s["text"])):
        loc = find_span(title, sp["text"], taken)
        if loc is None:
            kind = "overlap" if find_span(title, sp["text"], []) else "not found"
            problems.append(f"{kind}: {sp['label']}='{sp['text']}'")
            continue
        s, e = loc
        idx = [k for k, (_, ts, te) in enumerate(toks) if ts >= s and te <= e]
        if not idx:
            problems.append(f"no whole words: {sp['label']}='{sp['text']}'")
            continue
        if any(tags[k] != "O" for k in idx):
            problems.append(f"overlap: {sp['label']}='{sp['text']}'")
            continue
        taken.append(loc)
        for j, k in enumerate(idx):
            tags[k] = ("B-" if j == 0 else "I-") + sp["label"]
    return [t for t, _, _ in toks], tags, problems


# --------------------------------------------------------------------------- #
# comparison with the current extractor
# --------------------------------------------------------------------------- #

def load_extractor(spec: str):
    """Returns (extract_fn, size_fn). size_fn is the module's size_values() if it has one: it turns a
    Haiku SIZE span into the extractor's own units, so "8 fl oz" and volume_ml=236.6 can be compared."""
    mod, _, fn = spec.partition(":")
    sys.path.insert(0, os.getcwd())
    module = importlib.import_module(mod)
    return getattr(module, fn), getattr(module, "size_values", None)


def _norm_values(label: str, values) -> set[str]:
    if values in (None, "", [], ()):
        return set()
    if not isinstance(values, (list, tuple, set)):
        values = [values]
    out = set()
    for v in values:
        v = str(v).lower().strip()
        if label in NUMERIC_LABELS:
            out.update(re.findall(r"\d+(?:\.\d+)?", v.replace(",", "")))
        elif v:
            out.add(v)
    return out


def compare(spans: list[dict], extracted: dict, size_fn=None) -> tuple[list[str], list[str]]:
    """Returns (diffs, missed).
    diffs:  both have a value and they differ, or only the extractor has one
            (Haiku may have missed it, or the extractor misread, like "1.4 mL" calories) -> review
    missed: only Haiku has a value -> a gap in the extractor, not a reason to doubt Haiku
    Text labels match if one contains the other."""
    ours = defaultdict(list)
    for sp in spans:
        ours[sp["label"]].append(sp["text"])
    if size_fn and ours.get("SIZE"):
        ours["SIZE"] = [v for t in ours["SIZE"] for v in size_fn(t)]
    theirs = defaultdict(list)
    for field, label in FIELD_MAP.items():
        if field in extracted and extracted[field] not in (None, "", []):
            v = extracted[field]
            theirs[label].extend(v if isinstance(v, (list, tuple)) else [v])
    diffs, missed = [], []
    for label in LABELS:
        if label == "SIZE" and size_fn:   # both sides already in the extractor's units
            a = {str(v).lower() for v in ours.get(label, [])}
            b = {str(v).lower() for v in theirs.get(label, [])}
        else:
            a, b = _norm_values(label, ours.get(label)), _norm_values(label, theirs.get(label))
        if not a and not b:
            continue
        if a and not b:
            missed.append(label)
            continue
        if label in NUMERIC_LABELS:     # SIZE with size_fn also lands here: exact set match
            same = a == b
        else:
            same = bool(a) and bool(b) and all(any(x in y or y in x for y in b) for x in a)
        if not same:
            diffs.append(f"{label}: haiku={sorted(a)} extractor={sorted(b)}")
    return diffs, missed


# --------------------------------------------------------------------------- #
# split by vendor
# --------------------------------------------------------------------------- #

def split_vendors(vendors: list[str], test_share: float, val_share: float, seed: int):
    vs = sorted(set(vendors))
    rnd = random.Random(seed)
    rnd.shuffle(vs)
    if len(vs) < 3:
        print(f"  WARNING: only {len(vs)} vendor(s). A vendor split needs at least 3; "
              "test/val will be empty. Add exports from more vendors.")
        return set(), set()
    n_test = max(1, round(len(vs) * test_share))
    n_val = max(1, round(len(vs) * val_share))
    return set(vs[:n_test]), set(vs[n_test:n_test + n_val])


# --------------------------------------------------------------------------- #

def main() -> None:
    ap = argparse.ArgumentParser(description="Build a BIO-tagged NER dataset from product titles.")
    ap.add_argument("inputs", nargs="+", help="run exports (.xlsx/.csv, globs ok) OR the app's "
                    "catalog_verifier.db: titles of all runs are read straight from it")
    ap.add_argument("--out", default="data/ner", help="output folder")
    ap.add_argument("--title-cols", nargs="*", help="title columns (default: every column with 'title')")
    ap.add_argument("--vendor-col", help="vendor column (default: file name = vendor)")
    ap.add_argument("--limit", type=int, help="label at most N titles (random sample)")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--batch", type=int, default=20, help="titles per Haiku call")
    ap.add_argument("--workers", type=int, default=4, help="parallel Haiku calls")
    ap.add_argument("--extractor", help="current extractor as module:function, "
                    "normally scripts.ner.extractor_adapter:extract_for_ner")
    ap.add_argument("--test-share", type=float, default=0.2, help="share of vendors held out for test")
    ap.add_argument("--val-share", type=float, default=0.1, help="share of vendors for validation")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--fake", action="store_true", help="regex labeler, no API calls (pipeline test only)")
    ap.add_argument("--dry-run", action="store_true", help="print the first prompt and stop")
    args = ap.parse_args()

    paths = [p for pat in args.inputs for p in (glob.glob(pat) or [pat])]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    print("Reading titles...")
    if len(paths) == 1 and paths[0].endswith(".db"):
        rows = read_titles_db(paths[0])
    else:
        rows = read_titles(paths, args.title_cols, args.vendor_col)
    if not rows:
        sys.exit("No titles found. Check the files or pass --title-cols.")
    if args.limit and len(rows) > args.limit:
        rows = random.Random(args.seed).sample(rows, args.limit)
    by_v = Counter(r["vendor"] for r in rows)
    print(f"{len(rows)} titles from {len(by_v)} vendors (after run-name normalization):")
    for v, n in by_v.most_common():
        print(f"  {v:15} {n}")

    if args.dry_run:
        print("\n=== SYSTEM ===\n" + SYSTEM)
        print("\n=== USER (first batch) ===\n" + build_user_message([r["title"] for r in rows[:args.batch]]))
        return

    # ---- label (cache first) ----
    cache_path = out / ("fake_cache.jsonl" if args.fake else "haiku_cache.jsonl")
    cache = {} if args.fake else load_cache(cache_path)
    todo = [r["title"] for r in rows if cache_key(r["title"]) not in cache]
    print(f"{len(rows) - len(todo)} from cache, {len(todo)} to label")

    labeler = FakeLabeler() if args.fake else HaikuLabeler(args.model)
    batches = [todo[i:i + args.batch] for i in range(0, len(todo), args.batch)]
    failed = 0
    with cache_path.open("a", encoding="utf-8") as cf, ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(labeler.label_batch, b): b for b in batches}
        for n, fut in enumerate(as_completed(futures), 1):
            for title, spans in zip(futures[fut], fut.result()):
                if spans is None:
                    failed += 1
                    continue
                k = cache_key(title)
                cache[k] = spans
                cf.write(json.dumps({"key": k, "title": title, "spans": spans}, ensure_ascii=False) + "\n")
            if n % 10 == 0 or n == len(batches):
                print(f"  {n}/{len(batches)} batches")

    extractor, size_fn = load_extractor(args.extractor) if args.extractor else (None, None)

    # ---- BIO + checks ----
    labeled = []
    for r in rows:
        spans = cache.get(cache_key(r["title"]))
        if spans is None:
            continue
        words, tags, problems = to_bio(r["title"], spans)
        diffs, missed = [], []
        if extractor:
            try:
                extracted = extractor(r["title"]) or {}
                diffs, missed = compare(spans, extracted if isinstance(extracted, dict) else vars(extracted),
                                        size_fn)
            except Exception as e:
                diffs = [f"extractor error: {e}"]
        status = "ok" if not problems and not diffs else "review"
        labeled.append({**r, "words": words, "tags": tags, "spans": spans, "problems": problems,
                        "extractor_diffs": diffs, "extractor_missed": missed, "status": status})

    # ---- split by vendor ----
    test_v, val_v = split_vendors([r["vendor"] for r in labeled], args.test_share, args.val_share, args.seed)
    for r in labeled:
        r["split"] = "test" if r["vendor"] in test_v else "val" if r["vendor"] in val_v else "train"

    def dump(path: Path, items: list[dict]) -> None:
        with path.open("w", encoding="utf-8") as f:
            for it in items:
                f.write(json.dumps(it, ensure_ascii=False) + "\n")

    dump(out / "all_labeled.jsonl", labeled)
    keep = ("title", "vendor", "words", "tags")
    dump(out / "train.jsonl", [{k: r[k] for k in keep} for r in labeled if r["split"] == "train" and r["status"] == "ok"])
    dump(out / "val.jsonl", [{k: r[k] for k in keep} for r in labeled if r["split"] == "val" and r["status"] == "ok"])

    spans_str = lambda r: "; ".join(f"{s['label']}={s['text']}" for s in r["spans"])
    pd.DataFrame([{"vendor": r["vendor"], "title": r["title"], "haiku_spans": spans_str(r),
                   "problems": " | ".join(r["problems"] + r["extractor_diffs"]),
                   "correct_spans (fill in if wrong)": ""}
                  for r in labeled if r["split"] == "test"],
                 columns=["vendor", "title", "haiku_spans", "problems", "correct_spans (fill in if wrong)"]
                 ).to_csv(out / "test_candidates.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([{"vendor": r["vendor"], "split": r["split"], "title": r["title"],
                   "haiku_spans": spans_str(r), "problems": " | ".join(r["problems"]),
                   "extractor_diffs": " | ".join(r["extractor_diffs"]),
                   "correct_spans (fill in)": ""}
                  for r in labeled if r["status"] == "review" and r["split"] != "test"],
                 columns=["vendor", "split", "title", "haiku_spans", "problems", "extractor_diffs",
                          "correct_spans (fill in)"]
                 ).to_csv(out / "review_queue.csv", index=False, encoding="utf-8-sig")

    # ---- summary ----
    tag_counts = Counter(t[2:] for r in labeled for t in r["tags"] if t.startswith("B-"))
    summary = {
        "titles": len(labeled), "failed_to_label": failed,
        "vendors": {"train": len({r["vendor"] for r in labeled if r["split"] == "train"}),
                    "val": len(val_v), "test": len(test_v)},
        "rows": {s: sum(r["split"] == s for r in labeled) for s in ("train", "val", "test")},
        "status": dict(Counter(r["status"] for r in labeled)),
        "spans_per_label": dict(tag_counts),
        "titles_with_span_not_found": sum(any(p.startswith("not found") for p in r["problems"]) for r in labeled),
        "titles_with_overlap": sum(any(p.startswith("overlap") for p in r["problems"]) for r in labeled),
        "titles_extractor_disagrees": sum(bool(r["extractor_diffs"]) for r in labeled),
        "extractor_missed_per_label": dict(Counter(l for r in labeled for l in r["extractor_missed"])),
        "token_usage": dict(labeler.usage),
        "labeler": "fake" if args.fake else args.model,
        "prompt_version": PROMPT_VERSION,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n" + json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"\nFiles in {out}/: train.jsonl, val.jsonl, test_candidates.csv, review_queue.csv, all_labeled.jsonl")


if __name__ == "__main__":
    main()