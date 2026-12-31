"""Version history endpoints — list revisions, restore a revision."""

from __future__ import annotations

import asyncio
import logging

from datetime import datetime

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.dependencies import ApiKeyAuth, require_scope
from app.v1.document_helpers import (
    bucket_for,
    content_gone_410,
    content_is_gone,
    current_revision,
    encrypted_conflict,
    etag_for,
    expected_revision_from,
    fetch_content,
    find_document,
    infer_mime,
    revision_conflict,
    share_gone_now,
    snapshot_author,
    storage_content_type,
    swap_content,
    ContentMoved,
    writer_columns,
)
from app.internal.content_swap import (
    finishes_once_started,
    history_not_saved,
    remove_object,
    retire_object,
)
from app.internal.plain_leftovers import hidden_history
from app.since import parse_since
from models.share import ShareRevision, RevisionListResponse
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents/{slug}/revisions", tags=["Documents"])


class RestoreResponse(BaseModel):
    id: str
    slug: str
    revision: int  # the document's revision after the restore
    detail: str


class RestoreRequest(BaseModel):
    expected_revision: int | None = Field(default=None, ge=1)


async def save_revision(
    share_id: str,
    content: str,
    *,
    revision: int,
    filename: str | None = None,
    title: str | None = None,
    author_user_id: str | None = None,
    author_key_id: str | None = None,
    author_key_name: str | None = None,
) -> None:
    """Snapshot the content of `revision`, the one about to be replaced, with its author.

    Saving the same number twice keeps the first snapshot: two writers that both read
    revision N hold the same content, so whichever gets here first has already stored it.
    """
    client = get_admin_client()
    try:
        await asyncio.to_thread(
            lambda: client.table("share_revisions").upsert(
                {
                    "share_id": share_id,
                    "revision": revision,
                    "content": content,
                    "filename": filename,
                    "title": title,
                    "author_user_id": author_user_id,
                    "author_key_id": author_key_id,
                    "author_key_name": author_key_name,
                },
                on_conflict="share_id,revision",
                ignore_duplicates=True,
            ).execute(),
        )
        logger.info("Saved revision %d for share %s", revision, share_id)
    except Exception as exc:
        # The content is replaced only once it is kept.
        logger.error("Failed to save revision %d for share %s: %s", revision, share_id, db_error(exc))
        raise history_not_saved() from exc


async def delete_saved_revision(share_id: str, revision: int) -> None:
    """Best effort: remove the revision snapshot this request saved. A writer
    that lost its claim to a retired row must leave no revision row behind —
    a gone row holds nothing (security review finding 2)."""
    try:
        await asyncio.to_thread(
            lambda: get_admin_client()
            .table("share_revisions")
            .delete()
            .eq("share_id", share_id)
            .eq("revision", revision)
            .execute()
        )
    except Exception:
        logger.warning(
            "Failed to remove the saved revision %d for share %s", revision, share_id, exc_info=True
        )


@router.get("", response_model=RevisionListResponse, summary="List revisions")
async def list_revisions(
    slug: str,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    since: datetime | None = Depends(parse_since),
    auth: ApiKeyAuth = Depends(require_scope("read")),
) -> RevisionListResponse:
    """List revisions for a document, newest first.

    With `since` (ISO 8601) only snapshots created after it are listed, and `total` counts
    just those.
    """
    client = get_admin_client()
    row = await find_document(client, slug, auth, for_content=True, need="viewer")
    if row.get("enc_version") is not None:
        # A DXE1 row has no plain revisions; a plain revision row left behind
        # by a racing write must not surface either. Refused before any
        # lookup, like the restore below.
        raise encrypted_conflict()
    share_id = row["id"]
    offset = (page - 1) * limit

    def count_all():
        query = client.table("share_revisions").select("id", count="exact").eq("share_id", share_id)
        if since is not None:
            query = query.gt("created_at", since)
        return query.execute()

    def fetch_page():
        query = client.table("share_revisions").select("*").eq("share_id", share_id)
        if since is not None:
            query = query.gt("created_at", since)
        return query.order("revision", desc=True).range(offset, offset + limit - 1).execute()

    try:
        # Get total count
        count_resp = await asyncio.to_thread(count_all)
        total = count_resp.count if count_resp.count is not None else 0

        # Get page of revisions
        resp = await asyncio.to_thread(fetch_page)
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to list revisions for %s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to list revisions") from exc

    _, waiting = await hidden_history(client, row)
    kept = [r for r in rows if r.get("id") not in waiting]
    total -= len(rows) - len(kept)

    revisions = [ShareRevision(**r) for r in kept]
    return RevisionListResponse(revisions=revisions, total=total)


@router.get("/{revision}", response_model=ShareRevision, summary="Get a specific revision")
async def get_revision(
    slug: str,
    revision: int,
    auth: ApiKeyAuth = Depends(require_scope("read")),
) -> ShareRevision:
    """Get a specific revision by number."""
    client = get_admin_client()
    row = await find_document(client, slug, auth, for_content=True, need="viewer")
    if row.get("enc_version") is not None:
        # Refused before the lookup: an existing plain revision row (left by a
        # racing write) must not be served either.
        raise encrypted_conflict()
    share_id = row["id"]

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_revisions")
            .select("*")
            .eq("share_id", share_id)
            .eq("revision", revision)
            .execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to fetch revision %d for %s: %s", revision, slug, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch revision") from exc

    _, waiting = await hidden_history(client, row)
    if not rows or rows[0].get("id") in waiting:
        raise HTTPException(status_code=404, detail="Revision not found")

    return ShareRevision(**rows[0])


