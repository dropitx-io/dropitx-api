"""Shared helpers for document endpoints — storage ops, auth checks, text extraction."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import functools
import logging
import re
from datetime import datetime, timezone

from fastapi import HTTPException

from app.dependencies import ApiKeyAuth
from app.internal.content_swap import new_content_key, write_then_switch
from app.internal.stored_file import CHUNK
from models.share import Author
from app.public._share_auth import role_allows, viewer_access
from core.extract_text import extract_text_from_html, extract_text_from_markdown

logger = logging.getLogger(__name__)

_STORAGE_BUCKET = "shares"
_UPLOAD_BUCKET = "html-files"
_MIME_TEXT = "text/plain"


def extract_plain_text(content: str, filename: str | None) -> str:
    """Best-effort text extraction based on file extension."""
    if filename and filename.lower().endswith(".html"):
        return extract_text_from_html(content)
    return extract_text_from_markdown(content)


def infer_mime(filename: str | None) -> str:
    """Bare media type for a filename, as stored in `shares.mime_type` (no parameters)."""
    if not filename:
        return _MIME_TEXT
    low = filename.lower()
    if low.endswith(".html") or low.endswith(".htm"):
        return "text/html"
    if low.endswith(".md") or low.endswith(".markdown"):
        return "text/markdown"
    return _MIME_TEXT


def storage_content_type(filename: str | None) -> str:
    """Content-Type of the stored object: the media type plus its UTF-8 charset."""
    return f"{infer_mime(filename)}; charset=utf-8"


def team_key_may_read(row: dict, auth: ApiKeyAuth) -> bool:
    """Team keys never read the content of private or password-protected shares."""
    return not (auth.team_id and (row.get("is_private") or row.get("password_hash")))


async def find_document(
    client, slug: str, auth: ApiKeyAuth, *, for_content: bool = False, need: str = "owner",
) -> dict:
    """Fetch a share row by slug, enforcing ownership/team access.

    A personal key is the owner, or a user the owner granted the page to with a role of at
    least `need` ("viewer", "commenter", "editor"; the default "owner" admits nobody else).
    Team keys are never grantees.

    With ``for_content`` the caller is about to return the share's content (or its
    revisions): a team key then gets the same 404 as for a missing slug when the share
    is private or password-protected.
    """
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").select("*").eq("slug", slug).execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Document lookup failed for %s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to find document") from exc

    if not rows:
        raise HTTPException(status_code=404, detail="Document not found")

    row = rows[0]

    if auth.team_id:
        try:
            ts = await asyncio.to_thread(
                lambda: client.table("team_shares")
                .select("id")
                .eq("share_id", row["id"])
                .eq("team_id", auth.team_id)
                .execute(),
            )
            if not ts.data:
                raise HTTPException(status_code=403, detail="Not a team document")
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Team share check failed: %s", exc)
            raise HTTPException(status_code=500, detail="Access check failed") from exc
    else:
        if not role_allows(await viewer_access(row, auth.user_id), need):
            raise HTTPException(status_code=403, detail="Not your document")

    if for_content and not team_key_may_read(row, auth):
        raise HTTPException(status_code=404, detail="Document not found")

    return row


def bucket_for(row: dict) -> str:
    """Storage bucket holding a share's content: /api/upload and editor shares live in html-files."""
    return _UPLOAD_BUCKET if row.get("source") in ("upload", "editor") else _STORAGE_BUCKET


def content_is_gone(row: dict) -> bool:
    """A burned share or a consumed one-time download has no stored content left."""
    return bool(row.get("burned")) or bool(
        row.get("one_time_download") and (row.get("download_count") or 0) >= 1
    )


def guard_content_not_gone(cond):
    """Require on a shares update what `content_is_gone` refuses: the row must
    not be burned, and not a consumed one-time download (NULL columns count as
    unset, as they do in `content_is_gone`). The last row write of every
    content writer carries this, so a write that passed its 410 check but was
    outrun by a retire matches nothing instead of landing content on a
    tombstone that counts nothing (security review, finding 2)."""
    return cond.eq("burned", False).or_(
        "one_time_download.is.null,one_time_download.is.false,"
        "download_count.is.null,download_count.lt.1"
    )


