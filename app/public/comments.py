"""Comments/feedback endpoints (A7)."""

from __future__ import annotations

import asyncio
import logging

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.dependencies import User, get_client_ip, get_optional_user
from app.since import parse_since
from app.public.comment_access import check_parent, load_comment_share, resolve_commenter
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()


class CommentCreate(BaseModel):
    """Request to add a comment. ``author_name`` is used only for an anonymous caller."""
    author_name: str = Field(default="Anonymous", max_length=100)
    content: str = Field(..., min_length=1, max_length=5000)
    parent_id: str | None = None


class CommentResponse(BaseModel):
    """A single comment. ``verified`` means the server knows who wrote it (``user_id`` is set)."""
    id: str
    share_slug: str
    author_name: str
    content: str
    created_at: str
    user_id: str | None = None
    parent_id: str | None = None
    verified: bool = False
    # "api_key" (written with a key), "user" (web session) or "anonymous"
    author_type: str = "anonymous"

    @classmethod
    def from_row(cls, row: dict) -> "CommentResponse":
        return cls(
            id=str(row["id"]),
            share_slug=row["share_slug"],
            author_name=row["author_name"],
            content=row["content"],
            created_at=str(row["created_at"]),
            user_id=row.get("user_id"),
            parent_id=str(row["parent_id"]) if row.get("parent_id") else None,
            verified=row.get("user_id") is not None,
            author_type=(
                "api_key" if row.get("api_key_id")
                else "user" if row.get("user_id") else "anonymous"
            ),
        )


class CommentListResponse(BaseModel):
    """Paginated comment list."""
    comments: list[CommentResponse]
    total: int
    page: int
    per_page: int


@router.get("/{slug}/comments", response_model=CommentListResponse, tags=["Comments"])
async def list_comments(
    slug: str,
    request: Request,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    since: datetime | None = Depends(parse_since),
    user: User | None = Depends(get_optional_user),
):
    """List comments for a share (paginated, newest first).

    With `since` (ISO 8601) only comments created after it are returned, oldest first, so an
    agent can poll for what is new and read it in order.

    Comments follow the share: a private share needs its owner, and a password share
    needs the password in the `X-Share-Password` header (the owner needs none).
    """
    commenter = await resolve_commenter(request, user)
    await load_comment_share(slug, request, commenter.viewer)

    client = get_admin_client()
    offset = (page - 1) * per_page

    def fetch():
        query = client.table("share_comments").select("*", count="exact").eq("share_slug", slug)
        if since is not None:
            query = query.gt("created_at", since)
        return query.order("created_at", desc=since is None).range(offset, offset + per_page - 1).execute()

    try:
        resp = await asyncio.to_thread(fetch)
    except Exception as exc:
        logger.error("Failed to fetch comments: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load comments") from exc

    return CommentListResponse(
        comments=[CommentResponse.from_row(r) for r in resp.data or []],
        total=resp.count or 0,
        page=page,
        per_page=per_page,
    )


@router.post("/{slug}/comments", response_model=CommentResponse, tags=["Comments"])
async def add_comment(
    slug: str,
    body: CommentCreate,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """Add a comment to a share. Rate limited.

    A caller authenticated by session or API key is the author: the server sets
    ``author_name`` (the key's name, or the profile's display name) and ignores the
    body's. An API key that does not validate is a 401. Access follows the share, as
    for listing: a password share needs the `X-Share-Password` header.
    """
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    commenter = await resolve_commenter(request, user, scope="comment")
    await load_comment_share(slug, request, commenter.viewer, posting=True)
    await check_parent(slug, body.parent_id)

    comment_data = {
        "share_slug": slug,
        "user_id": commenter.user_id,
        "author_name": commenter.author_name or body.author_name,
        "content": body.content,
        "parent_id": body.parent_id,
        "api_key_id": commenter.key_id,
    }

    client = get_admin_client()
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_comments")
            .insert(comment_data)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to insert comment: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to add comment") from exc

    if not resp.data:
        raise HTTPException(status_code=500, detail="Failed to add comment")
    return CommentResponse.from_row(resp.data[0])
