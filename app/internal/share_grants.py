"""Share grants (Stage 3 A3): read-only access to one vault item for one recipient.

The sender's client wraps the item's data key under the recipient's share
public key (fetched from the A2 lookup) and posts that opaque blob here; the
server stores it and nothing else — there is no plaintext column. Reads are
one direction: the recipient's incoming list and item fetch answer only while
the grant is active, so a revoke stops the next pull (advisory until a DEK
rotation ships — the recipient may hold plaintext already read).

- POST   /api/vaults/{vault_id}/items/{item_id}/shares              grant {username, wrap}
- GET    /api/vaults/{vault_id}/items/{item_id}/shares              the item's grants (owner)
- DELETE /api/vaults/{vault_id}/items/{item_id}/shares/{grant_id}   revoke (owner, idempotent)
- GET    /api/share-grants/incoming                                 grants granted to me (active)
- GET    /api/share-grants/{grant_id}/item                          the granted container (active)

Every vault, item or grant that is not the caller's answers 404, never 403:
ids are capability-shaped and an answer must not confirm existence. The wrap
is opaque — canonical base64url of exactly 60 bytes, the same shape as every
other wrap — and the recipient is resolved through the same gate as the A2
lookup: exact username, key present, not a low-order point; any miss is 404.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app.dependencies import get_client_ip
from app.internal.e2ee import (
    AccountIdentity,
    decode_b64url,
    identity_reader,
    identity_writer,
)
from app.internal.share_keys import resolve_share_target
from core.db import db_error
from core.rate_limit import check_grant_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}
_NOT_FOUND = {"code": "not_found"}
_RECIPIENT_UNAVAILABLE = {"code": "share_key_unavailable"}


class GrantRequest(BaseModel):
    username: str
    wrap: str


def _uuid_or_none(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _own_vault_item(client, identity: AccountIdentity, vault_id: str, item_id: str) -> bool:
    """True when the vault exists, belongs to the caller, and holds the item.
    Sync on purpose: the callers run it through asyncio.to_thread."""
    vault = (
        client.table("vaults")
        .select("id")
        .eq("id", vault_id)
        .eq("user_id", identity.user_id)
        .limit(1)
        .execute()
    )
    if not (vault.data or []):
        return False
    item = (
        client.table("vault_items")
        .select("id, revision, deleted")
        .eq("vault_id", vault_id)
        .eq("id", item_id)
        .limit(1)
        .execute()
    )
    items = item.data or []
    return bool(items) and not items[0]["deleted"]


@router.post("/vaults/{vault_id}/items/{item_id}/shares", tags=["Share grants"], status_code=201)
async def grant_item(
    vault_id: str,
    item_id: str,
    request: Request,
    body: GrantRequest,
    identity: AccountIdentity = Depends(identity_writer),
):
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_grant_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    vault_uuid = _uuid_or_none(vault_id)
    item_uuid = _uuid_or_none(item_id)
    if vault_uuid is None or item_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    # decode_b64url raises 400 on any violation; the row stores the canonical
    # string the client sent (decode_b64url itself answers the decoded bytes).
    decode_b64url(body.wrap, expected_len=60, field="wrap")
    wrap_stored = body.wrap

    client = get_admin_client()
    try:
        owned = await asyncio.to_thread(_own_vault_item, client, identity, vault_uuid, item_uuid)
    except Exception as exc:
        logger.error("share grant failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if not owned:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    try:
        target = await asyncio.to_thread(resolve_share_target, client, body.username)
    except Exception as exc:
        logger.error("share grant failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if target is None:
        raise HTTPException(status_code=404, detail=_RECIPIENT_UNAVAILABLE, headers=_NO_STORE)
    recipient_id, _public_key, _previous = target
    if recipient_id == identity.user_id:
        raise HTTPException(status_code=400, detail={"code": "self_share_not_allowed"}, headers=_NO_STORE)

    try:
        created = await asyncio.to_thread(
            lambda: client.table("vault_item_keys")
            .insert(
                {
                    "vault_id": vault_uuid,
                    "item_id": item_uuid,
                    "granter_id": identity.user_id,
                    "recipient_id": recipient_id,
                    "wrap": wrap_stored,
                    "status": "active",
                }
            )
            .execute()
        )
    except Exception as exc:
        if getattr(exc, "code", None) == "23505" or "duplicate key" in str(exc).lower():
            raise HTTPException(status_code=409, detail={"code": "grant_exists"}, headers=_NO_STORE) from exc
        logger.error("share grant failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    row = (created.data or [{}])[0]
    logger.info(
        "share grant created user=%s grant=%s", identity.user_id, row.get("id"),
    )
    return JSONResponse(
        status_code=201,
        content={
            "id": row.get("id"),
            "vault_id": vault_uuid,
            "item_id": item_uuid,
            "username": (body.username or "").strip().lower(),
            "status": "active",
        },
        headers=_NO_STORE,
    )


@router.get("/vaults/{vault_id}/items/{item_id}/shares", tags=["Share grants"])
async def list_item_grants(
    vault_id: str,
    item_id: str,
    identity: AccountIdentity = Depends(identity_reader),
):
    vault_uuid = _uuid_or_none(vault_id)
    item_uuid = _uuid_or_none(item_id)
    if vault_uuid is None or item_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    client = get_admin_client()
    try:
        owned = await asyncio.to_thread(_own_vault_item, client, identity, vault_uuid, item_uuid)
        if owned:
            grants = (
                client.table("vault_item_keys")
                .select("id, recipient_id, status, created_at, revoked_at")
                .eq("vault_id", vault_uuid)
                .eq("item_id", item_uuid)
                .order("created_at", desc=True)
                .execute()
            )
        else:
            grants = None
    except Exception as exc:
        logger.error("share grant list failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if not owned:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    rows = grants.data or []

    names: dict[str, str] = {}
    recipient_ids = [r["recipient_id"] for r in rows]
    if recipient_ids:
        profiles = (
            client.table("user_profiles")
            .select("user_id, username")
            .in_("user_id", recipient_ids)
            .execute()
        )
        for p in profiles.data or []:
            names[p["user_id"]] = p["username"]
    return JSONResponse(
        status_code=200,
        content={
            "grants": [
                {
                    "id": r["id"],
                    "username": names.get(r["recipient_id"]),
                    "status": r["status"],
                    "created_at": r["created_at"],
                    "revoked_at": r["revoked_at"],
                }
                for r in rows
            ]
        },
        headers=_NO_STORE,
    )


@router.delete(
    "/vaults/{vault_id}/items/{item_id}/shares/{grant_id}",
    tags=["Share grants"],
    status_code=204,
)
async def revoke_grant(
    vault_id: str,
    item_id: str,
    grant_id: str,
    identity: AccountIdentity = Depends(identity_writer),
):
    vault_uuid = _uuid_or_none(vault_id)
    item_uuid = _uuid_or_none(item_id)
    grant_uuid = _uuid_or_none(grant_id)
    if vault_uuid is None or item_uuid is None or grant_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    client = get_admin_client()
    try:
        vault = (
            client.table("vaults")
            .select("id")
            .eq("id", vault_uuid)
            .eq("user_id", identity.user_id)
            .limit(1)
            .execute()
        )
        if vault.data or []:
            grants = (
                client.table("vault_item_keys")
                .select("id, status")
                .eq("id", grant_uuid)
                .eq("vault_id", vault_uuid)
                .eq("item_id", item_uuid)
                .eq("granter_id", identity.user_id)
                .limit(1)
                .execute()
            )
            grant_rows = grants.data or []
        else:
            grant_rows = []
    except Exception as exc:
        logger.error("share revoke failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if not grant_rows:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    if grant_rows[0]["status"] == "revoked":
        return Response(status_code=204, headers=_NO_STORE)
    try:
        revoked_at = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(
            lambda: client.table("vault_item_keys")
            .update({"status": "revoked", "revoked_at": revoked_at})
            .eq("id", grant_uuid)
            .execute()
        )
    except Exception as exc:
        logger.error("share revoke failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    logger.info("share grant revoked user=%s grant=%s", identity.user_id, grant_uuid)
    return Response(status_code=204, headers=_NO_STORE)


@router.get("/share-grants/incoming", tags=["Share grants"])
async def incoming_grants(identity: AccountIdentity = Depends(identity_reader)):
    client = get_admin_client()
    try:
        grants = (
            client.table("vault_item_keys")
            .select("id, vault_id, item_id, granter_id, created_at")
            .eq("recipient_id", identity.user_id)
            .eq("status", "active")
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as exc:
        logger.error("incoming grants failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    rows = grants.data or []
    granter_ids = [r["granter_id"] for r in rows]
    names: dict[str, str] = {}
    if granter_ids:
        profiles = (
            client.table("user_profiles")
            .select("user_id, username")
            .in_("user_id", granter_ids)
            .execute()
        )
        for p in profiles.data or []:
            names[p["user_id"]] = p["username"]
    return JSONResponse(
        status_code=200,
        content={
            "grants": [
                {
                    "id": r["id"],
                    "vault_id": r["vault_id"],
                    "item_id": r["item_id"],
                    "username": names.get(r["granter_id"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        },
        headers=_NO_STORE,
    )


@router.get("/share-grants/{grant_id}/item", tags=["Share grants"])
async def granted_item(grant_id: str, identity: AccountIdentity = Depends(identity_reader)):
    grant_uuid = _uuid_or_none(grant_id)
    if grant_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    client = get_admin_client()
    try:
        grants = (
            client.table("vault_item_keys")
            .select("vault_id, item_id, wrap")
            .eq("id", grant_uuid)
            .eq("recipient_id", identity.user_id)
            .eq("status", "active")
            .limit(1)
            .execute()
        )
        grant_rows = grants.data or []
        item_rows = []
        if grant_rows:
            items = (
                client.table("vault_items")
                .select("revision, blob, deleted")
                .eq("vault_id", grant_rows[0]["vault_id"])
                .eq("id", grant_rows[0]["item_id"])
                .limit(1)
                .execute()
            )
            item_rows = items.data or []
    except Exception as exc:
        logger.error("granted item failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    # Tombstone ruling (23 Dec 2026): deleting a shared item ends its grants;
    # restoring the item does not bring them back — the owner grants again.
    # Enforcement (revoke on delete, hide from the incoming list) ships with
    # the Low-2 follow-up; until then the rows stay active and this fetch
    # already answers 404 for a tombstone.
    if not grant_rows or not item_rows or item_rows[0]["deleted"]:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    blob = bytes(item_rows[0]["blob"])
    return JSONResponse(
        status_code=200,
        content={
            "revision": item_rows[0]["revision"],
            "wrap": grant_rows[0]["wrap"],
            "blob": base64.b64encode(blob).decode("ascii"),
        },
        headers=_NO_STORE,
    )
