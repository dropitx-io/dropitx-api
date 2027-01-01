"""Thumbnail generation for uploaded images.

Generates a small thumbnail (max 200x200) and stores it in object storage
at `public/thumbnails/{storage_base}_thumb.jpg` under the `html-files` bucket.
"""

from __future__ import annotations

import asyncio
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import BinaryIO

from core.db import PUBLIC_PREFIX, public_object_url
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

# Supported image MIME types for thumbnail generation
_THUMB_IMAGE_TYPES: set[str] = {
    "image/png", "image/jpeg", "image/gif", "image/webp",
    "image/bmp", "image/tiff",
}

_THUMB_MAX_SIZE = (200, 200)  # max width, height in pixels
_THUMB_QUALITY = 80  # JPEG quality

# A thumbnail must not cost the API its memory (NEX-64). Some decoders read the
# whole file (WebP), and the decoded pixels take 4 bytes each, so a source past
# either limit gets no thumbnail, and one image is decoded at a time.
_MAX_SOURCE_BYTES = 32 * 1024 * 1024
_MAX_DECODED_PIXELS = 16_000_000
_decoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="thumbnail")


def thumbnail_key(storage_path: str) -> str:
    """Key of the public thumbnail for an object.

    shares/abc123.png -> public/thumbnails/shares/abc123_thumb.jpg
    """
    base = storage_path.rsplit(".", 1)[0] if "." in storage_path else storage_path
    return f"{PUBLIC_PREFIX}thumbnails/{base}_thumb.jpg"


async def remove_thumbnail(storage_path: str) -> None:
    """Delete the public thumbnail of an object. Missing thumbnails are not an error.

    A public thumbnail may exist only while its share is unprotected, unlimited
    and live, so every transition out of that state calls this.
    """
    try:
        await asyncio.to_thread(
            lambda: get_admin_client().storage.from_("html-files").remove(
                [thumbnail_key(storage_path)]
            ),
        )
    except Exception:
        logger.warning("Failed to remove thumbnail for %s", storage_path, exc_info=True)


async def maybe_generate_thumbnail(
    content: bytes | BinaryIO,
    mime_type: str,
    storage_path: str,
) -> str | None:
    """Generate a thumbnail for image uploads.

    Args:
        content: The raw image bytes, or a reader of them, closed here.
        mime_type: The MIME type of the image.
        storage_path: The storage path of the original file (e.g., "shares/abc123.png").

    Returns:
        The public URL of the thumbnail, or None if generation failed or not applicable.
    """
    try:
        return await _thumbnail(content, mime_type, storage_path)
    finally:
        if not isinstance(content, bytes):
            content.close()


async def _thumbnail(content: bytes | BinaryIO, mime_type: str, storage_path: str) -> str | None:
    if mime_type not in _THUMB_IMAGE_TYPES:
        return None

    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow not installed — skipping thumbnail generation")
        return None

    try:
        # Run image processing in thread pool (Pillow is synchronous)
        thumb_bytes = await asyncio.get_running_loop().run_in_executor(
            _decoder, _generate_thumb_bytes, content
        )
        if thumb_bytes is None:
            return None

        thumb_path = thumbnail_key(storage_path)

        # Upload thumbnail to storage. A put that raises can still have
        # stored the thumbnail (lost reply), so the recheck below runs in
        # doubt too, not only on success (3B-1, Later-1).
        client = get_admin_client()
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").upload(
                    thumb_path,
                    thumb_bytes,
                    file_options={"content-type": "image/jpeg", "upsert": "true"},
                ),
            )
        except Exception:
            # In doubt: remove without looking. A missing preview is fine, a
            # public one is not.
            await _remove_late_thumbnail(client, thumb_path)
            return None

        logger.info("Thumbnail generated: %s", thumb_path)
        # A public thumbnail may only outlive its request while its share is
        # still plain, unlimited and live. The row can change while the
        # decoder runs — an encrypt or rewrite moves storage_path, a
        # set-password gates the share, a delete or a batch rollback removes
        # the row — so the share is read again after the store (3B-1, Later-1).
        if not await _share_still_plain(storage_path):
            await _remove_late_thumbnail(client, thumb_path)
            return None
        return public_object_url("html-files", thumb_path)

    except Exception as exc:
        logger.warning("Thumbnail generation failed for %s: %s", storage_path, exc)
        return None


