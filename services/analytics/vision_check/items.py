"""Which pairs the image check looks at, and the texts and photo links each one carries."""
from __future__ import annotations

import hashlib
import json
import sqlite3

from services import database

from .ai_calls import CLAUDE_MODEL
from .prompts import PROMPT_VERSION

MAX_IMAGES = 3     # the main image is often a collage or another variant: judge from several
MAX_WORKERS = 3    # parallel AI calls (the pipeline uses it; the estimate divides by it)

# rough, for the estimate shown before starting: photos are shrunken to <=800px before
# sending (images.py), ~600 tokens per image + the text
AVG_INPUT_TOKENS, AVG_OUTPUT_TOKENS, AVG_LATENCY_MS = 2200, 60, 1500
PRICE = {"input": 0.0008, "output": 0.004}        # Claude Haiku, per 1K tokens


# --------------------------------------------------------------------------- #
# Listing photo links (also used by runner.normalize_amazon_item for the saved record)
# --------------------------------------------------------------------------- #

def listing_image_urls(raw: dict) -> list[str]:
    """Up to MAX_IMAGES photo links from an SP-API item's "images" payload, the MAIN photo first."""
    main: list[str] = []
    rest: list[str] = []
    for group in (raw or {}).get("images") or []:
        for img in group.get("images") or []:
            link = img.get("link")
            if not link or link in main or link in rest:
                continue
            (main if (img.get("variant") or "").upper() == "MAIN" else rest).append(link)
    return (main + rest)[:MAX_IMAGES]


# --------------------------------------------------------------------------- #
# What is checked: approved pairs, barcode-confirmed ones skipped
# --------------------------------------------------------------------------- #

def _barcode_confirmed(scores: dict) -> bool:
    """The approval already rests on a matching barcode: the product is proven, so these pairs get
    the narrower pack-only question (team, 04.12: the barcode does not prove the QUANTITY sold)."""
    signals = scores.get("signals") or {}
    try:
        if float(signals.get("upc") or 0) >= 1:
            return True
    except (TypeError, ValueError):
        pass
    reasons = " ".join(str(r) for r in (scores.get("reasons") or []))
    return "brand+upc" in reasons or "upc_confirmed" in reasons


def _pack_mult(scores: dict) -> int:
    try:
        return int((scores.get("pack") or {}).get("multiplier") or 1)
    except (TypeError, ValueError):
        return 1


def _pack_line(scores: dict) -> str:
    n = _pack_mult(scores)
    if n > 1:
        return (f"NOTE: this listing is a {n}-pack of the vendor item, so a photo showing {n} of it "
                "still counts as the same product.")
    return ""


def _vendor_text(source: dict) -> str:
    ext = source.get("_extracted") or {}
    parts = [f"Vendor item: {source.get('title') or '-'}"]
    if source.get("brand"):
        parts.append(f"Brand: {source['brand']}")
    if ext.get("keyword_specs"):
        parts.append(f"Read by the title AI as: {ext['keyword_specs']}")
    return "\n".join(parts)


def _amazon_text(amazon: dict) -> str:
    """The listing's own words, so the AI can also catch a listing misleading about itself.

    Same caps as the AI audit uses: description 300 chars, first 3 bullets at 120 chars each."""
    parts = []
    if amazon.get("title"):
        parts.append(f"Amazon listing title: {amazon['title']}")
    desc = str(amazon.get("description") or "").strip()
    if desc:
        parts.append(f"Listing description: {desc[:300]}")
    bullets = [str(b).strip() for b in (amazon.get("bullet_points") or []) if b and str(b).strip()]
    if bullets:
        parts.append("Listing bullet points: " + " • ".join(b[:120] for b in bullets[:3]))
    return "\n".join(parts)


def eligible_items(run_id: int) -> list[dict]:
    """One work item per approved pair: vendor text, pack note, the listing's own words, photo
    links, cache key. Barcode-confirmed pairs are included with the pack-only question."""
    with database._connect() as conn:
        conn.row_factory = sqlite3.Row
        sources = {}
        for r in conn.execute(
                "SELECT row_idx, data_json, extracted_json FROM analytics_catalog_rows WHERE run_id=?",
                (run_id,)):
            try:
                d = json.loads(r["data_json"] or "{}") or {}
            except Exception:  # noqa: BLE001
                d = {}
            try:
                d["_extracted"] = json.loads(r["extracted_json"] or "null") or {}
            except Exception:  # noqa: BLE001
                d["_extracted"] = {}
            sources[int(r["row_idx"])] = d
        cands = conn.execute(
            "SELECT row_idx, asin, data_json FROM analytics_candidates "
            "WHERE run_id=? AND verdict='verified'", (run_id,)).fetchall()
    items = []
    for c in cands:
        try:
            data = json.loads(c["data_json"] or "{}") or {}
        except Exception:  # noqa: BLE001
            data = {}
        scores = data.get("scores") or {}
        barcode_ok = _barcode_confirmed(scores)
        src = sources.get(int(c["row_idx"])) or {}
        amazon = data.get("amazon") or {}
        images = [u for u in (amazon.get("images") or []) if isinstance(u, str)][:MAX_IMAGES]
        text = _vendor_text(src)
        pack = _pack_line(scores)
        amz_text = _amazon_text(amazon)
        items.append({
            "row_idx": int(c["row_idx"]), "asin": c["asin"], "run_id": int(run_id),
            "vendor_text": text, "pack_line": pack, "amazon_text": amz_text, "images": images,
            "pack_mult": _pack_mult(scores),
            "barcode_confirmed": barcode_ok,
            # the flag is part of the key: it changes the question, so it must change the cache slot
            "cache_key": hashlib.sha1("|".join(
                [CLAUDE_MODEL, PROMPT_VERSION, text, pack, amz_text, "bc" if barcode_ok else ""] + images
            ).encode()).hexdigest(),
        })
    return items


def count_eligible(run_id: int) -> int:
    return len(eligible_items(run_id))


def estimate_cost(count: int) -> dict:
    """Priced from the ledger's real 'AI image check' calls (one call = one item);
    the token constants only cover a first-ever run."""
    from services.analytics.ai_cost import step_call_stats
    s = step_call_stats("AI image check")
    if s:
        cost, basis = count * s["avg_cost_usd"], s["basis"]
        low, high = count * s["p10"], count * s["p90"]
    else:
        cost = count * ((AVG_INPUT_TOKENS / 1000) * PRICE["input"] + (AVG_OUTPUT_TOKENS / 1000) * PRICE["output"])
        basis, low, high = "defaults (no history yet)", None, None
    return {"candidate_count": count, "model": CLAUDE_MODEL,
            "cost_usd_est": round(cost, 4), "cost_basis": basis,
            **({"cost_usd_low": round(low, 4), "cost_usd_high": round(high, 4)} if low is not None else {}),
            "duration_ms_est": int(count * AVG_LATENCY_MS / MAX_WORKERS)}