async def share_gone_now(client, slug: str) -> bool:
    """Re-read the row by slug and answer whether its content is gone now:
    burned, a consumed one-time download, or the row itself deleted (an
    expired share is deleted outright, which is gone too). A failed re-read
    answers False, so the caller gives today's conflict answer rather than
    inventing a 410 for a database hiccup."""
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("burned,one_time_download,download_count")
            .eq("slug", slug)
            .execute()
        )
    except Exception:
        logger.warning("Failed to re-read the row of slug=%s", slug, exc_info=True)
        return False
    rows = resp.data or []
    if not rows:
        return True
    return content_is_gone(rows[0])


async def content_moved(client, row: dict) -> bool:
    """Whether the row now points at another object than the one this request
    read: a rewrite landed in between and removed the old one (NEX-65)."""
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").select("storage_path").eq("id", row["id"]).execute()
        )
    except Exception:
        logger.warning("Failed to re-read the row of %s", row.get("slug"), exc_info=True)
        return False
    rows = resp.data or []
    return bool(rows) and rows[0]["storage_path"] != row.get("storage_path")


class ContentMoved(HTTPException):
    """409: the object this request was reading was replaced under it."""

    def __init__(self) -> None:
        super().__init__(
            status_code=409,
            detail={
                "code": "share_state_conflict",
                "message": "The share changed while it was being read; reload it and try again",
            },
        )


