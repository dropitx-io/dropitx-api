"""File upload endpoints — single and batch file sharing."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Request, UploadFile, Form
from fastapi.exceptions import HTTPException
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
from core.anon_quota import anon_quota_exceeded, claim_anon_quota, refund_anon_quota
from core.config import settings
from core.extract_text import extract_text_from_html, extract_text_from_markdown
from core.language_detect import detect_language, get_all_languages
from core.nanoid import generate_delete_token, generate_slug
from core.object_keys import object_name_problem
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.security import hash_password
from core.share_urls import share_page_url
from core.thumbnail import thumbnail_key
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(route_class=UploadRoute)

# Allowed MIME types and their extensions (A2: expanded for general file
# support; public: the delete sweep enumerates the fixed-key names from it).
ALLOWED_TYPES: dict[str, str] = {
    # Text / markup
    "text/html": "html",
    "text/htm": "html",
    "text/markdown": "md",
    "text/plain": "txt",
    # Documents
    "application/pdf": "pdf",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    # Images
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    # Video
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-msvideo": "avi",
    "video/x-matroska": "mkv",
    # Audio
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/webm": "weba",
    # Archives
    "application/zip": "zip",
    "application/x-rar-compressed": "rar",
    "application/x-7z-compressed": "7z",
    "application/gzip": "gz",
    "application/x-tar": "tar",
}

# Extension-to-content_type mapping for fallback detection (public: the
# delete sweep enumerates the fixed-key names from it).
EXT_MAP: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".tiff": "image/tiff",
    ".tif": "image/tiff",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".zip": "application/zip",
    ".rar": "application/x-rar-compressed",
    ".7z": "application/x-7z-compressed",
    ".gz": "application/gzip",
    ".tar": "application/x-tar",
}

# Text-like MIME types that get text extraction for search indexing
TEXT_TYPES: set[str] = {"text/html", "text/htm", "text/markdown", "text/plain"}

_MAX_SIZE_TEXT = 50 * 1024 * 1024    # 50 MB for text files
_MAX_SIZE_BINARY = 500 * 1024 * 1024  # 500 MB for binary files


# Expiration options (seconds)
_EXPIRATION_OPTIONS: dict[str, int] = {
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
    "7d": 604800,
    "30d": 2592000,
}
_DEFAULT_EXPIRATION = 2592000  # 30 days


class UploadResponse:
    """Response model for single upload endpoint."""

    def __init__(
        self,
        slug: str,
        url: str,
        filename: str,
        deleteToken: str,
        encrypted: bool = False,
        encryption_iv: str | None = None,
        encryption_salt: str | None = None,
        burn_after_reading: bool = False,
        one_time_download: bool = False,
        expires_at: str | None = None,
        password_protected: bool = False,
        language: str | None = None,
    ):
        self.slug = slug
        self.url = url
        self.filename = filename
        self.deleteToken = deleteToken
        self.encrypted = encrypted
        self.encryption_iv = encryption_iv
        self.encryption_salt = encryption_salt
        self.burn_after_reading = burn_after_reading
        self.one_time_download = one_time_download
        self.expires_at = expires_at
        self.password_protected = password_protected
        self.language = language

    def dict(self) -> dict:
        return {
            "slug": self.slug,
            "url": self.url,
            "filename": self.filename,
            "deleteToken": self.deleteToken,
            "encrypted": self.encrypted,
            "encryption_iv": self.encryption_iv,
            "encryption_salt": self.encryption_salt,
            "burn_after_reading": self.burn_after_reading,
            "one_time_download": self.one_time_download,
            "expires_at": self.expires_at,
            "password_protected": self.password_protected,
            "language": self.language,
        }


class BatchUploadResponse(BaseModel):
    """Response model for batch upload endpoint (A1)."""
    group_slug: str
    group_url: str
    files: list[dict]


@router.post("/upload", tags=["Upload"])
@bounded_body(BodyRule(max_bytes=lambda: _MAX_SIZE_BINARY, room=web_upload_room))
@finishes_once_started
async def upload(
    request: Request,
    file: UploadFile,
    user: User | None = Depends(get_optional_user),
    # Query params for optional features
    encrypted: bool = False,
    encryption_iv: str | None = None,
    encryption_salt: str | None = None,
    burn_after_reading: bool = False,
    one_time_download: bool = False,
    expires_in: str | None = Form(default=None),
    max_downloads: int | None = Form(default=None),
    password: str | None = Form(default=None, max_length=128),
    language: str | None = Form(default=None, description="Programming language for syntax highlighting"),
) -> dict:
    """Upload a file. Optional auth for linking to user."""
    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Validate encryption params
    # Note: IV and salt are packed into the ciphertext by the client's crypto.ts,
    # so they're optional metadata fields. The actual IV/salt are in the encrypted content.

    # Validate file type
    content_type = _resolve_content_type(file)
    if not content_type:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type.",
        )

    # A name the row cannot carry is refused before anything is stored —
    # the same check the multi and file-request routes have. A raw NUL in
    # the name fails the shares insert with SQLSTATE 22021 (a 500 today).
    problem = object_name_problem(file.filename or "", "")
    if problem == "a NUL character":
        raise HTTPException(
            status_code=400,
            detail="The file has a name with a NUL character.",
        )

    # Validate size. The file stays where the parser spooled it.
    size = file_size(file.file)
    is_binary = content_type not in TEXT_TYPES
    max_size = _MAX_SIZE_BINARY if is_binary else _MAX_SIZE_TEXT
    if size > max_size:
        raise HTTPException(
            status_code=400, detail=f"File too large. Maximum size is {max_size // (1024*1024)} MB."
        )
    if size == 0:
        raise HTTPException(status_code=400, detail="File is empty.")

    # Validate max_downloads (A3)
    if max_downloads is not None and max_downloads < 1:
        raise HTTPException(status_code=400, detail="max_downloads must be >= 1")

    # Validate expires_in (A4)
    expires_seconds = _resolve_expiration(expires_in)
    # F-2: an upload without an account lives at most ANON_SHARE_EXPIRY_DAYS,
    # so the operator can tune how long an anonymous share lives. An explicit
    # expires_in can ask for less, never for more: the setting is a ceiling.
    if user is None:
        expires_seconds = min(expires_seconds, settings.anon_share_expiry_days * 86400)

    # Generate identifiers
    slug = generate_slug()
    ext = ALLOWED_TYPES[content_type]
    storage_path = f"shares/{slug}.{ext}"
    delete_token = generate_delete_token()

    # Detect language for syntax highlighting
    detected_language = detect_language(
        filename=file.filename,
        mime_type=content_type,
        explicit_language=language,
    )

    # Storage capacity (PR 3), before anything is stored. Anonymous uploads
    # have no account to charge; instead they claim their bytes against the
    # F-2 daily ceiling for their address (nothing stored on a refusal).
    client = get_admin_client()
    quota_claimed: int | None = None
    if user is not None:
        from app.internal.storage import ensure_storage_capacity
        await ensure_storage_capacity(client, user.id, size)
    else:
        if not await asyncio.to_thread(claim_anon_quota, ip, size):
            raise anon_quota_exceeded(ip)
        quota_claimed = size

    # Upload to Supabase Storage. The route runs to its end on a cancel
    # (finishes_once_started), so the outcome is complete or undone by the
    # normal error paths below (3B-1); the body read is inside the try, so a
    # failure there (a spooled-file rollover, a failed handle dup) gets the
    # same undo (3B-1).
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
        # take it down best effort; the charge is refunded only when it is
        # really gone (3B-1).
        logger.error("Storage upload failed for slug=%s: %s", slug, exc)
        if await _cleanup_storage(storage_path):
            await asyncio.to_thread(refund_anon_quota, ip, quota_claimed)
        else:
            logger.error(
                "Object of slug=%s could not be taken down after a failed put;"
                " the quota charge stays with it (3B-1)",
                slug,
            )
        raise HTTPException(status_code=500, detail="Failed to upload file") from exc

    # Extract plain text for search (only for text-based files, skip if encrypted)
    plain_text = ""
    if not encrypted and content_type in TEXT_TYPES:
        content_str = text_head(file)
        if content_type in ("text/html", "text/htm"):
            plain_text = extract_text_from_html(content_str)
        else:
            plain_text = extract_text_from_markdown(content_str)

    # Insert into shares table
    share_url = share_page_url(slug)
    filename = file.filename or f"upload.{ext}"

    # Calculate expires_at
    from datetime import datetime, timezone, timedelta
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)).isoformat()

    row_data: dict = {
        "slug": slug,
        "user_id": user.id if user else None,
        "storage_path": storage_path,
        "filename": filename,
        "title": None,
        "is_private": False,
        "delete_token": delete_token,
        "content_text": plain_text[:5000] if plain_text else None,
        "file_size": size,
        "mime_type": content_type,
        "source": "upload",
        "encrypted": encrypted,
        "encryption_iv": encryption_iv,
        "encryption_salt": encryption_salt,
        "burn_after_reading": burn_after_reading,
        "one_time_download": one_time_download,
        "expires_at": expires_at,
    }
    if detected_language:
        row_data["language"] = detected_language
    if max_downloads is not None:
        row_data["max_downloads"] = max_downloads
    if password:
        row_data["password_hash"] = hash_password(password)

    try:
        await asyncio.to_thread(
            lambda: client.table("shares").insert(row_data).execute(),
        )
    except Exception as exc:
        logger.error("DB insert failed for slug=%s: %s", slug, db_error(exc))
        # The insert can have committed and lost its reply: re-read before
        # undoing, or the answer deletes a stored share behind its row.
        committed = await _row_committed(client, row_data)
        if committed is True:
            logger.warning(
                "Insert reply lost for slug=%s; the share stays and the answer is success",
                slug,
            )
        elif committed is False:
            if await _cleanup_storage(storage_path):
                await asyncio.to_thread(refund_anon_quota, ip, quota_claimed)
            else:
                logger.error(
                    "Object of slug=%s could not be removed after a failed insert;"
                    " the quota charge stays with it (3B-1)",
                    slug,
                )
            raise HTTPException(status_code=500, detail="Failed to save share") from exc
        else:
            # The re-read failed: cannot tell. The object and the charge stay
            # (a stray file is safer than a share without its file).
            logger.error(
                "Could not re-read slug=%s after a failed insert; the object and"
                " the quota charge stay (3B-1)",
                slug,
            )
            raise HTTPException(status_code=500, detail="Failed to save share") from exc

    # Generate thumbnail for images (fire-and-forget). A thumbnail is a public
    # asset, so none is made for content that is gated or ephemeral.
    if not (password or encrypted or burn_after_reading or one_time_download or max_downloads is not None):
        from core.thumbnail import maybe_generate_thumbnail
        asyncio.create_task(
            maybe_generate_thumbnail(stored_body(file.file, size), content_type, storage_path)
        )

    resp = UploadResponse(
        slug=slug,
        url=share_url,
        filename=filename,
        deleteToken=delete_token,
        encrypted=encrypted,
        encryption_iv=encryption_iv,
        encryption_salt=encryption_salt,
        burn_after_reading=burn_after_reading,
        one_time_download=one_time_download,
        expires_at=expires_at,
        password_protected=bool(password),
        language=detected_language,
    )
    return resp.dict()


@router.post("/upload/batch", tags=["Upload"])
@bounded_body(
    # 40 files: a little over the 20 the handler allows, so its message answers.
    BodyRule(max_bytes=lambda: 20 * _MAX_SIZE_BINARY, max_files=40, room=web_upload_room)
)
@finishes_once_started
async def upload_batch(
    request: Request,
    files: list[UploadFile],
    user: User | None = Depends(get_optional_user),
    max_downloads: int | None = Form(default=None),
    expires_in: str | None = Form(default=None),
    password: str | None = Form(default=None, max_length=128),
) -> dict:
    """Upload multiple files as a group (A1). Returns group slug + individual file URLs."""
    if not files:
        raise HTTPException(status_code=400, detail="No files provided.")
    if len(files) > 20:
        raise HTTPException(status_code=400, detail="Maximum 20 files per batch.")

    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Validate max_downloads (A3)
    if max_downloads is not None and max_downloads < 1:
        raise HTTPException(status_code=400, detail="max_downloads must be >= 1")

    # Validate expires_in (A4)
    expires_seconds = _resolve_expiration(expires_in)
    # F-2: ANON_SHARE_EXPIRY_DAYS is the ceiling for uploads without an
    # account: an explicit expires_in can ask for less, never for more.
    if user is None:
        expires_seconds = min(expires_seconds, settings.anon_share_expiry_days * 86400)

    client = get_admin_client()
    group_slug = generate_slug()

    # Pass 1 (PR 3, review round): validate every file and total its size
    # without reading it. The capacity check runs once, before the first
    # upload; pass 2 then uploads one file at a time.
    prepared: list[tuple[UploadFile, str, int]] = []
    total_bytes = 0
    for file in files:
        content_type = _resolve_content_type(file)
        if not content_type:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type: {file.filename}",
            )

        size = file_size(file.file)
        is_binary = content_type not in TEXT_TYPES
        max_size = _MAX_SIZE_BINARY if is_binary else _MAX_SIZE_TEXT
        if size > max_size:
            raise HTTPException(
                status_code=400,
                detail=f"File {file.filename} too large. Max {max_size // (1024*1024)} MB.",
            )
        if size == 0:
            raise HTTPException(status_code=400, detail=f"File {file.filename} is empty.")

        prepared.append((file, content_type, size))
        total_bytes += size

    # Storage capacity (PR 3) for the whole group. Anonymous uploads have no
    # account to charge; instead they claim the group's bytes against the
    # F-2 daily ceiling for their address (nothing stored on a refusal).
    quota_claimed: int | None = None
    if user is not None:
        from app.internal.storage import ensure_storage_capacity
        await ensure_storage_capacity(client, user.id, total_bytes)
    else:
        if not await asyncio.to_thread(claim_anon_quota, ip, total_bytes):
            raise anon_quota_exceeded(ip)
        quota_claimed = total_bytes

    # Create share_groups record (A1)
    from datetime import datetime, timezone, timedelta
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_seconds)).isoformat()

    try:
        await asyncio.to_thread(
            lambda: client.table("share_groups").insert(
                {
                    "slug": group_slug,
                    "user_id": user.id if user else None,
                }
            ).execute(),
        )
    except Exception as exc:
        logger.error("Failed to create share_group slug=%s: %s", group_slug, exc)
        # The insert can have committed and lost its reply: re-read before
        # undoing. Committed: the batch goes on — the files name this group.
        try:
            still = await asyncio.to_thread(
                lambda: client.table("share_groups").select("slug").eq("slug", group_slug).execute(),
            )
        except Exception as re_exc:
            logger.error("Re-read of share_group slug=%s failed: %s", group_slug, db_error(re_exc))
            if quota_claimed is not None:
                await asyncio.to_thread(refund_anon_quota, ip, quota_claimed)
            raise HTTPException(status_code=500, detail="Failed to create share group") from re_exc
        if not still.data:
            if quota_claimed is not None:
                await asyncio.to_thread(refund_anon_quota, ip, quota_claimed)
            raise HTTPException(status_code=500, detail="Failed to create share group") from exc
        logger.warning("share_groups reply lost for slug=%s; the batch goes on", group_slug)

    # Upload each file
    uploaded_files: list[dict] = []
    uploaded_paths: list[str] = []
    share_rows: list[dict] = []  # every row whose insert is tried

    # Pass 2: upload one file at a time (3B-1).
    for file, content_type, size in prepared:
        slug = generate_slug()
        ext = ALLOWED_TYPES[content_type]
        storage_path = f"shares/{slug}.{ext}"
        delete_token = generate_delete_token()

        # Upload to storage. The path is recorded before the put: a put that
        # stores and then raises is taken down by the normal undo (3B-1); the
        # body read is inside the try so its failure gets the same undo
        # (3B-1).
        uploaded_paths.append(storage_path)
        try:
            body = stored_body(file.file, size)
            await asyncio.to_thread(
                lambda sp=storage_path, cb=body, ct=content_type: put_stored(
                    client.storage.from_("html-files"),
                    sp,
                    cb,
                    {"content-type": ct, "upsert": "true"},
                ),
            )
        except Exception as exc:
            logger.error("Storage upload failed for slug=%s: %s", slug, exc)
            kept_bytes = await _cleanup_batch(share_rows, uploaded_paths, group_slug, client)
            if quota_claimed is not None:
                await asyncio.to_thread(refund_anon_quota, ip, quota_claimed - kept_bytes)
            raise HTTPException(status_code=500, detail=f"Failed to upload {file.filename}") from exc

        # Extract text (only for text-based files)
        plain_text = None
        if content_type in TEXT_TYPES:
            content_str = text_head(file)
            if content_type in ("text/html", "text/htm"):
                plain_text = extract_text_from_html(content_str)
            else:
                plain_text = extract_text_from_markdown(content_str)

        share_url = share_page_url(slug)
        filename = file.filename or f"upload.{ext}"

        row_data: dict = {
            "slug": slug,
            "user_id": user.id if user else None,
            "storage_path": storage_path,
            "filename": filename,
            "title": None,
            "is_private": False,
            "delete_token": delete_token,
            "content_text": plain_text[:5000] if plain_text else None,
            "file_size": size,
            "mime_type": content_type,
            "source": "upload",
            "group_id": group_slug,
            "expires_at": expires_at,
        }
        if max_downloads is not None:
            row_data["max_downloads"] = max_downloads
        if password:
            row_data["password_hash"] = hash_password(password)

        share_rows.append(row_data)
        try:
            await asyncio.to_thread(
                lambda rd=row_data: client.table("shares").insert(rd).execute(),
            )
        except Exception as exc:
            logger.error("DB insert failed for slug=%s: %s", slug, db_error(exc))
            kept_bytes = await _cleanup_batch(share_rows, uploaded_paths, group_slug, client)
            if quota_claimed is not None:
                await asyncio.to_thread(refund_anon_quota, ip, quota_claimed - kept_bytes)
            raise HTTPException(status_code=500, detail=f"Failed to save {file.filename}") from exc

        # Generate thumbnail for images (fire-and-forget); thumbnails are public
        # assets, so none is made for password-protected or download-limited content.
        if not (password or max_downloads is not None):
            from core.thumbnail import maybe_generate_thumbnail
            asyncio.create_task(
                maybe_generate_thumbnail(stored_body(file.file, size), content_type, storage_path)
            )

        uploaded_files.append({
            "slug": slug,
            "url": share_url,
            "filename": filename,
            "deleteToken": delete_token,
        })

    group_url = f"{settings.frontend_url}/g/{group_slug}"
    return {
        "group_slug": group_slug,
        "group_url": group_url,
        "files": uploaded_files,
    }


def _resolve_content_type(file: UploadFile) -> str | None:
    """Determine valid content type from UploadFile metadata."""
    # Check content_type first
    ct = (file.content_type or "").lower().split(";")[0].strip()
    if ct in ALLOWED_TYPES:
        return ct

    # Fallback: check filename extension
    if file.filename:
        fname = file.filename.lower()
        for ext, mapped_ct in EXT_MAP.items():
            if fname.endswith(ext):
                return mapped_ct

    return None


def _resolve_expiration(expires_in: str | None) -> int:
    """Resolve expiration string to seconds (A4). Accepts '1h','6h','24h','7d','30d' or int."""
    if expires_in is None:
        return _DEFAULT_EXPIRATION
    expires_in = expires_in.strip()
    if expires_in in _EXPIRATION_OPTIONS:
        return _EXPIRATION_OPTIONS[expires_in]
    try:
        val = int(expires_in)
        if val < 60:
            raise HTTPException(status_code=400, detail="Minimum expiration is 60 seconds")
        if val > _EXPIRATION_OPTIONS["30d"]:
            raise HTTPException(status_code=400, detail="Maximum expiration is 30 days")
        return val
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid expires_in. Use: {', '.join(_EXPIRATION_OPTIONS.keys())} or seconds as integer.",
        )


async def _row_committed(client, row: dict) -> bool | None:
    """Whether an insert that raised still committed its row: the re-read is
    by slug and the row's own delete_token, so it never answers for another
    request's share. None when the re-read itself fails (cannot tell)."""
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("id")
            .eq("slug", row["slug"])
            .eq("delete_token", row["delete_token"])
            .execute(),
        )
    except Exception as exc:
        logger.warning("Re-read of slug=%s failed: %s", row["slug"], db_error(exc))
        return None
    return bool(resp.data)


