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
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO

from fastapi import APIRouter, Body, Depends, File, Form, Request, UploadFile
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
from app.internal.cancelled_upload import insert_with_cancel_rollback, upload_with_cancel_rollback
from app.internal.storage import ensure_storage_capacity
from app.internal.stored_file import file_size as handle_size
from app.internal.upload_body import (
    BodyRule,
    Room,
    UploadRoute,
    account_room,
    bounded_body,
    call_dependency,
    put_stored,
    stored_body,
)
from app.v1.document_helpers import content_gone_410, content_is_gone, guard_content_not_gone, share_gone_now
from core.nanoid import generate_delete_token, generate_slug
from core.rate_limit import check_upload_rate_limit, rate_limit_exceeded
from core.security import hash_password
from core.share_urls import share_page_url
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

account_router = APIRouter()

KDF_ID = "PBKDF2-SHA256"
MIN_ITERATIONS = 600_000
MAX_ITERATIONS = 10_000_000
SALT_LEN = 16  # bytes
WRAP_LEN = 60  # bytes: 12-byte IV + 32-byte key + 16-byte GCM tag
PUBLIC_KEY_LEN = 32  # bytes: the X25519 share public key (canonical base64url: 43 chars)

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


async def resolve_identity(request: Request, user: User | None, scope: str) -> AccountIdentity:
    """The caller of an account-key or encrypted-item endpoint, given the result
    of the optional session check: the session's user, else a personal API key
    that holds `scope`. A team key is refused: its `user_id` is the key creator's,
    so a holder could otherwise read the creator's salt and wraps, replace the
    creator's account key, or encrypt (and so wipe the history of) the creator's
    shares. 401 with neither."""
    if user is not None:
        return AccountIdentity(user.id, None)
    auth = await get_api_key(request)
    if auth.team_id is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "team_key_not_allowed",
                "message": "Team keys cannot use the account-key or encrypted-item endpoints; use a personal key or a session",
            },
        )
    ensure_scope(auth, scope)
    return AccountIdentity(auth.user_id, auth)


