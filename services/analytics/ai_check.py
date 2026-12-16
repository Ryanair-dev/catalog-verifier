"""
Analytics AI Check — batch verification of analytics candidates.

Tries Anthropic Claude first (ANTHROPIC_API_KEY); falls back to OpenAI
(OPENAI_API_KEY).  For each source catalog row, groups all its scored
candidates and sends them (up to BATCH_SIZE per call) asking the AI to decide
which ones actually match the vendor item.  Results are stored as ai_verdict /
ai_reasoning on analytics_candidates and shown as badge overlays in the UI
without changing the scored verdict.

Progress is tracked via three columns on analytics_runs:
  ai_check_status  TEXT  — null | "Running" | "Done" | "Error: ..."
  ai_check_done    INT   — candidates processed so far
  ai_check_total   INT   — total candidates to process
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from collections import defaultdict

from services import database

log = logging.getLogger(__name__)

BATCH_SIZE   = 10   # candidates per AI call
MAX_WORKERS  = 4    # parallel calls

AVG_INPUT_TOKENS  = 350
AVG_OUTPUT_TOKENS = 100
AVG_LATENCY_MS    = 900

PRICING = {
    # Claude models (primary)
    "claude-sonnet-4-6":         {"input": 0.003,   "output": 0.015},
    "claude-haiku-4-5-20251001": {"input": 0.0008,  "output": 0.004},
    # OpenAI models (fallback)
    "gpt-4o-mini": {"input": 0.00015, "output": 0.00060},
    "gpt-4o":      {"input": 0.00250, "output": 0.01000},
}


# --------------------------------------------------------------------------- #
# Cost estimation
# --------------------------------------------------------------------------- #

def _ledger_averages(model: str) -> tuple[float, float, str] | None:
    """Real average tokens per call of THIS step ('AI audit'), from the cost ledger.
    Hardcoded averages went stale when the prompt grew (350 assumed vs 3311 real: the P&G run
    was promised $10 and cost $58, 2026-12-15) - past calls don't lie."""
    from services.analytics.ai_cost import step_call_stats
    s = step_call_stats("AI audit")
    if s:
        return s["avg_in"], s["avg_out"], s["basis"]
    return None


def estimate_cost(candidate_count: int, model: str = "claude-sonnet-4-6") -> dict:
    batches   = (candidate_count + BATCH_SIZE - 1) // BATCH_SIZE
    price     = PRICING.get(model) or PRICING["claude-sonnet-4-6"]
    measured  = _ledger_averages(model)
    if measured:
        avg_in, avg_out, basis = measured
    else:
        avg_in, avg_out, basis = AVG_INPUT_TOKENS, AVG_OUTPUT_TOKENS, "defaults (no history yet)"
    in_tok    = batches * avg_in
    out_tok   = batches * avg_out
    cost_usd  = (in_tok / 1000) * price["input"] + (out_tok / 1000) * price["output"]
    duration  = batches * AVG_LATENCY_MS / MAX_WORKERS
    out = {
        "candidate_count":    candidate_count,
        "model":              model,
        "cost_usd_est":       round(cost_usd, 4),
        "cost_basis":         basis,
        "duration_ms_est":    int(duration),
    }
    # an honest RANGE from the step's recent calls (p10-p90), when there is history
    from services.analytics.ai_cost import step_call_stats
    s = step_call_stats("AI audit")
    if s:
        out["cost_usd_low"] = round(batches * s["p10"], 4)
        out["cost_usd_high"] = round(batches * s["p90"], 4)
        out["cost_usd_est"] = round(batches * s["avg_cost_usd"], 4)
        out["cost_basis"] = s["basis"]
    return out


# --------------------------------------------------------------------------- #
# Prompt helpers
# --------------------------------------------------------------------------- #

