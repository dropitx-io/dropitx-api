"""Public file request endpoints — anonymous upload to file requests."""

from __future__ import annotations
import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, Form
from fastapi.exceptions import HTTPException as HTTPExc

from app.dependencies import get_client_ip
from app.internal.content_swap import finishes_once_started
from app.internal.stored_file import file_size

from app.internal.upload_body import (
    BodyRule,
    Room,
    UploadRoute,
    account_room,
    bounded_body,
    put_stored,
    stored_body,
)
from core.config import settings
from core.object_keys import MAX_NAME_SEGMENT_BYTES, object_name_problem, safe_display_name, safe_object_name
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)
router = APIRouter(route_class=UploadRoute)

# The ceiling of a request's own max_file_size_mb (models/file_request.py).
_MAX_FILE_BYTES = 2000 * 1024 * 1024

# Allowed MIME types (reuse from upload.py)
_ALLOWED_TYPES: dict[str, str] = {
    "text/html": "html", "text/htm": "html", "text/markdown": "md", "text/plain": "txt",
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp",
    "image/svg+xml": "svg", "image/bmp": "bmp", "image/tiff": "tiff",
    "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
    "video/x-msvideo": "avi", "video/x-matroska": "mkv",
    "audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/wav": "wav",
    "audio/flac": "flac", "audio/aac": "aac", "audio/webm": "weba",
    "application/zip": "zip", "application/x-rar-compressed": "rar",
    "application/x-7z-compressed": "7z", "application/gzip": "gz", "application/x-tar": "tar",
}
_EXT_MAP: dict[str, str] = {
    ".html": "text/html", ".htm": "text/html", ".md": "text/markdown", ".txt": "text/plain",
    ".pdf": "application/pdf", ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".bmp": "image/bmp", ".tiff": "image/tiff", ".tif": "image/tiff",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".flac": "audio/flac", ".aac": "audio/aac",
    ".zip": "application/zip", ".rar": "application/x-rar-compressed",
    ".7z": "application/x-7z-compressed", ".gz": "application/gzip", ".tar": "application/x-tar",
}


def _resolve_content_type(file: UploadFile) -> str | None:
    """Determine valid content type from UploadFile metadata."""
    ct = (file.content_type or "").lower().split(";")[0].strip()
    if ct in _ALLOWED_TYPES:
        return ct
    if file.filename:
        fname = file.filename.lower()
        for ext, mapped_ct in _EXT_MAP.items():
            if fname.endswith(ext):
                return mapped_ct
    return None


def _is_expired(expires_at: str) -> bool:
    """Check if a request has expired."""
    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) > exp
    except Exception:
        return True


@router.get("/requests/{slug}", tags=["File Requests"], summary="Get file request info (public)")
async def get_file_request_public(slug: str) -> dict:
    """Public endpoint: get info about a file request for uploaders."""
    client = get_admin_client()

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("file_requests")
            .select("id, title, description, max_files, max_file_size_mb, expires_at, require_name, require_email, is_active, upload_count")
            .eq("slug", slug)
            .execute(),
        )
    except Exception as exc:
        logger.error("Failed to fetch file request %s: %s", slug, exc)
        raise HTTPExc(status_code=500, detail="Failed to fetch file request") from exc

    if not resp.data:
        raise HTTPExc(status_code=404, detail="File request not found")

    row = resp.data[0]
    is_expired = _is_expired(row["expires_at"])

    return {
        "id": row["id"],
        "title": row.get("title"),
        "description": row.get("description"),
        "max_files": row["max_files"],
        "max_file_size_mb": row["max_file_size_mb"],
        "expires_at": row["expires_at"],
        "require_name": row["require_name"],
        "require_email": row["require_email"],
        "upload_count": row["upload_count"],
        "is_expired": is_expired or not row["is_active"],
    }


_MAX_CLAIM_ROUNDS = 20


