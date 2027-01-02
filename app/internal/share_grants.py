"""Share grants (Stage 3 A3): read-only access to one version of one vault
item for one recipient.

A grant pins one version (NEX-138, D1: a shared note stays as it was when it
was shared). The create body carries the version the client saw (revision),
the recipient's key id its wrap was made for, the sender's own public key
and an idempotency key; one transaction checks the owner, the live revision,
both share keys and the limits, then stores the wrap, a copy of the
container's bytes and those ids together. The stored copy counts against the
sharer's storage. The wrap itself is opaque — canonical base64url of exactly
60 bytes; what the two clients make of it is the DXE1 share wrap
(docs/e2ee-share-wrap.md, with its test vectors).

Reads are one direction: the recipient's incoming list and item fetch answer
only while the grant is active, so a revoke stops the next pull (a recipient
that already opened a share cannot be made to forget it).

- POST   /api/vaults/{vault_id}/items/{item_id}/shares              grant {username, revision, recipient_key_id, sender_public_key, wrap, request_id}
- GET    /api/vaults/{vault_id}/items/{item_id}/shares              the item's grants (owner, paged)
- DELETE /api/vaults/{vault_id}/items/{item_id}/shares/{grant_id}   revoke (owner, idempotent; frees the stored copy)
- GET    /api/share-grants/incoming                                 grants granted to me (active, paged)
- GET    /api/share-grants/{grant_id}/item                          the granted snapshot (active)

Every vault, item or grant that is not the caller's answers 404, never 403:
ids are capability-shaped and an answer must not confirm existence. The wrap
is opaque — canonical base64url of exactly 60 bytes, the same shape as every
other wrap — and the recipient is resolved through the same gate as the A2
lookup: exact username, key present, not a low-order point; any miss is 404.

Deleting an item ends its grants, and restoring it does not bring them back
(a database trigger, infra/init/14). A sharer's active grants are limited, in
total and to one recipient, counted in the same transaction as the insert. A
grant write counts against the address and the account, and is refused when it
cannot be counted. Every database call here runs off the event loop.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from app.dependencies import get_client_ip
from app.internal.e2ee import (
    AccountIdentity,
    _bad,
    decode_b64url,
    identity_reader,
    identity_writer,
)
from app.internal.share_keys import resolve_share_target
from app.internal.storage import StorageLimitExceeded
from app.internal.vaults import _parse_limit
from core.db import db_error
from core.rate_limit import (
    check_grant_rate_limit,
    check_grant_user_rate_limit,
    rate_limit_exceeded,
)
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}
_NOT_FOUND = {"code": "not_found"}
_RECIPIENT_UNAVAILABLE = {"code": "share_key_unavailable"}

# A sharer's active grants. Revoked ones, and those ended by a delete, do not
# count. There is no limit on what one account may receive: one sharer could
# fill it and block everyone else.
MAX_ACTIVE_SHARES_PER_SHARER = 1000
MAX_ACTIVE_SHARES_PER_RECIPIENT = 100

# What vault_grant_item refuses, as the answer.
_GRANT_REFUSALS = {
    "not_found": (404, _NOT_FOUND),
    "sender_key_missing": (409, {"code": "sender_key_missing"}),
    "sender_key_changed": (409, {"code": "sender_key_changed"}),
    "recipient_key_changed": (409, {"code": "recipient_key_changed"}),
    "revision_conflict": (409, {"code": "revision_conflict"}),
    "request_id_conflict": (409, {"code": "request_id_conflict"}),
    "exists": (409, {"code": "grant_exists"}),
    "limit_total": (409, {"code": "share_limit_total"}),
    "limit_per_recipient": (409, {"code": "share_limit_per_recipient"}),
}


class GrantRequest(BaseModel):
    username: str
    revision: int
    recipient_key_id: str
    sender_public_key: str
    wrap: str
    request_id: str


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


def _page_cursor(row: dict) -> str:
    """Where a page ended: the last row's time and id, opaque to the client."""
    raw = f"{row['created_at']}|{row['id']}".encode("ascii")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _parse_before(value: str | None) -> tuple[str, str] | None:
    if value is None or value == "":
        return None
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        created_at, grant_id = raw.decode("ascii").split("|")
        moment = datetime.fromisoformat(created_at)
        if moment.tzinfo is None:
            raise ValueError("no time zone")
        # The database reads the time in UTC, so it must still be a date there.
        return moment.astimezone(timezone.utc).isoformat(), str(uuid.UUID(grant_id))
    except (ValueError, OverflowError) as exc:
        raise _bad("invalid_cursor", "before must be a next_cursor from an earlier answer") from exc


