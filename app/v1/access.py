"""Owner-only management of who a page is shared with (G6).

A grant gives another account `viewer`, `commenter` or `editor` rights on one page, named
by public username. Everything here answers 404 to anyone but the page's owner, with a
personal key that holds the `share` scope, so a wrong caller cannot tell the page exists.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.dependencies import ApiKeyAuth, require_scope
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents/{slug}/access", tags=["Access"])


class GrantRequest(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    role: Literal["viewer", "commenter", "editor"]


class Grant(BaseModel):
    user_id: str
    username: str | None = None
    display_name: str | None = None
    role: str
    created_at: datetime | None = None


async def _owned_share(client, slug: str, auth: ApiKeyAuth) -> dict:
    """The share, if this key is a personal key of its owner; otherwise the missing-page 404."""
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").select("id, slug, user_id").eq("slug", slug).execute(),
        )
    except Exception as exc:
        logger.error("Access lookup failed for %s: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to load document") from exc
    rows = resp.data or []
    if not rows or auth.team_id or rows[0].get("user_id") != auth.user_id:
        raise HTTPException(status_code=404, detail="Document not found")
    return rows[0]


async def _profiles(client, user_ids: list[str]) -> dict[str, dict]:
    if not user_ids:
        return {}
    resp = await asyncio.to_thread(
        lambda: client.table("user_profiles")
        .select("user_id, username, display_name")
        .in_("user_id", user_ids)
        .execute(),
    )
    return {p["user_id"]: p for p in resp.data or []}


def _grant(row: dict, profile: dict | None) -> Grant:
    return Grant(
        user_id=row["user_id"],
        username=(profile or {}).get("username"),
        display_name=(profile or {}).get("display_name"),
        role=row["role"],
        created_at=row.get("created_at"),
    )


@router.get("", response_model=list[Grant], summary="List who the document is shared with")
async def list_access(slug: str, auth: ApiKeyAuth = Depends(require_scope("share"))) -> list[Grant]:
    client = get_admin_client()
    share = await _owned_share(client, slug, auth)
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_access")
            .select("*")
            .eq("share_id", share["id"])
            .order("created_at")
            .execute(),
        )
        rows = resp.data or []
        profiles = await _profiles(client, [r["user_id"] for r in rows])
    except Exception as exc:
        logger.error("Listing access of %s failed: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to list access") from exc
    return [_grant(r, profiles.get(r["user_id"])) for r in rows]


@router.put("", response_model=Grant, summary="Grant or change a user's role on the document")
async def put_access(
    slug: str, body: GrantRequest, auth: ApiKeyAuth = Depends(require_scope("share")),
) -> Grant:
    """Share the document with the user named by `username` (an existing grant changes role)."""
    client = get_admin_client()
    share = await _owned_share(client, slug, auth)
    username = body.username.strip().lower()
    try:
        found = await asyncio.to_thread(
            lambda: client.table("user_profiles")
            .select("user_id, username, display_name")
            .eq("username", username)
            .execute(),
        )
    except Exception as exc:
        logger.error("Username lookup failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to grant access") from exc
    profile = (found.data or [None])[0]
    if profile is None:
        raise HTTPException(status_code=404, detail="User not found")
    if profile["user_id"] == share["user_id"]:
        raise HTTPException(status_code=400, detail="The owner already has full access")

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_access").upsert(
                {
                    "share_id": share["id"],
                    "user_id": profile["user_id"],
                    "role": body.role,
                    "granted_by": auth.user_id,
                },
                on_conflict="share_id,user_id",
            ).execute(),
        )
        row = resp.data[0]
    except Exception as exc:
        logger.error("Granting access on %s failed: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to grant access") from exc
    return _grant(row, profile)


@router.delete("/{user_id}", status_code=204, summary="Revoke a user's access to the document")
async def delete_access(
    slug: str, user_id: str, auth: ApiKeyAuth = Depends(require_scope("share")),
) -> None:
    client = get_admin_client()
    share = await _owned_share(client, slug, auth)
    try:
        existing = await asyncio.to_thread(
            lambda: client.table("share_access")
            .select("id")
            .eq("share_id", share["id"])
            .eq("user_id", user_id)
            .execute(),
        )
        if not existing.data:
            raise HTTPException(status_code=404, detail="Access grant not found")
        await asyncio.to_thread(
            lambda: client.table("share_access")
            .delete()
            .eq("share_id", share["id"])
            .eq("user_id", user_id)
            .execute(),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Revoking access on %s failed: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to revoke access") from exc