async def _claim_file_request_slot(client, request_id: str, file_bytes: int) -> dict | None:
    """Atomically claim one upload slot; None when the request is already full.

    Compare-and-set on the count: the UPDATE's WHERE compares the count that
    was read, so of two uploads that read the same count only one changes the
    row (the changed row comes back in ``resp.data``). No schema change, no
    SQL file — the increment is written as a read-modify-write with the old
    value in the WHERE clause.
    """
    for _ in range(_MAX_CLAIM_ROUNDS):
        resp = await asyncio.to_thread(
            lambda: client.table("file_requests")
            .select("upload_count, total_size_bytes, max_files")
            .eq("id", request_id)
            .execute(),
        )
        rows = resp.data or []
        if not rows:
            raise HTTPExc(status_code=404, detail="File request not found")
        row = rows[0]
        count = row["upload_count"]
        if count >= row["max_files"]:
            return None
        claimed = await asyncio.to_thread(
            lambda c=count, t=row["total_size_bytes"]: client.table("file_requests")
            .update({"upload_count": c + 1, "total_size_bytes": t + file_bytes})
            .eq("id", request_id)
            .eq("upload_count", c)
            .execute(),
        )
        if claimed.data:
            return claimed.data[0]
    raise RuntimeError(f"Could not claim an upload slot for file request {request_id}")


async def _file_request_room(request: Request) -> Room:
    """What a file request takes, known before the body is read: its own size
    limit and what its owner has left. A request that takes nothing answers
    here, as the handler would."""
    slug = request.path_params["slug"]
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("file_requests")
        .select("user_id, max_file_size_mb, is_active, expires_at")
        .eq("slug", slug)
        .execute(),
    )
    if not resp.data:
        raise HTTPExc(status_code=404, detail="File request not found")
    req = resp.data[0]
    if not req["is_active"]:
        raise HTTPExc(status_code=410, detail="This file request is no longer active")
    if _is_expired(req["expires_at"]):
        raise HTTPExc(status_code=410, detail="This file request has expired")

    from app.internal.storage import sanitized_storage_limit

    owner = await account_room(req["user_id"])
    return Room(
        free_bytes=owner.free_bytes,
        # A stranger must not learn the owner's usage.
        refusal=lambda: HTTPExc(status_code=413, detail=sanitized_storage_limit()),
        max_file_bytes=req["max_file_size_mb"] * 1024 * 1024,
    )


