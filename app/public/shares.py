"""Public share endpoints — view content, delete, set-password, unlock, download."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.dashboard.team_helpers import record_share_removed
from app.dependencies import User, get_client_ip, get_current_user, get_optional_user
from app.public._share_auth import (
    authorize_owner,
    can_view_share,
    require_share_accessible,
    viewer_access,
)
from core.content_disposition import content_disposition
from core.rate_limit import (
    check_password_rate_limit,
    check_public_read_rate_limit,
    check_share_meta_rate_limit,
    rate_limit_exceeded,
)
from core.security import hash_password, verify_password
from core.db import db_error
from core.supabase import get_admin_client
from core.thumbnail import remove_thumbnail
from models.share import GroupFile, ShareMeta

logger = logging.getLogger(__name__)

router = APIRouter()


def _decode_stored_content(resp: bytes | str) -> tuple[str, Literal["utf8", "base64"]]:
    raw = resp if isinstance(resp, bytes) else str(resp).encode("utf-8")
    try:
        return raw.decode("utf-8"), "utf8"
    except UnicodeDecodeError:
        return base64.b64encode(raw).decode("ascii"), "base64"


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class SetPasswordRequest(BaseModel):
    password: str | None = Field(default=None, max_length=128)
    delete_token: str | None = None


class DeleteShareRequest(BaseModel):
    delete_token: str | None = None


class UnlockRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


class BurnShareRequest(BaseModel):
    """Optional body for burn endpoint — allows delete_token auth."""
    delete_token: str | None = None


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class ShareContentResponse(BaseModel):
    """Content returned when viewing a share."""
    slug: str
    filename: str | None = None
    title: str | None = None
    content: str
    encoding: str = "utf8"
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # DXE1 ciphertext-only rows: the container as base64 plus its wrapped DEK.
    enc_version: int | None = None
    dek_wrapped_owner: str | None = None
    burn_after_reading: bool = False
    burned: bool = False
    is_private: bool = False
    password_protected: bool = False
    language: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _fetch_share(
    slug: str,
    *,
    viewer: User | None = None,
    enforce_private: bool = False,
    owner_check: tuple[User | None, str | None] | None = None,
    allow_consumed: bool = False,
) -> dict:
    """Fetch a share row by slug. Raises 404 if not found, 410 if expired.

    With ``enforce_private`` a private share is reported as 404 unless ``viewer``
    owns it. With ``owner_check`` (the caller and the delete token they presented)
    the caller must be authorized to modify the share. Both checks run before the
    burned/expired checks so a caller who may not see the share cannot tell it from a
    missing one by status code. The expiry is checked before the burned/consumed
    checks, so an expired anonymous share (F-2) answers the missing-share 404
    even when it was burned or consumed before it expired. With ``allow_consumed``
    a burned share or a consumed one-time download is returned instead of answering
    410, so its owner can delete it.
    """
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("shares")
        .select("*")
        .eq("slug", slug)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Share not found")

    row = rows[0]

    if enforce_private:
        await require_share_accessible(row, viewer)
    if owner_check is not None:
        authorize_owner(row, *owner_check)

    # F-2: the expiry is checked before the burned/consumed checks, so a
    # share that was burned or used up and then expired answers, to a
    # visitor, the same missing-share 404 an expired share always gave.
    if row.get("expires_at"):
        expires = row["expires_at"]
        if isinstance(expires, str):
            expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) > expires:
            # Auto-delete expired share
            await delete_share_row(row)
            if row.get("user_id") is None:
                # F-2: an anonymous share past its expiry no longer exists for
                # a visitor — the same 404 a missing share gives, so a stale
                # link is indistinguishable from one that was never there. An
                # owned share keeps the 410 the page knows.
                raise HTTPException(status_code=404, detail="Share not found")
            raise HTTPException(status_code=410, detail="Share has expired")

    if not allow_consumed:
        if row.get("burned"):
            raise HTTPException(status_code=410, detail="Share has been burned")
        if row.get("one_time_download") and (row.get("download_count", 0) >= 1):
            raise HTTPException(status_code=410, detail="One-time download link has been consumed")

    return row


async def _remove_share_storage(row: dict) -> None:
    """Remove a share's stored content, thumbnails, multi-file files and version snapshots (best-effort)."""
    client = get_admin_client()
    try:
        files = await asyncio.to_thread(
            lambda: client.table("share_files").select("storage_path").eq("share_id", row["id"]).execute()
        )
        # A multi-file share's row points at its first file only; the rest live in share_files.
        extra = [
            f["storage_path"] for f in files.data or []
            if f.get("storage_path") and f["storage_path"] != row.get("storage_path")
        ]
        for path in extra:
            await remove_thumbnail(path)
        if extra:
            await asyncio.to_thread(lambda: client.storage.from_("html-files").remove(extra))
    except Exception:
        logger.warning("Failed to remove the files of multi-file share %s", row.get("slug"), exc_info=True)
    try:
        versions = await asyncio.to_thread(
            lambda: client.table("share_versions").select("storage_path").eq("share_slug", row["slug"]).execute()
        )
        snapshots = [v["storage_path"] for v in versions.data or [] if v.get("storage_path")]
        if snapshots:
            await asyncio.to_thread(lambda: client.storage.from_("html-files").remove(snapshots))
    except Exception:
        logger.warning("Failed to remove version snapshots of %s", row.get("slug"), exc_info=True)
    storage_path = row.get("storage_path")
    if storage_path:
        await remove_thumbnail(storage_path)
        # Determine bucket from source
        source = row.get("source", "")
        bucket = "html-files" if source in ("upload", "editor") else "shares"
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_(bucket).remove([storage_path])
            )
        except Exception:
            logger.warning("Failed to remove storage file %s", storage_path, exc_info=True)


