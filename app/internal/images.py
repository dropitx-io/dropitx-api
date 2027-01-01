"""Image upload endpoint — for editor-embedded images."""

from __future__ import annotations

import asyncio
import logging
import secrets

from fastapi import APIRouter, Depends, UploadFile
from fastapi.exceptions import HTTPException

from app.dependencies import User, get_current_user
from app.internal.content_swap import finishes_once_started
from app.internal.upload_body import BodyRule, UploadRoute, bounded_body

from core.db import PUBLIC_PREFIX, public_object_url
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(route_class=UploadRoute)

# Allowed image MIME types
_ALLOWED_TYPES: set[str] = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
}

# Extension mapping for allowed types
_EXT_MAP: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

_MAX_SIZE = 5 * 1024 * 1024  # 5 MB


@router.post("/images/upload", tags=["Images"])
@bounded_body(BodyRule(max_bytes=lambda: _MAX_SIZE))
@finishes_once_started
async def upload_image(
    file: UploadFile,
    user: User = Depends(get_current_user),
) -> dict:
    """Upload an image for use in the editor. Requires authentication."""
    # Validate content type
    content_type = (file.content_type or "").lower().split(";")[0].strip()
    if content_type not in _ALLOWED_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Invalid image type. Allowed: PNG, JPG, GIF, WebP.",
        )

    # Read and validate size
    content_bytes = await file.read(_MAX_SIZE + 1)  # never more than the cap
    if len(content_bytes) > _MAX_SIZE:
        raise HTTPException(
            status_code=400, detail="Image too large. Maximum size is 5 MB."
        )
    if len(content_bytes) == 0:
        raise HTTPException(status_code=400, detail="Image is empty.")

    # The key is unguessable: a public URL must not be derivable from a user id
    # (exposed by the explore feed) and a predictable filename.
    filename = file.filename or f"image{_EXT_MAP[content_type]}"
    storage_path = (
        f"{PUBLIC_PREFIX}uploads/{user.id}/{secrets.token_urlsafe(16)}{_EXT_MAP[content_type]}"
    )

    # Storage capacity (PR 3), before anything is stored.
    client = get_admin_client()
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(client, user.id, len(content_bytes))

    # Upload to Supabase Storage
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_("html-files").upload(
                storage_path,
                content_bytes,
                file_options={"content-type": content_type, "upsert": "true"},
            ),
        )
    except Exception as exc:
        # A put that raised can still have stored the object (lost reply):
        # take the public object down best effort (3B-1).
        logger.error("Image upload failed for user=%s: %s", user.id, exc)
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([storage_path]),
            )
        except Exception:
            logger.warning("Could not remove %s after a failed put", storage_path, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload image") from exc

    # Record the stored bytes (PR 3): the row is what makes the image count.
    # On failure the object comes back down — a stored byte is always counted.
    try:
        await asyncio.to_thread(
            lambda: client.table("image_uploads").insert({
                "user_id": user.id,
                "storage_path": storage_path,
                "file_size": len(content_bytes),
            }).execute(),
        )
    except Exception as exc:
        logger.error("Failed to record image upload for user=%s: %s", user.id, exc)
        # The insert can have committed and lost its reply: re-read before
        # undoing, or the answer deletes a stored image behind its row.
        committed: bool | None
        try:
            re_resp = await asyncio.to_thread(
                lambda: client.table("image_uploads")
                .select("id")
                .eq("storage_path", storage_path)
                .execute(),
            )
            committed = bool(re_resp.data)
        except Exception as re_exc:
            logger.error("Re-read of image %s failed: %s", storage_path, re_exc)
            committed = None
        if committed is True:
            logger.warning(
                "Image row reply lost for %s; the image stays and the answer is success",
                storage_path,
            )
        elif committed is False:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove([storage_path]),
                )
            except Exception:
                logger.warning(
                    "Failed to remove the unrecorded image %s", storage_path, exc_info=True,
                )
            raise HTTPException(status_code=500, detail="Failed to upload image") from exc
        else:
            # Cannot tell: the public object stays (a stray file is safer
            # than a row without its file), the answer is an error.
            logger.error(
                "Could not re-read image %s after a failed insert; the object stays (3B-1)",
                storage_path,
            )
            raise HTTPException(status_code=500, detail="Failed to upload image") from exc

    return {"url": public_object_url("html-files", storage_path), "filename": filename}
