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


def step_call_stats(step: str, min_calls: int = 20, window: int = 500) -> dict | None:
    """What one call of this ledger step REALLY costs, from its RECENT history:
    {calls, avg_cost_usd (median), p10, p90, avg_in, avg_out, basis} - None until min_calls.

    Estimate dialogs price from this instead of hardcoded token guesses (a stale constant
    promised $10 for a $58 check, 2026-12-15).  Median over the last `window` calls, so one
    freak offer cannot drag the number, and a grown prompt updates it by itself; p10/p90 give
    an honest range instead of false precision.  Never raises."""
    try:
        with database._connect() as conn:
            costs = [float(r[0] or 0) for r in conn.execute(
                "SELECT cost_usd FROM ai_cost WHERE step=? ORDER BY id DESC LIMIT ?",
                (step, window),
            ).fetchall()]
            tok = conn.execute(
                "SELECT COUNT(*), SUM(tokens_in), SUM(tokens_out) FROM ai_cost "
                "WHERE id IN (SELECT id FROM ai_cost WHERE step=? ORDER BY id DESC LIMIT ?)",
                (step, window),
            ).fetchone()
        n = len(costs)
        if n < min_calls:
            return None
        costs.sort()
        med = costs[n // 2] if n % 2 else (costs[n // 2 - 1] + costs[n // 2]) / 2
        return {
            "calls": n,
            "avg_cost_usd": med,                        # the point estimate: a MEDIAN on purpose
            "p10": costs[max(0, int(n * 0.10) - 1)] if n >= 10 else costs[0],
            "p90": costs[min(n - 1, int(n * 0.90))],
            "avg_in": float(tok[1] or 0) / n, "avg_out": float(tok[2] or 0) / n,
            "basis": f"median of last {n} calls",
        }
    except Exception as exc:  # noqa: BLE001
        log.debug("[ai_cost] step_call_stats failed: %s", exc)
        return None


def report(date_from: str = "", date_to: str = "") -> dict:
    """The Reports tab's AI-cost dashboard: months (always last 6), and - for the chosen
    period, or this month/last 30 days without one - steps, models, days, and every run
    with its item count and cost per item.  Never raises."""
    out = {"months": [], "steps": [], "runs": [], "days": [], "models": []}
    period, args = "", []
    if date_from:
        period += " AND created_at >= ?"
        args.append(date_from)
    if date_to:
        period += " AND created_at < date(?, '+1 day')"
        args.append(date_to)
    out["period"] = bool(period)
    step_window = period if period else " AND created_at >= date('now','start of month')"
    days_window = period if period else " AND created_at >= date('now','-30 days')"
    try:
        with database._connect() as conn:
            out["months"] = [
                {"month": r[0], "total": round(float(r[1] or 0), 2),
                 "openai": round(float(r[2] or 0), 2),
                 "anthropic": round(float(r[1] or 0) - float(r[2] or 0), 2)}
                for r in conn.execute(
                    "SELECT strftime('%Y-%m', created_at) m, SUM(cost_usd), "
                    "SUM(CASE WHEN provider='openai' THEN cost_usd ELSE 0 END) "
                    "FROM ai_cost GROUP BY m ORDER BY m DESC LIMIT 6").fetchall()]
            out["steps"] = [
                {"step": r[0], "calls": int(r[1] or 0), "cost": round(float(r[2] or 0), 3),
                 "openai": round(float(r[3] or 0), 3)}
                for r in conn.execute(
                    "SELECT step, COUNT(*), SUM(cost_usd), "
                    "SUM(CASE WHEN provider='openai' THEN cost_usd ELSE 0 END) "
                    "FROM ai_cost WHERE 1=1" + step_window +
                    " GROUP BY step ORDER BY SUM(cost_usd) DESC", args).fetchall()]
            out["models"] = [
                {"model": r[0] or "?", "calls": int(r[1] or 0), "cost": round(float(r[2] or 0), 3)}
                for r in conn.execute(
                    "SELECT model, COUNT(*), SUM(cost_usd) FROM ai_cost WHERE 1=1" + step_window +
                    " GROUP BY model ORDER BY SUM(cost_usd) DESC", args).fetchall()]
            out["runs"] = [
                {"run_id": int(r[0]), "name": r[1] or f"Run {r[0]}",
                 "cost": round(float(r[2] or 0), 3), "when": r[3] or "",
                 "items": int(r[4] or 0),
                 "per_item": round(float(r[2] or 0) / int(r[4]), 4) if r[4] else None}
                for r in conn.execute(
                    "SELECT c.run_id, (SELECT name FROM analytics_runs ar WHERE ar.id=c.run_id), "
                    "SUM(c.cost_usd), MAX(substr(c.created_at, 1, 10)), "
                    "(SELECT COUNT(*) FROM analytics_catalog_rows cr WHERE cr.run_id=c.run_id) "
                    "FROM ai_cost c WHERE c.run_id > 0"
                    + period.replace("created_at", "c.created_at") +
                    " GROUP BY c.run_id ORDER BY MAX(c.created_at) DESC LIMIT 200", args).fetchall()]
            out["days"] = [
                {"day": r[0], "cost": round(float(r[1] or 0), 3)}
                for r in conn.execute(
                    "SELECT substr(created_at, 1, 10) d, SUM(cost_usd) FROM ai_cost "
                    "WHERE 1=1" + days_window + " GROUP BY d ORDER BY d", args).fetchall()]
    except Exception as exc:  # noqa: BLE001
        log.debug("[ai_cost] report failed: %s", exc)
    return out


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
