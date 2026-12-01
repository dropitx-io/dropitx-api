"""Shared authorization check for share-mutating endpoints."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException

from app.dependencies import User
from core.supabase import get_admin_client

_ROLE_RANK = {"viewer": 1, "commenter": 2, "editor": 3, "owner": 4}


def authorize_owner(row: dict, user: User | None, delete_token: str | None) -> None:
    """Verify the caller is the share owner or has the delete token.

    A caller who fails this check gets the missing-slug 404 for a private share, so a
    wrong token cannot tell a private share from a nonexistent one; a public share is
    already visible to everyone and answers 403.
    """
    if delete_token and row.get("delete_token") == delete_token:
        return
    if user and user.id == row.get("user_id"):
        return
    if row.get("is_private"):
        raise HTTPException(status_code=404, detail="Share not found")
    raise HTTPException(status_code=403, detail="Not authorized to modify this share")


def can_view_share(row: dict, user: User | None) -> bool:
    """A private share is visible to its owner only; everything else is visible to all."""
    if not row.get("is_private"):
        return True
    return user is not None and user.id == row.get("user_id")


def require_share_visible(row: dict, user: User | None) -> None:
    """Raise 404 (identical to a missing share) when `user` may not view this share."""
    if not can_view_share(row, user):
        raise HTTPException(status_code=404, detail="Share not found")


async def viewer_access(row: dict, user_id: str | None) -> str | None:
    """What `user_id` is on this share: "owner", a granted role, or None for neither.

    The one place that knows about grants. It says nothing about public shares: whether
    anyone may see a public share is `can_view_share`'s question.
    """
    if not user_id:
        return None
    if row.get("user_id") == user_id:
        return "owner"
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("share_access")
        .select("role")
        .eq("share_id", row["id"])
        .eq("user_id", user_id)
        .execute()
    )
    rows = resp.data or []
    return rows[0]["role"] if rows else None


def role_allows(role: str | None, need: str) -> bool:
    """Whether `role` (from `viewer_access`) is at least `need`; None is nothing."""
    return role is not None and _ROLE_RANK[role] >= _ROLE_RANK[need]


async def can_access_share(row: dict, user: User | None) -> bool:
    """`can_view_share`, plus a private share is visible to the users it was granted to."""
    if can_view_share(row, user):
        return True
    return user is not None and await viewer_access(row, user.id) is not None


async def require_share_accessible(row: dict, user: User | None) -> None:
    """Raise 404 (identical to a missing share) unless `user` owns, was granted, or the share is public."""
    if not await can_access_share(row, user):
        raise HTTPException(status_code=404, detail="Share not found")
