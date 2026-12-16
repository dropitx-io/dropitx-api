"""Encrypted vaults and sync (Stage 2): the server only ever stores and returns ciphertext.

A vault is a bucket of encrypted items. An item is one DXE1 container plus the
data key wrapped to its owner; the server checks the DXE1 magic and a size cap
and nothing else — it never decrypts, indexes or inspects. A vault's name is a
DXE1 container too, or absent. The tables (infra/init/10_vaults.sql) have no
plain-text column, and CHECK constraints refuse a row that is not ciphertext.

Sync is a per-vault change sequence: every change to an item takes the vault's
next number (under the vault row's lock, in the database), so a pull "since a
cursor" is exact and ordered. A push carries the revision the client based its
change on; the compare-and-set runs in one SQL function (vault_put_item /
vault_delete_item), never read-then-write in Python.

Auth: a Firebase session or a personal API key (`read` for reads, `write` for
writes); a team key is refused, as on the Stage 1 account endpoints. Every
vault is found only through its owner: another account's vault, or an id that
does not exist, answers the same 404.

Log rule (design §12): no handler here logs a body, a header value, a query
string or any request field other than ids, sizes, revisions and status.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.internal.e2ee import (
    DXE1_MAGIC,
    WRAP_LEN,
    AccountIdentity,
    decode_b64url,
    identity_reader,
    identity_writer,
)
from app.internal.storage import StorageLimitExceeded
from core.db import db_error
from core.rate_limit import (
    check_bulk_download_rate_limit,
    check_upload_rate_limit,
    rate_limit_exceeded,
)
from core.supabase import get_admin_client
from app.dependencies import get_client_ip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/vaults", tags=["Vaults"])

# One vault item (a DXE1 container) is capped here. Items are notes, not
# attachments: the blob lives in the row, and a larger file belongs in a share.
MAX_VAULT_ITEM_BYTES = 10 * 1024 * 1024
# A vault name is a short container.
MAX_VAULT_NAME_BYTES = 4096
MIN_CONTAINER_BYTES = 16  # the DXE1 header
# Pull pages: at most this many items and about this many blob bytes (the first
# item of a page is always returned, however large).
PULL_DEFAULT_LIMIT = 100
PULL_MAX_LIMIT = 200
PULL_BYTE_BUDGET = 8 * 1024 * 1024
MAX_CURSOR = 2**62

_NO_STORE = {"Cache-Control": "no-store"}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _bad(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": code, "message": message})


def _not_found(code: str) -> HTTPException:
    return HTTPException(status_code=404, detail={"code": code})


def _uuid_or_404(value: str, code: str) -> str:
    """A path id that is not a UUID can match nothing: 404, never a 422."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise _not_found(code) from None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _b64(raw: bytes | None) -> str | None:
    return None if raw is None else base64.b64encode(bytes(raw)).decode("ascii")


def _json_of(data: Any) -> dict:
    """An RPC that returns jsonb answers it as text (or already parsed)."""
    return json.loads(data) if isinstance(data, (str, bytes)) else (data or {})


async def _run(call):
    """Run one shim call `call(client)` (a lambda that ends in `.execute()`) in a
    thread. A failing call is logged as its class name and SQLSTATE only (a failed
    row write's message carries the row) and answers a plain 500."""
    client = get_admin_client()
    try:
        return await asyncio.to_thread(call, client)
    except Exception as exc:
        logger.error("vault database call failed: %s", db_error(exc))
        raise HTTPException(status_code=500, detail="Vault operation failed") from exc


async def _run_json(call) -> dict:
    """`_run` for one of the sync SQL functions, which answer a jsonb status."""
    resp = await _run(call)
    return _json_of(resp.data)