async def delete_share_row(row: dict, actor_id: str | None = None) -> None:
    """Delete a share and its storage (best-effort). ``actor_id`` is None when nobody asked (expiry).

    The page's uploaded images are collected while the plain content can still
    be read and retired after the row delete, best effort — a failure in the
    retire is a warning, never a failure of the delete (a failed read is a
    warning of the collect)."""
    client = get_admin_client()
    from app.internal.page_images import collect_page_images, retire_page_images
    plain_images: list[str] = []
    try:
        plain_images = await collect_page_images(client, row, strict=False)
    except Exception:
        logger.warning(
            "Failed to collect the page images of %s before its delete",
            row.get("slug"), exc_info=True,
        )
    await record_share_removed(row, actor_id)
    await _remove_share_storage(row)
    try:
        await asyncio.to_thread(
            lambda: client.table("shares").delete().eq("id", row["id"]).execute()
        )
    except Exception:
        logger.warning("Failed to delete share row %s", row["id"], exc_info=True)
    try:
        await retire_page_images(client, row, plain_images)
    except Exception:
        logger.warning(
            "Failed to retire the page images of %s", row.get("slug"), exc_info=True,
        )


async def _retire_share_content(row: dict, *, burned: bool) -> None:
    """Remove a share's content but keep its row as a tombstone that answers 410.

    ``burned`` marks the row burned; a consumed one-time download is already
    recognised by its download count.

    The mark comes first (security review finding 2): from this update on, the
    not-gone guard of every content writer's last row write matches nothing,
    so a write that passed its 410 check before the mark cannot land its
    content on the tombstone. The storage removal then works from the row read
    again after the mark — ``storage_path`` can have become a new container key
    between the caller's read and the mark — and one best-effort sweep after
    the row deletes takes the live object and every snapshot under
    ``versions/{slug}/`` down, so an object stored between the reads above and
    the deletes is not left behind either. Failures of the reads and the sweep
    stay warning-only; the tombstone is what the row already is after the mark.

    The plain page's uploaded images are collected before the mark (not
    strict: a failed read is a warning) and retired at the very end, after
    the two sweeps, best effort — a failure in the retire never fails the
    burn or the consume."""
    client = get_admin_client()
    from app.internal.page_images import collect_page_images, retire_page_images
    plain_images: list[str] = []
    try:
        plain_images = await collect_page_images(client, row, strict=False)
    except Exception:
        logger.warning(
            "Failed to collect the page images of %s before its retire",
            row.get("slug"), exc_info=True,
        )
    update: dict = {"content_text": None}
    if burned:
        update["burned"] = True
    await asyncio.to_thread(
        lambda: client.table("shares").update(update).eq("id", row["id"]).execute()
    )
    try:
        fresh_resp = await asyncio.to_thread(
            lambda: client.table("shares").select("*").eq("id", row["id"]).execute()
        )
        fresh = (fresh_resp.data or [row])[0]
    except Exception:
        logger.warning(
            "Failed to re-read the row of %s before its storage removal",
            row.get("slug"), exc_info=True,
        )
        fresh = row
    await _remove_share_storage(fresh)
    await asyncio.to_thread(
        lambda: client.table("share_versions").delete().eq("share_slug", row["slug"]).execute()
    )
    # v1 document revisions hold earlier copies of the content in the row itself.
    await asyncio.to_thread(
        lambda: client.table("share_revisions").delete().eq("share_id", row["id"]).execute()
    )
    await asyncio.to_thread(
        lambda: client.table("share_files").delete().eq("share_id", row["id"]).execute()
    )
    # The last sweep: the live object and every snapshot under versions/{slug}/.
    # A writer whose object or snapshot landed between the reads above and the
    # row deletes has nothing naming it any more — it goes by key, whatever the
    # rows said. Best effort, like every removal here.
    live_paths = [
        p for p in dict.fromkeys([fresh.get("storage_path"), row.get("storage_path")]) if p
    ]
    try:
        if live_paths:
            source_bucket = "html-files" if fresh.get("source", "") in ("upload", "editor") else "shares"
            for bucket in dict.fromkeys(["html-files", source_bucket]):
                await asyncio.to_thread(
                    lambda b=bucket: client.storage.from_(b).remove(live_paths)
                )
    except Exception:
        logger.warning("Failed to sweep the live object of %s", row.get("slug"), exc_info=True)
    try:
        snapshot_keys = await asyncio.to_thread(
            lambda: client.storage.from_("html-files").list(prefix=f"versions/{row['slug']}/")
        )
        snapshots = [k for k in snapshot_keys or [] if k]
        if snapshots:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove(snapshots)
            )
    except Exception:
        logger.warning(
            "Failed to sweep the version snapshots of %s", row.get("slug"), exc_info=True
        )
    try:
        await retire_page_images(client, row, plain_images)
    except Exception:
        logger.warning(
            "Failed to retire the page images of %s", row.get("slug"), exc_info=True,
        )


