"""
One Claude-first asker for every AI step (2026-12-03). Claude answers; a call Claude cannot answer is retried
on OpenAI, and after 3 failed Claude calls the rest go straight to OpenAI. With no ANTHROPIC_API_KEY the asker
runs on OpenAI alone; with neither key it raises a plain error.

Used by attr_ai (title reader), query_agent (LLM query fallback) and verification_agent (approval verifier).
The title cleanup has the same behaviour in its own batch loop (amazon_title_cleaner.py).

Claude failures are logged at INFO on purpose: the run page's log watcher turns WARNINGs into banner lines,
and the fallback is already reported by the step itself.
"""
from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_OPENAI_SONNET = "gpt-4o"      # the fallback for Sonnet-class steps (reader, query agent, verifier)
SWITCH_AFTER = 3


def have_any_key() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("OPENAI_API_KEY"))


class ClaudeFirstAsker:
    """ask(system, user, max_tokens) -> (text, tokens_in, tokens_out).

    `state` (optional dict) collects {"claude_fails", "used_openai", "first_error"} across askers, so a module
    can show one summary; without it each asker keeps its own."""

    def __init__(self, claude_model: str, openai_model: str = DEFAULT_OPENAI_SONNET,
                 state: dict | None = None, timeout: float = 60.0, retries: int = 1,
                 claude_client: Any = "auto", openai_client: Any = "auto",
                 run_id: Any = 0, cost_step: str = "") -> None:
        self.claude_model, self.openai_model, self.timeout = claude_model, openai_model, timeout
        self.run_id, self.cost_step = run_id, cost_step      # the cost ledger line this asker writes
        self.state = state if state is not None else {"claude_fails": 0, "used_openai": 0, "first_error": ""}
        self.state.setdefault("claude_fails", 0)
        self.state.setdefault("used_openai", 0)
        self.state.setdefault("first_error", "")
        if claude_client != "auto":
            self.claude = claude_client
        else:
            self.claude = None
            if os.getenv("ANTHROPIC_API_KEY"):
                try:
                    from anthropic import Anthropic
                    self.claude = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"),
                                            max_retries=retries, timeout=timeout)
                except ImportError:
                    self.claude = None
        self._oa = openai_client                 # "auto" = build lazily on first need

    def _openai(self):
        if self._oa == "auto":
            self._oa = None
            if os.getenv("OPENAI_API_KEY"):
                try:
                    from openai import OpenAI
                    self._oa = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
                except ImportError:
                    self._oa = None
        return self._oa

    def ask(self, system: str, user: str, max_tokens: int) -> tuple[str, int, int]:
        claude_error: Exception | None = None
        if self.claude is not None and self.state["claude_fails"] < SWITCH_AFTER:
            try:
                r = self.claude.messages.create(model=self.claude_model, max_tokens=max_tokens,
                                                system=system,
                                                messages=[{"role": "user", "content": user}])
                self._cost("anthropic", self.claude_model, r.usage.input_tokens, r.usage.output_tokens)
                return (r.content[0].text if r.content else "",
                        r.usage.input_tokens, r.usage.output_tokens)
            except Exception as exc:  # noqa: BLE001
                claude_error = exc
                self.state["claude_fails"] += 1
                self.state["first_error"] = self.state["first_error"] or f"{type(exc).__name__}: {exc}"
                log.info("ai_fallback: Claude failed a call (%s); trying OpenAI", exc)
        oa = self._openai()
        if oa is None:
            if claude_error is not None:
                raise claude_error
            raise RuntimeError("Neither ANTHROPIC_API_KEY nor OPENAI_API_KEY is configured "
                               "(or the packages are not installed)")
        r = oa.chat.completions.create(model=self.openai_model, temperature=0, max_tokens=max_tokens,
                                       messages=[{"role": "system", "content": system},
                                                 {"role": "user", "content": user}],
                                       timeout=self.timeout)
        self.state["used_openai"] += 1
        u = getattr(r, "usage", None)
        t_in = int(getattr(u, "prompt_tokens", 0) or 0)
        t_out = int(getattr(u, "completion_tokens", 0) or 0)
        self._cost("openai", self.openai_model, t_in, t_out)
        return (r.choices[0].message.content or "" if r.choices else "", t_in, t_out)

    def _cost(self, provider: str, model: str, t_in: int, t_out: int) -> None:
        try:
            from services.analytics.ai_cost import record
            record(self.run_id, self.cost_step or "AI step", provider, model, t_in, t_out)
        except Exception:  # noqa: BLE001 - the ledger must never break a step
            pass