async def _cleanup_storage(storage_path: str) -> bool:
    """Remove an uploaded file from storage (compensating transaction). The
    answer says whether the object is really gone: the quota refund happens
    only for bytes that are (3B-1)."""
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


async def _cleanup_batch(
    share_rows: list[dict], uploaded_paths: list[str], group_slug: str, client
) -> int:
    """Compensating transaction for batch upload failures (A1): the share rows,
    then the files, then the group. The answer is the bytes that stay stored:
    a row that cannot be removed keeps its file, and a file whose removal
    fails keeps its charge (3B-1: refund only what is really gone)."""
    kept = await remove_own_share_rows(share_rows)
    kept_paths = {row["storage_path"] for row in kept}
    kept_bytes = sum(row["file_size"] for row in kept)
    sizes = {row["storage_path"]: row["file_size"] for row in share_rows}
    paths = [path for path in uploaded_paths if path not in kept_paths]
    stuck: list[str] = []
    if paths:
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove(paths),
            )
        except Exception:
            # The bulk call failed as a whole; that says nothing about the
            # single objects. Retry one by one: only the objects that really
            # could not go keep their bytes (3B-1).
            logger.warning("Bulk removal of %d batch objects failed; removing one by one", len(paths), exc_info=True)
            for path in paths:
                if not await _cleanup_storage(path):
                    stuck.append(path)
        # The public thumbnails of the removed files go too; one that is still
        # being made is caught by the thumbnail recheck (3B-1, Later-1).
        thumbs = [thumbnail_key(p) for p in paths if p not in stuck]
        if thumbs:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove(thumbs),
                )
            except Exception:
                logger.warning("Failed to cleanup batch thumbnails=%s", thumbs, exc_info=True)
    kept_bytes += sum(sizes.get(p, 0) for p in stuck)
    if not kept:
        try:
            await asyncio.to_thread(
                lambda: client.table("share_groups").delete().eq("slug", group_slug).execute(),
            )
        except Exception:
            logger.warning("Failed to cleanup share_group slug=%s", group_slug, exc_info=True)
    return kept_bytes
