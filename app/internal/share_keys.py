"""Share key lookup (Stage 3 A2): another user's share public key by username.

GET /api/users/{username}/share-key — a session or a personal API key with
`read`; team keys are refused (the same rule as /api/account/key). Every miss
answers the same 404: an unknown or malformed username, a profile without a
share key, and a stored key that is unusable for sharing, so the answer never
tells the caller whether a username exists. Setting a share key is the opt-in
to receive shares.

A stored key is refused when it is a low-order X25519 point — the shared
secret every peer would compute with it is the all-zero constant. The check is
one X25519 exchange with the scalar 8: 8·P is the identity exactly when P's
order divides 8, and the crypto backend reports that as a failed exchange
(RFC 7748 §6.1 recommends refusing it).

The answer carries the recipient's canonical public_key and
previous_public_key (one rotation back, so a sharer can tell that a cached
key rotated) and never the recipient's user_id. 30 lookups per minute per IP.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.dependencies import get_client_ip
from app.internal.e2ee import AccountIdentity, identity_reader
from core.db import db_error
from core.rate_limit import check_share_key_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/users")

_NO_STORE = {"Cache-Control": "no-store"}

_MAX_USERNAME = 100
_NOT_FOUND = {"code": "share_key_unavailable"}
_LOOKUP_FAILED = {"code": "lookup_failed"}

# The scalar 8 (X25519 clamps it to 2^254 + 8, which changes nothing for a
# point of order 1, 2, 4 or 8: 8·P is the identity for all of them).
_LOW_ORDER_PROBE = bytes([8]) + bytes(31)


def _decodes_to_low_order_point(public_key: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(public_key + "=" * (-len(public_key) % 4))
        peer = X25519PublicKey.from_public_bytes(raw)
        X25519PrivateKey.from_private_bytes(_LOW_ORDER_PROBE).exchange(peer)
    except (binascii.Error, ValueError):
        return True
    return False


def resolve_share_target(client, username: str) -> tuple[str, str, str | None] | None:
    """The recipient behind an exact username: (user_id, public_key,
    previous_public_key), or None for any miss — unknown or malformed
    username, no profile, no key row, null key, or a key that is a low-order
    point. The callers own the 404 semantics; this answers None, so both the
    lookup and the grant flow refuse identically."""

    wanted = (username or "").strip().lower()
    # A NUL (or other unthinkable character) must be a miss, not a 500: the
    # database refuses NUL in text. Control characters cannot occur in a
    # claimed username (core/usernames.py), so refusing early leaks nothing.
    if (
        not wanted
        or len(wanted) > _MAX_USERNAME
        or any(ord(ch) < 32 or ch == "\x7f" for ch in wanted)
    ):
        return None
    profile = (
        client.table("user_profiles")
        .select("user_id, username")
        .eq("username", wanted)
        .limit(1)
        .execute()
    )
    profiles = profile.data or []
    # Both miss paths run the same two statements, so a caller cannot time a
    # known username against an unknown one (PR #66 review, Low-2).
    key_rows = []
    user_id = profiles[0]["user_id"] if profiles else wanted
    keys = (
        client.table("account_keys")
        .select("public_key, previous_public_key")
        .eq("user_id", user_id)
        .execute()
    )
    key_rows = keys.data or []
    if not profiles:
        return None
    public_key = key_rows[0].get("public_key") if key_rows else None
    if not public_key or _decodes_to_low_order_point(public_key):
        return None
    return profiles[0]["user_id"], public_key, (key_rows[0].get("previous_public_key") if key_rows else None)


@router.get("/{username}/share-key", tags=["Share keys"])
async def get_share_key(
    username: str,
    request: Request,
    identity: AccountIdentity = Depends(identity_reader),
):
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_share_key_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    client = get_admin_client()
    try:
        target = await asyncio.to_thread(resolve_share_target, client, username)
    except Exception as exc:
        logger.error("share-key lookup failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail=_LOOKUP_FAILED, headers=_NO_STORE) from exc
    if target is None:
        # Same 404 as every other miss: the caller cannot tell why. The log
        # line names no username and no key material.
        logger.info("share-key lookup by user=%s found no usable key", identity.user_id)
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    recipient_id, public_key, previous_public_key = target

    logger.info("share-key lookup by user=%s served", identity.user_id)
    return JSONResponse(
        status_code=200,
        content={
            "v": 1,
            "username": (username or "").strip().lower(),
            "public_key": public_key,
            "previous_public_key": previous_public_key,
        },
        headers=_NO_STORE,
    )