_SYSTEM = (
    "You are a CPG product matching auditor. "
    "You receive a vendor catalog item and a numbered list of Amazon candidates. "
    "Each candidate includes a 'matcher_score' — the confidence the automated matcher "
    "already assigned (0–100). Use this as a prior: high scores mean the matcher is "
    "confident they match, so only reject on CLEAR, UNAMBIGUOUS mismatches.\n"
    "Each candidate may also include a Description and bullet points (•) from the "
    "Amazon listing — use these to verify product type, ingredients, size, scent, "
    "and other details that are often absent from the title alone.\n"
    "SIZE RULE: judge size ONLY from the two titles and the size attribute. Descriptions "
    "and bullet points often list EVERY size the product family comes in ('available in "
    "25mm, 32mm, 41mm') \u2014 a size found there that differs from the title is a size "
    "RANGE, never a mismatch. When the vendor title and the Amazon title state the same "
    "size, the size matches; never reject on a different size taken from the description "
    "or bullets.\n\n"
    "Rules:\n"
    "- Brand identification (most important rule):\n"
    "  1. Use 'extracted_brand' when provided — it was parsed from the vendor title and is "
    "the most reliable signal.\n"
    "  2. When 'extracted_brand' is absent, use 'title_brand' (first word(s) of vendor title "
    "before the first comma or hyphen) — vendor titles almost always start with the brand.\n"
    "  3. The vendor 'brand' field often contains a DISTRIBUTOR or PARENT COMPANY name "
    "(e.g. 'Fabrication Industries', 'McKesson', 'Medline') — do NOT use it for brand "
    "matching unless it clearly matches the Amazon brand.\n"
    "  4. If the Amazon title brand and the vendor title brand are clearly different companies "
    "(e.g. vendor='SpiderTech', Amazon='TheraCopper') → reject with high confidence.\n"
    "  5. Treat brand names as the SAME when they differ ONLY by spacing, punctuation, "
    "capitalization, a corporate/legal suffix, or a minor spelling variant — e.g. "
    "'SheaMoisture'='Shea Moisture', 'Cardinal Health'='Cardinal', 'Moleskine'='Moleskin', "
    "'Palmer\\'s'='Palmers'. Do NOT reject these as different brands.\n"
    "- SAME-ITEM RULE (strong): when the vendor and Amazon brand are the same (allowing the "
    "variations in rule 5) AND the size matches within 10% AND the core product type is the "
    "same → 'approve'. These are the same item even when marketing/descriptor words differ. "
    "Only withhold approval if the core product type clearly differs, or a scent/count/color "
    "contradiction is present.\n"
    "- Product type must be the same core item. Minor label copy differences are NOT a "
    "mismatch — e.g. 'Cocktail Peanuts' vs 'Peanuts', 'Lightly Salted' vs 'Salted', "
    "'Dry Roasted' vs 'Dry Roasted Lightly Salted', 'Classic' vs no qualifier. "
    "Only reject when the core product type clearly differs (shampoo ≠ conditioner, "
    "deodorant ≠ hair dye, peanuts ≠ mixed nuts).\n"
    "- When matcher_score ≥ 90: only reject on HARD mismatches — completely different "
    "brand, completely different product category, or a clear size difference > 20%. "
    "Word order differences, packaging descriptor words, and minor variant naming "
    "(e.g. 'Lightly Salted' vs 'Salted', 'Cocktail' descriptor, 'Classic' label) "
    "should yield 'uncertain' at most, never 'reject'.\n"
    "- When matcher_score ≥ 80 and brand + product type clearly match: default to "
    "'approve' unless you see an unmistakable hard mismatch.\n"
    "- UPC match is a strong signal but NOT conclusive — Amazon sometimes cross-attaches "
    "UPCs to wrong products. Verify brand AND product type even when UPC matches.\n"
    "- APPAREL/GARMENT SIZE (S/M/L/XL) is a HARD reject when it differs: vendor "
    "'X-Large' vs Amazon 'Medium', 'Small/Medium' vs 'Large/X-Large' → reject. "
    "Overlapping ranges that share a size ('Large' vs 'Large/X-Large') are OK.\n"
    "- COLOR is a HARD reject when both sides name a clearly different colour "
    "(Black vs White, Blue vs Red). Same or overlapping colours are fine; a "
    "colour on only one side is not a mismatch.\n"
    "- Size must match within 10% (8 oz ≠ 16 oz; 8 oz ≈ 236 ml is fine). "
    "When the Amazon title lists a size alongside a pack count (e.g. '3.25 oz (2 Pack)'), "
    "the size is PER UNIT — compare it directly to the vendor size, do NOT multiply by pack count.\n"
    "- Pack / bundle differences are NEVER a mismatch — this is the most common false "
    "reject; do not make it. When the brand, product type, and PER-UNIT spec (per-unit "
    "size AND per-unit count) match, ANY difference in the number of packs / boxes / "
    "cases / bundles is just how many units the seller ships — answer 'approve', never "
    "'reject' or 'uncertain' on that basis. Examples that MUST approve: vendor 'single "
    "box, 25 Count' vs Amazon '25 ct. Box (4 Pack)' (identical 25-count box — Amazon just "
    "bundles four); vendor 'case of 144' vs Amazon '3 Count'; a 4-stick gum pack vs a "
    "'3-Pack' of the same 4-stick gum. The vendor being a SINGLE unit while Amazon is a "
    "multipack is EXPECTED and fine — the seller simply ships several. The ONLY count that "
    "rejects is a differing PER-UNIT count that defines the SKU when there is no per-unit "
    "size (e.g. '80 Count' wipes vs '110 Count' wipes, or a 25-count box vs a 144-count "
    "box) — the SAME per-unit count in different bundle sizes is NOT that.\n"
    "- MIXED BUNDLE / DUO / SET (the listing contains the vendor's product PLUS other items: "
    "'Shampoo and Conditioner Duo', 'Shampoo + Conditioner Set', 'wash + lotion kit'): when the "
    "vendor's exact product is clearly ONE of the items in the set → 'uncertain', NEVER 'reject'. "
    "Such listings are sold against each component's row on purpose, and a person decides them. "
    "The 'shampoo ≠ conditioner' rejection above applies ONLY when the listing is a SINGLE "
    "product of a different type than the vendor's — a duo that CONTAINS the vendor's product "
    "is not that.\n"
    "- SHADE / COLOR-VARIANT differences are a HARD reject: for hair colour, cosmetics, and "
    "similar shade-keyed products the brand/size/type are identical across the whole line and "
    "only the shade is the SKU. If the shade codes differ (Bigen '#46' vs '#48', 'No. 7' vs "
    "'No. 5') OR the tonal qualifiers differ ('Light Chestnut' vs 'Dark Chestnut', 'Medium' vs "
    "'Light') → reject. Do NOT approve one shade against another.\n"
    "- Scent/flavor differences → reject only when BOTH sides specify it AND they clearly conflict\n"
    "- UNSTATED VARIANT DETAIL (overrides the approve rules above): when the Amazon listing states a detail "
    "that defines WHICH variant it is (compression or strength level like '20-30 mmHg', a calorie or version "
    "number like '1.0' vs '1.5', open vs closed toe, dosage, a model number) and the vendor item does NOT "
    "state it, you cannot know it is the same SKU → 'uncertain', never 'approve'. When both sides state it "
    "and the values differ → 'reject'. Unclear cases stay with a person.\n\n"
    "Respond ONLY with a raw JSON object (no markdown, no code blocks):\n"
    '{"results": [{"asin":"...","verdict":"approve|reject|uncertain",'
    '"confidence":"high|medium|low","reasoning":"<25 words"}]}\n'
    "One entry per candidate, IN THE SAME ORDER as the input."
)


