"""Multi-file upload endpoint — upload multiple files under a single share."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import List

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel

from app.dependencies import User, get_client_ip, get_optional_user
from app.internal.cancelled_upload import remove_own_share_rows
from app.internal.content_swap import finishes_once_started
from app.internal.stored_file import file_size
from app.internal.upload_body import (
    BodyRule,
    UploadRoute,
    bounded_body,
    put_stored,
    stored_body,
    text_head,
    web_upload_room,
)
from app.public._share_auth import require_share_visible
from core.anon_quota import anon_quota_exceeded, claim_anon_quota, refund_anon_quota
from core.config import settings
from core.extract_text import extract_text_from_html, extract_text_from_markdown
from core.nanoid import generate_delete_token, generate_slug
from core.object_keys import MAX_NAME_SEGMENT_BYTES, object_name_problem, safe_display_name, safe_object_name
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.security import hash_password
from core.share_urls import share_page_url
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(route_class=UploadRoute)

# Allowed MIME types and their extensions
_ALLOWED_TYPES: dict[str, str] = {
    "text/html": "html",
    "text/htm": "html",
    "text/markdown": "md",
    "text/plain": "md",
}

_EXT_MAP: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
}

_MAX_SIZE_PER_FILE = 50 * 1024 * 1024  # 50 MB
_MAX_FILES = 20  # Max files per multi-upload


class MultiFileResponse(BaseModel):
    """Response for multi-file upload."""
    slug: str
    url: str
    delete_token: str
    files: list[dict]
    file_count: int


@router.post(
    "/upload/multi",
    response_model=MultiFileResponse,
    tags=["Upload"],
    summary="Upload multiple files as a single share",
)
@bounded_body(
    BodyRule(
        max_bytes=lambda: _MAX_FILES * _MAX_SIZE_PER_FILE,
        max_files=2 * _MAX_FILES,  # past _MAX_FILES the handler answers
        room=web_upload_room,
    )
)
@finishes_once_started
async def multi_upload(
    request: Request,
    files: List[UploadFile] = File(..., description="Files to upload (up to 20)"),
    title: str | None = Form(None),
    custom_slug: str | None = Form(None),
    is_private: bool = Form(False),
    password: str | None = Form(default=None, max_length=128),
    user: User | None = Depends(get_optional_user),
) -> MultiFileResponse:
    """Upload multiple HTML/Markdown files under a single share URL."""
    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    if not files:
        raise HTTPException(status_code=400, detail="No files provided")
    if len(files) > _MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {_MAX_FILES} files allowed")
    if is_private and user is None:
        # A private share is readable by its owner only, so an ownerless one is unreadable.
        raise HTTPException(status_code=400, detail="Private shares require sign-in")

    client = get_admin_client()
    slug = generate_slug()
    delete_token = generate_delete_token()

    # Pass 1 (PR 3, review round): validate every file and total its size
    # without reading it. The capacity check runs once, before the first
    # upload; pass 2 then uploads one file at a time.
    prepared: list[tuple[int, UploadFile, str, int]] = []
    total_bytes = 0
    for idx, file in enumerate(files):
        # A name the storage cannot carry is refused here, in pass 1, so
        # nothing is stored when one member of the batch is bad.
        key_prefix = f"{idx:03d}-"
        problem = object_name_problem(file.filename or "", key_prefix)
        if problem is not None:
            if problem == "a NUL character":
                raise HTTPException(
                    status_code=400,
                    detail=f"File {idx + 1} has a name with a NUL character.",
                )
            at_most = MAX_NAME_SEGMENT_BYTES - len(key_prefix.encode("utf-8"))
            raise HTTPException(
                status_code=400,
                detail=f"File {idx + 1} has a name that is too long (at most {at_most} bytes).",
            )
        content_type = _resolve_content_type(file)
        if not content_type:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid file type for '{file.filename}'. Only .html, .htm, and .md files are allowed.",
            )

        size = file_size(file.file)
        if size > _MAX_SIZE_PER_FILE:
            raise HTTPException(
                status_code=400,
                detail=f"File '{file.filename}' too large. Maximum size is 50 MB.",
            )
        if size == 0:
            raise HTTPException(status_code=400, detail=f"File '{file.filename}' is empty.")

        prepared.append((idx, file, content_type, size))
        total_bytes += size

    # Storage capacity (PR 3) for all members at once. Anonymous uploads have
    # no account to charge; instead they claim the request's bytes against
    # the F-2 daily ceiling for their address (nothing stored on a refusal).
    quota_claimed: int | None = None
    if user is not None:
        from app.internal.storage import ensure_storage_capacity
        await ensure_storage_capacity(client, user.id, total_bytes)
    else:
        if not await asyncio.to_thread(claim_anon_quota, ip, total_bytes):
            raise anon_quota_exceeded(ip)
        quota_claimed = total_bytes

    uploaded_paths: list[str] = []
    file_records: list[dict] = []
    share_rows: list[dict] = []  # the share row, once its insert is tried
    combined_text = ""

    try:
        # Pass 2: upload one member at a time.
        for idx, file, content_type, size in prepared:
            ext = _ALLOWED_TYPES[content_type]
            storage_path = f"shares/{slug}/{idx:03d}-{safe_object_name(file.filename or f'file.{ext}')}"
            filename = safe_display_name(file.filename or f"upload.{ext}")

            # Read everything the member needs BEFORE the put. The route runs
            # to its end on a cancel (finishes_once_started), and the request's
            # form files are closed while it finishes: a read after the gated
            # put raised "I/O operation on closed file" and undid a share whose
            # object was already stored (measured, 3B-1).
            body = stored_body(file.file, size)
            content_str = text_head(file)
            plain_text = (
                extract_text_from_html(content_str)
                if ext == "html"
                else extract_text_from_markdown(content_str)
            )
            combined_text += plain_text[:2000] + "\n"

            # Upload to Supabase Storage. The path is recorded before the
            # put: a put that stores and then raises is taken down by the
            # normal undo (3B-1).
            uploaded_paths.append(storage_path)
            await asyncio.to_thread(
                lambda sp=storage_path, cb=body, ct=content_type: put_stored(
                    client.storage.from_("html-files"),
                    sp,
                    cb,
                    {"content-type": ct, "upsert": "true"},
                ),
            )

            file_records.append({
                "share_slug": slug,
                "storage_path": storage_path,
                "filename": filename,
                "mime_type": content_type,
                "file_size": size,
                "sort_order": idx,
            })

        # Insert share row (backward-compatible: first file's data in main row)
        first_file = file_records[0]
        share_url = share_page_url(slug)

        # F-2: an upload without an account expires after the anonymous
        # window. Without this the row carries no expires_at, so neither the
        # read path nor the cleanup loop ever retires it. An owned upload
        # keeps the no-expiry shape it had.
        share_row: dict = {
            "slug": slug,
            "user_id": user.id if user else None,
            "storage_path": first_file["storage_path"],
            "filename": first_file["filename"],
            "title": title,
            "is_private": is_private,
            "delete_token": delete_token,
            "content_text": combined_text[:5000],
            "file_size": sum(f["file_size"] for f in file_records),
            "mime_type": first_file["mime_type"],
            "source": "upload",
            "password_hash": hash_password(password) if password else None,
        }
        if user is None:
            share_row["expires_at"] = (
                datetime.now(timezone.utc) + timedelta(days=settings.anon_share_expiry_days)
            ).isoformat()

        share_rows.append(share_row)
        await asyncio.to_thread(
            lambda: client.table("shares").insert(share_row).execute(),
        )

        # Insert share_files rows (skip first if only 1 file — backward compat)
        if len(file_records) > 1:
            share_resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("id")
                .eq("slug", slug)
                .execute()
            )
            share_id = share_resp.data[0]["id"] if share_resp.data else None

            # A share without its member rows is broken, so a lost or empty
            # id read-back undoes the upload instead of answering success
            # (3B-1): the outer handler takes row, members and objects down.
            if not share_id:
                raise RuntimeError(f"share id for slug={slug} could not be read back")

            if share_id:
                files_to_insert = []
                for rec in file_records:
                    files_to_insert.append({
                        "share_id": share_id,
                        "storage_path": rec["storage_path"],
                        "filename": rec["filename"],
                        "mime_type": rec["mime_type"],
                        "file_size": rec["file_size"],
                        "sort_order": rec["sort_order"],
                    })

                await asyncio.to_thread(
                    lambda: client.table("share_files")
                    .insert(files_to_insert)
                    .execute()
                )

    except HTTPException:
        await _undo_multi_upload(share_rows, uploaded_paths, ip, quota_claimed, slug)
        raise
    except Exception as exc:
        logger.error("Multi-upload failed for slug=%s: %s", slug, db_error(exc))
        await _undo_multi_upload(share_rows, uploaded_paths, ip, quota_claimed, slug)
        raise HTTPException(status_code=500, detail="Failed to upload files") from exc

    return MultiFileResponse(
        slug=slug,
        url=share_url,
        delete_token=delete_token,
        files=file_records,
        file_count=len(file_records),
    )


def _anon_expired(row: dict) -> bool:
    """True for an anonymous row past its expires_at (F-2).

    An owned row is never decided here: its expiry keeps the owned-share
    answers, not the anonymous 404.
    """
    expires = row.get("expires_at")
    if not expires or row.get("user_id") is not None:
        return False
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    return datetime.now(timezone.utc) > expires


@router.get(
    "/shares/{slug}/files",
    tags=["Upload"],
    summary="List files in a multi-file share",
)
async def list_share_files(
    slug: str,
    user: User | None = Depends(get_optional_user),
):
    """List all files attached to a share."""
    client = get_admin_client()

    # Get share ID
    share_resp = await asyncio.to_thread(
        lambda: client.table("shares")
        .select("id, is_private, user_id, enc_version, expires_at")
        .eq("slug", slug)
        .execute()
    )
    if not share_resp.data:
        raise HTTPException(status_code=404, detail="Share not found")

    share = share_resp.data[0]
    # Visibility first, so a stranger reads the same 404 a private plain share
    # gives — the encrypted 409 would set an encrypted share apart.
    require_share_visible(share, user)
    if _anon_expired(share):
        # F-2: an anonymous share past its expiry no longer exists for a
        # visitor — the same 404 a missing share gives.
        raise HTTPException(status_code=404, detail="Share not found")
    if share.get("enc_version") is not None:
        # An encrypted share has exactly one opaque member (its container);
        # its member-file list would be a lie, so it does not exist.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "encrypted_share_conflict",
                "message": "An encrypted share has no member-file list",
            },
        )

    # Get files (storage_path is internal and not part of the listing)
    files_resp = await asyncio.to_thread(
        lambda: client.table("share_files")
        .select("id, share_id, filename, mime_type, file_size, sort_order, created_at")
        .eq("share_id", share["id"])
        .order("sort_order")
        .execute()
    )

    return {"slug": slug, "files": files_resp.data or []}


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


async def _undo_multi_upload(
    share_rows: list[dict],
    uploaded_paths: list[str],
    ip: str,
    quota_claimed: int | None,
    slug: str,
) -> None:
    """Undo a failed multi upload: the share row (its share_files go with
    it), then the files. The charge is refunded only when everything is
    really gone; what stayed keeps it, and the answer says so (3B-1)."""
    something_stayed = bool(share_rows) and bool(await remove_own_share_rows(share_rows))
    if not something_stayed:
        for path in uploaded_paths:
            if not await _cleanup_storage(path):
                something_stayed = True
    if quota_claimed is not None and not something_stayed:
        await asyncio.to_thread(refund_anon_quota, ip, quota_claimed)
    elif something_stayed:
        logger.error(
            "Multi upload slug=%s failed and its undo could not finish;"
            " the quota charge stays with what is stored (3B-1)",
            slug,
        )


async def _cleanup_storage(storage_path: str) -> bool:
    """Remove an uploaded file from storage (compensating transaction). The
    answer says whether the object is really gone (3B-1)."""
    try:
        client = get_admin_client()
        await asyncio.to_thread(
            lambda: client.storage.from_("html-files").remove([storage_path]),
        )
        return True
    except Exception:
        logger.warning(
            "Failed to cleanup storage path=%s", storage_path, exc_info=True
        )
        return False
