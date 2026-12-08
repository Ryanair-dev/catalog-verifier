"""Start / stop / the background pipeline (the ai_check pattern), with both caches in front
of every paid call."""
from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from services import database
from services.analytics.ai_check import PermanentAIError

from . import ai_calls, cache, images
from .items import MAX_WORKERS, eligible_items

log = logging.getLogger(__name__)

_RUNNING: dict[int, threading.Thread] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}
_RUNNING_LOCK = threading.Lock()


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


def _check_one(client, use_claude: bool, item: dict, counters: dict | None = None) -> tuple[str, str]:
    """Answer for one pair: ASIN cache, then the photo-fingerprint cache, then a paid AI call."""
    if not item["images"]:
        return "no_image", ("No photo links saved for this listing (the run was searched before the image "
                            "update) - run a new search to fetch them.")
    with database._connect() as conn:
        hit = cache._cache_get(conn, item["asin"], item["cache_key"])
    if hit:
        if counters is not None:
            counters["cached"] += 1
        return hit
    # photo fingerprints: the same photos + the same question may be answered under another ASIN
    fp_key = cache.fingerprint_key(item)
    with database._connect() as conn:
        hit = cache._fp_get(conn, fp_key)
    if hit:
        with database._LOCK, database._connect() as conn:
            cache._cache_put(conn, item["asin"], item["cache_key"], *hit)
        if counters is not None:
            counters["cached"] += 1
        return hit
    verdict, reason = (ai_calls._call_claude if use_claude else ai_calls._call_openai)(client, item)
    if verdict in ("same", "different", "cant_tell"):
        with database._LOCK, database._connect() as conn:
            cache._cache_put(conn, item["asin"], item["cache_key"], verdict, reason)
            cache._fp_put(conn, fp_key, verdict, reason)
    return verdict, reason


def _pipeline(run_id: int) -> None:
    try:
        items = eligible_items(run_id)
        total, done = len(items), 0
        if not total:
            _set_status(run_id, "Done: nothing to check (no approved pairs without a barcode match)", 0, 0)
            return
        client, use_claude = ai_calls._make_client()
        if client is None:
            _set_status(run_id, "Error: no AI API key set (ANTHROPIC_API_KEY or OPENAI_API_KEY)", 0, 0)
            return
        _set_status(run_id, "Running", 0, total)
        images.clear_memory()               # fresh per check: photos download at most once within it
        with _RUNNING_LOCK:
            stop_ev = _STOP_EVENTS.get(run_id) or threading.Event()

        fallback = {"claude_dead": False, "openai": None, "tried": False}
        flock = threading.Lock()
        counters = {"cached": 0}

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
                    return (item, *_check_one(client, True, item, counters))
                oa = client if not use_claude else _openai_fallback()
                return (item, *_check_one(oa, False, item, counters)) if oa else (item, "error", "no working AI client")
            except PermanentAIError as exc:
                if use_claude:
                    with flock:
                        fallback["claude_dead"] = True
                    oa = _openai_fallback()
                    if oa:
                        log.warning("[vision] Claude unusable (%s) - switching run %s to OpenAI", exc, run_id)
                        try:
                            return (item, *_check_one(oa, False, item, counters))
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
        final = "Stopped" if stopped else f"Done — {done} checked, {counters['cached']} from cache"
        _set_status(run_id, final, done, total)
    except Exception as exc:  # noqa: BLE001
        log.exception("[vision] pipeline error for run %s", run_id)
        _set_status(run_id, f"Error: {exc}", 0, 0)
    finally:
        with _RUNNING_LOCK:
            _RUNNING.pop(run_id, None)