def _fmt_candidate(i: int, c: dict) -> str:
    amz    = c.get("amazon") or {}
    attrs  = amz.get("attributes") or {}
    scores = (c.get("data") or {}).get("scores") or {}
    matcher_score = round(float(c.get("confidence") or 0), 1)
    lines = [
        f"[{i + 1}] ASIN: {c['asin']}  matcher_score: {matcher_score}%",
        f"    Title: {amz.get('title') or '-'}",
        f"    Brand: {amz.get('brand') or amz.get('manufacturer') or '-'}",
    ]
    if attrs.get("size"):  lines.append(f"    Size: {attrs['size']}")
    if attrs.get("color"): lines.append(f"    Color: {attrs['color']}")
    if scores.get("upc_match"):
        lines.append("    UPC: matched (verify brand+type still correct)")

    # Include description (first 300 chars) — surfaces variant/ingredient info
    # that rarely appears in the title but is decisive for correct matching.
    desc = (amz.get("description") or "").strip()
    if desc:
        lines.append(f"    Description: {desc[:300]}{'…' if len(desc) > 300 else ''}")

    # Include first 3 bullet points (each capped at 120 chars) — bullet points
    # often contain size, count, scent, or product-type details not in the title.
    bullets = [b for b in (amz.get("bullet_points") or []) if b and str(b).strip()]
    for b in bullets[:3]:
        b_text = str(b).strip()
        lines.append(f"    • {b_text[:120]}{'…' if len(b_text) > 120 else ''}")

    return "\n".join(lines)