def _identity_dependency(scope: str):
    """JWT session first; a personal API key with `scope` otherwise; 401 with
    neither (see `resolve_identity`)."""

    async def dependency(
        request: Request,
        user: User | None = Depends(get_optional_user),
    ) -> AccountIdentity:
        return await resolve_identity(request, user, scope)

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
        "public_key": row.get("public_key"),
        "previous_public_key": row.get("previous_public_key"),
        "share_privkey_wrapped": row.get("share_privkey_wrapped"),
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

    # Every value below is validated before it is stored; the decoded sizes are
    # checked, the canonical strings themselves go into the row.
    decode_b64url(body.get("salt"), expected_len=SALT_LEN, field="salt")
    decode_b64url(body.get("mk_wrapped_pass"), expected_len=WRAP_LEN, field="mk_wrapped_pass")
    decode_b64url(body.get("mk_wrapped_recovery"), expected_len=WRAP_LEN, field="mk_wrapped_recovery")

    # Optional share key material (Stage 3). Absent or null keeps the stored
    # value: the server never clears a share key, and a client that round-trips
    # a record it read — public_key null on an account that never set one —
    # stays valid. previous_public_key is server-managed and never read from
    # the body.
    public_key = body.get("public_key")
    if public_key is not None:
        decode_b64url(public_key, expected_len=PUBLIC_KEY_LEN, field="public_key")
    share_privkey_wrapped = body.get("share_privkey_wrapped")
    if share_privkey_wrapped is not None:
        decode_b64url(share_privkey_wrapped, expected_len=WRAP_LEN, field="share_privkey_wrapped")

    return {
        "kdf_iterations": iterations,
        "salt": body.get("salt"),
        "mk_wrapped_pass": body.get("mk_wrapped_pass"),
        "mk_wrapped_recovery": body.get("mk_wrapped_recovery"),
        "public_key": public_key,
        "share_privkey_wrapped": share_privkey_wrapped,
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


_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


@account_router.get("/account/key", tags=["Account key"])
async def get_account_key(
    identity: AccountIdentity = Depends(identity_reader),
):
    row = await _fetch_account_key(get_admin_client(), identity.user_id)
    if row is None:
        raise HTTPException(status_code=404, detail={"code": "account_key_missing"})
    # The payload is the account's key material: no cache may ever hold it.
    return JSONResponse(content=_account_key_payload(row), headers=_NO_STORE_HEADERS)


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

    update_values = {
        "kdf_id": KDF_ID,
        "kdf_iterations": fields["kdf_iterations"],
        "salt": body.get("salt"),
        "mk_wrapped_pass": fields["mk_wrapped_pass"],
        "mk_wrapped_recovery": fields["mk_wrapped_recovery"],
    }

    if existing is None:
        # A replace that finds no row means the record the caller saw is gone;
        # it is refused, never created.
        if body.get("prev_updated_at") is not None:
            raise HTTPException(status_code=409, detail={"code": "account_key_conflict"})
        # Create (S5: setup runs only on a 404). A concurrent create loses the
        # race and answers 409.
        insert_row: dict = {"user_id": identity.user_id}
        insert_row.update(update_values)
        if fields["public_key"] is not None:
            insert_row["public_key"] = fields["public_key"]
        if fields["share_privkey_wrapped"] is not None:
            insert_row["share_privkey_wrapped"] = fields["share_privkey_wrapped"]
        try:
            created = await asyncio.to_thread(
                lambda: client.table("account_keys").insert(insert_row).execute()
            )
        except Exception:
            if await _fetch_account_key(client, identity.user_id) is not None:
                raise HTTPException(
                    status_code=409, detail={"code": "account_key_conflict"}
                ) from None
            raise
        logger.info("account key created user_id=%s", identity.user_id)
        return JSONResponse(
            status_code=201,
            content=_account_key_payload(created.data[0]),
            headers=_NO_STORE_HEADERS,
        )

    prev = body.get("prev_updated_at")
    if prev is None or not _same_timestamp(prev, existing.get("updated_at")):
        raise HTTPException(status_code=409, detail={"code": "account_key_conflict"})

    # A changed public key is a rotation: the old value is kept one version in
    # previous_public_key, so a peer can tell that a key it cached was rotated.
    # The same value again is not a rotation, and an absent value keeps the
    # stored key (an old client's rewrap changes nothing). The share private
    # key wrap is bound to the master key, which never changes, so an absent
    # value keeps it too.
    new_public_key = fields["public_key"]
    if new_public_key is not None and new_public_key != existing.get("public_key"):
        update_values["public_key"] = new_public_key
        update_values["previous_public_key"] = existing.get("public_key")
    if fields["share_privkey_wrapped"] is not None:
        update_values["share_privkey_wrapped"] = fields["share_privkey_wrapped"]

    # Compare-and-swap on updated_at: the guard re-checks the value the caller
    # saw, so a concurrent replace answers 409 instead of overwriting blindly.
    # A failed write's database error carries both wraps in its message: it is
    # logged as class name and SQLSTATE only, and answers the JSON 500 the
    # sibling writers answer.
    try:
        swapped = await asyncio.to_thread(
            lambda: client.table("account_keys")
            .update(update_values)
            .eq("user_id", identity.user_id)
            .eq("updated_at", existing["updated_at"])
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Account key update failed for user_id=%s: %s",
            identity.user_id, db_error(exc),
        )
        raise HTTPException(status_code=500, detail="Failed to update account key") from exc
    if not swapped.data:
        raise HTTPException(status_code=409, detail={"code": "account_key_conflict"})

    logger.info("account key replaced user_id=%s", identity.user_id)
    row = await _fetch_account_key(client, identity.user_id)
    if row is None:  # unreachable: the swap above just updated this row
        raise HTTPException(status_code=500, detail="Account key replaced but not found")
    return JSONResponse(content=_account_key_payload(row), headers=_NO_STORE_HEADERS)


# ---------------------------------------------------------------------------
# Encrypted items (DXE1 containers). The object is the container exactly:
# shares/<slug>/<token>.dxe in the html-files bucket — a fresh key per write,
# so nobody ever overwrites a live container. application/octet-stream. The
# server checks the DXE1 magic and the size cap and nothing else — it never
# decrypts, extracts text, detects a language or makes a thumbnail.
# ---------------------------------------------------------------------------

items_router = APIRouter(route_class=UploadRoute)

DXE1_MAGIC = b"DXE1"
# 16-byte header + 52,428,800 plaintext + 32 x 51,200 chunks (1 KiB minimum).
MAX_CONTAINER_BYTES = 54_067_216

_EXPIRATION_OPTIONS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800, "30d": 2592000}
_DEFAULT_EXPIRATION_SECS = 2592000


def apply_encrypted_row_fields(
    row: dict,
    slug: str,
    *,
    dek_wrapped_owner: str,
    file_size: int,
    storage_path: str,
) -> dict:
    """The one row shape of an encrypted share — every writer of an encrypted
    row goes through here, and the CHECK constraints back it up. `storage_path`
    is the fresh key this writer uploaded (or is about to upload) the container
    to: one key per write, so the wrapped key in the row and the object behind
    it always come from the same write. The content and identity columns go
    NULL and the user's `tags` (user text) is emptied: nothing a plain share
    carried survives encryption except its slug."""
    row.update({
        "encrypted": True,
        "enc_version": 1,
        "dek_wrapped_owner": dek_wrapped_owner,
        # Readers and deleters pick the bucket from `source`; the container lives
        # in html-files, so every encrypted row must resolve there — an api
        # document's plain object sits in the shares bucket and would otherwise
        # survive the transition (security review B1).
        "source": "editor",
        "title": None,
        "content": None,
        "content_html": None,
        "content_text": None,
        "language": None,
        "encryption_iv": None,
        "encryption_salt": None,
        "file_name": None,
        "file_path": None,
        "file_type": None,
        "mime_type": "application/octet-stream",
        "filename": f"{slug}.dxe",
        "tags": [],
        "storage_path": storage_path,
        "file_size": file_size,
    })
    return row