def _vault_payload(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": _b64(row.get("name_ciphertext")),
        "name_dek_wrapped": row.get("name_dek_wrapped"),
        "cursor": row["change_seq"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _item_meta_payload(item: dict) -> dict:
    return {
        "id": str(item["id"]),
        "revision": item["revision"],
        "seq": item["seq"],
        "deleted": item["deleted"],
        "enc_version": item["enc_version"],
        "size_bytes": item["size_bytes"],
        "created_at": _iso(item["created_at"]),
        "updated_at": _iso(item["updated_at"]),
    }


def _item_full_payload(item: dict) -> dict:
    """Metadata plus the ciphertext and its wrapped key (null on a tombstone)."""
    payload = _item_meta_payload(item)
    payload["dek_wrapped"] = item.get("dek_wrapped")
    payload["blob"] = _b64(item.get("blob"))
    return payload


async def _find_vault(user_id: str, vault_id: str) -> dict:
    """The caller's vault row, or 404. Another account's vault is a 404 too."""
    vault_id = _uuid_or_404(vault_id, "vault_not_found")
    resp = await _run(
        lambda c: c.table("vaults")
        .select("*")
        .eq("id", vault_id)
        .eq("user_id", user_id)
        .execute()
    )
    if not resp.data:
        raise _not_found("vault_not_found")
    return resp.data[0]


async def _current_item(vault_id: str, item_id: str) -> dict | None:
    resp = await _run(
        lambda c: c.table("vault_items")
        .select("*")
        .eq("vault_id", vault_id)
        .eq("id", item_id)
        .execute()
    )
    return resp.data[0] if resp.data else None


def _revision_conflict(current: dict | None, fallback_meta: dict | None = None) -> HTTPException:
    """409 for a push based on a revision the item has moved past. The body names
    the current revision and carries the current item (with its ciphertext) so
    the client can decrypt, merge or keep a conflict copy without another call."""
    if current is not None:
        item = _item_full_payload(current)
    else:
        item = _item_meta_payload(fallback_meta) if fallback_meta else None
    return HTTPException(
        status_code=409,
        detail={
            "code": "revision_conflict",
            "current_revision": item["revision"] if item else 0,
            "current": item,
        },
    )


def _validate_wrapped(value: Any, field: str) -> str:
    decode_b64url(value, expected_len=WRAP_LEN, field=field)
    return value


def _decode_name(value: Any) -> bytes:
    """A vault name arrives as standard base64 of a DXE1 container. Anything
    else (a plain-text name above all) is refused before anything is stored."""
    if not isinstance(value, str) or not value:
        raise _bad("invalid_name", "name must be a base64 DXE1 container, or null")
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        raise _bad("invalid_name", "name must be base64") from None
    if len(raw) > MAX_VAULT_NAME_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "name_too_large", "max_bytes": MAX_VAULT_NAME_BYTES},
        )
    if len(raw) < MIN_CONTAINER_BYTES or raw[:4] != DXE1_MAGIC:
        raise _bad("bad_container", "name must be a DXE1 container")
    return raw


def _name_fields(body: Any) -> tuple[bytes | None, str | None]:
    """(name_ciphertext, name_dek_wrapped) from a create/patch body. Both set or
    both null; unknown fields are ignored and never stored or logged."""
    if not isinstance(body, dict):
        raise _bad("invalid_body", "the body must be a JSON object")
    name = body.get("name")
    wrapped = body.get("name_dek_wrapped")
    if name is None and wrapped is None:
        return None, None
    if name is None or wrapped is None:
        raise _bad(
            "invalid_name", "name and name_dek_wrapped must be set together, or both null"
        )
    raw = _decode_name(name)
    return raw, _validate_wrapped(wrapped, "name_dek_wrapped")


async def _read_container(file: UploadFile) -> bytes:
    # At most one byte over the cap is ever held.
    blob = await file.read(MAX_VAULT_ITEM_BYTES + 1)
    if len(blob) > MAX_VAULT_ITEM_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "item_too_large", "max_bytes": MAX_VAULT_ITEM_BYTES},
        )
    if len(blob) < MIN_CONTAINER_BYTES or blob[:4] != DXE1_MAGIC:
        raise _bad("bad_container", "the file must be a DXE1 container")
    return blob