async def _consume_share(row: dict) -> None:
    """Called once a share's content was served: burn-after-reading and one-time shares lose it."""
    if row.get("one_time_download"):
        await _increment_download_count(row["id"])
    if row.get("burn_after_reading") or row.get("one_time_download"):
        await _retire_share_content(row, burned=bool(row.get("burn_after_reading")))


# ---------------------------------------------------------------------------
# GET /shares/{slug}/content — view share content (burn-after-reading aware)
# ---------------------------------------------------------------------------

@router.get("/shares/{slug}/content", tags=["Shares"], summary="View share content")
async def get_share_content(
    slug: str,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """View a share's content. Handles:
    - Expiration check (returns 410 if expired)
    - Password protection (empty content with password_protected=true; the owner gets the content)
    - Burn-after-reading (removes the content after the first view)
    - E2E encryption metadata passthrough
    - Download limit enforcement
    """
    ip = get_client_ip(request)
    rate = check_public_read_rate_limit(ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    row = await _fetch_share(slug, viewer=user, enforce_private=True)

    # Check download limit
    _check_download_limit(row)

    # Check password protection: only the owner, or a user the owner granted the page to,
    # reads a protected share without the password
    if row.get("password_hash") and not await _is_owner_or_grantee(row, user):
        return ShareContentResponse(
            slug=row["slug"],
            filename=row.get("filename"),
            title=row.get("title"),
            content="",
            encrypted=row.get("encrypted", False),
            encryption_iv=row.get("encryption_iv"),
            encryption_salt=row.get("encryption_salt"),
            enc_version=row.get("enc_version"),
            dek_wrapped_owner=row.get("dek_wrapped_owner"),
            burn_after_reading=row.get("burn_after_reading", False),
            burned=row.get("burned", False),
            is_private=row.get("is_private", False),
            password_protected=True,
            language=row.get("language"),
        ).model_dump()

    # Fetch content from storage
    client = get_admin_client()
    storage_path = row["storage_path"]
    source = row.get("source", "")
    bucket = "html-files" if source in ("upload", "editor") else "shares"

    try:
        resp = await asyncio.to_thread(
            lambda: client.storage.from_(bucket).download(storage_path),
        )
        content, encoding = _decode_stored_content(resp)
    except Exception as exc:
        logger.error("Content download failed for %s: %s", storage_path, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch content") from exc

    # Increment view count (fire-and-forget)
    asyncio.create_task(_increment_view_count(row["id"]))

    await _consume_share(row)

    return ShareContentResponse(
        slug=row["slug"],
        filename=row.get("filename"),
        title=row.get("title"),
        content=content,
        encoding=encoding,
        encrypted=row.get("encrypted", False),
        encryption_iv=row.get("encryption_iv"),
        encryption_salt=row.get("encryption_salt"),
        enc_version=row.get("enc_version"),
        dek_wrapped_owner=row.get("dek_wrapped_owner"),
        burn_after_reading=row.get("burn_after_reading", False),
        burned=row.get("burned", False),
        is_private=row.get("is_private", False),
        password_protected=bool(row.get("password_hash")),
        language=row.get("language"),
    ).model_dump()


# ---------------------------------------------------------------------------
# GET /shares/{slug} — metadata and access state (no side effects)
# ---------------------------------------------------------------------------

# Exactly the columns ShareMeta.from_row and the visibility checks read: no content columns.
_SHARE_META_COLUMNS = (
    "id, slug, user_id, filename, title, mime_type, language, file_size, view_count, "
    "created_at, expires_at, is_private, password_hash, burn_after_reading, burned, "
    "one_time_download, encrypted, enc_version, dek_wrapped_owner, group_id"
)


def _is_expired(row: dict) -> bool:
    expires = row.get("expires_at")
    if not expires:
        return False
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    return datetime.now(timezone.utc) > expires


async def _visible_group_files(row: dict, viewer: User | None) -> list[GroupFile]:
    """Live siblings of a grouped share that `viewer` may see, oldest first.

    Private siblings need their owner. Password-protected ones are listed with
    ``has_password`` set: a filename is not content.
    """
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("shares")
        .select("slug, user_id, filename, mime_type, file_size, download_count, max_downloads, "
                "is_private, password_hash, burn_after_reading, one_time_download, burned, expires_at")
        .eq("group_id", row["group_id"])
        .order("created_at", desc=False)
        .execute()
    )
    files = []
    for sibling in resp.data or []:
        if sibling.get("burned") or _is_expired(sibling) or not can_view_share(sibling, viewer):
            continue
        files.append(GroupFile.from_row(sibling))
    return files


def _is_owner(row: dict, viewer: User | None) -> bool:
    return viewer is not None and row.get("user_id") is not None and viewer.id == row["user_id"]


async def _is_owner_or_grantee(row: dict, viewer: User | None) -> bool:
    return viewer is not None and await viewer_access(row, viewer.id) is not None


@router.get(
    "/shares/{slug}",
    response_model=ShareMeta,
    tags=["Shares"],
    summary="Get share metadata",
)
async def get_share_meta(
    slug: str,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """Metadata and access state for a share page, embed, OG image or link unfurler.

    Never returns content, the password hash or the delete token, and never counts a
    view, burns the share or deletes it: it is safe to call any number of times.
    Private shares are 404 for everyone but the owner; expired shares are 410,
    except an anonymous one (F-2), which answers the missing-share 404.
    """
    rate = check_share_meta_rate_limit(get_client_ip(request))
    if not rate.success:
        raise rate_limit_exceeded(rate)

    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("shares").select(_SHARE_META_COLUMNS).eq("slug", slug).execute()
    )
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Share not found")
    row = rows[0]

    await require_share_accessible(row, user)
    if _is_expired(row):
        if row.get("user_id") is None:
            # F-2: an anonymous share past its expiry answers the missing-share 404.
            raise HTTPException(status_code=404, detail="Share not found")
        raise HTTPException(status_code=410, detail="Share has expired")

    group_files = await _visible_group_files(row, user) if row.get("group_id") else []
    return ShareMeta.from_row(row, is_owner=_is_owner(row, user), group_files=group_files)


async def _increment_download_count(share_id: str) -> None:
    """Increment download count for a share (fire-and-forget)."""
    try:
        client = get_admin_client()
        await asyncio.to_thread(
            lambda: client.rpc("increment_download_count", {"share_id": share_id}).execute()
        )
    except Exception:
        # Fallback: direct update
        try:
            client = get_admin_client()
            resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("download_count")
                .eq("id", share_id)
                .execute()
            )
            if resp.data:
                current = resp.data[0].get("download_count", 0)
                await asyncio.to_thread(
                    lambda: client.table("shares")
                    .update({"download_count": current + 1})
                    .eq("id", share_id)
                    .execute()
                )
        except Exception:
            logger.warning("Failed to increment download count for %s", share_id, exc_info=True)


def _check_download_limit(row: dict) -> None:
    """Raise 429 if the share has reached its max_downloads limit."""
    max_dl = row.get("max_downloads")
    if max_dl is not None and max_dl > 0:
        current_dl = row.get("download_count", 0)
        if current_dl >= max_dl:
            raise HTTPException(
                status_code=410,
                detail=f"Download limit reached ({max_dl} downloads)",
            )


async def _increment_view_count(share_id: str) -> None:
    """Increment view count for a share (fire-and-forget)."""
    try:
        client = get_admin_client()
        # Use RPC to atomically increment
        await asyncio.to_thread(
            lambda: client.rpc("increment_view_count", {"share_id": share_id}).execute()
        )
    except Exception:
        # Fallback: direct update
        try:
            client = get_admin_client()
            resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("view_count")
                .eq("id", share_id)
                .execute()
            )
            if resp.data:
                current = resp.data[0].get("view_count", 0)
                await asyncio.to_thread(
                    lambda: client.table("shares")
                    .update({"view_count": current + 1})
                    .eq("id", share_id)
                    .execute()
                )
        except Exception:
            logger.warning("Failed to increment view count for %s", share_id, exc_info=True)


