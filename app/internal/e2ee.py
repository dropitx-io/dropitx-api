"""E2EE Stage 1 (DXE1): account keys and ciphertext-only encrypted items.

The server never decrypts. An account key is stored as two wrapped copies of
the master key plus public KDF parameters; an encrypted item is stored as an
opaque DXE1 container object with the data key wrapped for the owner. Every
content-bearing column of an encrypted row stays NULL — the schema's CHECK
constraints (infra/init/08_e2ee.sql) enforce that at the database.

Log rule (design §12): no handler here logs a body, a header value, a query
string or any request field other than slug, sizes, ids and status.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse

from app.dependencies import (
    ApiKeyAuth,
    User,
    ensure_scope,
    get_api_key,
    get_client_ip,
    get_optional_user,
)
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

account_router = APIRouter()

KDF_ID = "PBKDF2-SHA256"
MIN_ITERATIONS = 600_000
MAX_ITERATIONS = 10_000_000
SALT_LEN = 16  # bytes
WRAP_LEN = 60  # bytes: 12-byte IV + 32-byte key + 16-byte GCM tag

_B64URL_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


# ---------------------------------------------------------------------------
# Identity: a Firebase session or an API key
# ---------------------------------------------------------------------------

class AccountIdentity:
    """Who is calling an account-key or encrypted-item endpoint."""

    def __init__(self, user_id: str, key: ApiKeyAuth | None):
        self.user_id = user_id
        self.key = key


def _identity_dependency(scope: str):
    """JWT session first; an API key with `scope` otherwise; 401 with neither."""

    async def dependency(
        request: Request,
        user: User | None = Depends(get_optional_user),
    ) -> AccountIdentity:
        if user is not None:
            return AccountIdentity(user.id, None)
        auth = await get_api_key(request)
        ensure_scope(auth, scope)
        return AccountIdentity(auth.user_id, auth)

    return dependency


identity_reader = _identity_dependency("read")
identity_writer = _identity_dependency("write")


# ---------------------------------------------------------------------------
# Canonical base64url (DXE1 spec §3): no padding, fixed alphabet, no redundant
# trailing bits — re-encoding the decoded bytes must reproduce the input.
# ---------------------------------------------------------------------------

def _bad(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": code, "message": message})


def decode_b64url(value: Any, *, expected_len: int, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise _bad("invalid_base64url", f"{field} must be a base64url string")
    if "=" in value or any(ch not in _B64URL_ALPHABET for ch in value):
        raise _bad("invalid_base64url", f"{field} is not canonical base64url")
    try:
        raw = base64.b64decode(
            value.translate(str.maketrans("-_", "+/")) + "=" * (-len(value) % 4),
            validate=True,
        )
    except Exception:
        raise _bad("invalid_base64url", f"{field} is not valid base64url") from None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
        raise _bad("non_canonical_base64url", f"{field} has non-canonical trailing bits")
    if len(raw) != expected_len:
        raise _bad("invalid_length", f"{field} must decode to exactly {expected_len} bytes")
    return raw


# ---------------------------------------------------------------------------
# Account key (design §4, S5). GET: 404 or the stored record. PUT: strict
# validation; create 201; replace only as a compare-and-swap on updated_at
# (200) — without prev_updated_at, or with any other value, 409.
# ---------------------------------------------------------------------------

async def _fetch_account_key(client, user_id: str) -> dict | None:
    resp = await asyncio.to_thread(
        lambda: client.table("account_keys").select("*").eq("user_id", user_id).execute()
    )
    rows = resp.data or []
    return rows[0] if rows else None


def _account_key_payload(row: dict) -> dict:
    updated_at = row.get("updated_at")
    if isinstance(updated_at, datetime):
        updated_at = updated_at.isoformat()
    return {
        "v": 1,
        "kdf": {"id": row["kdf_id"], "iterations": row["kdf_iterations"]},
        "salt": row["salt"],
        "mk_wrapped_pass": row["mk_wrapped_pass"],
        "mk_wrapped_recovery": row["mk_wrapped_recovery"],
        "updated_at": updated_at,
    }


def _validate_account_key_body(body: Any) -> dict:
    """Every violation is a 400 with a stable code — never a 422 coercion."""
    if not isinstance(body, dict):
        raise _bad("invalid_body", "the body must be a JSON object")

    v = body.get("v")
    if isinstance(v, bool) or not isinstance(v, int) or v != 1:
        raise _bad("invalid_version", "v must be 1")

    kdf = body.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("id") != KDF_ID:
        raise _bad("invalid_kdf", f"kdf.id must be exactly {KDF_ID}")
    iterations = kdf.get("iterations")
    if (
        isinstance(iterations, bool)
        or not isinstance(iterations, int)
        or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS
    ):
        raise _bad(
            "invalid_iterations",
            f"kdf.iterations must be an integer from {MIN_ITERATIONS} to {MAX_ITERATIONS}",
        )

    return {
        "kdf_iterations": iterations,
        "mk_wrapped_pass": body.get("mk_wrapped_pass"),
        "mk_wrapped_recovery": body.get("mk_wrapped_recovery"),
    }


def _same_timestamp(value: Any, current: Any) -> bool:
    """prev_updated_at names the row's current updated_at (ISO strings compare
    as instants; anything unparseable can never match)."""
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if isinstance(current, str):
        try:
            current = datetime.fromisoformat(current.replace("Z", "+00:00"))
        except ValueError:
            return False
    return parsed == current


@account_router.get("/account/key", tags=["Account key"])
async def get_account_key(
    identity: AccountIdentity = Depends(identity_reader),
):
    row = await _fetch_account_key(get_admin_client(), identity.user_id)
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "account_key_missing"})
    return _account_key_payload(row)


@account_router.put("/account/key", tags=["Account key"])
async def put_account_key(
    request: Request,
    body: Any = Body(...),
    identity: AccountIdentity = Depends(identity_writer),
):
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    fields = _validate_account_key_body(body)
    client = get_admin_client()
    existing = await _fetch_account_key(client, identity.user_id)

    row_values = {
        "kdf_id": KDF_ID,
        "kdf_iterations": fields["kdf_iterations"],
        "salt": body.get("salt"),
        "mk_wrapped_pass": fields["mk_wrapped_pass"],
        "mk_wrapped_recovery": fields["mk_wrapped_recovery"],
    }

    if existing is None:
        # Create (S5: setup runs only on a 404). A concurrent create loses the
        # race and answers 409.
        try:
            created = await asyncio.to_thread(
                lambda: client.table("account_keys").insert(
                    {"user_id": identity.user_id, **row_values}
                ).execute()
            )
        except Exception:
            if await _fetch_account_key(client, identity.user_id) is not None:
                raise HTTPException(
                    status_code=409, detail={"code": "account_key_conflict"}
                ) from None
            raise
        logger.info("account key created user_id=%s", identity.user_id)
        return JSONResponse(status_code=201, content=_account_key_payload(created.data[0]))

    prev = body.get("prev_updated_at")
    if prev is None or not _same_timestamp(prev, existing.get("updated_at")):
        raise HTTPException(status_code=409, detail={"code": "account_key_conflict"})

    # Compare-and-swap on updated_at: the guard re-checks the value the caller
    # saw, so a concurrent replace answers 409 instead of overwriting blindly.
    swapped = await asyncio.to_thread(
        lambda: client.table("account_keys")
        .update(row_values)
        .eq("user_id", identity.user_id)
        .eq("updated_at", existing["updated_at"])
        .execute()
    )
    if not swapped.data:
        raise HTTPException(status_code=409, detail={"code": "account_key_conflict"})

    logger.info("account key replaced user_id=%s", identity.user_id)
    row = await _fetch_account_key(client, identity.user_id)
    if row is None:  # unreachable: the swap above just updated this row
        raise HTTPException(status_code=500, detail="Account key replaced but not found")
    return _account_key_payload(row)