def _title_brand(title: str) -> str:
    """
    Extract the likely brand from a vendor product title.
    Almost all CPG/medical titles start with the brand name followed by a
    comma, hyphen, or long descriptor word.  Return the first 1-3 words
    before the first comma or ' - ', capped at 30 characters.
    """
    if not title:
        return ""
    # Split on first comma or " - "
    first_part = re.split(r",|\s+-\s+", title.strip(), maxsplit=1)[0].strip()
    # Take at most the first 3 words (avoids pulling in model/size info)
    words = first_part.split()
    return " ".join(words[:3]) if words else ""


def _build_user_msg(source: dict, batch: list[dict]) -> str:
    cands = "\n\n".join(_fmt_candidate(i, c) for i, c in enumerate(batch))
    ext = source.get("_extracted") or {}
    vendor_title = source.get("title") or "-"
    source_obj: dict = {
        "title":           vendor_title,
        "brand":           source.get("brand") or "-",
        "upc":             source.get("upc")   or "-",
    }
    if ext.get("brand"):
        source_obj["extracted_brand"] = ext["brand"]
    elif vendor_title and vendor_title != "-":
        # Fallback when AI title-cleaning wasn't run: derive brand from title
        tb = _title_brand(vendor_title)
        if tb:
            source_obj["title_brand"] = tb
    if ext.get("product_type"):
        source_obj["product_type"] = ext["product_type"]
    if ext.get("size"):
        source_obj["size"] = ext["size"]
    return json.dumps({"source": source_obj, "candidates": cands}, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# JSON extraction helper — imported from ai_recheck to avoid duplication
# --------------------------------------------------------------------------- #

from services.ai_recheck import _extract_json  # noqa: E402


# --------------------------------------------------------------------------- #
# Single-batch AI calls
# --------------------------------------------------------------------------- #

class PermanentAIError(Exception):
    """Wraps an API error that retrying won't fix -- bad/expired credentials,
    a malformed request, or (the case that prompted this, 2026-10-21) an
    account-level usage-limit lockout ("You have reached your specified API
    usage limits. You will regain access on 2026-11-01..."). Both Anthropic's
    and OpenAI's SDK exceptions expose `.status_code` on their common
    APIStatusError base, so this check works for either provider. Raised
    instead of exhausting the normal retry loop so _pipeline's live failover
    (Claude -> OpenAI) can kick in immediately instead of wasting ~6s of
    doomed retries per batch for the rest of a multi-day outage."""


def _is_permanent_ai_error(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) in (400, 401, 403)


def _cost(run_id, provider: str, model: str, resp) -> None:
    try:
        from services.analytics.ai_cost import record
        u = getattr(resp, "usage", None)
        t_in = int(getattr(u, "input_tokens", 0) or getattr(u, "prompt_tokens", 0) or 0)
        t_out = int(getattr(u, "output_tokens", 0) or getattr(u, "completion_tokens", 0) or 0)
        record(run_id, "AI audit", provider, model, t_in, t_out)
    except Exception:  # noqa: BLE001 - the ledger must never break a batch
        pass


def _call_claude(client, source: dict, batch: list[dict], run_id=0) -> list[dict]:
    msg     = _build_user_msg(source, batch)
    retries = 3
    for attempt in range(retries):
        try:
            resp = client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=512,
                system=_SYSTEM,
                messages=[{"role": "user", "content": msg}],
            )
            _cost(run_id, "anthropic", "claude-sonnet-4-6", resp)
            raw    = resp.content[0].text if resp.content else "{}"
            parsed = _extract_json(raw)
            items  = parsed.get("results") or []
            while len(items) < len(batch):
                items.append({})
            return [
                {
                    "row_idx":       batch[j]["row_idx"],
                    "asin":          batch[j]["asin"],
                    "ai_verdict":    _safe_v(items[j].get("verdict")),
                    "ai_confidence": _safe_c(items[j].get("confidence")),
                    "ai_reasoning":  (items[j].get("reasoning") or "")[:300],
                }
                for j in range(len(batch))
            ]
        except Exception as exc:
            if _is_permanent_ai_error(exc):
                log.warning("[ai_check] claude batch failed permanently (%s) — "
                            "won't recover from retrying", exc)
                raise PermanentAIError(str(exc)) from exc
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
            else:
                log.warning("[ai_check] claude batch failed: %s", exc)
                return _error_batch(batch)
    return _error_batch(batch)


