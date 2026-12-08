"""Two caches so the same photos are never paid for twice (the ТЗ doc: photo fingerprints).

1. Per-ASIN answer cache (vision_cache): the same listing asked the same question — free, no downloads.
2. Photo-fingerprint cache (vision_fp_cache): a DIFFERENT listing with the SAME photos and the SAME
   question (duplicate and re-listed products). The fingerprint is a SHA-256 of the downloaded image
   bytes; the question hash is part of the key, because the same photo is right for the 41mm row and
   wrong for the 25mm one — a verdict is reused only when both the photos AND the question match.
"""
from __future__ import annotations

import hashlib
import logging

from . import images
from .ai_calls import CLAUDE_MODEL

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Per-ASIN answer cache
# --------------------------------------------------------------------------- #

def _cache_get(conn, asin: str, key: str):
    row = conn.execute("SELECT verdict, reason FROM vision_cache WHERE asin=? AND prompt_hash=?",
                       (asin, key)).fetchone()
    return (row[0], row[1] or "") if row else None


def _cache_put(conn, asin: str, key: str, verdict: str, reason: str) -> None:
    conn.execute("INSERT OR REPLACE INTO vision_cache (asin, prompt_hash, verdict, reason, model) "
                 "VALUES (?,?,?,?,?)", (asin, key, verdict, reason, CLAUDE_MODEL))


# --------------------------------------------------------------------------- #
# Photo fingerprints — works across ASINs
# --------------------------------------------------------------------------- #

def fingerprint_key(item: dict) -> str:
    """One stable key for (these exact photos + this exact question).

    Each photo's fingerprint is the SHA-256 of its bytes; when a download fails, the SHA-256 of
    the URL stands in (still a valid identity — the link names the photo). The item's cache_key
    already hashes the model and every text the AI sees, so it is the question half of the key."""
    fps = [images.fingerprint(u) for u in item["images"]]
    joined = "|".join(fps) + "||" + item["cache_key"]
    return hashlib.sha256(joined.encode()).hexdigest()


def _fp_get(conn, fp_key: str):
    row = conn.execute("SELECT verdict, reason FROM vision_fp_cache WHERE fp_key=?",
                       (fp_key,)).fetchone()
    return (row[0], row[1] or "") if row else None


def _fp_put(conn, fp_key: str, verdict: str, reason: str) -> None:
    conn.execute("INSERT OR REPLACE INTO vision_fp_cache (fp_key, verdict, reason, model) "
                 "VALUES (?,?,?,?)", (fp_key, verdict, reason, CLAUDE_MODEL))
