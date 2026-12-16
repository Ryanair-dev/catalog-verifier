"""AI cleanup for Amazon candidate titles used during matching.

Claude first; a batch Claude cannot answer is cleaned by OpenAI instead (2026-12-03: a host where Claude was
unreachable retried every batch and the whole step died - now the step finishes and the run page says who did
the work).  After 3 failed Claude batches the rest go straight to OpenAI.  With no ANTHROPIC_API_KEY at all,
the step runs on OpenAI alone.  The caller learns about a fallback through the optional fallback_notes list."""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from services.analytics.matching_core.agents.keyword_prompts import AMAZON_TITLE_CLEANER_PROMPT

log = logging.getLogger(__name__)

# ---- cross-run cache: a cleaned title is PAID FOR ONCE, ever (2026-12-16) -------------------
# Re-running an offer re-cleaned the same titles for the same money.  Cleanings are keyed by the
# title AND a hash of the prompt, so a changed prompt naturally re-cleans instead of serving
# stale answers.
import hashlib

_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS title_clean_cache (
    title TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    cleaned TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (title, prompt_hash)
)
"""


def _prompt_hash() -> str:
    return hashlib.md5(AMAZON_TITLE_CLEANER_PROMPT.encode("utf-8")).hexdigest()[:12]


def _cache_get(titles: list[str]) -> dict[str, str]:
    """title -> cleaned for every title already paid for under the CURRENT prompt."""
    try:
        from services import database
        ph = _prompt_hash()
        out: dict[str, str] = {}
        with database._LOCK, database._connect() as conn:
            conn.execute(_CACHE_DDL)
            for start in range(0, len(titles), 500):
                chunk = titles[start:start + 500]
                marks = ",".join("?" * len(chunk))
                out.update({r[0]: r[1] for r in conn.execute(
                    f"SELECT title, cleaned FROM title_clean_cache "
                    f"WHERE prompt_hash=? AND title IN ({marks})", [ph] + chunk).fetchall()})
        return out
    except Exception:  # noqa: BLE001 - the cache must never break cleaning
        log.exception("title_clean_cache read failed")
        return {}


def _cache_put(cleaned: dict[str, str]) -> None:
    if not cleaned:
        return
    try:
        from services import database
        ph = _prompt_hash()
        with database._LOCK, database._connect() as conn:
            conn.execute(_CACHE_DDL)
            conn.executemany(
                "INSERT OR REPLACE INTO title_clean_cache(title, prompt_hash, cleaned) VALUES (?, ?, ?)",
                [(k, ph, v) for k, v in cleaned.items()])
    except Exception:  # noqa: BLE001
        log.exception("title_clean_cache write failed")

BATCH_SIZE = 20
MAX_WORKERS = 3
MODEL = "claude-haiku-4-5-20251001"
PRICE_INPUT_PER_MILLION = 0.80
PRICE_OUTPUT_PER_MILLION = 4.00
OPENAI_MODEL = "gpt-4o-mini"
OPENAI_PRICE_INPUT_PER_MILLION = 0.15
OPENAI_PRICE_OUTPUT_PER_MILLION = 0.60
CLAUDE_FAILURES_BEFORE_SWITCH = 3    # after this many failed Claude batches, the rest go straight to OpenAI


BATCH_RETRIES = 2      # a malformed-JSON / timed-out batch is usually fine on the next try


class PartialCleanup(RuntimeError):
    """Some batches still failed after retries. `partial` holds every title that WAS cleaned, so callers
    keep those instead of dropping the whole step (run 284 lost all its cleaned titles over one batch)."""

    def __init__(self, message: str, partial: dict[str, str], failed_titles: int):
        super().__init__(message)
        self.partial = partial
        self.failed_titles = failed_titles


def _batches(items: list[str], size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _clean_batch_with_usage(
    client,
    titles: list[str],
    run_id: int | None = None,
    require_usage: bool = True,
) -> tuple[list[str], int, int]:
    numbered = "\n".join(
        f"{i + 1}. {json.dumps({'title': title}, ensure_ascii=False)}"
        for i, title in enumerate(titles)
    )
    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=AMAZON_TITLE_CLEANER_PROMPT,
        messages=[{"role": "user", "content": numbered}],
        timeout=120.0,                      # a hanging call must fail, not freeze the step (02.12)
    )
    usage = getattr(response, "usage", None)
    if usage is None and require_usage:
        raise ValueError("Amazon title cleaner response omitted token usage")
    tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
    tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
    if run_id is not None and usage is not None:
        _record_batch_usage(run_id, titles, tokens_in, tokens_out)

    raw = response.content[0].text if response.content else ""
    return _parse_cleaned(raw, len(titles)), tokens_in, tokens_out


def _parse_cleaned(raw: str, expected: int) -> list[str]:
    """The model's reply -> the cleaned titles, same checks for both providers."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        fenced = re.search(r"```(?:json)?\s*([\s\S]+?)```", raw)
        if not fenced:
            raise ValueError("Amazon title cleaner returned invalid JSON")
        parsed = json.loads(fenced.group(1).strip())
    items = parsed if isinstance(parsed, list) else (
        parsed.get("results") or parsed.get("items") or []
        if isinstance(parsed, dict) else []
    )
    if len(items) != expected or any(not isinstance(item, dict) for item in items):
        raise ValueError(
            f"Amazon title cleaner returned {len(items)} rows; expected {expected}"
        )
    cleaned = [str(item.get("cleaned_title") or "").strip() for item in items]
    if any(not title for title in cleaned):
        raise ValueError("Amazon title cleaner omitted cleaned_title")
    return cleaned