def rereads_moved_content(handler):
    """A reader that was overtaken by a rewrite starts once more, so it reads the
    new row and the new object together instead of failing."""

    @functools.wraps(handler)
    async def wrapper(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except ContentMoved:
            return await handler(*args, **kwargs)

    return wrapper


def content_gone_410() -> HTTPException:
    """410: the share's content was retired while this request was in flight."""
    return HTTPException(status_code=410, detail="This share's content is gone")


async def fetch_content(client, row: dict, *, binary_as_empty: bool = False) -> str:
    """Download and decode a share's content from storage.

    With ``binary_as_empty`` content that is not UTF-8 text (a server-side encrypted
    share) reads as "" instead of failing; the row's ``encrypted`` flag says why.
    """
    storage_path = row["storage_path"]
    try:
        return await asyncio.to_thread(_read_text, client.storage.from_(bucket_for(row)), storage_path)
    except UnicodeDecodeError as exc:
        if binary_as_empty:
            logger.warning("Content of %s is not UTF-8 text; returning it without content", storage_path)
            return ""
        logger.error("Content download failed for %s: %s", storage_path, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch document content") from exc
    except Exception as exc:
        if await content_moved(client, row):
            raise ContentMoved() from exc
        logger.error("Content download failed for %s: %s", storage_path, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch document content") from exc


def _read_text(store, path: str) -> str:
    """The stored object as UTF-8 text, giving up at the first chunk that is not.

    A document list reads every share of an account, uploads included, so a
    500 MB video must cost one chunk, not itself. Blocking.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    parts = []
    with contextlib.closing(store.iter_chunks(path, CHUNK)) as chunks:
        for chunk in chunks:
            parts.append(decoder.decode(chunk))
    parts.append(decoder.decode(b"", final=True))
    return "".join(parts)


async def fetch_content_following(client, row: dict, **kwargs) -> str:
    """fetch_content for an answer that must not fail because a rewrite landed in
    between: `row` is brought up to date in place and its content read again."""
    try:
        return await fetch_content(client, row, **kwargs)
    except ContentMoved:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").select("*").eq("id", row["id"]).execute()
        )
        if not resp.data:
            raise
        row.update(resp.data[0])
        return await fetch_content(client, row, **kwargs)


async def fetch_listing_content(client, row: dict) -> str:
    """Content for one item of a document list: an unreadable document reads as "" so it never fails the list."""
    if content_is_gone(row) or row.get("enc_version") is not None:
        # A ciphertext-only row's bytes are an opaque container, never list content.
        return ""
    try:
        return await fetch_content_following(client, row, binary_as_empty=True)
    except HTTPException:
        logger.warning("Listing document %s without content", row.get("slug"))
        return ""


# ---------------------------------------------------------------------------
# Optimistic concurrency (G5)
# ---------------------------------------------------------------------------

_IF_MATCH = re.compile(r'^(?:W/)?"?r(\d+)"?$')


def expected_revision_from(body_value: int | None, if_match: str | None) -> int | None:
    """The revision the caller says it read: the body field wins over `If-Match: "r<n>"`.

    `If-Match: *` states no revision. Anything else that is not `"r<n>"` is a 400, so a
    typo never turns into an unchecked write.
    """
    if body_value is not None:
        return body_value
    if if_match is None or if_match.strip() == "*":
        return None
    match = _IF_MATCH.match(if_match.strip())
    if not match:
        raise HTTPException(status_code=400, detail='If-Match must look like "r<revision>"')
    return int(match.group(1))


def revision_conflict(current_revision: int | None) -> HTTPException:
    """409 for a write that was based on a revision the document has moved past."""
    return HTTPException(
        status_code=409,
        detail={"code": "revision_conflict", "current_revision": current_revision},
    )


def encrypted_conflict() -> HTTPException:
    """409 for a v1 write to a ciphertext-only (DXE1) row, raised before any write.

    The row's CHECK constraints refuse content columns on an encrypted share, so a
    v1 write would surface as a 500 from the database; the refusal here is the
    contract instead. The owner works on such a document through the encrypted-item
    endpoints (app/internal/e2ee.py).
    """
    return HTTPException(
        status_code=409,
        detail={
            "code": "encrypted_conflict",
            "message": "This document is end-to-end encrypted; the v1 content API cannot change it",
        },
    )


def etag_for(row: dict) -> str:
    return f'"r{row.get("revision", 1)}"'


# ---------------------------------------------------------------------------
# Authorship (G7)
# ---------------------------------------------------------------------------


def writer_columns(auth: ApiKeyAuth) -> dict:
    """`shares.updated_by_*` for content this key is writing now."""
    return {
        "updated_by_user_id": auth.user_id,
        "updated_by_key_id": auth.key_id,
        "updated_by_key_name": auth.key_name,
    }


def author_of(row: dict) -> Author:
    """Who wrote the content a share row holds."""
    return Author(
        user_id=row.get("updated_by_user_id"),
        key_id=row.get("updated_by_key_id"),
        key_name=row.get("updated_by_key_name"),
    )


def snapshot_author(row: dict) -> dict:
    """`share_revisions.author_*` for a snapshot of the content `row` holds: whoever wrote it."""
    return {
        "author_user_id": row.get("updated_by_user_id"),
        "author_key_id": row.get("updated_by_key_id"),
        "author_key_name": row.get("updated_by_key_name"),
    }


async def current_revision(client, share_id: str) -> int | None:
    """The revision stored on the row right now (None when the share is gone)."""
    resp = await asyncio.to_thread(
        lambda: client.table("shares").select("revision").eq("id", share_id).execute(),
    )
    rows = resp.data or []
    return rows[0]["revision"] if rows else None


# Columns a document write may change together with the revision. A literal set so the
# schema inventory test can check every name against infra/init.
_SWAPPABLE = (
    "content_text", "file_size", "filename", "mime_type", "title", "is_private",
    "encryption_iv", "encryption_salt", "storage_path",
    "updated_by_user_id", "updated_by_key_id", "updated_by_key_name",
)


def _revision_swap(client, row: dict, values: dict):
    """The compare-and-swap query behind `swap_revision` and `swap_content`."""
    revision = row["revision"]
    payload = {k: v for k, v in values.items() if k in _SWAPPABLE}
    payload["revision"] = revision + 1
    cond = client.table("shares").update(payload).eq("id", row["id"]).eq("revision", revision)
    if "storage_path" in payload:
        # The encryption and restore routes move content without a revision.
        cond = cond.eq("storage_path", row["storage_path"])
    return guard_content_not_gone(cond)


async def swap_revision(client, row: dict, values: dict) -> dict | None:
    """Compare-and-swap: write `values` and move the revision on, only if the row is still
    at `row["revision"]` and its content is not gone (a retire that raced this
    claim matches nothing). Returns the updated row, or None when another writer
    got there first or the row was retired."""
    resp = await asyncio.to_thread(_revision_swap(client, row, values).execute)
    rows = resp.data or []
    return rows[0] if rows else None


async def swap_content(client, row: dict, values: dict, content: bytes, content_type: str) -> dict | None:
    """`swap_revision` for a write that changes the content: `content` is stored
    under a new key first and the same update moves the row to it, so the row
    never names content that is not stored in full (NEX-65). None as for
    `swap_revision`; then nothing of this request is stored."""
    bucket = bucket_for(row)
    key = new_content_key(row["slug"], row.get("storage_path"))
    cond = _revision_swap(client, row, {**values, "storage_path": key})
    return await write_then_switch(
        slug=row["slug"],
        bucket=bucket,
        key=key,
        put=lambda: client.storage.from_(bucket).upload(
            path=key, file=content, file_options={"content-type": content_type}
        ),
        switch=cond.execute,
    )