async def _remove_late_thumbnail(client, thumb_path: str) -> None:
    """Remove a late thumbnail; a failed removal is tried once more after a
    short wait. When both fail it stays: the next encrypt, restore or
    set-password of its share removes it again, and a deleted share has no
    next transition, so a manual removal is the last resort. Mamori judges
    this trade-off (3B-1, Later-1)."""
    for attempt in (1, 2):
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([thumb_path]),
            )
            return
        except Exception:
            logger.warning(
                "Failed to remove the late thumbnail %s (attempt %d)",
                thumb_path,
                attempt,
                exc_info=True,
            )
            if attempt == 1:
                await asyncio.sleep(2)


async def _share_still_plain(storage_path: str) -> bool:
    """Whether the share that owns `storage_path` may still show a public
    thumbnail. Read failure answers False: a missing preview is fine, a
    public one is not."""
    try:
        resp = await asyncio.to_thread(
            lambda: get_admin_client()
            .table("shares")
            .select(
                "storage_path, encrypted, enc_version, password_hash,"
                " is_private,"
                " max_downloads, burn_after_reading, one_time_download,"
                " expires_at"
            )
            .eq("storage_path", storage_path)
            .limit(1)
            .execute(),
        )
    except Exception:
        logger.warning(
            "Could not re-read the share of %s; removing its thumbnail",
            storage_path,
            exc_info=True,
        )
        return False
    rows = resp.data or []
    if not rows or rows[0].get("storage_path") != storage_path:
        return False
    row = rows[0]
    if row.get("encrypted") or row.get("enc_version") is not None:
        return False
    if row.get("is_private"):
        return False
    if row.get("password_hash"):
        return False
    if row.get("max_downloads") is not None or row.get("burn_after_reading") or row.get("one_time_download"):
        return False
    expires_at = row.get("expires_at")
    if expires_at:
        from datetime import datetime, timezone

        try:
            if datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) < datetime.now(timezone.utc):
                return False
        except ValueError:
            return False
    return True


def _generate_thumb_bytes(content: bytes | BinaryIO) -> bytes | None:
    """Generate thumbnail bytes from image bytes (synchronous).

    Returns JPEG bytes or None on failure.
    """
    try:
        from PIL import Image

        source = io.BytesIO(content) if isinstance(content, bytes) else content
        if source.seek(0, io.SEEK_END) > _MAX_SOURCE_BYTES:
            return None
        source.seek(0)
        img = Image.open(source)
        img.draft("RGB", _THUMB_MAX_SIZE)  # a JPEG decodes at a fraction of its size
        if img.width * img.height > _MAX_DECODED_PIXELS:
            return None

        # Convert to RGB (handles RGBA, palette, etc.)
        if img.mode in ("RGBA", "LA", "P"):
            # Create white background for transparency
            bg = Image.new("RGB", img.size, (255, 255, 255))
            if img.mode == "P":
                img = img.convert("RGBA")
            bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        # Resize maintaining aspect ratio
        img.thumbnail(_THUMB_MAX_SIZE, Image.LANCZOS)

        # Encode as JPEG
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_THUMB_QUALITY, optimize=True)
        return buf.getvalue()

    except Exception as exc:
        logger.warning("Pillow thumbnail error: %s", exc)
        return None


async def maybe_generate_thumbnail_for_batch(
    content_bytes: bytes | BinaryIO,
    mime_type: str,
    storage_path: str,
) -> str | None:
    """Same as maybe_generate_thumbnail but for batch upload context."""
    return await maybe_generate_thumbnail(content_bytes, mime_type, storage_path)