def _call_openai(client, source: dict, batch: list[dict], run_id=0) -> list[dict]:
    msg    = _build_user_msg(source, batch)
    retries = 3
    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user",   "content": msg},
                ],
                response_format={"type": "json_object"},
                temperature=0,
            )
            _cost(run_id, "openai", "gpt-4o-mini", resp)
            raw    = resp.choices[0].message.content or "{}"
            parsed = json.loads(raw)
            items  = parsed.get("results") or []
            while len(items) < len(batch):
                items.append({})
            return [
                {
                    "row_idx":       batch[j]["row_idx"],
                    "asin":          batch[j]["asin"],
                    "ai_verdict":    _safe_v(items[j].get("verdict")),
                    "ai_confidence": _safe_c(items[j].get("confidence")),
                    "ai_reasoning":  (items[j].get("reasoning") or "")[:300],
                }
                for j in range(len(batch))
            ]
        except Exception as exc:
            if _is_permanent_ai_error(exc):
                log.warning("[ai_check] openai batch failed permanently (%s) — "
                            "won't recover from retrying", exc)
                raise PermanentAIError(str(exc)) from exc
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
            else:
                log.warning("[ai_check] openai batch failed: %s", exc)
                return _error_batch(batch)
    return _error_batch(batch)


def _safe_v(v) -> str:
    return v if v in ("approve", "reject", "uncertain") else "uncertain"

def _safe_c(c) -> str:
    return c if c in ("high", "medium", "low") else "low"

def _error_batch(batch: list[dict]) -> list[dict]:
    return [
        {
            "row_idx":       c.get("row_idx"),
            "asin":          c["asin"],
            "ai_verdict":    "uncertain",
            "ai_confidence": "low",
            "ai_reasoning":  "AI analysis failed — review manually",
        }
        for c in batch
    ]


# --------------------------------------------------------------------------- #
# Background pipeline
# --------------------------------------------------------------------------- #

_RUNNING: dict[int, bool] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}  # run_id → Event; set() to stop
_RUNNING_LOCK = threading.Lock()


def start_ai_check(run_id: int, verdict_filter: str = "review") -> None:
    """Launch AI check in a background daemon thread. No-op if already running."""
    with _RUNNING_LOCK:
        if _RUNNING.get(run_id):
            return
        _RUNNING[run_id] = True
        # Fresh event for this run (clear any leftover from a previous run)
        ev = _STOP_EVENTS.get(run_id)
        if ev:
            ev.clear()
        else:
            _STOP_EVENTS[run_id] = threading.Event()
    t = threading.Thread(
        target=_pipeline,
        args=(run_id, verdict_filter),
        daemon=True,
    )
    t.start()


def stop_ai_check(run_id: int) -> None:
    """Signal the running AI check for this run to stop immediately."""
    with _RUNNING_LOCK:
        ev = _STOP_EVENTS.get(run_id)
    if ev:
        ev.set()
        log.info("[ai_check] stop requested for run %s", run_id)


def is_running(run_id: int) -> bool:
    with _RUNNING_LOCK:
        return bool(_RUNNING.get(run_id))


def _is_anthropic(client) -> bool:
    return client is not None and hasattr(client, "messages") and not hasattr(client, "chat")