def _openai_client():
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    try:
        from openai import OpenAI
    except ImportError:
        return None
    return OpenAI(api_key=key)


def _clean_batch_openai(client, titles: list[str], run_id: int | None = None) -> list[str]:
    """The same job on OpenAI (the fallback), with the same prompt, parsing and usage record."""
    numbered = "\n".join(
        f"{i + 1}. {json.dumps({'title': title}, ensure_ascii=False)}"
        for i, title in enumerate(titles)
    )
    response = client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0,
        max_tokens=4096,
        messages=[{"role": "system", "content": AMAZON_TITLE_CLEANER_PROMPT},
                  {"role": "user", "content": numbered}],
        timeout=120.0,
    )
    usage = getattr(response, "usage", None)
    if run_id is not None and usage is not None:
        _record_batch_usage(run_id, titles,
                            int(getattr(usage, "prompt_tokens", 0) or 0),
                            int(getattr(usage, "completion_tokens", 0) or 0),
                            OPENAI_PRICE_INPUT_PER_MILLION, OPENAI_PRICE_OUTPUT_PER_MILLION,
                            model=OPENAI_MODEL)
    raw = response.choices[0].message.content or "" if response.choices else ""
    return _parse_cleaned(raw, len(titles))


def _record_batch_usage(run_id: int, titles: list[str], tokens_in: int, tokens_out: int,
                        price_in: float = PRICE_INPUT_PER_MILLION,
                        price_out: float = PRICE_OUTPUT_PER_MILLION,
                        model: str = MODEL) -> None:
    from services import database
    from services.analytics import ai_cost

    ai_cost.record(run_id, "Amazon title cleanup",
                   "openai" if model.startswith("gpt") else "anthropic", model, tokens_in, tokens_out)
    cost = (tokens_in * price_in + tokens_out * price_out) / 1_000_000
    with database._LOCK, database._connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS amazon_title_clean_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                titles INTEGER NOT NULL,
                title_chars INTEGER NOT NULL,
                tokens_in INTEGER NOT NULL,
                tokens_out INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute(
            "INSERT INTO amazon_title_clean_usage "
            "(run_id, titles, title_chars, tokens_in, tokens_out, cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, len(titles), sum(len(title) for title in titles),
             tokens_in, tokens_out, cost),
        )


def run_usage(run_id: int) -> dict[str, int | float]:
    from services import database

    with database._LOCK, database._connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS amazon_title_clean_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                titles INTEGER NOT NULL,
                title_chars INTEGER NOT NULL,
                tokens_in INTEGER NOT NULL,
                tokens_out INTEGER NOT NULL,
                cost_usd REAL NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        row = conn.execute(
            "SELECT COALESCE(SUM(titles), 0) AS titles, "
            "COALESCE(SUM(title_chars), 0) AS title_chars, "
            "COALESCE(SUM(tokens_in), 0) AS tokens_in, "
            "COALESCE(SUM(tokens_out), 0) AS tokens_out, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd "
            "FROM amazon_title_clean_usage WHERE run_id=?",
            (run_id,),
        ).fetchone()
    return {
        "titles": int(row["titles"]),
        "title_chars": int(row["title_chars"]),
        "tokens_in": int(row["tokens_in"]),
        "tokens_out": int(row["tokens_out"]),
        "cost_usd": round(float(row["cost_usd"]), 6),
    }


def _clean_batch(client, titles: list[str]) -> list[str]:
    return _clean_batch_with_usage(client, titles, require_usage=False)[0]