def _parse_expected_revision(value: Any, *, allow_zero: bool) -> int:
    """0 (or absent) means create, N means "I based this on revision N"."""
    if value is None or value == "":
        if allow_zero:
            return 0
        raise _bad("invalid_expected_revision", "expected_revision is required")
    try:
        number = int(str(value))
    except ValueError:
        raise _bad(
            "invalid_expected_revision", "expected_revision must be an integer"
        ) from None
    if number < (0 if allow_zero else 1) or number > 2_147_483_647:
        raise _bad("invalid_expected_revision", "expected_revision is out of range")
    return number


def _parse_cursor(value: str | None) -> int:
    if value is None or value == "":
        return 0
    try:
        number = int(value)
    except ValueError:
        raise _bad("invalid_cursor", "since must be a cursor from an earlier answer, or 0") from None
    if number < 0 or number > MAX_CURSOR:
        raise _bad("invalid_cursor", "since must be a cursor from an earlier answer, or 0")
    return number


def _parse_limit(value: str | None) -> int:
    if value is None or value == "":
        return PULL_DEFAULT_LIMIT
    try:
        number = int(value)
    except ValueError:
        raise _bad("invalid_limit", f"limit must be an integer from 1 to {PULL_MAX_LIMIT}") from None
    if not 1 <= number <= PULL_MAX_LIMIT:
        raise _bad("invalid_limit", f"limit must be an integer from 1 to {PULL_MAX_LIMIT}")
    return number


# ---------------------------------------------------------------------------
# Vaults
# ---------------------------------------------------------------------------

@router.post("", status_code=201)
async def create_vault(
    request: Request,
    body: Any = Body(default=None),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Create a vault. 403 `vault_limit_reached` once the plan's count is used."""
    rate = await asyncio.to_thread(check_upload_rate_limit, get_client_ip(request))
    if not rate.success:
        raise rate_limit_exceeded(rate)

    name, wrapped = _name_fields(body if body is not None else {})
    result = await _run_json(
        lambda c: c.rpc(
            "vault_create",
            {"p_user_id": identity.user_id, "p_name": name, "p_name_dek_wrapped": wrapped},
        ).execute()
    )
    if result.get("status") == "vault_limit":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "vault_limit_reached",
                "message": (
                    f"Your plan allows {result['vault_limit']} "
                    f"vault{'s' if result['vault_limit'] != 1 else ''}"
                ),
                "vault_limit": result["vault_limit"],
                "vault_count": result["vault_count"],
            },
        )
    vault = await _find_vault(identity.user_id, result["id"])
    logger.info("vault created user_id=%s vault=%s", identity.user_id, vault["id"])
    return JSONResponse(status_code=201, content=_vault_payload(vault), headers=_NO_STORE)


@router.get("")
async def list_vaults(identity: AccountIdentity = Depends(identity_reader)):
    """The caller's vaults, oldest first, with the plan's vault limit."""
    resp = await _run(
        lambda c: c.table("vaults")
        .select("*")
        .eq("user_id", identity.user_id)
        .order("created_at")
        .order("id")
        .execute()
    )
    limit_resp = await _run(
        lambda c: c.rpc("account_vault_limit", {"p_user_id": identity.user_id}).execute()
    )
    limit = int(limit_resp.data)
    return JSONResponse(
        content={
            "vaults": [_vault_payload(r) for r in resp.data or []],
            "vault_limit": limit,
        },
        headers=_NO_STORE,
    )


@router.get("/{vault_id}")
async def get_vault(vault_id: str, identity: AccountIdentity = Depends(identity_reader)):
    vault = await _find_vault(identity.user_id, vault_id)
    return JSONResponse(content=_vault_payload(vault), headers=_NO_STORE)