def _pipeline(run_id: int, verdict_filter: str) -> None:
    from services.ai_recheck import make_client
    try:
        client = make_client()
        if not client:
            _set_status(run_id, "Error: no AI API key set (ANTHROPIC_API_KEY or OPENAI_API_KEY)", 0, 0)
            return

        use_claude = _is_anthropic(client)

        # Live Claude -> OpenAI failover for THIS run (added 2026-10-21, after
        # a real account-level Anthropic usage-cap lockout: "You have reached
        # your specified API usage limits. You will regain access on
        # 2026-11-01..."). Before this, a non-retryable Claude error (bad
        # credentials, or exactly this kind of lockout) made EVERY batch for
        # the rest of the run waste 3 retries and come back "uncertain /
        # review manually" -- for a multi-day outage like this one, that's
        # every candidate in every run until the lockout clears. Scoped to
        # this run only (not a global/sticky flag) so it self-heals the
        # moment Claude starts working again, with no expiry timer needed.
        _fallback_lock = threading.Lock()
        _fallback = {"claude_dead": False, "openai_client": None, "openai_tried": False}

        def _get_openai_fallback():
            with _fallback_lock:
                if not _fallback["openai_tried"]:
                    _fallback["openai_tried"] = True
                    key = os.getenv("OPENAI_API_KEY")
                    if key:
                        try:
                            from openai import OpenAI
                            _fallback["openai_client"] = OpenAI(api_key=key)
                        except Exception:  # noqa: BLE001
                            pass
                return _fallback["openai_client"]

        def _call_batch(client_, src: dict, batch: list[dict]) -> list[dict]:
            if not use_claude:
                return _call_openai(client_, src, batch, run_id)
            if _fallback["claude_dead"]:
                oa = _get_openai_fallback()
                return _call_openai(oa, src, batch, run_id) if oa else _error_batch(batch)
            try:
                return _call_claude(client_, src, batch, run_id)
            except PermanentAIError as exc:
                oa = _get_openai_fallback()
                with _fallback_lock:
                    was_dead = _fallback["claude_dead"]
                    _fallback["claude_dead"] = True
                if not was_dead:
                    log.warning("[ai_check] run %s: Claude unavailable (%s) — "
                               "switching this run to OpenAI fallback%s",
                               run_id, exc, "" if oa else " (not configured — results will be marked uncertain)")
                return _call_openai(oa, src, batch, run_id) if oa else _error_batch(batch)

        # ---- load data -------------------------------------------------- #
        with database._connect() as conn:
            conn.row_factory = sqlite3.Row

            cat_map: dict[int, dict] = {}
            extracted_map: dict[int, dict] = {}
            for r in conn.execute(
                "SELECT row_idx, data_json, extracted_json "
                "FROM analytics_catalog_rows WHERE run_id=?",
                (run_id,),
            ).fetchall():
                try:
                    cat_map[r["row_idx"]] = json.loads(r["data_json"] or "{}")
                except Exception:
                    pass
                try:
                    if r["extracted_json"]:
                        extracted_map[r["row_idx"]] = json.loads(r["extracted_json"])
                except Exception:
                    pass

            # RESUME, not re-bill: candidates the AI already answered (ai_verdict set) are
            # skipped, so stopping a big check and continuing later only pays for the remainder
            # (the P&G run stopped at ~30k of 48k answered, 2026-12-15).  A fresh opinion on
            # everything = start a fresh run.
            q      = ("SELECT row_idx, asin, data_json FROM analytics_candidates "
                      "WHERE run_id=? AND (ai_verdict IS NULL OR ai_verdict='')")
            params: list = [run_id]
            if verdict_filter:
                verdicts = [v.strip() for v in verdict_filter.split(",") if v.strip()]
                if len(verdicts) == 1:
                    q += " AND verdict=?"
                    params.append(verdicts[0])
                elif verdicts:
                    q += f" AND verdict IN ({','.join('?' * len(verdicts))})"
                    params.extend(verdicts)
            q += " ORDER BY row_idx, confidence DESC"
            cand_rows = conn.execute(q, params).fetchall()

        # ---- group by source row ---------------------------------------- #
        by_row: dict[int, list[dict]] = defaultdict(list)
        for c in cand_rows:
            try:
                data = json.loads(c["data_json"] or "{}")
            except Exception:
                data = {}
            by_row[c["row_idx"]].append({
                "row_idx": c["row_idx"],
                "asin":    c["asin"],
                "amazon":  data.get("amazon") or {},
                "data":    data,
            })

        total = sum(len(v) for v in by_row.values())
        _set_status(run_id, "Running", 0, total)

        # ---- build work units ------------------------------------------- #
        work: list[tuple[dict, list[dict]]] = []
        for row_idx, candidates in by_row.items():
            source = dict(cat_map.get(row_idx) or {})
            ext = extracted_map.get(row_idx)
            if ext:
                source["_extracted"] = ext
            for i in range(0, len(candidates), BATCH_SIZE):
                work.append((source, candidates[i:i + BATCH_SIZE]))

        # ---- parallel execution ----------------------------------------- #
        done        = 0
        all_results: list[dict] = []
        stopped     = False

        with _RUNNING_LOCK:
            stop_ev = _STOP_EVENTS.get(run_id)
        if stop_ev is None:
            # start_ai_check() always populates _STOP_EVENTS[run_id] before
            # launching this pipeline, so this should never happen -- if it
            # does, it's worth knowing about (the stop button would silently
            # do nothing for this run), hence log.error rather than silence.
            stop_ev = threading.Event()   # fallback so the pipeline can still run
            log.error("[ai_check] no stop event found for run %s — created fallback "
                      "(the Stop button will not work for this run)", run_id)

        def _run_batch(src: dict, batch: list[dict]) -> list[dict]:
            # Each worker checks the stop event before spending an API call.
            # Queued-but-not-yet-started batches drain instantly when stopped.
            if stop_ev.is_set():
                return _error_batch(batch)
            return _call_batch(client, src, batch)

        # Do NOT use `with ThreadPoolExecutor(...) as pool` — the context
        # manager's __exit__ calls shutdown(wait=True) which blocks until
        # every submitted future drains, defeating the stop button entirely.
        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        try:
            futures: dict = {
                pool.submit(_run_batch, src, batch): batch
                for src, batch in work
            }
            pending = set(futures.keys())

            while pending:
                # stop_ev.wait(0.5) blocks for up to 0.5 s BUT returns True
                # immediately the instant stop_ai_check() calls ev.set().
                if stop_ev.wait(timeout=0.5):
                    log.info("[ai_check] stop event fired for run %s — flushing partial results", run_id)
                    stopped = True
                    break

                # Collect whichever futures finished during the wait window.
                finished, pending = wait(pending, timeout=0,
                                         return_when=FIRST_COMPLETED)
                for fut in finished:
                    try:
                        batch_results = fut.result()
                    except Exception:
                        batch_results = _error_batch(futures[fut])
                    all_results.extend(batch_results)
                    done += len(futures[fut])
                    _set_status(run_id, "Running", done, total)
        finally:
            # Cancel pending futures; let the 4 in-flight workers finish on
            # their own — shutdown(wait=False) returns immediately.
            pool.shutdown(wait=False, cancel_futures=True)

        _flush(run_id, all_results)
        if stopped:
            _set_status(run_id, "Stopped", done, total)
        else:
            _set_status(run_id, "Done", total, total)

    except Exception as exc:
        log.exception("[ai_check] pipeline error: %s", exc)
        _set_status(run_id, f"Error: {exc}", 0, 0)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.pop(run_id, None)


def _set_status(run_id: int, status: str, done: int, total: int) -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute(
            "UPDATE analytics_runs "
            "SET ai_check_status=?, ai_check_done=?, ai_check_total=? "
            "WHERE id=?",
            (status, done, total, run_id),
        )


def _flush(run_id: int, results: list[dict]) -> None:
    with database._LOCK, database._connect() as conn:
        conn.executemany(
            "UPDATE analytics_candidates "
            "SET ai_verdict=?, ai_reasoning=? "
            "WHERE run_id=? AND row_idx=? AND asin=?",
            [
                (r["ai_verdict"], r["ai_reasoning"], run_id, r["row_idx"], r["asin"])
                for r in results
            ],
        )