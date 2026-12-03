"""
AI image check of APPROVED candidates — the listing's photos against the vendor row's text.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from services import database

log = logging.getLogger(__name__)

MAX_IMAGES   = 3     # the main image is often a collage or another variant: judge from several
MAX_WORKERS  = 3
CLAUDE_MODEL = os.getenv("VISION_MODEL") or "claude-haiku-4-5-20251001"
OPENAI_MODEL = "gpt-4o-mini"

# rough, for the estimate shown before starting: ~1300 tokens per image + the text
AVG_INPUT_TOKENS, AVG_OUTPUT_TOKENS, AVG_LATENCY_MS = 4300, 60, 1500
PRICE = {"input": 0.0008, "output": 0.004}        # Claude Haiku, per 1K tokens

_RUNNING: dict[int, threading.Thread] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}
_RUNNING_LOCK = threading.Lock()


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
    """The approval already rests on a matching barcode: the safe case, not worth a vision call."""
    signals = scores.get("signals") or {}
    try:
        if float(signals.get("upc") or 0) >= 1:
            return True
    except (TypeError, ValueError):
        pass
    reasons = " ".join(str(r) for r in (scores.get("reasons") or []))
    return "brand+upc" in reasons or "upc_confirmed" in reasons


def _pack_line(scores: dict) -> str:
    try:
        n = int((scores.get("pack") or {}).get("multiplier") or 1)
    except (TypeError, ValueError):
        n = 1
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


def eligible_items(run_id: int) -> list[dict]:
    """One work item per approved, non-barcode pair: vendor text, pack note, photo links, cache key."""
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
        if _barcode_confirmed(scores):
            continue
        src = sources.get(int(c["row_idx"])) or {}
        amazon = data.get("amazon") or {}
        images = [u for u in (amazon.get("images") or []) if isinstance(u, str)][:MAX_IMAGES]
        text = _vendor_text(src)
        pack = _pack_line(scores)
        items.append({
            "row_idx": int(c["row_idx"]), "asin": c["asin"],
            "vendor_text": text, "pack_line": pack, "images": images,
            "cache_key": hashlib.sha1("|".join([CLAUDE_MODEL, text, pack] + images).encode()).hexdigest(),
        })
    return items


def count_eligible(run_id: int) -> int:
    return len(eligible_items(run_id))


def estimate_cost(count: int) -> dict:
    cost = count * ((AVG_INPUT_TOKENS / 1000) * PRICE["input"] + (AVG_OUTPUT_TOKENS / 1000) * PRICE["output"])
    return {"candidate_count": count, "model": CLAUDE_MODEL,
            "cost_usd_est": round(cost, 4),
            "duration_ms_est": int(count * AVG_LATENCY_MS / MAX_WORKERS)}


# --------------------------------------------------------------------------- #
# The one narrow question
# --------------------------------------------------------------------------- #

_SYSTEM = (
    "You audit product photos for a catalog-matching tool. You get ONE vendor item (text) and the photos of "
    "ONE Amazon listing that the tool has already matched to it. Answer one question only: do these photos "
    "show that product and that version of it?\n"
    "Rules:\n"
    "- A multipack photo showing several of the vendor's item is the SAME product.\n"
    "- The first photo is often a collage of all flavors or shows another variant of the family: judge from "
    "ALL photos together, and from the one that clearly shows what is sold.\n"
    "- Old vs new packaging of the same product is the SAME ('packaging differs, product looks the same').\n"
    "- 'different' is for a clearly other product or other version: another form (spray vs foam vs gel vs "
    "cream vs patch), another named variant (Overnight vs regular, a bundle of two products, another count "
    "printed on the box when the pack note does not explain it).\n"
    "- When the photos cannot settle it (generic shot, shared stock photo, unreadable), answer cant_tell.\n"
    "Respond ONLY with raw JSON (no markdown): "
    '{"verdict":"same|different|cant_tell","reason":"<20 words"}'
)


def _user_text(item: dict) -> str:
    out = item["vendor_text"]
    if item["pack_line"]:
        out += "\n" + item["pack_line"]
    out += "\nThe listing's photos follow."
    return out


# --------------------------------------------------------------------------- #
# Single-pair AI calls (Claude first, OpenAI fallback — same shape as ai_check)
# --------------------------------------------------------------------------- #

from services.analytics.ai_check import PermanentAIError, _is_permanent_ai_error  # noqa: E402
from services.ai_recheck import _extract_json  # noqa: E402


def _make_client():
    key = os.getenv("ANTHROPIC_API_KEY")
    if key:
        try:
            import anthropic
            return anthropic.Anthropic(api_key=key), True
        except Exception as exc:  # noqa: BLE001
            log.warning("[vision] anthropic client failed (%s), trying OpenAI", exc)
    key = os.getenv("OPENAI_API_KEY")
    if key:
        try:
            from openai import OpenAI
            return OpenAI(api_key=key), False
        except Exception as exc:  # noqa: BLE001
            log.warning("[vision] openai client failed: %s", exc)
    return None, False


def _parse(raw: str) -> tuple[str, str]:
    parsed = _extract_json(raw or "{}") or {}
    v = parsed.get("verdict")
    if v not in ("same", "different", "cant_tell"):
        v = "cant_tell"
    return v, str(parsed.get("reason") or "")[:200]


def _call_claude(client, item: dict) -> tuple[str, str]:
    content: list[dict] = [{"type": "text", "text": _user_text(item)}]
    for u in item["images"]:
        content.append({"type": "image", "source": {"type": "url", "url": u}})
    for attempt in range(2):
        try:
            resp = client.messages.create(model=CLAUDE_MODEL, max_tokens=120, system=_SYSTEM,
                                          messages=[{"role": "user", "content": content}],
                                          timeout=90.0)        # a hanging call froze a run at 2/4 (02.12)
            return _parse(resp.content[0].text if resp.content else "{}")
        except Exception as exc:  # noqa: BLE001
            if _is_permanent_ai_error(exc):
                raise PermanentAIError(str(exc)) from exc
            if attempt == 0:
                time.sleep(2)
            else:
                log.warning("[vision] claude call failed: %s", exc)
                return "error", str(exc)[:200]
    return "error", "retries exhausted"


def _call_openai(client, item: dict) -> tuple[str, str]:
    content: list[dict] = [{"type": "text", "text": _user_text(item)}]
    for u in item["images"]:
        content.append({"type": "image_url", "image_url": {"url": u}})
    for attempt in range(2):
        try:
            resp = client.chat.completions.create(
                model=OPENAI_MODEL, temperature=0, max_tokens=120,
                messages=[{"role": "system", "content": _SYSTEM}, {"role": "user", "content": content}],
                timeout=90.0)
            return _parse(resp.choices[0].message.content or "{}")
        except Exception as exc:  # noqa: BLE001
            if _is_permanent_ai_error(exc):
                raise PermanentAIError(str(exc)) from exc
            if attempt == 0:
                time.sleep(2)
            else:
                log.warning("[vision] openai call failed: %s", exc)
                return "error", str(exc)[:200]
    return "error", "retries exhausted"


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #

def _cache_get(conn, asin: str, key: str):
    row = conn.execute("SELECT verdict, reason FROM vision_cache WHERE asin=? AND prompt_hash=?",
                       (asin, key)).fetchone()
    return (row[0], row[1] or "") if row else None


def _cache_put(conn, asin: str, key: str, verdict: str, reason: str) -> None:
    conn.execute("INSERT OR REPLACE INTO vision_cache (asin, prompt_hash, verdict, reason, model) "
                 "VALUES (?,?,?,?,?)", (asin, key, verdict, reason, CLAUDE_MODEL))


# --------------------------------------------------------------------------- #
# Start / stop / pipeline (the ai_check pattern)
# --------------------------------------------------------------------------- #

def start_vision_check(run_id: int) -> None:
    with _RUNNING_LOCK:
        if run_id in _RUNNING:
            return
        _STOP_EVENTS[run_id] = threading.Event()
        t = threading.Thread(target=_pipeline, args=(run_id,), daemon=True, name=f"vision-{run_id}")
        _RUNNING[run_id] = t
    t.start()


def stop_vision_check(run_id: int) -> None:
    with _RUNNING_LOCK:
        ev = _STOP_EVENTS.get(run_id)
    if ev:
        ev.set()


def is_running(run_id: int) -> bool:
    with _RUNNING_LOCK:
        t = _RUNNING.get(run_id)
    return bool(t and t.is_alive())


def _set_status(run_id: int, status: str, done: int, total: int) -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute("UPDATE analytics_runs SET image_check_status=?, image_check_done=?, image_check_total=? "
                     "WHERE id=?", (status, done, total, run_id))


def _store(run_id: int, row_idx: int, asin: str, verdict: str, reason: str) -> None:
    with database._LOCK, database._connect() as conn:
        conn.execute("UPDATE analytics_candidates SET image_verdict=?, image_reason=? "
                     "WHERE run_id=? AND row_idx=? AND asin=?", (verdict, reason, run_id, row_idx, asin))


def _check_one(client, use_claude: bool, item: dict) -> tuple[str, str]:
    if not item["images"]:
        return "no_image", ("No photo links saved for this listing (the run was searched before the image "
                            "update) - run a new search to fetch them.")
    with database._connect() as conn:
        hit = _cache_get(conn, item["asin"], item["cache_key"])
    if hit:
        return hit
    verdict, reason = (_call_claude if use_claude else _call_openai)(client, item)
    if verdict in ("same", "different", "cant_tell"):
        with database._LOCK, database._connect() as conn:
            _cache_put(conn, item["asin"], item["cache_key"], verdict, reason)
    return verdict, reason


def _pipeline(run_id: int) -> None:
    try:
        items = eligible_items(run_id)
        total, done = len(items), 0
        if not total:
            _set_status(run_id, "Done: nothing to check (no approved pairs without a barcode match)", 0, 0)
            return
        client, use_claude = _make_client()
        if client is None:
            _set_status(run_id, "Error: no AI API key set (ANTHROPIC_API_KEY or OPENAI_API_KEY)", 0, 0)
            return
        _set_status(run_id, "Running", 0, total)
        with _RUNNING_LOCK:
            stop_ev = _STOP_EVENTS.get(run_id) or threading.Event()

        fallback = {"claude_dead": False, "openai": None, "tried": False}
        flock = threading.Lock()

        def _openai_fallback():
            with flock:
                if not fallback["tried"]:
                    fallback["tried"] = True
                    key = os.getenv("OPENAI_API_KEY")
                    if key:
                        try:
                            from openai import OpenAI
                            fallback["openai"] = OpenAI(api_key=key)
                        except Exception:  # noqa: BLE001
                            fallback["openai"] = None
                return fallback["openai"]

        def _run_one(item: dict) -> tuple[dict, str, str]:
            if stop_ev.is_set():
                return item, "", ""
            try:
                if use_claude and not fallback["claude_dead"]:
                    return (item, *_check_one(client, True, item))
                oa = client if not use_claude else _openai_fallback()
                return (item, *_check_one(oa, False, item)) if oa else (item, "error", "no working AI client")
            except PermanentAIError as exc:
                if use_claude:
                    with flock:
                        fallback["claude_dead"] = True
                    oa = _openai_fallback()
                    if oa:
                        log.warning("[vision] Claude unusable (%s) - switching run %s to OpenAI", exc, run_id)
                        try:
                            return (item, *_check_one(oa, False, item))
                        except Exception as exc2:  # noqa: BLE001
                            return item, "error", str(exc2)[:200]
                return item, "error", str(exc)[:200]
            except Exception as exc:  # noqa: BLE001
                return item, "error", str(exc)[:200]

        pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
        stopped = False
        try:
            futures = {pool.submit(_run_one, it): it for it in items}
            pending = set(futures)
            while pending:
                if stop_ev.wait(timeout=0.5):
                    stopped = True
                    break
                finished, pending = wait(pending, timeout=0, return_when=FIRST_COMPLETED)
                for fut in finished:
                    try:
                        item, verdict, reason = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        item, verdict, reason = futures[fut], "error", str(exc)[:200]
                    if verdict:
                        _store(run_id, item["row_idx"], item["asin"], verdict, reason)
                    done += 1
                    _set_status(run_id, "Running", done, total)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        _set_status(run_id, "Stopped" if stopped else "Done", done, total)
    except Exception as exc:  # noqa: BLE001
        log.exception("[vision] pipeline error for run %s", run_id)
        _set_status(run_id, f"Error: {exc}", 0, 0)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.pop(run_id, None)
