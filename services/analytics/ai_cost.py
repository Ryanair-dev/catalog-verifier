"""One ledger for what the AI actually cost — every step, every provider, per run.

Steps call record() right where the API response (with its token counts) is in hand.
The run page shows the run's total and per-step lines; the runs list shows the month.
Prices are per 1K tokens (input, output) and live here, in ONE place.
"""
from __future__ import annotations

import logging
from typing import Any

from services import database

log = logging.getLogger(__name__)

# per 1K tokens: (input, output).  Update here when Anthropic/OpenAI change pricing.
PRICES: dict[str, tuple[float, float]] = {
    "claude-sonnet-4-6": (0.003, 0.015),
    "claude-haiku-4-5-20251001": (0.0008, 0.004),
    "gpt-4o": (0.0025, 0.01),
    "gpt-4o-mini": (0.00015, 0.0006),
}


def price_for(model: str) -> tuple[float, float]:
    m = str(model or "")
    if m in PRICES:
        return PRICES[m]
    for known, p in PRICES.items():      # version-suffixed names ("claude-haiku-4-5-...")
        if m.startswith(known.split("-2025")[0]) and known.split("-2025")[0]:
            return p
    log.info("[ai_cost] no price for model %r - tokens recorded, cost 0", m)
    return (0.0, 0.0)


def record(run_id: Any, step: str, provider: str, model: str,
           tokens_in: int, tokens_out: int) -> None:
    """Never raises: a missing table or a bad value must not break an AI step."""
    try:
        p_in, p_out = price_for(model)
        cost = (int(tokens_in or 0) / 1000) * p_in + (int(tokens_out or 0) / 1000) * p_out
        with database._LOCK, database._connect() as conn:
            conn.execute(
                "INSERT INTO ai_cost (run_id, step, provider, model, tokens_in, tokens_out, cost_usd) "
                "VALUES (?,?,?,?,?,?,?)",
                (int(run_id or 0), str(step or "?"), str(provider or "?"), str(model or "?"),
                 int(tokens_in or 0), int(tokens_out or 0), round(cost, 6)))
    except Exception as exc:  # noqa: BLE001
        log.debug("[ai_cost] record failed: %s", exc)


def run_costs(run_id: Any) -> dict:
    """{"total": $, "openai": $, "steps": [{step, provider, calls, tokens_in, tokens_out, cost}]}."""
    try:
        with database._connect() as conn:
            rows = conn.execute(
                "SELECT step, provider, COUNT(*), SUM(tokens_in), SUM(tokens_out), SUM(cost_usd) "
                "FROM ai_cost WHERE run_id=? GROUP BY step, provider ORDER BY SUM(cost_usd) DESC",
                (int(run_id or 0),)).fetchall()
    except Exception:  # noqa: BLE001
        return {"total": 0.0, "openai": 0.0, "steps": []}
    steps = [{"step": r[0], "provider": r[1], "calls": int(r[2] or 0),
              "tokens_in": int(r[3] or 0), "tokens_out": int(r[4] or 0),
              "cost": round(float(r[5] or 0), 4)} for r in rows]
    total = round(sum(s["cost"] for s in steps), 4)
    openai = round(sum(s["cost"] for s in steps if s["provider"] == "openai"), 4)
    return {"total": total, "openai": openai, "steps": steps}


def month_costs() -> dict:
    """This calendar month, all runs: {"total": $, "openai": $}."""
    try:
        with database._connect() as conn:
            row = conn.execute(
                "SELECT SUM(cost_usd), SUM(CASE WHEN provider='openai' THEN cost_usd ELSE 0 END) "
                "FROM ai_cost WHERE created_at >= date('now','start of month')").fetchone()
        return {"total": round(float(row[0] or 0), 2), "openai": round(float(row[1] or 0), 2)}
    except Exception:  # noqa: BLE001
        return {"total": 0.0, "openai": 0.0}
