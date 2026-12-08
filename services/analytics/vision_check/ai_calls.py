"""The actual AI calls: Claude first, OpenAI as the spare — same shape as ai_check."""
from __future__ import annotations

import logging
import os
import time

from services.ai_recheck import _extract_json
from services.analytics.ai_check import PermanentAIError, _is_permanent_ai_error

from .prompts import VISION_SYSTEM, user_text

log = logging.getLogger(__name__)

CLAUDE_MODEL = os.getenv("VISION_MODEL") or "claude-haiku-4-5-20251001"
OPENAI_MODEL = "gpt-4o-mini"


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
    content: list[dict] = [{"type": "text", "text": user_text(item)}]
    for u in item["images"]:
        content.append({"type": "image", "source": {"type": "url", "url": u}})
    for attempt in range(2):
        try:
            resp = client.messages.create(model=CLAUDE_MODEL, max_tokens=120, system=VISION_SYSTEM,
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
    content: list[dict] = [{"type": "text", "text": user_text(item)}]
    for u in item["images"]:
        content.append({"type": "image_url", "image_url": {"url": u}})
    for attempt in range(2):
        try:
            resp = client.chat.completions.create(
                model=OPENAI_MODEL, temperature=0, max_tokens=120,
                messages=[{"role": "system", "content": VISION_SYSTEM}, {"role": "user", "content": content}],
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
