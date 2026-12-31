"""Editor publish endpoint — authenticated content sharing."""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import HTTPException
from pydantic import BaseModel, Field, field_validator

from app.dependencies import User, get_client_ip, get_current_user
from app.internal.cancelled_upload import insert_with_cancel_rollback, upload_with_cancel_rollback
from app.internal.upload import _TEXT_TYPES
from app.internal.upload_body import DOCUMENT_BODY, UploadRoute, bounded_body, call_dependency
from app.v1.document_helpers import content_gone_410, content_is_gone, guard_content_not_gone, share_gone_now
from core.extract_text import extract_text_from_html, extract_text_from_markdown
from core.language_detect import detect_language
from core.nanoid import generate_delete_token, generate_slug
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.security import hash_password
from core.share_urls import share_page_url
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(route_class=UploadRoute)

# The publish body cap, surfaced by GET /api/account as publish_bytes_max.
PUBLISH_BYTES_MAX = 10_000_000


def _publish_mime_type(language: str | None, filename: str | None) -> str:
    """Markdown when the editor says so (language or a .md filename); HTML otherwise."""
    if (language or "").strip().lower() == "markdown" or (filename or "").lower().endswith(".md"):
        return "text/markdown"
    return "text/html"


def _plain_text(content: str, mime_type: str) -> str:
    if mime_type == "text/markdown":
        return extract_text_from_markdown(content)
    return extract_text_from_html(content)


def _slug_has_unsafe_shape(slug: str) -> bool:
    """True when a chosen slug must be refused: it carries a path separator
    ('/' or '\\'), a character the storage delete request cannot carry, or
    one of the other control characters. A separator would make the page
    path name another share's object — a multi-file member lives at
    shares/<share>/<NNN>-<filename>.

    The characters the delete request cannot carry, measured on the app's
    own StorageBucket.remove (boto3 delete_objects, core/db.py remove):
    U+0000 to U+0008, U+000B, U+000C, U+000E to U+001F, U+FFFE and U+FFFF —
    its XML raises MalformedXML with the illegal character code on each, so
    an object under such a slug could never be removed again. Tab, line
    feed and carriage return are carried unchanged (measured for all
    three); they and the rest of Cc are refused anyway, because they are no
    letters for a name. Every other slug stays accepted: dots, underscores,
    upper case, characters outside ASCII, one to one hundred characters."""
    return any(ch in "/\\\ufffe\uffff" or unicodedata.category(ch) == "Cc" for ch in slug)


class PublishRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=PUBLISH_BYTES_MAX)
    filename: str | None = None
    title: str | None = None
    is_private: bool = False
    custom_slug: str | None = Field(None, max_length=100)
    max_downloads: int | None = None
    expires_in: str | None = Field(default=None, description="Expiration: '1h','6h','24h','7d','30d' or seconds as int string")
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # One-time download (file.io style)
    one_time_download: bool = False
    # Password protection
    password: str | None = Field(default=None, max_length=128)
    # Language for syntax highlighting
    language: str | None = Field(default=None, description="Programming language for syntax highlighting")

    @field_validator("custom_slug")
    @classmethod
    def _chosen_slug_has_a_safe_shape(cls, value: str | None) -> str | None:
        if value is not None and _slug_has_unsafe_shape(value):
            raise ValueError(
                "Slug must not contain a path separator, a control character or a non-character"
            )
        return value


class PublishResponse(BaseModel):
    slug: str
    url: str
    filename: str | None
    title: str | None
    custom_slug: str | None
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # One-time download
    one_time_download: bool = False
    # Expiration
    expires_at: str | None = None
    # Password protection
    password_protected: bool = False
    # Language for syntax highlighting
    language: str | None = None


async def _signed_in_first(request: Request) -> None:
    """A published body may be 64 MiB: none of it is read for a caller who is not signed in."""
    await call_dependency(request, get_current_user)


_PUBLISH_BODY = replace(DOCUMENT_BODY, before_read=_signed_in_first)