# ---------------------------------------------------------------------------
# DELETE /shares/{slug}
# ---------------------------------------------------------------------------

@router.delete("/shares/{slug}", tags=["Shares"], summary="Delete share")
async def delete_share(
    slug: str,
    body: DeleteShareRequest | None = None,
    user: User | None = Depends(get_optional_user),
):
    """Delete a share. Auth: owner cookie OR delete_token in body."""
    body = body or DeleteShareRequest()

    # If no JWT user, we still allow delete_token
    if user is None and not body.delete_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    row = await _fetch_share(slug, owner_check=(user, body.delete_token), allow_consumed=True)

    await delete_share_row(row, user.id if user else None)

    return {"detail": "Share deleted"}


# ---------------------------------------------------------------------------
# POST /shares/{slug}/set-password
# ---------------------------------------------------------------------------

@router.post("/shares/{slug}/set-password", tags=["Shares"], summary="Set share password")
async def set_password(
    slug: str,
    body: SetPasswordRequest,
    user: User | None = Depends(get_optional_user),
):
    """Set or clear a share password. Auth: owner OR delete_token."""
    if user is None and not body.delete_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    row = await _fetch_share(slug, owner_check=(user, body.delete_token))

    # null or empty string clears the password
    if body.password:
        password_hash = hash_password(body.password)
    else:
        password_hash = None

    client = get_admin_client()
    if password_hash and row.get("storage_path"):
        await remove_thumbnail(row["storage_path"])
    # A failed write's database error carries the password hash in its row: it
    # is logged as class name and SQLSTATE only, and answers the JSON 500 the
    # sibling writers answer.
    try:
        await asyncio.to_thread(
            lambda: client.table("shares")
            .update({"password_hash": password_hash})
            .eq("id", row["id"])
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Password update failed for slug=%s: %s", slug, db_error(exc),
        )
        raise HTTPException(status_code=500, detail="Failed to update share") from exc

    return {"detail": "Password updated"}


