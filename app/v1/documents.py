"""Document CRUD endpoints — authenticated via API key."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone

from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.dashboard.team_helpers import record_share_removed, record_team_event
from app.dependencies import ApiKeyAuth, ensure_scope, get_api_key, require_scope
from app.internal.content_swap import (
    finishes_once_started,
    remove_moved_content,
    remove_object,
    retire_object,
    sweep_share_objects,
)
from app.internal.content_swap import finishes_once_started
from app.internal.storage import ensure_storage_capacity
from app.internal.upload_body import DOCUMENT_BODY, UploadRoute, bounded_body, call_dependency
from app.v1.document_helpers import (
    bucket_for,
    content_gone_410,
    content_is_gone,
    current_revision,
    etag_for,
    expected_revision_from,
    extract_plain_text,
    ContentMoved,
    fetch_content,
    fetch_content_following,
    fetch_listing_content,
    find_document,
    encrypted_conflict,
    infer_mime,
    revision_conflict,
    share_gone_now,
    storage_content_type,
    swap_content,
    swap_revision,
    snapshot_author,
    team_key_may_read,
    writer_columns,
    author_of,
)
from models.share import Author
from core.nanoid import generate_delete_token, generate_slug
from core.db import db_error
from core.supabase import get_admin_client
from core.thumbnail import remove_thumbnail

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["Documents"], route_class=UploadRoute)

_STORAGE_BUCKET = "shares"

# DocumentUpdate fields that carry or describe content. On a DXE1-encrypted row
# any of these in the request is a 409 before any write (the row's CHECK
# constraints refuse content columns); a privacy-only request is allowed.
_CONTENT_BEARING_FIELDS = frozenset({"content", "filename", "title", "encryption_iv", "encryption_salt"})

# ---------------------------------------------------------------------------
# Request / Response DTOs
# ---------------------------------------------------------------------------


class DocumentCreate(BaseModel):
    content: str = Field(min_length=1, max_length=5_000_000)
    filename: str | None = None
    title: str | None = None
    is_private: bool = False
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # One-time download (file.io style)
    one_time_download: bool = False
    # Expiration
    expires_in: int | None = Field(default=None, description="Seconds until expiry")


class DocumentUpdate(BaseModel):
    content: str | None = Field(default=None, min_length=1, max_length=5_000_000)
    filename: str | None = None
    title: str | None = None
    is_private: bool | None = None
    # E2E encryption (when updating encrypted content)
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # Optimistic concurrency: the revision the caller read. A different current revision is a 409.
    expected_revision: int | None = Field(default=None, ge=1)


class DocumentResponse(BaseModel):
    id: str
    slug: str
    filename: str | None = None
    title: str | None = None
    content: str
    is_private: bool = False
    view_count: int = 0
    created_at: datetime
    updated_at: datetime
    # Number of the current content; moves on with every PATCH or restore
    revision: int = 1
    # Who wrote the current content (nulls when unknown)
    updated_by: Author = Field(default_factory=Author)
    # Comment activity, filled on the single-document GET only (null in lists)
    comment_count: int | None = None
    last_comment_at: datetime | None = None
    # E2E encryption
    encrypted: bool = False
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    # DXE1 container version: set when the row is ciphertext-only (no content)
    enc_version: int | None = None
    # Burn after reading
    burn_after_reading: bool = False
    # One-time download
    one_time_download: bool = False
    # Expiration
    expires_at: datetime | None = None


def _to_response(
    row: dict, content: str, activity: tuple[int, datetime | str | None] | None = None,
) -> DocumentResponse:
    """Map a DB row + content bytes into a DocumentResponse.

    `activity` is (comment_count, last_comment_at) when the caller looked it up.
    """
    comment_count, last_comment_at = activity if activity else (None, None)
    return DocumentResponse(
        comment_count=comment_count,
        last_comment_at=last_comment_at,
        id=row["id"],
        slug=row["slug"],
        filename=row.get("filename"),
        title=row.get("title"),
        content=content,
        is_private=row.get("is_private", False),
        view_count=row.get("view_count", 0),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        revision=row.get("revision", 1),
        updated_by=author_of(row),
        encrypted=row.get("encrypted", False),
        encryption_iv=row.get("encryption_iv"),
        encryption_salt=row.get("encryption_salt"),
        enc_version=row.get("enc_version"),
        burn_after_reading=row.get("burn_after_reading", False),
        one_time_download=row.get("one_time_download", False),
        expires_at=row.get("expires_at"),
    )


async def comment_activity(client, slug: str) -> tuple[int, str | None]:
    """How many comments the page has and when the newest was written (replies included)."""
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_comments")
            .select("created_at", count="exact")
            .eq("share_slug", slug)
            .order("created_at", desc=True)
            .range(0, 0)
            .execute(),
        )
    except Exception as exc:
        logger.error("Failed to read comment activity for %s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to read comment activity") from exc
    newest = resp.data[0]["created_at"] if resp.data else None
    return resp.count or 0, newest


# ---------------------------------------------------------------------------
# Expiration helper
# ---------------------------------------------------------------------------

def _compute_expires_at(expires_in: int | None) -> str | None:
    """Convert expires_in (seconds) to an ISO timestamp string."""
    if expires_in is None:
        return None
    from datetime import timedelta
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    return expires_at.isoformat()


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


async def _write_key_first(request: Request) -> None:
    """A document body may be 64 MiB: none of it is read without a key that may write."""
    ensure_scope(await call_dependency(request, get_api_key), "write")


_DOCUMENT_WRITE = replace(DOCUMENT_BODY, before_read=_write_key_first)


@router.post("", response_model=DocumentResponse, status_code=201, summary="Create document")
@bounded_body(_DOCUMENT_WRITE)
@finishes_once_started
async def create_document(
    body: DocumentCreate,
    response: Response,
    auth: ApiKeyAuth = Depends(require_scope("write")),
) -> DocumentResponse:
    """Create a new document owned by the API key holder."""
    # Storage capacity (PR 3), before anything is stored.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(
        get_admin_client(), auth.user_id, len(body.content.encode("utf-8")),
    )

    slug = generate_slug()
    delete_token = generate_delete_token()
    storage_path = f"{auth.user_id}/{slug}"
    content_text = extract_plain_text(body.content, body.filename)

    client = get_admin_client()

    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(_STORAGE_BUCKET).upload(
                path=storage_path,
                file=body.content.encode("utf-8"),
                file_options={"content-type": storage_content_type(body.filename)},
            ),
        )
    except Exception as exc:
        # A put that raised can still have stored the object (lost reply):
        # take it down best effort (3B-1).
        logger.error("Storage upload failed for %s: %s", storage_path, exc)
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_(_STORAGE_BUCKET).remove([storage_path]),
            )
        except Exception:
            logger.warning("Could not remove %s after a failed put", storage_path, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload document") from exc

    row_data = {
        "slug": slug,
        "filename": body.filename or f"{slug}.txt",
        "storage_path": storage_path,
        "content_text": content_text,
        "file_size": len(body.content.encode("utf-8")),
        "mime_type": infer_mime(body.filename),
        "delete_token": delete_token,
        "user_id": auth.user_id,
        "title": body.title,
        "is_private": body.is_private,
        "source": "api",
        "encrypted": body.encrypted,
        "encryption_iv": body.encryption_iv,
        "encryption_salt": body.encryption_salt,
        "burn_after_reading": body.burn_after_reading,
        "one_time_download": body.one_time_download,
        "updated_by_user_id": auth.user_id,
        "updated_by_key_id": auth.key_id,
        "updated_by_key_name": auth.key_name,
    }

    expires_at = _compute_expires_at(body.expires_in)
    if expires_at:
        row_data["expires_at"] = expires_at

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").insert(row_data).execute(),
        )
        share_row = resp.data[0]
    except Exception as exc:
        logger.error("Share insert failed: %s", db_error(exc))
        # The insert can have committed and lost its reply: re-read before
        # undoing, or the answer deletes a stored document behind its row.
        committed: bool | None
        try:
            re_resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("id")
                .eq("slug", slug)
                .eq("delete_token", row_data["delete_token"])
                .execute(),
            )
            committed = bool(re_resp.data)
        except Exception as re_exc:
            logger.error("Re-read of document slug=%s failed: %s", slug, db_error(re_exc))
            committed = None
        if committed is True:
            logger.warning(
                "Insert reply lost for slug=%s; the document stays and the answer is success",
                slug,
            )
            share_row = (await asyncio.to_thread(
                lambda: client.table("shares")
                .select("*")
                .eq("slug", slug)
                .eq("delete_token", row_data["delete_token"])
                .execute(),
            )).data[0]
        elif committed is False:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_(_STORAGE_BUCKET).remove([storage_path]),
                )
            except Exception:
                pass
            raise HTTPException(status_code=500, detail="Failed to create document") from exc
        else:
            # Cannot tell: the object stays (a stray file is safer than a
            # document without its file), the answer is an error.
            logger.error(
                "Could not re-read document slug=%s after a failed insert; the object stays (3B-1)",
                slug,
            )
            raise HTTPException(status_code=500, detail="Failed to create document") from exc

    if auth.team_id:
        try:
            await asyncio.to_thread(
                lambda: client.table("team_shares").insert({
                    "team_id": auth.team_id,
                    "share_id": share_row["id"],
                    "shared_by": auth.user_id,
                }).execute(),
            )
        except Exception as exc:
            logger.warning("team_shares insert failed for %s: %s", slug, exc)
        else:
            await record_team_event(auth.team_id, auth.user_id, "share.added", {
                "share_id": share_row["id"], "slug": slug,
            })

    response.headers["ETag"] = etag_for(share_row)
    return _to_response(share_row, body.content)


@router.get("", response_model=list[DocumentResponse], summary="List documents")
async def list_documents(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    scope: Literal["owned", "shared"] = Query(default="owned"),
    auth: ApiKeyAuth = Depends(require_scope("read")),
) -> list[DocumentResponse]:
    """List documents for the authenticated user or team.

    `scope=shared` lists the documents other users granted to the caller instead of the
    caller's own (a team key has none).
    """
    client = get_admin_client()
    offset = (page - 1) * limit

    try:
        if scope == "shared":
            if auth.team_id:
                rows = []
            else:
                resp = await asyncio.to_thread(
                    lambda: client.table("share_access")
                    .select("shares(*)")
                    .eq("user_id", auth.user_id)
                    .order("created_at", desc=True)
                    .range(offset, offset + limit - 1)
                    .execute(),
                )
                rows = [item["shares"] for item in resp.data if item.get("shares")]
        elif auth.team_id:
            resp = await asyncio.to_thread(
                lambda: client.table("team_shares")
                .select("shares(*)")
                .eq("team_id", auth.team_id)
                .order("created_at", foreign_table="shares", desc=True)
                .range(offset, offset + limit - 1)
                .execute(),
            )
            rows = [
                item["shares"] for item in resp.data
                if item.get("shares") and team_key_may_read(item["shares"], auth)
            ]
        else:
            resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("*")
                .eq("user_id", auth.user_id)
                .order("created_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute(),
            )
            rows = resp.data or []
    except Exception as exc:
        logger.error("Document list query failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list documents") from exc

    results = []
    for row in rows:
        content = await fetch_listing_content(client, row)
        results.append(_to_response(row, content))
    return results


@router.get("/{slug}", response_model=DocumentResponse, summary="Get document by slug")
async def get_document(
    slug: str,
    response: Response,
    auth: ApiKeyAuth = Depends(require_scope("read")),
) -> DocumentResponse:
    """Get a single document by slug."""
    client = get_admin_client()
    row = await find_document(client, slug, auth, for_content=True, need="viewer")

    # Check expiration
    if row.get("expires_at"):
        from datetime import datetime as dt
        expires = row["expires_at"]
        if isinstance(expires, str):
            expires = dt.fromisoformat(expires.replace("Z", "+00:00"))
        if dt.now(timezone.utc) > expires:
            raise HTTPException(status_code=410, detail="Document has expired")

    if content_is_gone(row):
        raise HTTPException(status_code=410, detail="Document has been burned")

    if row.get("enc_version") is not None:
        # Ciphertext-only row: the container is opaque and the v1 API never
        # hands its bytes out — the metadata above is the whole document.
        content = ""
    else:
        content = await fetch_content_following(client, row, binary_as_empty=True)
    response.headers["ETag"] = etag_for(row)
    return _to_response(row, content, await comment_activity(client, slug))


@router.patch("/{slug}", response_model=DocumentResponse, summary="Update document")
@bounded_body(_DOCUMENT_WRITE)
@finishes_once_started
async def update_document(
    slug: str,
    body: DocumentUpdate,
    response: Response,
    if_match: str | None = Header(default=None),
    auth: ApiKeyAuth = Depends(require_scope("write")),
) -> DocumentResponse:
    """Update an existing document. Saves a revision before updating.

    A user the owner granted the page to as `editor` may edit it too, but never change its
    privacy. A team key may edit an open team share but never reads or changes a private or
    password-protected one, nor a share's privacy.

    Every successful update moves the document's `revision` on by one. When the caller
    states the revision it read (`expected_revision` in the body, or `If-Match: "r<n>"`)
    and the document has moved on, nothing is written and the answer is 409
    `revision_conflict` with the `current_revision`. Without a precondition the update
    is last-writer-wins, as before.

    On a DXE1-encrypted row (`enc_version` set) a request carrying any content-bearing
    field (`content`, `filename`, `title`, `encryption_iv`, `encryption_salt`) is
    refused with 409 `encrypted_conflict` before any write. A privacy-only request
    (only `is_private`, optionally `expected_revision`) is allowed: `is_private` is
    the one column written — no revision claim, no authorship columns, no content
    column — so the row changes in that field alone and the container's revision
    history stays coherent.
    """
    if not body.content and body.filename is None and body.title is None and body.is_private is None:
        raise HTTPException(status_code=400, detail="No fields to update")

    if body.is_private is not None:
        ensure_scope(auth, "share")
    expected = expected_revision_from(body.expected_revision, if_match)
    client = get_admin_client()

    # A write without a precondition that loses the compare-and-swap re-reads once and
    # tries again, so old clients keep last-writer-wins without corrupting the counter.
    attempts = 1 if expected is not None else 2
    for attempt in range(attempts):
        row = await find_document(client, slug, auth, for_content=True, need="editor")
        # A retired row (burned, or a consumed one-time download) holds no
        # content and counts nothing (PR 3, security round): a write would be
        # stored uncounted.
        if content_is_gone(row):
            raise HTTPException(status_code=410, detail="This share's content is gone")
        # A share with member rows in share_files is not a single page: this
        # write would rewrite the first member while the account is counted by
        # the members' sizes. Refused before anything is read, uploaded or
        # written, with the same shape as PUT /api/publish/{slug}.
        member_files = await asyncio.to_thread(
            lambda: client.table("share_files")
            .select("id")
            .eq("share_id", row["id"])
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
        if row.get("enc_version") is not None and (_CONTENT_BEARING_FIELDS & body.model_fields_set):
            raise encrypted_conflict()
        if auth.team_id is not None and body.is_private is not None:
            raise HTTPException(status_code=403, detail="Team keys cannot change a document's privacy")
        if body.is_private is not None and row.get("user_id") != auth.user_id:
            raise HTTPException(status_code=403, detail="Only the owner can change a document's privacy")
        if expected is not None and expected != row["revision"]:
            raise revision_conflict(row["revision"])

        if row.get("enc_version") is not None:
            # Privacy-only on an encrypted row (content fields refused above):
            # `is_private` is the one column written — no revision claim, no
            # authorship, no content column — and the answer carries no content.
            try:
                toggled = await asyncio.to_thread(
                    lambda: client.table("shares")
                    .update({"is_private": body.is_private})
                    .eq("id", row["id"])
                    .execute()
                )
            except Exception as exc:
                logger.error("Privacy update failed for %s: %s", slug, db_error(exc))
                raise HTTPException(status_code=500, detail="Failed to update document") from exc
            new_row = (toggled.data or [None])[0]
            if new_row is None:
                raise HTTPException(status_code=500, detail="Failed to update document")
            # NEX-157: the preview's removal follows the write. The preview
            # maker is fire-and-forget (app/internal/upload.py): one that
            # stores after an earlier removal re-reads the still-public row
            # and keeps its preview; after the write its own re-read sees the
            # private row (core/thumbnail.py) and one stored before is
            # removed here.
            if body.is_private and new_row.get("storage_path"):
                await remove_thumbnail(new_row["storage_path"])
            response.headers["ETag"] = etag_for(new_row)
            return _to_response(new_row, "")

        # Save the content being replaced as a snapshot of its own revision number
        if body.content:
            from app.internal.storage import (
                StorageLimitExceeded,
                sanitized_storage_limit,
            )
            from app.v1.revisions import save_revision
            try:
                current_content = await fetch_content(client, row)
            except ContentMoved as exc:
                # Another writer replaced the content under this read: the same
                # as losing the claim below.
                if attempt == attempts - 1:
                    raise revision_conflict(await current_revision(client, row["id"])) from exc
                continue
            # Storage capacity (PR 3): the bytes count under the share owner's
            # account (rules a and d), not the caller's — a team member or a
            # granted editor writes into the owner's quota, so the owner's
            # numbers are hidden from a caller who is not the owner.
            try:
                await ensure_storage_capacity(
                    get_admin_client(), row["user_id"],
                    len(body.content.encode("utf-8")),
                )
            except StorageLimitExceeded as exc:
                if row["user_id"] != auth.user_id:
                    raise HTTPException(
                        status_code=413,
                        detail=sanitized_storage_limit(
                            "The owner of this document has no storage left for this change"
                        ),
                    ) from exc
                raise
            await save_revision(
                row["id"],
                current_content,
                revision=row["revision"],
                filename=row.get("filename"),
                title=row.get("title"),
                **snapshot_author(row),
            )

        update_data: dict = writer_columns(auth)
        if body.content:
            update_data["content_text"] = extract_plain_text(
                body.content, body.filename or row.get("filename"),
            )
            update_data["file_size"] = len(body.content.encode("utf-8"))
        if body.filename is not None:
            update_data["filename"] = body.filename
            update_data["mime_type"] = infer_mime(body.filename)
        if body.title is not None:
            update_data["title"] = body.title
        if body.is_private is not None:
            update_data["is_private"] = body.is_private
        if body.encryption_iv is not None:
            update_data["encryption_iv"] = body.encryption_iv
        if body.encryption_salt is not None:
            update_data["encryption_salt"] = body.encryption_salt

        # One update claims the next revision; new content is stored under its
        # own key before it, so a failed write leaves the document as it was.
        try:
            if body.content:
                updated = await swap_content(
                    client, row, update_data, body.content.encode("utf-8"),
                    storage_content_type(update_data.get("filename", row.get("filename"))),
                )
            else:
                updated = await swap_revision(client, row, update_data)
        except Exception as exc:
            logger.error("Document update failed for %s: %s", slug, db_error(exc))
            raise HTTPException(status_code=500, detail="Failed to update document") from exc
        if updated is not None:
            break
        # The claim matched nothing: another writer got there first, or the
        # row was retired while this request was saving (security review
        # finding 2). A gone row must hold nothing: the revision snapshot
        # this request saved goes (no object of this request exists yet —
        # the storage write follows the claim), and the answer is the same
        # 410 the check above gives.
        if await share_gone_now(client, slug):
            from app.v1.revisions import delete_saved_revision
            await delete_saved_revision(row["id"], row["revision"])
            raise content_gone_410()
        if attempt == attempts - 1:
            raise revision_conflict(await current_revision(client, row["id"]))

    # NEX-157: a public preview may exist only while the share is unprotected
    # and live (core/thumbnail.py), and is_private hides the share from
    # everyone but its owner (app/public/_share_auth.py). The removal follows
    # the write, for the reason spelled out on the encrypted branch above.
    if body.is_private and updated.get("storage_path"):
        await remove_thumbnail(updated["storage_path"])

    if body.content:
        # A retire that ran after the switch may have read the row before it:
        # then the new object sits on a tombstone and comes back down. The
        # response stays the success the switch already was.
        if await share_gone_now(client, slug):
            await remove_object(bucket_for(row), updated["storage_path"])
        await retire_object(bucket_for(row), row["storage_path"])

    final_content = body.content if body.content else await fetch_content_following(client, updated)
    response.headers["ETag"] = etag_for(updated)
    return _to_response(updated, final_content)


@router.delete("/{slug}", status_code=204, summary="Delete document")
async def delete_document(
    slug: str,
    auth: ApiKeyAuth = Depends(require_scope("delete")),
) -> None:
    """Delete a document and its storage object."""
    client = get_admin_client()
    row = await find_document(client, slug, auth)
    await record_share_removed(row, auth.user_id)

    bucket = bucket_for(row)
    await remove_thumbnail(row["storage_path"])
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(bucket).remove([row["storage_path"]]),
        )
    except Exception as exc:
        logger.warning("Storage removal failed for %s: %s", row["storage_path"], exc)
    # What an interrupted rewrite or a failed removal left under this slug.
    await sweep_share_objects(row["slug"])

    try:
        deleted = await asyncio.to_thread(
            lambda: client.table("shares").delete().eq("id", row["id"]).execute(),
        )
        await remove_moved_content(row, deleted.data)
    except Exception as exc:
        logger.error("Share delete failed for %s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to delete document") from exc