@router.post("/publish", response_model=PublishResponse, tags=["Publish"])
@bounded_body(_PUBLISH_BODY)
async def publish(
    body: PublishRequest,
    request: Request,
    user: User = Depends(get_current_user),
) -> PublishResponse:
    """Publish HTML content from the editor. Requires authentication."""
    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Storage capacity (PR 3), before anything is stored.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(
        get_admin_client(), user.id, len(body.content.encode("utf-8")),
    )

    # Resolve slug
    slug: str
    if body.custom_slug:
        slug = await _resolve_custom_slug(body.custom_slug)
    else:
        slug = generate_slug()

    storage_path = f"shares/{slug}.html"
    delete_token = generate_delete_token()
    mime_type = _publish_mime_type(body.language, body.filename)

    # Everything the shares row needs is known before any write.
    # No text extraction for any encrypted row (design §4): legacy server-side
    # encryption and DXE1 rows both store ciphertext only.
    plain_text = None if body.encrypted else _plain_text(body.content, mime_type)
    share_url = share_page_url(slug)

    # Compute expiration (A4)
    _EXPIRATION_OPTIONS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000}
    expires_at = None
    if body.expires_in is not None:
        ei = body.expires_in.strip()
        if ei in _EXPIRATION_OPTIONS:
            secs = _EXPIRATION_OPTIONS[ei]
        else:
            try:
                secs = int(ei)
            except ValueError:
                secs = 2592000
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()
    else:
        # Default 30 days
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=2592000)).isoformat()

    # Derive filename so it's never None, with the extension of its content type.
    filename = body.filename or f"{slug}.{'md' if mime_type == 'text/markdown' else 'html'}"

    # Detect language for syntax highlighting (use derived filename so editor
    # publishes — which don't carry a filename — still get language detection)
    detected_language = detect_language(
        filename=filename,
        explicit_language=body.language,
    )

    client = get_admin_client()

    share_data: dict = {
        "slug": slug,
        "user_id": user.id,
        "storage_path": storage_path,
        "filename": filename,
        "title": body.title,
        "is_private": body.is_private,
        "delete_token": delete_token,
        "content_text": None if plain_text is None else plain_text[:5000],
        "file_size": len(body.content.encode("utf-8")),
        "mime_type": mime_type,
        "source": "editor",
        "encrypted": body.encrypted,
        "encryption_iv": body.encryption_iv,
        "encryption_salt": body.encryption_salt,
        "burn_after_reading": body.burn_after_reading,
        "one_time_download": body.one_time_download,
        "expires_at": expires_at,
    }
    if detected_language:
        share_data["language"] = detected_language
    if body.max_downloads is not None:
        share_data["max_downloads"] = body.max_downloads
    if body.password:
        share_data["password_hash"] = hash_password(body.password)

    # Claim the slug before any storage write: shares.slug is UNIQUE, so this
    # insert is the atomic claim. A taken slug answers 409 here, before a byte
    # is stored — also when the slug-uniqueness check failed above and the
    # publish proceeded optimistically, and for two requests racing for the
    # same slug: the storage upsert that used to run first overwrote the
    # existing share's page, and the failed insert then deleted that object.
    try:
        resp = await insert_with_cancel_rollback(
            lambda: client.table("shares").insert(share_data).execute(),
            row=share_data,
        )
        share_row = resp.data[0]
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":  # unique_violation: slug taken
            logger.info("Publish refused, slug already taken: slug=%s", slug)
            raise HTTPException(status_code=409, detail="Slug already taken") from exc
        logger.error("DB insert failed for slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to save share") from exc

    # Upload to Supabase Storage only after the row has claimed the slug.
    # "upsert" stays: after the claim, for a chosen slug that passes the
    # shape check, that path can hold only an object that no row owns. If
    # the upload fails, remove the row this request inserted so the slug is
    # free again.
    try:
        await upload_with_cancel_rollback(
            lambda: client.storage.from_("html-files").upload(
                storage_path,
                body.content.encode("utf-8"),
                file_options={"content-type": f"{mime_type}; charset=utf-8", "upsert": "true"},
            ),
            bucket="html-files",
            key=storage_path,
            row_id=share_row["id"],
            slug=slug,
        )
    except Exception as exc:
        logger.error("Storage upload failed for slug=%s: %s", slug, exc)
        try:
            await asyncio.to_thread(
                lambda: client.table("shares").delete().eq("id", share_row["id"]).execute(),
            )
        except Exception as del_exc:
            logger.warning(
                "Failed to remove the inserted share row for slug=%s: %s",
                slug,
                db_error(del_exc),
            )
        raise HTTPException(status_code=500, detail="Failed to upload content") from exc

    return PublishResponse(
        slug=slug,
        url=share_url,
        filename=filename,
        title=body.title,
        custom_slug=body.custom_slug,
        encrypted=body.encrypted,
        encryption_iv=body.encryption_iv,
        encryption_salt=body.encryption_salt,
        burn_after_reading=body.burn_after_reading,
        one_time_download=body.one_time_download,
        expires_at=expires_at,
        password_protected=bool(body.password),
        language=detected_language,
    )


