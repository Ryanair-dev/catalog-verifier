"""Each listing photo is downloaded ONCE, shrunken, and reused.

- url -> fingerprint persists in the database (vision_url_fp): a photo the tool has seen
  before is recognized without downloading anything.
- The shrunken bytes live in a small in-process store: they are only needed when a paid
  AI call actually happens, and the AI gets the shrunken picture itself (base64), not the
  link - so the provider never downloads the photo a second time, and a photo is ~800px,
  not 2000px, which roughly halves the image tokens.
- Shrinking uses Pillow when it is installed (pip install pillow). Without it the
  original bytes are sent - still one download instead of two.
"""
from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections import OrderedDict

from services import database

log = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT = 10
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_SIDE = 800            # longest image side sent to the AI, in pixels
JPEG_QUALITY = 80

_MEM: OrderedDict[str, tuple[bytes | None, str]] = OrderedDict()   # url -> (shrunk bytes, media type)
_MEM_CAP = 300
_MEM_LOCK = threading.Lock()


def clear_memory() -> None:
    with _MEM_LOCK:
        _MEM.clear()


def _remember(url: str, data: bytes | None, media_type: str) -> None:
    with _MEM_LOCK:
        _MEM[url] = (data, media_type)
        _MEM.move_to_end(url)
        while len(_MEM) > _MEM_CAP:
            _MEM.popitem(last=False)


def _download(url: str) -> tuple[bytes, str]:
    import requests
    resp = requests.get(url, timeout=DOWNLOAD_TIMEOUT, stream=True)
    resp.raise_for_status()
    chunks, read = [], 0
    for chunk in resp.iter_content(chunk_size=65536):
        read += len(chunk)
        if read > MAX_IMAGE_BYTES:
            raise ValueError("image larger than the download cap")
        chunks.append(chunk)
    media_type = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
    if not media_type.startswith("image/"):
        media_type = "image/jpeg"
    return b"".join(chunks), media_type


def _shrink(data: bytes) -> tuple[bytes, str]:
    """The picture at <= MAX_SIDE px as JPEG. Without Pillow, or on any failure, the
    original bytes go out unchanged - correctness never depends on the shrink."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        w, h = img.size
        scale = MAX_SIDE / max(w, h)
        if scale < 1:
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=JPEG_QUALITY)
        shrunk = out.getvalue()
        return (shrunk, "image/jpeg") if len(shrunk) < len(data) else (data, "image/jpeg")
    except Exception as exc:  # noqa: BLE001 - Pillow missing or a broken image
        log.debug("[vision] shrink skipped: %s", exc)
        return data, ""


def _fetch(url: str) -> tuple[bytes | None, str, str]:
    """(shrunk bytes or None, media type, fingerprint of the ORIGINAL bytes)."""
    try:
        data, media_type = _download(url)
    except Exception as exc:  # noqa: BLE001
        log.debug("[vision] download failed for %s: %s", url, exc)
        _remember(url, None, "")
        return None, "", hashlib.sha256(("url:" + url).encode()).hexdigest()
    fp = hashlib.sha256(data).hexdigest()
    shrunk, mt = _shrink(data)
    _remember(url, shrunk, mt or media_type)
    return shrunk, mt or media_type, fp


def fingerprint(url: str) -> str:
    """The photo's fingerprint; a known link costs no download (vision_url_fp)."""
    key = hashlib.sha256(url.encode()).hexdigest()
    with database._connect() as conn:
        row = conn.execute("SELECT fingerprint FROM vision_url_fp WHERE url_hash=?", (key,)).fetchone()
    if row:
        return row[0]
    data, _, fp = _fetch(url)
    if data is not None:
        # real bytes gave a stable fingerprint, worth keeping; a failed download is not
        with database._LOCK, database._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO vision_url_fp (url_hash, fingerprint) VALUES (?,?)",
                         (key, fp))
    return fp


def bytes_for(url: str) -> tuple[bytes | None, str]:
    """The shrunken picture for the AI call; downloaded at most once per check."""
    with _MEM_LOCK:
        hit = _MEM.get(url)
    if hit is not None:
        return hit
    data, media_type, _ = _fetch(url)
    return data, media_type