# ---------------------------------------------------------------------------
# POST /shares/{slug}/unlock
# ---------------------------------------------------------------------------

@router.post("/shares/{slug}/unlock", tags=["Shares"], summary="Unlock share with password")
async def unlock_share(
    slug: str,
    request: Request,
    body: UnlockRequest,
    user: User | None = Depends(get_optional_user),
):
    """Verify a share password. Rate-limited 5/10min per IP+slug."""
    ip = get_client_ip(request)
    rate = check_password_rate_limit(ip, slug)
    if not rate.success:
        raise rate_limit_exceeded(rate, "Too many attempts. Try again later.")

    row = await _fetch_share(slug, viewer=user, enforce_private=True)

    # Check download limit
    _check_download_limit(row)

    stored_hash = row.get("password_hash")
    if not stored_hash:
        raise HTTPException(status_code=400, detail="Share is not password-protected")

    if not verify_password(body.password, stored_hash):
        raise HTTPException(status_code=401, detail="Incorrect password")

    # After successful unlock, return content and handle burn-after-reading
    client = get_admin_client()
    storage_path = row["storage_path"]
    source = row.get("source", "")
    bucket = "html-files" if source in ("upload", "editor") else "shares"

    try:
        resp = await asyncio.to_thread(
            lambda: client.storage.from_(bucket).download(storage_path),
        )
        content, encoding = _decode_stored_content(resp)
    except Exception as exc:
        logger.error("Content download failed for %s: %s", storage_path, exc)
        content = ""
        encoding = "utf8"

    # Increment view count
    asyncio.create_task(_increment_view_count(row["id"]))

    await _consume_share(row)

    return {
        "detail": "Unlocked",
        "content": content,
        "encoding": encoding,
        "slug": row["slug"],
        "filename": row.get("filename"),
        "title": row.get("title"),
        "encrypted": row.get("encrypted", False),
        "encryption_iv": row.get("encryption_iv"),
        "encryption_salt": row.get("encryption_salt"),
        "enc_version": row.get("enc_version"),
        "dek_wrapped_owner": row.get("dek_wrapped_owner"),
        "burn_after_reading": row.get("burn_after_reading", False),
        "burned": row.get("burned", False),
    }