async def _resolve_custom_slug(custom_slug: str) -> str:
    """Verify a custom slug is free. Slugs are one global namespace: no username prefix,
    since a 'handle/slug' slug is unreachable at /api/shares/{slug}."""
    client = get_admin_client()

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("slug")
            .eq("slug", custom_slug)
            .execute(),
        )
        if resp.data:
            raise HTTPException(
                status_code=409, detail="Slug already taken"
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Slug uniqueness check failed: %s", exc)
        # Proceeding is safe: the INSERT below is the real claim — a slug taken
        # in the meantime fails there with SQLSTATE 23505 and answers 409.

    return custom_slug


# ---------------------------------------------------------------------------
# PUT /publish/{slug} — update existing share with version history (A8)
# ---------------------------------------------------------------------------

class UpdatePublishRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=PUBLISH_BYTES_MAX)
    title: str | None = None
    is_private: bool | None = None
    max_downloads: int | None = None
    expires_in: str | None = None
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None


@router.put("/publish/{slug}", response_model=PublishResponse, tags=["Publish"])
@bounded_body(_PUBLISH_BODY)
async def update_publish(
    slug: str,
    body: UpdatePublishRequest,
    request: Request,
    user: User = Depends(get_current_user),
) -> PublishResponse:
    """Update an existing share. Saves old version to history (A8)."""
    # Rate limit
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Storage capacity (PR 3), before anything is stored. The content being
    # replaced stays counted — it becomes a version snapshot below.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(
        get_admin_client(), user.id, len(body.content.encode("utf-8")),
    )

    client = get_admin_client()

    # Fetch existing share
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("*")
            .eq("slug", slug)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to fetch share for update: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch share") from exc

    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Share not found")

    existing = rows[0]
    if existing.get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to update this share")
    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): a write would be stored
    # uncounted and invisible to the accounting. After the owner check, so a
    # non-owner learns nothing about the row's state.
    if content_is_gone(existing):
        raise HTTPException(status_code=410, detail="This share's content is gone")

    # A v1 document (source `api`) has its own writer: this editor write would
    # overwrite the row's file_size and content_text under the object a v1
    # reader uses and store a shares/<slug>.html nobody reads. Refused before
    # anything is stored, with the same shape as the multipart refusal.
    if existing.get("source") == "api":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "api_document_unsupported",
                "message": "Edit this document through the v1 API",
            },
        )

    # A share with member files is not a single page: today's write would
    # snapshot the first member as if it were the page, store a
    # shares/<slug>.html nobody reads and overwrite the row's summed
    # file_size and content_text. Refused before anything is stored, with
    # the same shape and code as PUT /api/encrypted/{slug}.
    member_files = await asyncio.to_thread(
        lambda: client.table("share_files")
        .select("id")
        .eq("share_id", existing["id"])
        .limit(1)
        .execute()
    )
    if member_files.data:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "multipart_share_unsupported",
                "message": "A share with multiple files cannot be updated here in Stage 1",
            },
        )

    # A DXE1-encrypted row is refused here unless the owner is turning
    # encryption off on purpose (design §4): the body must say encrypted=false.
    was_encrypted = existing.get("enc_version") is not None
    # The state this request read: the row update below is conditional on it,
    # so an owner write cannot clobber a share that raced this update. The
    # row's key is part of the guard too: with one key per write, a turn-off
    # (or plain update) that read the row before an encrypted update completed
    # loses here — the update moved storage_path to its own fresh key —
    # instead of winning afterwards and leaving two snapshots of one history.
    # Plain rows usually hold the fixed key (shares/<slug>.html); an upload
    # keeps shares/<slug>.<ext>. Either way a plain row's key is stable, so
    # the clause never bites there.
    expected_enc = existing.get("enc_version")
    expected_path = existing.get("storage_path")
    if was_encrypted and ("encrypted" not in body.model_fields_set or body.encrypted):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "encrypted_conflict",
                "message": "This share is encrypted; pass encrypted=false to turn encryption off",
            },
        )

    # PUT here writes editor text into the object the row names. A plain row
    # holding a non-text file (an image, video, pdf, archive upload) would get
    # that text stored under its binary content type, so readers would get a
    # broken file. Refused before the history copy and before anything is
    # stored, with the same shape as the refusals above. The list is what the
    # upload routes store as text (app/internal/upload.py _TEXT_TYPES).
    # Encrypted rows are exempt: turning encryption off writes the editor page
    # to the fixed key and moves the row to text/html, as before this change.
    if not was_encrypted:
        row_mime = (existing.get("mime_type") or "").split(";")[0].strip().lower()
        # An empty or unknown mime_type is treated as text: uploads always set
        # one, and a legacy row without one must stay updatable here.
        if row_mime and row_mime not in _TEXT_TYPES:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "binary_share_unsupported",
                    "message": f"Only text shares can be updated here; this share is stored as {row_mime}",
                },
            )

    # Save old version (A8); an encrypted current state keeps its own wrapped DEK.
    # The inserted row comes back so a lost race can delete exactly this snapshot.
    from app.public.versions import save_version
    saved_version_row = await save_version(
        slug=slug,
        content_text=existing.get("content_text"),
        storage_path=existing.get("storage_path"),
        enc_version=existing.get("enc_version"),
        dek_wrapped_owner=existing.get("dek_wrapped_owner"),
        file_size=existing.get("file_size"),
    )

    # Upload new content; the share keeps the content type it was published with.
    # A plain text share is rewritten at the key its row names, whatever that key is:
    # readers follow the row, so a write to any other key would answer success
    # and keep showing the old text. Turning encryption off writes the share's
    # plain key and moves the row to it below.
    fixed_path = f"shares/{slug}.html"
    storage_path = fixed_path if was_encrypted else (expected_path or fixed_path)
    # Writing in place over any other key replaces the only copy, so it needs
    # the history copy saved first.
    if storage_path != fixed_path and not (saved_version_row or {}).get("storage_path"):
        from app.public.versions import _discard_saved_version
        await _discard_saved_version(client, saved_version_row)
        logger.error("No history copy for slug=%s; update refused", slug)
        raise HTTPException(status_code=500, detail="Failed to update share")
    mime_type = existing.get("mime_type") or "text/html"
    if was_encrypted:
        # Plain again: the content type is the editor's, not the container's.
        mime_type = "text/html"
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_("html-files").upload(
                storage_path,
                body.content.encode("utf-8"),
                file_options={"content-type": f"{mime_type}; charset=utf-8", "upsert": "true"},
            ),
        )
    except Exception as exc:
        logger.error("Storage upload failed for update slug=%s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to upload content") from exc

    # A public thumbnail may exist only for an unprotected, unlimited share.
    if body.encrypted or body.max_downloads is not None:
        from core.thumbnail import remove_thumbnail
        await remove_thumbnail(storage_path)

    # Build update data. No text extraction for any encrypted row (design §4).
    plain_text = None if body.encrypted else _plain_text(body.content, mime_type)
    update_data: dict = {
        "content_text": None if plain_text is None else plain_text[:5000],
        "file_size": len(body.content.encode("utf-8")),
        "encrypted": body.encrypted,
        "encryption_iv": body.encryption_iv,
        "encryption_salt": body.encryption_salt,
    }
    if was_encrypted:
        # Turning encryption off on purpose: the row becomes a plain row again.
        update_data["enc_version"] = None
        update_data["dek_wrapped_owner"] = None
        update_data["mime_type"] = mime_type
        update_data["filename"] = f"{slug}.html"
        # Point the row at the plain object written above; the container it
        # pointed at is removed below (security review S1: a stale .dxe
        # storage_path left the page unreadable and made a later re-encrypt
        # remove the wrong object).
        update_data["storage_path"] = storage_path
    if body.title is not None:
        update_data["title"] = body.title
    if body.is_private is not None:
        update_data["is_private"] = body.is_private
    if body.max_downloads is not None:
        update_data["max_downloads"] = body.max_downloads
    if body.expires_in is not None:
        _EXPIRATION_OPTIONS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000}
        ei = body.expires_in.strip()
        secs = _EXPIRATION_OPTIONS.get(ei, None)
        if secs is None:
            try:
                secs = int(ei)
            except ValueError:
                secs = 2592000
        update_data["expires_at"] = (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()

    # The row update is conditional on the state this request read: if the
    # encryption transition (or any other owner write) changed the row in
    # between, the update matches nothing and this request answers 409. It
    # also requires the row not gone: a burn or a one-time consume that ran
    # while this request was saving must win over the write (security review
    # finding 2 — a gone row counts nothing, so content on it would be
    # uncounted and invisible to the accounting).
    cond = client.table("shares").update(update_data).eq("slug", slug)
    if expected_enc is None:
        cond = cond.is_("enc_version", "null")
    else:
        cond = cond.eq("enc_version", expected_enc)
    if expected_path is None:
        cond = cond.is_("storage_path", "null")
    else:
        cond = cond.eq("storage_path", expected_path)
    cond = guard_content_not_gone(cond)
    try:
        updated = await asyncio.to_thread(cond.execute)
    except Exception as exc:
        logger.error("DB update failed for slug=%s: %s", slug, db_error(exc))
        # A database error after the plain upload must not leave the plain
        # object at its fixed key beside a still-encrypted row (the row
        # names a container key, so the re-read finds a different key and
        # the object comes down); a plain row names this very key, so its
        # object stays. A failed re-read or removal is a warning.
        from app.public.versions import _remove_upload_if_unreferenced
        await _remove_upload_if_unreferenced(client, slug, storage_path)
        raise HTTPException(status_code=500, detail="Failed to update share") from exc

    if not (updated.data or []):
        from app.public.versions import (
            _discard_saved_version,
            _remove_upload_if_unreferenced,
            _share_state_conflict,
        )
        gone = await share_gone_now(client, slug)
        # Lost the race: the snapshot row and the plain object this request
        # put in storage must not outlive it.
        await _discard_saved_version(client, saved_version_row)
        if gone:
            # The row is a tombstone now and must hold nothing. The retire may
            # have removed the live key before this request overwrote it, so
            # the object comes down whatever the row points at.
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove([storage_path])
                )
            except Exception:
                logger.warning(
                    "Failed to remove the raced upload of slug=%s", slug, exc_info=True
                )
            raise content_gone_410()
        await _remove_upload_if_unreferenced(client, slug, storage_path)
        raise _share_state_conflict()

    if was_encrypted:
        # The old container survives only in the version snapshot saved above;
        # the live object the row pointed at is gone.
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove(
                    [existing.get("storage_path")]
                )
            )
        except Exception:
            logger.warning(
                "Failed to remove the retired container of slug=%s", slug, exc_info=True
            )

    share_url = share_page_url(slug)

    return PublishResponse(
        slug=slug,
        url=share_url,
        filename=existing.get("filename"),
        title=body.title or existing.get("title"),
        custom_slug=existing.get("custom_slug"),
        encrypted=body.encrypted,
        encryption_iv=body.encryption_iv,
        encryption_salt=body.encryption_salt,
        expires_at=update_data.get("expires_at", existing.get("expires_at")),
    )