def _grants_page(
    client,
    limit: int,
    before: tuple[str, str] | None,
    *,
    vault_id: str | None = None,
    item_id: str | None = None,
    recipient_id: str | None = None,
) -> tuple[list[dict], str | None]:
    """One page of one item's grants, or of the active grants to `recipient_id`,
    newest first (time, then id), and the cursor of the next page or None. Sync.

    The queries are written out so tests/test_schema_inventory.py can read them."""
    if recipient_id is None:
        same_time = (
            client.table("vault_item_keys")
            .select("id, recipient_id, status, created_at, revoked_at")
            .eq("vault_id", vault_id)
            .eq("item_id", item_id)
        )
        older = (
            client.table("vault_item_keys")
            .select("id, recipient_id, status, created_at, revoked_at")
            .eq("vault_id", vault_id)
            .eq("item_id", item_id)
        )
    else:
        same_time = (
            client.table("vault_item_keys")
            .select("id, vault_id, item_id, granter_id, created_at")
            .eq("recipient_id", recipient_id)
            .eq("status", "active")
        )
        older = (
            client.table("vault_item_keys")
            .select("id, vault_id, item_id, granter_id, created_at")
            .eq("recipient_id", recipient_id)
            .eq("status", "active")
        )

    rows: list[dict] = []
    if before is not None:
        created_at, grant_id = before
        # First the rest of the rows that share the cursor's time.
        rows = (
            same_time.eq("created_at", created_at)
            .lt("id", grant_id)
            .order("id", desc=True)
            .limit(limit + 1)
            .execute()
        ).data or []
        older = older.lt("created_at", created_at)
    if len(rows) <= limit:
        rows += (
            older.order("created_at", desc=True)
            .order("id", desc=True)
            .limit(limit + 1 - len(rows))
            .execute()
        ).data or []
    if len(rows) <= limit:
        return rows, None
    return rows[:limit], _page_cursor(rows[limit - 1])


def _usernames(client, user_ids: list[str]) -> dict[str, str]:
    """Profile names by user id. Sync."""
    if not user_ids:
        return {}
    profiles = (
        client.table("user_profiles")
        .select("user_id, username")
        .in_("user_id", sorted(set(user_ids)))
        .execute()
    )
    return {p["user_id"]: p["username"] for p in profiles.data or []}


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
    rate = await asyncio.to_thread(check_grant_user_rate_limit, identity.user_id)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    vault_uuid = _uuid_or_none(vault_id)
    item_uuid = _uuid_or_none(item_id)
    if vault_uuid is None or item_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    # decode_b64url raises 400 on any violation; the row stores the canonical
    # string the client sent (decode_b64url itself answers the decoded bytes).
    decode_b64url(body.wrap, expected_len=60, field="wrap")
    decode_b64url(body.sender_public_key, expected_len=32, field="sender_public_key")
    decode_b64url(body.recipient_key_id, expected_len=16, field="recipient_key_id")
    if isinstance(body.revision, bool) or body.revision < 1:
        raise _bad("invalid_revision", "revision must be an integer of at least 1")
    if not 1 <= len(body.request_id) <= 128:
        raise _bad("invalid_request_id", "request_id must be 1 to 128 characters")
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
        answer = await asyncio.to_thread(
            lambda: client.rpc(
                "vault_grant_item",
                {
                    "p_user_id": identity.user_id,
                    "p_vault_id": vault_uuid,
                    "p_item_id": item_uuid,
                    "p_recipient_id": recipient_id,
                    "p_revision": body.revision,
                    "p_sender_public_key": body.sender_public_key,
                    "p_recipient_key_id": body.recipient_key_id,
                    "p_wrap": wrap_stored,
                    "p_request_id": body.request_id,
                    "p_max_total": MAX_ACTIVE_SHARES_PER_SHARER,
                    "p_max_per_recipient": MAX_ACTIVE_SHARES_PER_RECIPIENT,
                },
            ).execute()
        )
    except Exception as exc:
        logger.error("share grant failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    row = json.loads(answer.data) if isinstance(answer.data, str) else (answer.data or {})
    if row.get("status") == "replayed":
        # An idempotent retry: the first grant, with its real status.
        logger.info("share grant replayed user=%s grant=%s", identity.user_id, row.get("id"))
        return JSONResponse(
            status_code=200,
            content={
                "id": row.get("id"),
                "vault_id": vault_uuid,
                "item_id": item_uuid,
                "username": (body.username or "").strip().lower(),
                "status": row.get("grant_status"),
            },
            headers=_NO_STORE,
        )
    if row.get("status") == "storage_limit":
        raise StorageLimitExceeded(
            int(row.get("used_bytes") or 0), int(row.get("limit_bytes") or 0)
        )
    if row.get("status") != "created":
        status_code, detail = _GRANT_REFUSALS.get(row.get("status"), (500, {"code": "grant_failed"}))
        raise HTTPException(status_code=status_code, detail=detail, headers=_NO_STORE)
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
    limit: str | None = None,
    before: str | None = None,
    identity: AccountIdentity = Depends(identity_reader),
):
    vault_uuid = _uuid_or_none(vault_id)
    item_uuid = _uuid_or_none(item_id)
    if vault_uuid is None or item_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    size = _parse_limit(limit)
    after = _parse_before(before)

    client = get_admin_client()

    def read():
        if not _own_vault_item(client, identity, vault_uuid, item_uuid):
            return None
        rows, next_cursor = _grants_page(client, size, after, vault_id=vault_uuid, item_id=item_uuid)
        return rows, _usernames(client, [r["recipient_id"] for r in rows]), next_cursor

    try:
        page = await asyncio.to_thread(read)
    except Exception as exc:
        logger.error("share grant list failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if page is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    rows, names, next_cursor = page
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
            ],
            "next_cursor": next_cursor,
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

    def find() -> list[dict]:
        vault = (
            client.table("vaults")
            .select("id")
            .eq("id", vault_uuid)
            .eq("user_id", identity.user_id)
            .limit(1)
            .execute()
        )
        if not (vault.data or []):
            return []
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
        return grants.data or []

    try:
        grant_rows = await asyncio.to_thread(find)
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
            .update({"status": "revoked", "revoked_at": revoked_at, "blob": None})
            .eq("id", grant_uuid)
            .execute()
        )
    except Exception as exc:
        logger.error("share revoke failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    logger.info("share grant revoked user=%s grant=%s", identity.user_id, grant_uuid)
    return Response(status_code=204, headers=_NO_STORE)


@router.get("/share-grants/incoming", tags=["Share grants"])
async def incoming_grants(
    limit: str | None = None,
    before: str | None = None,
    identity: AccountIdentity = Depends(identity_reader),
):
    size = _parse_limit(limit)
    after = _parse_before(before)
    client = get_admin_client()

    def read():
        rows, next_cursor = _grants_page(client, size, after, recipient_id=identity.user_id)
        return rows, _usernames(client, [r["granter_id"] for r in rows]), next_cursor

    try:
        rows, names, next_cursor = await asyncio.to_thread(read)
    except Exception as exc:
        logger.error("incoming grants failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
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
            ],
            "next_cursor": next_cursor,
        },
        headers=_NO_STORE,
    )