@router.patch("/{vault_id}")
async def update_vault(
    vault_id: str,
    body: Any = Body(...),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Set or clear the vault's (ciphertext) name: `{"name": ..., "name_dek_wrapped": ...}`,
    or both null to remove it. Last writer wins; no item changes."""
    name, wrapped = _name_fields(body)
    vault = await _find_vault(identity.user_id, vault_id)
    resp = await _run(
        lambda c: c.table("vaults")
        .update({
            "name_ciphertext": name,
            "name_dek_wrapped": wrapped,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        .eq("id", vault["id"])
        .eq("user_id", identity.user_id)
        .execute()
    )
    if not resp.data:
        raise _not_found("vault_not_found")
    logger.info("vault renamed user_id=%s vault=%s", identity.user_id, vault["id"])
    return JSONResponse(content=_vault_payload(resp.data[0]), headers=_NO_STORE)


@router.delete("/{vault_id}", status_code=204)
async def delete_vault(vault_id: str, identity: AccountIdentity = Depends(identity_writer)):
    """Delete the vault and all its items for good (their bytes are freed)."""
    vault = await _find_vault(identity.user_id, vault_id)
    resp = await _run(
        lambda c: c.table("vaults")
        .delete()
        .eq("id", vault["id"])
        .eq("user_id", identity.user_id)
        .execute()
    )
    if not resp.data:
        raise _not_found("vault_not_found")
    logger.info("vault deleted user_id=%s vault=%s", identity.user_id, vault["id"])
    return Response(status_code=204, headers=_NO_STORE)


# ---------------------------------------------------------------------------
# Sync: pull
# ---------------------------------------------------------------------------

async def _pull_page(
    user_id: str, vault_id: str, since: int, limit: int, *, upto: int | None = None,
    byte_budget: int | None = None,
) -> tuple[list[dict], bool]:
    """(kept rows, has_more) for one page, from one SQL statement."""
    params: dict[str, Any] = {
        "p_user_id": user_id,
        "p_vault_id": vault_id,
        "p_since": since,
        "p_limit": limit,
        "p_byte_budget": PULL_BYTE_BUDGET if byte_budget is None else byte_budget,
    }
    if upto is not None:
        params["p_upto"] = upto
    resp = await _run(lambda c: c.rpc("vault_changes", params).execute())
    rows = resp.data or []
    kept = [r for r in rows if r["kept"]]
    return kept, len(kept) < len(rows)


@router.get("/{vault_id}/changes")
async def pull_changes(
    vault_id: str,
    since: str | None = Query(default=None),
    limit: str | None = Query(default=None),
    identity: AccountIdentity = Depends(identity_reader),
):
    """Changes after a cursor, oldest first, tombstones included.

    `since` is the `cursor` of an earlier answer (0 or absent: from the start).
    The answer is `{items, cursor, has_more}`; pass `cursor` back as `since`. A
    page ends at `limit` items or about 8 MiB of ciphertext, whichever is first;
    `has_more` says to ask again. An item appears once, at its latest revision.
    """
    cursor = _parse_cursor(since)
    page_limit = _parse_limit(limit)
    vault = await _find_vault(identity.user_id, vault_id)
    kept, has_more = await _pull_page(identity.user_id, vault["id"], cursor, page_limit)
    next_cursor = kept[-1]["seq"] if kept else cursor
    return JSONResponse(
        content={
            "items": [_item_full_payload(r) for r in kept],
            "cursor": next_cursor,
            "has_more": has_more,
        },
        headers=_NO_STORE,
    )


# ---------------------------------------------------------------------------
# Sync: push (create / update / delete with compare-and-set on the revision)
# ---------------------------------------------------------------------------

@router.get("/{vault_id}/items/{item_id}")
async def get_item(
    vault_id: str, item_id: str, identity: AccountIdentity = Depends(identity_reader)
):
    """One item with its ciphertext (a tombstone has `deleted: true` and no blob)."""
    vault = await _find_vault(identity.user_id, vault_id)
    item = await _current_item(vault["id"], _uuid_or_404(item_id, "item_not_found"))
    if item is None:
        raise _not_found("item_not_found")
    return JSONResponse(content=_item_full_payload(item), headers=_NO_STORE)


@router.put("/{vault_id}/items/{item_id}")
async def put_item(
    vault_id: str,
    item_id: str,
    file: UploadFile = File(...),
    dek_wrapped: str = Form(...),
    expected_revision: str | None = Form(None),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Create or replace an item (multipart: `file` = the DXE1 container,
    `dek_wrapped`, `expected_revision`).

    `expected_revision` 0 or absent creates (the id must be new: 409 if it
    exists); N replaces revision N, a tombstone's included (409 `revision_conflict`
    with the current item when the item has moved on). The answer is 201 for a
    create, 200 for a replace: the item's metadata, no ciphertext.
    """
    item_id = _uuid_or_404(item_id, "item_not_found")
    expected = _parse_expected_revision(expected_revision, allow_zero=True)
    wrapped = _validate_wrapped(dek_wrapped, "dek_wrapped")
    blob = await _read_container(file)
    vault = await _find_vault(identity.user_id, vault_id)

    result = await _run_json(
        lambda c: c.rpc(
            "vault_put_item",
            {
                "p_user_id": identity.user_id,
                "p_vault_id": vault["id"],
                "p_item_id": item_id,
                "p_expected_revision": expected,
                "p_dek_wrapped": wrapped,
                "p_blob": blob,
            },
        ).execute()
    )
    status = result.get("status")
    if status in ("created", "updated"):
        item = result["item"]
        logger.info(
            "vault item %s user_id=%s vault=%s item=%s revision=%s bytes=%s",
            status, identity.user_id, vault["id"], item_id, item["revision"], item["size_bytes"],
        )
        return JSONResponse(
            status_code=201 if status == "created" else 200,
            content=_item_meta_payload(item),
            headers=_NO_STORE,
        )
    raise await _refusal(status, result, vault["id"], item_id)


@router.delete("/{vault_id}/items/{item_id}")
async def delete_item(
    vault_id: str,
    item_id: str,
    expected_revision: str | None = Query(default=None),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Delete an item: it becomes a tombstone (bytes freed, revision and change
    number kept so other devices learn of it). `expected_revision` (query) is
    required; 409 `revision_conflict` when the item has moved on. Deleting a
    tombstone at its current revision answers 200 again with no new change."""
    item_id = _uuid_or_404(item_id, "item_not_found")
    expected = _parse_expected_revision(expected_revision, allow_zero=False)
    vault = await _find_vault(identity.user_id, vault_id)
    result = await _run_json(
        lambda c: c.rpc(
            "vault_delete_item",
            {
                "p_user_id": identity.user_id,
                "p_vault_id": vault["id"],
                "p_item_id": item_id,
                "p_expected_revision": expected,
            },
        ).execute()
    )
    status = result.get("status")
    if status in ("deleted", "already_deleted"):
        item = result["item"]
        logger.info(
            "vault item %s user_id=%s vault=%s item=%s revision=%s",
            status, identity.user_id, vault["id"], item_id, item["revision"],
        )
        return JSONResponse(content=_item_meta_payload(item), headers=_NO_STORE)
    raise await _refusal(status, result, vault["id"], item_id)


async def _refusal(status: str | None, result: dict, vault_id: str, item_id: str) -> HTTPException:
    """The HTTP error for a status a sync function answered instead of a write."""
    if status == "conflict":
        # The function names the item as it was under its lock; the row now is at
        # least as new, so the body carries the row as it is (with its ciphertext).
        current = await _current_item(vault_id, item_id)
        return _revision_conflict(current, result.get("item"))
    if status == "storage_limit":
        return StorageLimitExceeded(int(result["used_bytes"]), int(result["limit_bytes"]))
    if status == "item_not_found":
        return _not_found("item_not_found")
    if status == "vault_not_found":
        return _not_found("vault_not_found")
    logger.error("vault function answered an unknown status: %s", status)
    return HTTPException(status_code=500, detail="Vault operation failed")


# ---------------------------------------------------------------------------
# Export: a zip of ciphertext and a manifest
# ---------------------------------------------------------------------------

EXPORT_PAGE_LIMIT = PULL_MAX_LIMIT


def _build_export(user_id: str, vault: dict, upto: int) -> tempfile.SpooledTemporaryFile:
    """Write the zip to a spooled temp file, page by page (bounded memory).

    The export ends at `upto`, the vault's change number when it started: an item
    changed after that point is not in the zip (its newer revision has a number
    above `upto`; a client that wants it pulls since the manifest's cursor).
    """
    out = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    entries: list[dict] = []
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        since = 0
        while True:
            client = get_admin_client()
            resp = client.rpc(
                "vault_changes",
                {
                    "p_user_id": user_id,
                    "p_vault_id": vault["id"],
                    "p_since": since,
                    "p_limit": EXPORT_PAGE_LIMIT,
                    "p_byte_budget": PULL_BYTE_BUDGET,
                    "p_upto": upto,
                },
            ).execute()
            rows = resp.data or []
            kept = [r for r in rows if r["kept"]]
            for r in kept:
                path = None if r["deleted"] else f"items/{r['id']}.dxe"
                if path is not None:
                    archive.writestr(path, bytes(r["blob"]))
                entries.append({
                    "id": str(r["id"]),
                    "revision": r["revision"],
                    "seq": r["seq"],
                    "deleted": r["deleted"],
                    "size_bytes": r["size_bytes"],
                    "updated_at": _iso(r["updated_at"]),
                    "enc_version": r["enc_version"],
                    "dek_wrapped": r["dek_wrapped"],
                    "path": path,
                })
            if kept:
                since = kept[-1]["seq"]
            if len(kept) == len(rows):
                break
        manifest = {
            "format": "dropitx-vault-export",
            "version": 1,
            "vault": {
                "id": vault["id"],
                "name": _b64(vault.get("name_ciphertext")),
                "name_dek_wrapped": vault.get("name_dek_wrapped"),
                "cursor": upto,
            },
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "items": entries,
        }
        archive.writestr("manifest.json", json.dumps(manifest, separators=(",", ":")))
    out.seek(0)
    return out


def _iter_file(handle: tempfile.SpooledTemporaryFile, chunk: int = 1024 * 1024):
    try:
        while True:
            data = handle.read(chunk)
            if not data:
                break
            yield data
    finally:
        handle.close()


@router.get("/{vault_id}/export")
async def export_vault(
    vault_id: str,
    request: Request,
    identity: AccountIdentity = Depends(identity_reader),
):
    """A zip of the vault's ciphertext for client-side unpacking: `manifest.json`
    (id, revision, seq, deleted, size_bytes, updated_at, enc_version,
    dek_wrapped and `path` of every item, tombstones included; the vault's
    ciphertext name and its `cursor`) and `items/<id>.dxe` for each live item.
    Nothing is decrypted here."""
    rate = await asyncio.to_thread(check_bulk_download_rate_limit, get_client_ip(request))
    if not rate.success:
        raise rate_limit_exceeded(rate)

    vault = await _find_vault(identity.user_id, vault_id)
    try:
        handle = await asyncio.to_thread(
            _build_export, identity.user_id, vault, int(vault["change_seq"])
        )
    except Exception as exc:
        logger.error("vault export failed: %s", db_error(exc))
        raise HTTPException(status_code=500, detail="Vault export failed") from exc
    logger.info("vault exported user_id=%s vault=%s", identity.user_id, vault["id"])
    return StreamingResponse(
        _iter_file(handle),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="vault-{vault["id"]}.zip"',
            **_NO_STORE,
        },
    )