@router.post("/requests/{slug}/upload", tags=["File Requests"], summary="Upload a file to a request (anonymous)")
@bounded_body(BodyRule(max_bytes=lambda: _MAX_FILE_BYTES, room=_file_request_room))
@finishes_once_started
async def upload_to_file_request(
    request: Request,
    slug: str,
    file: UploadFile,
    uploader_name: str | None = Form(default=None, max_length=200),
    uploader_email: str | None = Form(default=None, max_length=300),
) -> dict:
    """Upload a file to a file request. No authentication required."""
    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    client = get_admin_client()

    # Fetch the request
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("file_requests")
            .select("*")
            .eq("slug", slug)
            .execute(),
        )
    except Exception as exc:
        logger.error("Failed to fetch file request %s: %s", slug, exc)
        raise HTTPExc(status_code=500, detail="Failed to fetch file request") from exc

    if not resp.data:
        raise HTTPExc(status_code=404, detail="File request not found")

    req = resp.data[0]
    request_id = req["id"]

    # Check active and not expired
    if not req["is_active"]:
        raise HTTPExc(status_code=410, detail="This file request is no longer active")

    if _is_expired(req["expires_at"]):
        raise HTTPExc(status_code=410, detail="This file request has expired")

    # Check upload count limit
    if req["upload_count"] >= req["max_files"]:
        raise HTTPExc(status_code=400, detail=f"Maximum {req['max_files']} files allowed for this request")

    # Validate required fields
    if req["require_name"] and not uploader_name:
        raise HTTPExc(status_code=400, detail="Uploader name is required for this request")
    if req["require_email"] and not uploader_email:
        raise HTTPExc(status_code=400, detail="Uploader email is required for this request")

    # Validate file type
    content_type = _resolve_content_type(file)
    if not content_type:
        raise HTTPExc(status_code=400, detail="Unsupported file type")

    # Validate size; the file stays in its temporary file
    size = file_size(file.file)
    max_size = req["max_file_size_mb"] * 1024 * 1024
    if size > max_size:
        raise HTTPExc(
            status_code=400,
            detail=f"File too large. Maximum size is {req['max_file_size_mb']} MB.",
        )
    if size == 0:
        raise HTTPExc(status_code=400, detail="File is empty")

    # Storage capacity (PR 3): the file is stored on the request owner's
    # account, so the check is the owner's. The answer carries no numbers —
    # a stranger must not learn the owner's usage.
    from app.internal.storage import (
        StorageLimitExceeded,
        ensure_storage_capacity,
        sanitized_storage_limit,
    )
    try:
        await ensure_storage_capacity(client, req["user_id"], size)
    except StorageLimitExceeded as exc:
        raise HTTPExc(status_code=413, detail=sanitized_storage_limit()) from exc

    # Generate storage path
    from core.nanoid import generate_slug as gen_slug
    file_slug = gen_slug()
    ext = _ALLOWED_TYPES[content_type]
    storage_path = f"requests/{request_id}/{file_slug}-{safe_object_name(file.filename or f'file.{ext}')}"

    # A name the storage cannot carry is refused with a 400 and a message
    # (a raw NUL fails the row insert with SQLSTATE 22021; one key segment
    # holds at most 255 bytes in UTF-8), before anything is stored.
    key_prefix = f"{file_slug}-"
    problem = object_name_problem(file.filename or "", key_prefix)
    if problem == "a NUL character":
        raise HTTPExc(status_code=400, detail="File name contains a NUL character.")
    if problem == "too long":
        at_most = MAX_NAME_SEGMENT_BYTES - len(key_prefix.encode("utf-8"))
        raise HTTPExc(status_code=400, detail=f"File name is too long (at most {at_most} bytes).")

    # Low-2 (the PR #62 security review): a NUL in an uploader field fails the
    # row insert with SQLSTATE 22021 and would answer 500 after the object was
    # stored. Refused here, beside the file-name check, before anything is
    # stored.
    if uploader_name and "\x00" in uploader_name:
        raise HTTPExc(status_code=400, detail="Uploader name contains a NUL character.")
    if uploader_email and "\x00" in uploader_email:
        raise HTTPExc(status_code=400, detail="Uploader email contains a NUL character.")

    # Upload to Supabase Storage. The body read is inside the try: a failure
    # there (a spooled-file rollover, a failed handle dup) gets the same
    # best-effort takedown and the clean 500 (3B-1).
    try:
        body = stored_body(file.file, size)
        await asyncio.to_thread(
            lambda: put_stored(
                client.storage.from_("html-files"),
                storage_path,
                body,
                {"content-type": content_type, "upsert": "true"},
            ),
        )
    except Exception as exc:
        # A put or a body read that raised can still have stored the object
        # (lost reply):
        # take it down best effort (3B-1).
        logger.error("Storage upload failed for file request %s: %s", slug, exc)
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([storage_path]),
            )
        except Exception:
            logger.warning("Could not remove %s after a failed put", storage_path, exc_info=True)
        raise HTTPExc(status_code=500, detail="Failed to upload file") from exc

    # Insert upload record
    filename = safe_display_name(file.filename or f"upload.{ext}")
    upload_data = {
        "file_request_id": request_id,
        "storage_path": storage_path,
        "filename": filename,
        "mime_type": content_type,
        "file_size": size,
        "uploader_name": uploader_name,
        "uploader_email": uploader_email,
    }

    try:
        upload_resp = await asyncio.to_thread(
            lambda: client.table("file_request_uploads").insert(upload_data).execute(),
        )
    except Exception as exc:
        logger.error("DB insert failed for file request upload: %s", exc)
        # The insert can have committed and lost its reply: re-read before
        # undoing, or the answer deletes a stored file behind its row.
        committed: bool | None
        try:
            re_resp = await asyncio.to_thread(
                lambda: client.table("file_request_uploads")
                .select("id")
                .eq("file_request_id", request_id)
                .eq("storage_path", storage_path)
                .execute(),
            )
            committed = bool(re_resp.data)
        except Exception as re_exc:
            logger.error("Re-read of the upload for request %s failed: %s", request_id, re_exc)
            committed = None
        if committed is True:
            logger.warning(
                "Upload row reply lost for request %s (%s); the file stays and the answer is success",
                request_id, storage_path,
            )
            upload_resp = re_resp
        elif committed is False:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove([storage_path]),
                )
            except Exception:
                pass
            raise HTTPExc(status_code=500, detail="Failed to save upload") from exc
        else:
            # Cannot tell: the object stays with its row if there is one
            # (a stray file is safer than a row without its file).
            logger.error(
                "Could not re-read the upload for request %s (%s); the object stays (3B-1)",
                request_id, storage_path,
            )
            raise HTTPExc(status_code=500, detail="Failed to save upload") from exc

    upload_row = upload_resp.data[0] if upload_resp.data else upload_data

    # Claim one slot of the request atomically. The upload row was inserted,
    # so a failed claim undoes it: a limit that can be lost is no limit.
    try:
        claimed = await _claim_file_request_slot(client, request_id, size)
    except HTTPExc:
        raise
    except Exception as exc:
        logger.error(
            "Slot claim failed for file request upload %s (%s): %s",
            upload_row.get("id", ""),
            storage_path,
            exc,
        )
        claimed = "error"

    # One shape for both claim outcomes: object first, then the row. The
    # answer is False when something could not go — then what stayed keeps
    # its slot and the count is not written (3B-1).
    if claimed is None or claimed == "error":
        undone = await _undo_file_request_upload(client, storage_path, upload_row)
        if claimed is None:
            # Full: nothing was counted, so the count is not written.
            raise HTTPExc(status_code=400, detail=f"Maximum {req['max_files']} files allowed for this request")
        if undone:
            try:
                await _refund_file_request_slot(client, request_id)
            except Exception as count_exc:
                logger.error("Slot-count refund for request %s failed: %s", request_id, count_exc)
        else:
            logger.error(
                "Upload %s (%s) stays with its claimed slot after a failed claim (3B-1)",
                upload_row.get("id", ""),
                storage_path,
            )
        raise HTTPExc(status_code=500, detail="Failed to save upload")

    return {
        "id": upload_row.get("id", ""),
        "filename": filename,
        "file_size": size,
        "mime_type": content_type,
        "message": "File uploaded successfully",
    }