# ---------------------------------------------------------------------------
# POST /shares/{slug}/burn — mark share as burned (consumed)
# ---------------------------------------------------------------------------

@router.post("/shares/{slug}/burn", tags=["Shares"], summary="Burn a share (mark as consumed)")
async def burn_share(
    slug: str,
    body: BurnShareRequest | None = None,
    user: User | None = Depends(get_optional_user),
):
    """Burn a share — removes its content and keeps the row as a burned tombstone.

    Returns 410 Gone if already burned.

    Auth: owner cookie OR delete_token in body.
    """
    body = body or BurnShareRequest()

    # Authorization: require owner or delete_token, before any lookup
    if user is None and not body.delete_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    # The lookup answers 410 for a burned share, but only after the caller is authorized.
    row = await _fetch_share(slug, owner_check=(user, body.delete_token))

    await _retire_share_content(row, burned=True)

    logger.info("Share %s burned", slug)

    return {"detail": "Share burned", "slug": slug}


# ---------------------------------------------------------------------------
# GET /shares/{slug}/download — download share as file attachment
# ---------------------------------------------------------------------------

@router.get("/shares/{slug}/download", tags=["Shares"], summary="Download share as file")
async def download_share(
    slug: str,
    request: Request,
    password: str | None = None,
    user: User | None = Depends(get_optional_user),
):
    """Download a share's content as a file attachment.

    - Checks max_downloads limit
    - Increments download_count
    - Handles burn-after-reading (burns after download)
    - Supports ?password= query param for password-protected shares
    """
    ip = get_client_ip(request)
    rate = check_public_read_rate_limit(ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    row = await _fetch_share(slug, viewer=user, enforce_private=True)

    # Check download limit BEFORE serving
    _check_download_limit(row)

    # Check password protection (the owner and a granted user need no password to read)
    if row.get("password_hash") and not await _is_owner_or_grantee(row, user):
        if not password:
            raise HTTPException(
                status_code=403,
                detail="Password required. Pass ?password=YOUR_PASSWORD",
            )
        if not verify_password(password, row["password_hash"]):
            # Rate limit password attempts
            ip = get_client_ip(request)
            rate = check_password_rate_limit(ip, slug)
            if not rate.success:
                raise rate_limit_exceeded(rate, "Too many attempts. Try again later.")
            raise HTTPException(status_code=401, detail="Incorrect password")

    # Fetch content from storage
    client = get_admin_client()
    storage_path = row["storage_path"]
    source = row.get("source", "")
    bucket = "html-files" if source in ("upload", "editor") else "shares"

    try:
        resp = await asyncio.to_thread(
            lambda: client.storage.from_(bucket).download(storage_path),
        )
        content_bytes = resp if isinstance(resp, bytes) else str(resp).encode("utf-8")
    except Exception as exc:
        logger.error("Download failed for %s: %s", storage_path, exc)
        raise HTTPException(status_code=500, detail="Failed to download content") from exc

    # Increment download count (a one-time download counts itself when consumed)
    if not row.get("one_time_download"):
        asyncio.create_task(_increment_download_count(row["id"]))

    # Increment view count
    asyncio.create_task(_increment_view_count(row["id"]))

    await _consume_share(row)

    # Determine filename
    filename = row.get("filename") or f"{slug}.html"
    mime_type = row.get("mime_type", "text/html; charset=utf-8")

    return StreamingResponse(
        io.BytesIO(content_bytes),
        media_type=mime_type,
        headers={
            "Content-Disposition": content_disposition(filename),
            "Content-Length": str(len(content_bytes)),
            # The bytes must arrive as stored: no CDN rewriting (e.g. injected scripts).
            "Cache-Control": "no-transform",
        },
    )


# ---------------------------------------------------------------------------
# GET /shares/{slug}/download-status — check download availability
# ---------------------------------------------------------------------------

@router.get("/shares/{slug}/download-status", tags=["Shares"], summary="Check download status")
async def get_download_status(
    slug: str,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """Check if a share is available for download.

    A private share is 404 for everyone but its owner, before any status is reported.

    Returns status info including:
    - available: whether the file can still be downloaded
    - one_time_download: whether this is a one-time download link
    - consumed: whether a one-time download link has been used
    - download_count: current download count
    - max_downloads: max allowed downloads (null = unlimited)
    - burn_after_reading: whether the file burns after reading
    - expired: whether the file has expired
    """
    ip = get_client_ip(request)
    rate = check_public_read_rate_limit(ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    client = get_admin_client()
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("id,slug,is_private,user_id,one_time_download,download_count,max_downloads,burn_after_reading,expires_at,burned")
            .eq("slug", slug)
            .execute()
        )
    except Exception as exc:
        logger.error("Download status query failed for %s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to check download status") from exc

    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Share not found")

    row = rows[0]
    await require_share_accessible(row, user)

    # F-2: the expiry is checked first — an expired anonymous share is the
    # missing-share 404 even when it was burned or consumed before it
    # expired, like every other public read of it.
    expired = False
    if row.get("expires_at"):
        expires_at = row["expires_at"]
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) > expires_at:
            expired = True
    if expired and row.get("user_id") is None:
        raise HTTPException(status_code=404, detail="Share not found")

    # Check if burned
    if row.get("burned"):
        return {
            "slug": slug,
            "available": False,
            "status": "burned",
            "one_time_download": row.get("one_time_download", False),
            "consumed": True,
            "download_count": row.get("download_count", 0),
            "max_downloads": row.get("max_downloads"),
            "burn_after_reading": True,
            "expired": False,
        }

    # Check if one-time download consumed
    if row.get("one_time_download") and row.get("download_count", 0) >= 1:
        return {
            "slug": slug,
            "available": False,
            "status": "consumed",
            "one_time_download": True,
            "consumed": True,
            "download_count": row.get("download_count", 0),
            "max_downloads": row.get("max_downloads"),
            "burn_after_reading": row.get("burn_after_reading", False),
            "expired": False,
        }

    # Check max downloads
    max_dl = row.get("max_downloads")
    download_count = row.get("download_count", 0)
    limit_reached = max_dl is not None and max_dl > 0 and download_count >= max_dl

    available = not expired and not limit_reached
    status = "available" if available else ("expired" if expired else "limit_reached")

    return {
        "slug": slug,
        "available": available,
        "status": status,
        "one_time_download": row.get("one_time_download", False),
        "consumed": False,
        "download_count": download_count,
        "max_downloads": max_dl,
        "burn_after_reading": row.get("burn_after_reading", False),
        "expired": expired,
    }