def clean_amazon_titles(titles: list[str], progress_cb=None, run_id: int | None = None,
                        fallback_notes: list | None = None) -> dict[str, str]:
    """Return original-title -> cleaned-title.  Claude first; a batch Claude cannot answer goes to OpenAI.
    When any batch used OpenAI, one dict is appended to fallback_notes (when given):
    {"batches": N, "titles": M, "error": "<Claude's first error>"} - so the run page can say who did the work."""
    import threading

    titles = list(dict.fromkeys(title.strip() for title in titles if title.strip()))
    if not titles:
        return {}
    # a title cleaned in ANY earlier run is served from the cache - paid for once, ever
    cached = _cache_get(titles)
    titles = [t for t in titles if t not in cached]
    if cached:
        log.info("Amazon-title cleanup: %d of %d titles from the cache (free)",
                 len(cached), len(cached) + len(titles))
    if not titles:
        if progress_cb:
            progress_cb(len(cached), len(cached))
        return cached

    claude = None
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            import anthropic
            claude = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        except ImportError:
            claude = None
    openai_box: dict = {"client": None, "made": False}
    openai_lock = threading.Lock()

    def _openai():
        with openai_lock:
            if not openai_box["made"]:
                openai_box["made"] = True
                openai_box["client"] = _openai_client()
            return openai_box["client"]

    if claude is None:
        if _openai() is None:
            raise RuntimeError("Neither ANTHROPIC_API_KEY nor OPENAI_API_KEY is configured (or the packages "
                               "are not installed)")
        log.warning("Amazon-title cleanup: no Claude client; running on OpenAI (%s) alone", OPENAI_MODEL)

    state = {"claude_failures": 0, "fallback_batches": 0, "fallback_titles": 0,
             "first_error": "" if claude is not None else "no usable Claude client "
                            "(ANTHROPIC_API_KEY missing/invalid or the anthropic package not installed)"}
    state_lock = threading.Lock()

    def _claude_alive() -> bool:
        with state_lock:
            return claude is not None and state["claude_failures"] < CLAUDE_FAILURES_BEFORE_SWITCH

    def _clean_one(batch: list[str]) -> list[str]:
        claude_error: Exception | None = None
        if _claude_alive():
            try:
                return _clean_batch_with_usage(claude, batch, run_id)[0]
            except Exception as exc:  # noqa: BLE001
                claude_error = exc
                with state_lock:
                    state["claude_failures"] += 1
                    state["first_error"] = state["first_error"] or f"{type(exc).__name__}: {exc}"
                # INFO on purpose: the run page's log watcher turns WARNINGs into their own banner line,
                # and the "fell back to OpenAI" notice already tells this story (03.12: duplicate banner)
                log.info("Amazon-title cleanup: Claude failed a batch (%s); trying OpenAI", exc)
        oa = _openai()
        if oa is None:
            raise claude_error if claude_error else RuntimeError("no AI client for this batch")
        cleaned = _clean_batch_openai(oa, batch, run_id)
        if claude is not None:                       # only a FALLBACK when Claude was supposed to do it
            with state_lock:
                state["fallback_batches"] += 1
                state["fallback_titles"] += len(batch)
        return cleaned

    batches = list(_batches(titles, BATCH_SIZE))
    result: dict[str, str] = {}
    failed: list[tuple[list[str], Exception]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(_clean_one, batch): batch for batch in batches}
        for future in as_completed(futures):
            batch = futures[future]
            try:
                cleaned = future.result()
                result.update(zip(batch, cleaned))
            except Exception as exc:
                failed.append((batch, exc))
                log.exception("Amazon-title cleanup batch failed")
            done += len(batch)
            if progress_cb:
                progress_cb(done, len(titles))
    for _ in range(BATCH_RETRIES):
        if not failed:
            break
        retry, failed = failed, []
        for batch, _exc in retry:
            try:
                cleaned = _clean_one(batch)
                result.update(zip(batch, cleaned))
            except Exception as exc:  # noqa: BLE001
                failed.append((batch, exc))
                log.warning("Amazon-title cleanup batch failed again: %s", exc)
    openai_batches = (state["fallback_batches"] if claude is not None
                      else len(batches) - len(failed))
    if fallback_notes is not None and openai_batches > 0:
        fallback_notes.append({"batches": openai_batches,
                               "titles": state["fallback_titles"] if claude is not None
                               else len(result),
                               "error": state["first_error"][:200]})
    _cache_put(result)
    result.update(cached)
    if failed:
        n_titles = sum(len(b) for b, _ in failed)
        raise PartialCleanup(
            f"Amazon-title cleanup failed for {len(failed)} batch(es) after {BATCH_RETRIES} retries "
            f"({n_titles} of {len(titles)} titles kept their original): {failed[0][1]}",
            result, n_titles,
        ) from failed[0][1]
    return result