async def _undo_file_request_upload(client, storage_path: str, upload_row: dict) -> bool:
    """Take a refused or failed-claim upload down: the object first, then its
    row. False when something could not be removed — what stayed keeps its
    slot, and the caller does not write the count."""
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_("html-files").remove([storage_path]),
        )
    except Exception as undo_exc:
        logger.error(
            "Undo of object %s for upload %s failed: %s",
            storage_path,
            upload_row.get("id", ""),
            undo_exc,
        )
        return False
    try:
        await asyncio.to_thread(
            lambda: client.table("file_request_uploads")
            .delete()
            .eq("id", upload_row["id"])
            .execute(),
        )
    except Exception as undo_exc:
        logger.error(
            "Undo of upload %s (%s) failed: %s", upload_row.get("id", ""), storage_path, undo_exc
        )
        return False
    return True


async def _refund_file_request_slot(client, request_id) -> None:
    """Set the request's count and bytes from its upload rows, with the
    current upload_count in the WHERE (the claim's own pattern). One query
    carries the sizes; its length is the count."""
    for _ in range(_MAX_CLAIM_ROUNDS):
        cur = await asyncio.to_thread(
            lambda: client.table("file_requests")
            .select("upload_count")
            .eq("id", request_id)
            .execute(),
        )
        rows = cur.data or []
        if not rows:
            return
        owned = await asyncio.to_thread(
            lambda: client.table("file_request_uploads")
            .select("file_size")
            .eq("file_request_id", request_id)
            .execute(),
        )
        real_count = len(owned.data or [])
        real_bytes = sum(u["file_size"] or 0 for u in owned.data or [])
        updated = await asyncio.to_thread(
            lambda c=rows[0]["upload_count"], n=real_count, b=real_bytes: client.table(
                "file_requests"
            )
            .update({"upload_count": n, "total_size_bytes": b})
            .eq("id", request_id)
            .eq("upload_count", c)
            .execute(),
        )
        if updated.data:
            return
    # Every round raced a concurrent writer; after the last one the count is
    # still not written. Say so once, instead of returning without a word
    # (3B-1 review).
    logger.warning(
        "Slot refund for file request %s gave up after %d rounds;"
        " its count is not written",
        request_id,
        _MAX_CLAIM_ROUNDS,
    )