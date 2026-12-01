"""Who may read or write the comments of a share, and who a new comment is from.

Comments follow the visibility of their share: a caller who may not see the share
cannot list or add its comments (G1). An authenticated caller's comment is signed by
the server, never by the request body (G2).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from app.dependencies import User, _extract_bearer, ensure_scope, get_api_key, get_client_ip
from app.public._share_auth import can_access_share, role_allows, viewer_access
from core.rate_limit import check_password_rate_limit, rate_limit_exceeded
from core.security import verify_password
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

PASSWORD_HEADER = "X-Share-Password"
_SHARE_COLUMNS = "id, slug, user_id, is_private, password_hash, expires_at"


@dataclass(frozen=True)
class Commenter:
    """The caller of a comment route.

    ``viewer`` is the identity whose access to the share is checked: the session user,
    the owner of a personal key, or nobody for a team key and for an anonymous caller.
    ``author_name`` is None for an anonymous caller, who names themselves.
    """

    user_id: str | None = None
    author_name: str | None = None
    viewer: User | None = None
    key_id: str | None = None

    @property
    def verified(self) -> bool:
        return self.user_id is not None


ANONYMOUS = Commenter()


async def resolve_commenter(request: Request, user: User | None, scope: str = "read") -> Commenter:
    """Identify the caller. A `shk_`/`sht_` key that does not validate is a 401, never anonymous.

    A key must hold `scope` (`read` to list comments, `comment` to post one), else 403.
    """
    token = _extract_bearer(request)
    if token and token.startswith(("shk_", "sht_")):
        auth = await get_api_key(request)
        ensure_scope(auth, scope)
        return Commenter(
            user_id=auth.user_id,
            author_name=auth.key_name or "API key",
            viewer=None if auth.team_id else User(id=auth.user_id),
            key_id=auth.key_id,
        )
    if user is not None:
        return Commenter(user_id=user.id, author_name=await _profile_name(user.id), viewer=user)
    return ANONYMOUS


async def _profile_name(user_id: str) -> str:
    client = get_admin_client()
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("user_profiles")
            .select("display_name, username")
            .eq("user_id", user_id)
            .execute()
        )
    except Exception as exc:
        logger.warning("Profile lookup failed for commenter %s: %s", user_id, exc)
        return "User"
    row = (resp.data or [{}])[0]
    return (row.get("display_name") or "").strip() or (row.get("username") or "").strip() or "User"


def _is_expired(row: dict) -> bool:
    expires = row.get("expires_at")
    if not expires:
        return False
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    return datetime.now(timezone.utc) > expires


async def load_comment_share(
    slug: str, request: Request, viewer: User | None, *, posting: bool = False,
) -> dict:
    """The share whose comments `viewer` asks for, or the HTTP error they get instead.

    Missing, expired and not-visible-private shares all answer the same 404. A share
    with a password needs it in the ``X-Share-Password`` header unless the viewer owns
    it, nor a user it was granted to; only wrong passwords count toward the password rate
    limit, so an agent that polls with the right one is never locked out. A burned share
    keeps its comments. A user with a `viewer` grant reads the comments of a private share
    but may not post (403); `commenter` and `editor` may.
    """
    client = get_admin_client()
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares").select(_SHARE_COLUMNS).eq("slug", slug).execute()
        )
    except Exception as exc:
        logger.error("Failed to load share %s for comments: %s", slug, exc)
        raise HTTPException(status_code=500, detail="Failed to load comments") from exc

    rows = resp.data or []
    if not rows or _is_expired(rows[0]) or not await can_access_share(rows[0], viewer):
        raise HTTPException(status_code=404, detail="Share not found")
    row = rows[0]

    role = await viewer_access(row, viewer.id if viewer else None)
    if posting and role not in (None, "owner") and row.get("is_private") and not role_allows(role, "commenter"):
        raise HTTPException(status_code=403, detail="Your access to this share does not allow comments")
    if row.get("password_hash") and role is None:
        password = request.headers.get(PASSWORD_HEADER)
        if not password:
            raise HTTPException(status_code=401, detail="Password required")
        if not verify_password(password, row["password_hash"]):
            rate = await asyncio.to_thread(check_password_rate_limit, get_client_ip(request), slug)
            if not rate.success:
                raise rate_limit_exceeded(rate, "Too many attempts. Try again later.")
            raise HTTPException(status_code=401, detail="Incorrect password")
    return row


async def check_parent(slug: str, parent_id: str | None) -> None:
    """A reply must point at a comment of the same share."""
    if parent_id is None:
        return
    try:
        uuid.UUID(parent_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid parent_id") from None
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("share_comments")
        .select("id")
        .eq("id", parent_id)
        .eq("share_slug", slug)
        .execute()
    )
    if not resp.data:
        raise HTTPException(status_code=400, detail="Invalid parent_id")