def _new_container_path(slug: str) -> str:
    """A fresh object key per write: shares/<slug>/<token>.dxe with a random
    token. Never a counter (two racing writers would pick the same number)
    and never anything derived from the content."""
    return f"shares/{slug}/{secrets.token_hex(16)}.dxe"


_CUSTOM_SLUG_RE = re.compile(r"^[a-z0-9-]+$")


def _validate_custom_slug(custom_slug: str | None) -> str | None:
    """A slug is a URL path segment: lowercase letters, digits and hyphens only,
    with at least one letter or digit (a lone '-' is not a name)."""
    if custom_slug is None:
        return None
    if (
        not custom_slug
        or len(custom_slug) > 100
        or not _CUSTOM_SLUG_RE.fullmatch(custom_slug)
        or not re.search(r"[a-z0-9]", custom_slug)
    ):
        raise _bad(
            "invalid_slug",
            "custom_slug must be 1-100 characters of a-z, 0-9 and '-', with at least one letter or digit",
        )
    return custom_slug


def _validate_password(password: str | None) -> str | None:
    """bcrypt refuses passwords longer than 72 bytes; refuse here with a stable
    400, before anything is stored, instead of a 500 after the upload."""
    if password is None:
        return None
    if not password or len(password.encode("utf-8")) > 72:
        raise _bad("invalid_password", "password must be 1 to 72 UTF-8 bytes")
    return password


def _container_too_large(max_bytes: int = MAX_CONTAINER_BYTES) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail={"code": "container_too_large", "max_bytes": max_bytes},
    )


async def _read_container(file) -> int:
    """The container's size. It stays in its temporary file: only the magic is
    read here."""
    size = handle_size(file.file)
    if size > MAX_CONTAINER_BYTES:
        raise _container_too_large(MAX_CONTAINER_BYTES)
    head = await file.read(len(DXE1_MAGIC))
    await file.seek(0)
    if head != DXE1_MAGIC:
        raise _bad("bad_container", "the file must be a DXE1 container")
    return size


async def _new_container_room(request: Request) -> Room | None:
    """A signed-in account's room. An API key's is checked by the handler."""
    user = await call_dependency(request, get_optional_user)
    return None if user is None else await account_room(user.id)


def _validate_dek_wrapped_owner(value: Any) -> str:
    decode_b64url(value, expected_len=WRAP_LEN, field="dek_wrapped_owner")
    return value


def _resolve_expires_at(expires_in: str | None) -> str:
    secs = _DEFAULT_EXPIRATION_SECS
    if expires_in is not None:
        ei = expires_in.strip()
        secs = _EXPIRATION_OPTIONS.get(ei)
        if secs is None:
            try:
                secs = int(ei)
            except ValueError:
                secs = _DEFAULT_EXPIRATION_SECS
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()


async def _upload_container(path: str, container: bytes | BinaryIO) -> None:
    # `path` is this request's fresh key (see _new_container_path), so the
    # upsert option below never matters: the key is never written twice.
    await asyncio.to_thread(_upload_container_sync, path, container)


def _upload_container_sync(path: str, container: bytes | BinaryIO) -> None:
    put_stored(
        get_admin_client().storage.from_("html-files"),
        path,
        container,
        {"content-type": "application/octet-stream", "upsert": "true"},
    )


async def _fetch_share_row(slug: str) -> dict | None:
    resp = await asyncio.to_thread(
        lambda: get_admin_client().table("shares").select("*").eq("slug", slug).execute()
    )
    rows = resp.data or []
    return rows[0] if rows else None


async def _resolve_custom_slug(custom_slug: str) -> str:
    from app.internal.publish import _resolve_custom_slug
    return await _resolve_custom_slug(custom_slug)