@router.post("/{revision}/restore", response_model=RestoreResponse, summary="Restore a revision")
@finishes_once_started
async def restore_revision(
    slug: str,
    revision: int,
    response: Response,
    body: RestoreRequest | None = Body(default=None),
    if_match: str | None = Header(default=None),
    auth: ApiKeyAuth = Depends(require_scope("write")),
) -> RestoreResponse:
    """Restore a document to a specific revision.

    The current content is snapshotted first, then the restored content becomes the
    document's next revision. `expected_revision` (body) or `If-Match: "r<n>"` makes the
    restore fail with 409 when the document moved on since the caller read it.
    """
    client = get_admin_client()
    row = await find_document(client, slug, auth, for_content=True, need="editor")
    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): a write would be stored
    # uncounted.
    if content_is_gone(row):
        raise HTTPException(status_code=410, detail="This share's content is gone")
    # A share with member rows in share_files is not a single page: this
    # restore would rewrite the first member while the account is counted by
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
                "message": "A share with multiple files cannot be restored here in Stage 1",
            },
        )
    if row.get("enc_version") is not None:
        # Refused before any write: no snapshot of the ciphertext is taken either.
        raise encrypted_conflict()
    share_id = row["id"]
    expected = expected_revision_from(body.expected_revision if body else None, if_match)
    if expected is not None and expected != row["revision"]:
        raise revision_conflict(row["revision"])

    # Fetch the target revision
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_revisions")
            .select("*")
            .eq("share_id", share_id)
            .eq("revision", revision)
            .execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to fetch revision %d for restore: %s", revision, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch revision") from exc

    _, waiting = await hidden_history(client, row)
    if not rows or rows[0].get("id") in waiting:
        raise HTTPException(status_code=404, detail="Revision not found")

    rev_row = rows[0]
    restored_content = rev_row["content"]

    # Snapshot the content being replaced under its own revision number
    try:
        current_content = await fetch_content(client, row)
    except ContentMoved as exc:
        raise revision_conflict(await current_revision(client, share_id)) from exc
    # Storage capacity (PR 3): the bytes count under the share owner's account
    # (rules a and d), not the caller's — the owner's numbers are hidden from
    # a caller who is not the owner.
    from app.internal.storage import (
        StorageLimitExceeded,
        ensure_storage_capacity,
        sanitized_storage_limit,
    )
    try:
        await ensure_storage_capacity(
            get_admin_client(), row["user_id"],
            len(restored_content.encode("utf-8")),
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
        share_id,
        current_content,
        revision=row["revision"],
        filename=row.get("filename"),
        title=row.get("title"),
        **snapshot_author(row),
    )

    from core.extract_text import extract_text_from_html, extract_text_from_markdown

    filename = rev_row.get("filename") or row.get("filename")
    if filename and filename.lower().endswith(".html"):
        plain_text = extract_text_from_html(restored_content)
    else:
        plain_text = extract_text_from_markdown(restored_content)

    new_title = rev_row.get("title") or row.get("title")
    restored_meta = {
        "content_text": plain_text[:5000],
        "file_size": len(restored_content.encode("utf-8")),
        "title": new_title,
        "filename": filename,
        **writer_columns(auth),
    }
    if filename != row.get("filename"):
        restored_meta["mime_type"] = infer_mime(filename)

    # The restored content is stored under a new key, then one update claims the
    # next revision and moves the row to it.
    try:
        updated = await swap_content(
            client, row, restored_meta, restored_content.encode("utf-8"),
            storage_content_type(filename),
        )
    except Exception as exc:
        logger.error("Restore failed for %s: %s", slug, db_error(exc))
        detail = "Failed to restore content" if getattr(exc, "content_not_stored", False) else "Failed to update share"
        raise HTTPException(status_code=500, detail=detail) from exc
    if updated is None:
        # The claim matched nothing: another writer got there first, or the
        # row was retired while this request was saving (security review
        # finding 2). A gone row must hold nothing: the revision snapshot
        # this request saved goes, and the answer is the same 410 the check
        # above gives.
        if await share_gone_now(client, slug):
            await delete_saved_revision(share_id, row["revision"])
            raise content_gone_410()
        raise revision_conflict(await current_revision(client, share_id))

    # A retire that ran after the switch may have read the row before it: then
    # the new object sits on a tombstone and comes back down (best effort).
    if await share_gone_now(client, slug):
        await remove_object(bucket_for(row), updated["storage_path"])
    await retire_object(bucket_for(row), row["storage_path"])

    response.headers["ETag"] = etag_for(updated)
    return RestoreResponse(
        id=share_id,
        slug=slug,
        revision=updated["revision"],
        detail=f"Restored to revision {revision}",
    )
