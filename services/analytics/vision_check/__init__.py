"""AI image check of APPROVED candidates — the listing's photos against the vendor row's text
and against the listing's OWN title and description (the Vision check ТЗ doc).

Split into small modules (2026-12-04); the package keeps the old
`services.analytics.vision_check` import path:

    prompts.py   - the question to the vision AI (the prompts module, like agents/query_prompts.py)
    items.py     - which pairs get checked, their texts, photo links, cost estimate
    ai_calls.py  - the Claude call, the OpenAI call, answer parsing, models
    cache.py     - per-ASIN answer cache + cross-listing photo-fingerprint cache
    pipeline.py  - start/stop, the background thread, statuses
"""
from . import ai_calls, cache, items, pipeline, prompts  # noqa: F401

from .ai_calls import CLAUDE_MODEL, OPENAI_MODEL  # noqa: F401
from .items import (MAX_IMAGES, count_eligible, eligible_items,  # noqa: F401
                    estimate_cost, listing_image_urls)
from .pipeline import (is_running, start_vision_check,  # noqa: F401
                       stop_vision_check, _check_one, _pipeline)
from .prompts import VISION_SYSTEM, user_text as _user_text  # noqa: F401