@items_router.post("/encrypted", tags=["Encrypted shares"])
@bounded_body(
    BodyRule(
        max_bytes=lambda: MAX_CONTAINER_BYTES,
        too_large=_container_too_large,
        room=_new_container_room,
    )
)
async def create_encrypted_share(
    request: Request,
    file: UploadFile = File(...),
    dek_wrapped_owner: str = Form(...),
    is_private: bool = Form(False),
    expires_in: str | None = Form(None),
    burn_after_reading: bool = Form(False),
    one_time_download: bool = Form(False),
    password: str | None = Form(None),
    max_downloads: int | None = Form(None),
    custom_slug: str | None = Form(None),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Store a DXE1 container as a new encrypted share (ciphertext only)."""
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Validate everything before anything is stored.
    password = _validate_password(password)
    _validate_custom_slug(custom_slug)
    size = await _read_container(file)
    dek = _validate_dek_wrapped_owner(dek_wrapped_owner)

    # Storage capacity (PR 3), before anything is stored.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(get_admin_client(), identity.user_id, size)

    if custom_slug:
        slug = await _resolve_custom_slug(custom_slug)
    else:
        slug = generate_slug()

    client = get_admin_client()

    # The container's key is a fresh one, decided before the claim row: the
    # row names the key this request will upload to, so the wrapped key in
    # the row and the object behind it always come from the same write.
    container_path = _new_container_path(slug)

    row: dict = {
        "slug": slug,
        "user_id": identity.user_id,
        "source": "editor",
        "is_private": is_private,
        "delete_token": generate_delete_token(),
        "burn_after_reading": burn_after_reading,
        "one_time_download": one_time_download,
        "expires_at": _resolve_expires_at(expires_in),
    }
    apply_encrypted_row_fields(
        row, slug, dek_wrapped_owner=dek, file_size=size,
        storage_path=container_path,
    )
    if max_downloads is not None:
        row["max_downloads"] = max_downloads
    if password:
        row["password_hash"] = hash_password(password)

    # The row goes first: its unique slug is the atomic claim on the name, so a
    # lost race can never overwrite another share's object (the upload would
    # have — upsert before insert was the review's N5). If the insert fails,
    # nothing was uploaded and there is nothing to clean up.
    try:
        created = await insert_with_cancel_rollback(
            lambda: client.table("shares").insert(row).execute(),
            row=row,
        )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":  # unique_violation: slug taken
            logger.info("Encrypted publish refused, slug already taken: slug=%s", slug)
            raise HTTPException(status_code=409, detail="Slug already taken") from exc
        logger.error("DB insert failed for slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to save share") from exc

    try:
        body = stored_body(file.file, size)  # its own reader: the thread may outlive `file`
        await upload_with_cancel_rollback(
            lambda: _upload_container_sync(container_path, body),
            bucket="html-files",
            key=container_path,
            row_id=(created.data or [{}])[0].get("id", ""),
            slug=slug,
        )
    except Exception as exc:
        logger.error("Storage upload failed for slug=%s: %s", slug, exc)
        # The claim row exists but has no container: remove the row, and best
        # effort whatever a partial upload left at this request's fresh key —
        # a key no other writer ever uses.
        claim_id = (created.data or [{}])[0].get("id")
        if claim_id:
            try:
                await asyncio.to_thread(
                    lambda: client.table("shares").delete().eq("id", claim_id).execute()
                )
            except Exception:
                logger.warning("Failed to remove the claim row of slug=%s", slug, exc_info=True)
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([container_path])
            )
        except Exception:
            logger.warning("Failed to remove the unfinished container of slug=%s", slug, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload content") from exc

    logger.info("encrypted share created slug=%s size=%d", slug, size)
    return {
        "slug": slug,
        "url": share_page_url(slug),
        "filename": row["filename"],
        "title": None,
        "custom_slug": custom_slug,
        "encrypted": True,
        "enc_version": 1,
        "encryption_iv": None,
        "encryption_salt": None,
        "burn_after_reading": burn_after_reading,
        "one_time_download": one_time_download,
        "expires_at": row["expires_at"],
        "password_protected": bool(password),
        "language": None,
    }


@items_router.put("/encrypted/{slug}", tags=["Encrypted shares"])
# No early quota check: a write can replace bytes already counted.
@bounded_body(BodyRule(max_bytes=lambda: MAX_CONTAINER_BYTES, too_large=_container_too_large))
async def update_encrypted_share(
    slug: str,
    request: Request,
    file: UploadFile = File(...),
    dek_wrapped_owner: str = Form(...),
    is_private: bool | None = Form(None),
    expires_in: str | None = Form(None),
    max_downloads: int | None = Form(None),
    identity: AccountIdentity = Depends(identity_writer),
):
    """Replace a share's container with a new DXE1 one. Owner only.

    Encrypted → encrypted: the previous container becomes a version with its
    own wrapped data key. Plain → encrypted (S2): the same operation removes
    the earlier plain objects and history first, in the order and with the
    failure behaviour `_transition_plain_to_encrypted` documents.

    A share with member files in `share_files` is refused with 409
    `multipart_share_unsupported` before anything is read, uploaded or
    removed: Stage 1 encrypts single-container shares only.
    """
    ip = get_client_ip(request)
    rate = await asyncio.to_thread(check_upload_rate_limit, ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    existing = await _fetch_share_row(slug)
    if existing is None:
        raise HTTPException(status_code=404, detail="Share not found")
    if existing.get("user_id") != identity.user_id:
        raise HTTPException(status_code=403, detail="Not authorized to update this share")
    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): a write would be stored
    # uncounted. Refused before the body is read, after the owner check.
    if content_is_gone(existing):
        raise HTTPException(status_code=410, detail="This share's content is gone")

    member_files = await asyncio.to_thread(
        lambda: get_admin_client()
        .table("share_files")
        .select("id")
        .eq("share_id", existing["id"])
        .limit(1)
        .execute()
    )
    if member_files.data:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "multipart_share_unsupported",
                "message": "A share with multiple files cannot be encrypted in Stage 1",
            },
        )

    size = await _read_container(file)
    dek = _validate_dek_wrapped_owner(dek_wrapped_owner)
    client = get_admin_client()

    # Storage capacity (PR 3), before anything is stored. Encrypted →
    # encrypted keeps the previous container counted (it becomes a version);
    # the plain → encrypted transition retires the plain object, so its bytes
    # are replaced (the purged plain versions and revisions are ignored: the
    # safe side).
    from app.internal.storage import ensure_storage_capacity
    replaced_bytes = (
        0 if existing.get("enc_version") is not None
        else (existing.get("file_size") or 0)
    )
    await ensure_storage_capacity(
        client, identity.user_id, size, replaced_bytes=replaced_bytes,
    )

    if existing.get("enc_version") is not None:
        # Encrypted → encrypted: snapshot the previous container as a version.
        from app.public.versions import (
            _discard_saved_version,
            _remove_upload_if_unreferenced,
            _share_state_conflict,
            save_version,
        )
        saved_version_row = await save_version(
            slug=slug,
            content_text=None,
            storage_path=existing.get("storage_path"),
            enc_version=existing.get("enc_version"),
            dek_wrapped_owner=existing.get("dek_wrapped_owner"),
            file_size=existing.get("file_size"),
        )
        container_path = _new_container_path(slug)
        update: dict = {}
        apply_encrypted_row_fields(
            update, slug, dek_wrapped_owner=dek, file_size=size,
            storage_path=container_path,
        )
        if is_private is not None:
            update["is_private"] = is_private
        if max_downloads is not None:
            update["max_downloads"] = max_downloads
        if expires_in is not None:
            update["expires_at"] = _resolve_expires_at(expires_in)
        await _upload_container(container_path, stored_body(file.file, size))
        # The write matches only while enc_version and storage_path are what
        # `existing` held when read, as in restore_version: a turn-off that
        # lands between this read and this write must not be undone — it
        # would leave an encrypted row with no live container behind it.
        # A second encrypted writer loses for the same reason: this request
        # uploaded to its own fresh key, and the row's storage_path has moved
        # to the other request's, so the update matches nothing. Nobody ever
        # overwrites a live container, and the wrap never sits over a
        # container it does not open. The write also requires the row not
        # gone: a retire that ran while this request was saving must win
        # (security review finding 2).
        expected_enc = existing.get("enc_version")
        expected_path = existing.get("storage_path")
        cond = client.table("shares").update(update).eq("slug", slug)
        if expected_enc is None:
            cond = cond.is_("enc_version", "null")
        else:
            cond = cond.eq("enc_version", expected_enc)
        if expected_path is None:
            cond = cond.is_("storage_path", "null")
        else:
            cond = cond.eq("storage_path", expected_path)
        cond = guard_content_not_gone(cond)
        try:
            updated = await asyncio.to_thread(cond.execute)
        except Exception as exc:
            # A database error here must not leave this request's container
            # in storage under the row's old wrap: the row still names its
            # old key, so take the container back down unless the row names
            # it, keep the snapshot row (the owner can restore it), and
            # answer the JSON 500 the other two writers answer.
            logger.error("DB update failed for slug=%s: %s", slug, db_error(exc))
            await _remove_upload_if_unreferenced(client, slug, container_path)
            raise HTTPException(status_code=500, detail="Failed to update share") from exc
        if not (updated.data or []):
            # Lost the race: take this request's snapshot row and its
            # uploaded container back down. A gone row must hold nothing and
            # answers 410; anything else asks the client to reload.
            gone = await share_gone_now(client, slug)
            await _discard_saved_version(client, saved_version_row)
            await _remove_upload_if_unreferenced(
                client, slug, container_path
            )
            if gone:
                raise content_gone_410()
            raise _share_state_conflict()
        # Won: the superseded key the row pointed at goes, in its own try —
        # its content survives in the version snapshot saved above.
        if expected_path and expected_path != container_path:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove([expected_path])
                )
            except Exception:
                logger.warning(
                    "Failed to remove the superseded container %s of slug=%s",
                    expected_path, slug, exc_info=True,
                )
        logger.info("encrypted share updated slug=%s size=%d", slug, size)
        return _encrypted_update_response(slug, update)

    # Plain → encrypted (S2, design §12): retire every plain copy first.
    applied = await _transition_plain_to_encrypted(
        client, existing, stored_body(file.file, size), size, dek,
        is_private, max_downloads,
        _resolve_expires_at(expires_in) if expires_in is not None else None,
    )
    logger.info("share encrypted (plain copy retired) slug=%s size=%d", slug, size)
    return _encrypted_update_response(slug, applied)


def _encrypted_update_response(slug: str, update: dict) -> dict:
    return {
        "slug": slug,
        "url": share_page_url(slug),
        "filename": update["filename"],
        "title": None,
        "custom_slug": None,
        "encrypted": True,
        "enc_version": 1,
        "encryption_iv": None,
        "encryption_salt": None,
        "burn_after_reading": None,
        "one_time_download": None,
        "expires_at": update.get("expires_at"),
        "password_protected": None,
        "language": None,
    }


async def _transition_plain_to_encrypted(
    client,
    existing: dict,
    container: bytes | BinaryIO,
    size: int,
    dek_wrapped_owner: str,
    is_private: bool | None,
    max_downloads: int | None,
    expires_at: str | None,
) -> dict:
    """S2: encrypting a plain share removes its plain past in a fixed order.

    The data layer has no multi-statement transaction, so the steps are
    ordered so that every partial state is still a plain share and a retry
    completes the work:

    1. the new container lands in the bucket (its own key);
    2. every plain object is removed strictly — from the bucket the plain row's
       readers used (`bucket_for(existing)`: html-files for upload/editor, the
       shares bucket for api documents) and, because version snapshots always
       land in html-files, from that bucket too; a missing key is a no-op. A
       failure here answers 500 with the share row untouched and the
       just-uploaded container dropped, so the share is exactly as it was;
    3. the version rows go, then the revision rows, and only then the share
       row: the last write is what turns the share encrypted (and points its
       readers at html-files via `source`);
    4. the plain past is swept by `_purge_plain_history` in three independent
       blocks: the share's revision rows, any plain version row a racing
       writer left (deleted with its snapshot object), the plain keys a
       racing publish may have re-created between steps 2 and 3, and every
       orphan plain snapshot under versions/{slug}/. Best effort — the row
       never points at those keys again, and a failure in one block never
       skips the next.

    Between 2 and 3 the row still says plain (with its objects already gone) —
    a state only an interrupted run leaves behind, and a retry re-runs the
    whole sequence and completes it. A failed sweep leaves the row exactly as
    it was too, but when the sweep removed a share's plain keys from one
    bucket and failed on the other, that first bucket's copies are already
    gone until the retry's sweep runs there as well.

    The page's uploaded images: collected before step 2, while the plain page
    can still be read (strict — an unexpected read failure fails the request
    before anything is removed) and retired right after step 2, whatever its
    outcome — after a failed step 2 as well, so the retry of a failed step 3
    leaves no image behind. A second collect runs after the version and
    revision deletes of step 3, before the row write, from the row's text
    columns as they are then and from every plain key of `plain_paths` (a
    plain publish racing the transition re-creates the page's object with a
    new image); its keys are retired on the won path, after the purge. A plain
    publish landing between that second collect and the row write can still
    leave its images: they are collected by no step of this request, and only
    the next writer of the row sees them.
    """
    slug = existing["slug"]
    container_path = _new_container_path(slug)
    update: dict = {}
    apply_encrypted_row_fields(update, slug, dek_wrapped_owner=dek_wrapped_owner,
                               file_size=size, storage_path=container_path)
    if is_private is not None:
        update["is_private"] = is_private
    if max_downloads is not None:
        update["max_downloads"] = max_downloads
    if expires_at is not None:
        update["expires_at"] = expires_at

    await _upload_container(container_path, container)
    plain_paths: list[str] = []
    if existing.get("storage_path"):
        plain_paths.append(existing["storage_path"])
    versions = await asyncio.to_thread(
        lambda: client.table("share_versions")
        .select("storage_path")
        .eq("share_slug", slug)
        .execute()
    )
    for v in versions.data or []:
        if v.get("storage_path"):
            plain_paths.append(v["storage_path"])
    from core.thumbnail import thumbnail_key
    removal = list(dict.fromkeys(plain_paths + [thumbnail_key(p) for p in plain_paths]))

    from app.v1.document_helpers import bucket_for
    plain_bucket = bucket_for(existing)
    sweep_buckets = list(dict.fromkeys([plain_bucket, "html-files"]))

    # The page's uploaded images are collected while the plain object can
    # still be read — step 2 below removes it. The collect is strict: an
    # unexpected failure of that read fails the request here, before anything
    # is removed (the just-uploaded container is dropped, the row and every
    # plain object stay exactly as they were).
    from app.internal.page_images import collect_page_images, retire_page_images
    try:
        page_image_keys = await collect_page_images(client, existing, strict=True)
    except Exception as read_exc:
        logger.warning(
            "Failed to read the page of slug=%s before encrypting it; "
            "nothing has been removed", slug, exc_info=True,
        )
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([container_path])
            )
        except Exception:
            logger.warning("Failed to cleanup new container of slug=%s", slug, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to read the page before encrypting it; retry the request",
        ) from read_exc

    try:
        if removal:
            for bucket in sweep_buckets:
                await asyncio.to_thread(
                    lambda b=bucket: client.storage.from_(b).remove(removal)
                )
    except Exception as exc:
        logger.error("Failed to retire plain objects of slug=%s: %s", slug, exc)
        # The plain page can no longer be read after the removals that did
        # land, so its images go on this path too: a retry of this request
        # would find nothing to collect and could leave them behind for good.
        await retire_page_images(client, existing, page_image_keys)
        # Leave the share exactly as it was: drop the container we just uploaded.
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([container_path])
            )
        except Exception:
            logger.warning("Failed to cleanup new container of slug=%s", slug, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retire plain content") from exc

    # Step 2 is done either way: the page can no longer be read, so its
    # images go now, before the row write. A failed step 3 leaves a plain row
    # whose retry collects nothing (the image_uploads rows are gone) — these
    # keys are what stands between a failed attempt and a permanent image.
    await retire_page_images(client, existing, page_image_keys)

    share_id = existing["id"]
    try:
        await asyncio.to_thread(
            lambda: client.table("share_versions").delete().eq("share_slug", slug).execute()
        )
        await asyncio.to_thread(
            lambda: client.table("share_revisions").delete().eq("share_id", share_id).execute()
        )
    except Exception as exc:
        logger.error("Failed to switch share slug=%s to encrypted: %s", slug, db_error(exc))
        # The row stays plain; a retry re-runs the whole sequence and completes it.
        raise HTTPException(
            status_code=500,
            detail="Failed to switch the share to encrypted; retry the request",
        ) from exc

    # A plain publish racing this transition re-creates the page's object and
    # updates the row's text columns; both are read again here — after the
    # version and revision deletes, before the row write — so the re-created
    # references are collected too. The collect is strict like the first one:
    # an unexpected failure answers the same retryable 500 (the container is
    # dropped; the version and revision rows are already deleted and the
    # retry re-runs the whole sequence). The keys this second collect finds
    # are retired on the won path, after the purge below. A plain publish
    # landing between this collect and the row write can still leave its
    # images (see the docstring).
    try:
        fresh_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select(
                "id, user_id, slug, source, storage_path, content, "
                "content_html, content_text"
            )
            .eq("id", share_id)
            .execute()
        )
        fresh_row = (fresh_resp.data or [existing])[0]
        page_image_keys_after = await collect_page_images(
            client, fresh_row, strict=True, extra_paths=tuple(plain_paths),
        )
    except HTTPException:
        raise
    except Exception as read_exc:
        logger.warning(
            "Failed to re-read the page of slug=%s before its row write; the "
            "plain objects are already removed and the first collect's images "
            "retired, the container just uploaded is dropped", slug, exc_info=True,
        )
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([container_path])
            )
        except Exception:
            logger.warning("Failed to cleanup new container of slug=%s", slug, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to read the page before encrypting it; retry the request",
        ) from read_exc

    try:
        # The last write is what turns the share encrypted (and points its
        # readers at html-files via `source`) — and like every other writer,
        # it is conditional on the plain state this request read: a competing
        # owner write that landed first (a restore of an encrypted version,
        # say) has already made the row encrypted and moved storage_path to
        # its own fresh key, so this update matches nothing and this
        # request's just-uploaded container comes back down instead of
        # orphaning beside the winner's page. It also requires the row not
        # gone: a retire that ran while this request was saving must win
        # (security review finding 2).
        cond = client.table("shares").update(update).eq("id", share_id)
        if existing.get("enc_version") is None:
            cond = cond.is_("enc_version", "null")
        else:
            cond = cond.eq("enc_version", existing.get("enc_version"))
        if existing.get("storage_path") is None:
            cond = cond.is_("storage_path", "null")
        else:
            cond = cond.eq("storage_path", existing.get("storage_path"))
        cond = guard_content_not_gone(cond)
        switched = await asyncio.to_thread(cond.execute)
    except Exception as exc:
        logger.error("Failed to switch share slug=%s to encrypted: %s", slug, db_error(exc))
        # The row stays plain; a retry re-runs the whole sequence and completes it.
        raise HTTPException(
            status_code=500,
            detail="Failed to switch the share to encrypted; retry the request",
        ) from exc
    if not (switched.data or []):
        # Lost the race: the share is already encrypted under another write's
        # fresh key, and the plain past this request removed is gone either
        # way. The container uploaded in step 1 names no row now, so it goes,
        # and the client reloads — unless the row is a tombstone now, which
        # answers 410 instead (security review finding 2).
        from app.public.versions import _share_state_conflict
        gone = await share_gone_now(client, slug)
        try:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove([container_path])
            )
        except Exception:
            logger.warning(
                "Failed to remove the raced container of slug=%s", slug, exc_info=True
            )
        if gone:
            raise content_gone_410()
        raise _share_state_conflict()

    # Steps 4 and 5, in the one purge helper the restore of an encrypted
    # version shares: a plain publish that raced the transition can have
    # re-created an object after step 2, and a plain writer or a v1 PATCH
    # that raced inside step 3 can have left a plain version row with its
    # snapshot object, an orphan snapshot object and a v1 revision row —
    # none of which is legitimate on an encrypted share. Best effort: a
    # failure logs a warning and never fails the request.
    await _purge_plain_history(
        client, slug, share_id, plain_paths, plain_bucket,
    )
    await retire_page_images(client, fresh_row, page_image_keys_after)
    return update


async def _purge_plain_history(
    client,
    slug: str,
    share_id: str,
    plain_paths: list[str],
    plain_bucket: str,
) -> None:
    """Remove the plain past of a share whose row is now encrypted.

    The one helper for both writers that leave a row encrypted — the
    plain-to-encrypted transition (after its row update) and the restore of
    an encrypted version onto a plain row — so the two cannot drift. Best
    effort like the transition's old step 5: every block has its own try, a
    failure logs a warning and never fails the request.

    A. the share's revision rows — the plaintext left at rest in the
       database;
    B. the plain version rows (`enc_version` NULL) deleted by id, then the
       objects of those rows, the superseded live plain keys in
       `plain_paths` and the thumbnail of every one of those paths, from
       html-files and from the bucket the plain row's readers used
       (`plain_bucket`); a missing key is a no-op;
    C. the orphan sweep: every key under versions/{slug}/ that is not a .dxe
       container snapshot. The listing runs after the deletes, so objects a
       racing plain writer created in between are included.
    """
    # A. Revision rows first: they are the plaintext in the database.
    try:
        await asyncio.to_thread(
            lambda: client.table("share_revisions")
            .delete()
            .eq("share_id", share_id)
            .execute()
        )
    except Exception:
        logger.warning(
            "Plain-history purge: revision rows of slug=%s failed", slug, exc_info=True
        )

    # B. Plain version rows, then their snapshot objects — the database
    # deletes first, so a failed object removal never leaves the row beside
    # its text.
    try:
        plain_versions = await asyncio.to_thread(
            lambda: client.table("share_versions")
            .select("id, storage_path")
            .eq("share_slug", slug)
            .is_("enc_version", "null")
            .execute()
        )
        rows = plain_versions.data or []
        if rows:
            await asyncio.to_thread(
                lambda ids=[r["id"] for r in rows]: client.table("share_versions")
                .delete()
                .in_("id", ids)
                .execute()
            )
        from core.thumbnail import thumbnail_key
        snapshot_paths = [r["storage_path"] for r in rows if r.get("storage_path")]
        every_path = plain_paths + snapshot_paths
        removal = list(dict.fromkeys(
            every_path + [thumbnail_key(p) for p in every_path]
        ))
        if removal:
            for bucket in dict.fromkeys(["html-files", plain_bucket]):
                await asyncio.to_thread(
                    lambda b=bucket: client.storage.from_(b).remove(removal)
                )
    except Exception:
        logger.warning(
            "Plain-history purge: plain version rows or objects of slug=%s failed",
            slug, exc_info=True,
        )

    # C. Orphan plain snapshots under versions/{slug}/: everything that is
    # not a .dxe container snapshot.
    try:
        snapshot_keys = await asyncio.to_thread(
            lambda: client.storage.from_("html-files").list(prefix=f"versions/{slug}/")
        )
        plain_snapshots = [k for k in snapshot_keys if not k.endswith(".dxe")]
        if plain_snapshots:
            await asyncio.to_thread(
                lambda: client.storage.from_("html-files").remove(plain_snapshots)
            )
    except Exception:
        logger.warning(
            "Plain-history purge: orphan sweep of slug=%s failed", slug, exc_info=True
        )
