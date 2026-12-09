"""The actual AI calls: Claude first, OpenAI as the spare — same shape as ai_check."""
from __future__ import annotations

import base64
import logging
import os
import time

from services.ai_recheck import _extract_json
from services.analytics.ai_check import PermanentAIError, _is_permanent_ai_error

from . import images
from .prompts import COMPLAINTS, VISION_SYSTEM, apply_code_rules, user_text


def _claude_image_block(url: str) -> dict:
    """The shrunken downloaded picture when we have it (half the tokens, no second
    download on the provider's side); the bare link only when the download failed."""
    data, media_type = images.bytes_for(url)
    if data:
        return {"type": "image", "source": {"type": "base64", "media_type": media_type or "image/jpeg",
                                            "data": base64.standard_b64encode(data).decode()}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _openai_image_block(url: str) -> dict:
    data, media_type = images.bytes_for(url)
    if data:
        return {"type": "image_url", "image_url": {
            "url": f"data:{media_type or 'image/jpeg'};base64," + base64.standard_b64encode(data).decode()}}
    return {"type": "image_url", "image_url": {"url": url}}

log = logging.getLogger(__name__)

CLAUDE_MODEL = os.getenv("VISION_MODEL") or "claude-haiku-4-5-20251001"
OPENAI_MODEL = "gpt-4o-mini"


def _cost(item: dict, provider: str, model: str, resp) -> None:
    try:
        from services.analytics.ai_cost import record
        u = getattr(resp, "usage", None)
        t_in = int(getattr(u, "input_tokens", 0) or getattr(u, "prompt_tokens", 0) or 0)
        t_out = int(getattr(u, "output_tokens", 0) or getattr(u, "completion_tokens", 0) or 0)
        record(item.get("run_id") or 0, "AI image check", provider, model, t_in, t_out)
    except Exception:  # noqa: BLE001 - the ledger must never break a check
        pass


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


def _parse(raw: str, item: dict) -> tuple[str, str]:
    parsed = _extract_json(raw or "{}") or {}
    v = parsed.get("verdict")
    if v not in ("same", "different", "cant_tell"):
        v = "cant_tell"
    complaint = parsed.get("complaint")
    if complaint not in COMPLAINTS:
        complaint = "none" if v == "same" else ""
    return apply_code_rules(item, v, complaint, str(parsed.get("reason") or "")[:200])


def _call_claude(client, item: dict) -> tuple[str, str]:
    content: list[dict] = [{"type": "text", "text": user_text(item)}]
    for u in item["images"]:
        content.append(_claude_image_block(u))
    for attempt in range(2):
        try:
            resp = client.messages.create(model=CLAUDE_MODEL, max_tokens=120, system=VISION_SYSTEM,
                                          messages=[{"role": "user", "content": content}],
                                          timeout=90.0)        # a hanging call froze a run at 2/4 (02.12)
            _cost(item, "anthropic", CLAUDE_MODEL, resp)
            return _parse(resp.content[0].text if resp.content else "{}", item)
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
        content.append(_openai_image_block(u))
    for attempt in range(2):
        try:
            resp = client.chat.completions.create(
                model=OPENAI_MODEL, temperature=0, max_tokens=120,
                messages=[{"role": "system", "content": VISION_SYSTEM}, {"role": "user", "content": content}],
                timeout=90.0)
            _cost(item, "openai", OPENAI_MODEL, resp)
            return _parse(resp.choices[0].message.content or "{}", item)
        except Exception as exc:  # noqa: BLE001
            if _is_permanent_ai_error(exc):
                raise PermanentAIError(str(exc)) from exc
            if attempt == 0:
                time.sleep(2)
            else:
                log.warning("[vision] openai call failed: %s", exc)
                return "error", str(exc)[:200]
    return "error", "retries exhausted"