@router.get("/share-grants/{grant_id}/item", tags=["Share grants"])
async def granted_item(grant_id: str, identity: AccountIdentity = Depends(identity_reader)):
    grant_uuid = _uuid_or_none(grant_id)
    if grant_uuid is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)

    client = get_admin_client()

    def read() -> tuple[list[dict], bool]:
        grants = (
            client.table("vault_item_keys")
            .select("vault_id, item_id, revision, recipient_key_id, sender_public_key, wrap, blob")
            .eq("id", grant_uuid)
            .eq("recipient_id", identity.user_id)
            .eq("status", "active")
            .limit(1)
            .execute()
        )
        grant_rows = grants.data or []
        if not grant_rows:
            return [], False
        items = (
            client.table("vault_items")
            .select("deleted")
            .eq("vault_id", grant_rows[0]["vault_id"])
            .eq("id", grant_rows[0]["item_id"])
            .limit(1)
            .execute()
        )
        item_rows = items.data or []
        # The content is the pinned version from the grant row, never the
        # live item: an edit after the share changes nothing here. A delete
        # of the item ends the grant (the trigger revokes); the tombstone is
        # refused on its own too, so a deleted note answers 404 whatever the
        # grant row says.
        return grant_rows, bool(item_rows) and not item_rows[0]["deleted"]

    try:
        grant_rows, item_live = await asyncio.to_thread(read)
    except Exception as exc:
        logger.error("granted item failed for user=%s: %s", identity.user_id, db_error(exc))
        raise HTTPException(status_code=500, detail={"code": "grant_failed"}, headers=_NO_STORE) from exc
    if not grant_rows or not item_live:
        raise HTTPException(status_code=404, detail=_NOT_FOUND, headers=_NO_STORE)
    row = grant_rows[0]
    blob = bytes(row["blob"])
    return JSONResponse(
        status_code=200,
        content={
            "item_id": row["item_id"],
            "revision": row["revision"],
            "recipient_key_id": row["recipient_key_id"],
            "sender_public_key": row["sender_public_key"],
            "wrap": row["wrap"],
            "blob": base64.b64encode(blob).decode("ascii"),
        },
        headers=_NO_STORE,
    )
