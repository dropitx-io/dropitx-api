"""E2E Encryption endpoints for shares.

Provides:
- POST /shares/{slug}/encrypt — encrypt an existing share with a password
- POST /shares/{slug}/reencrypt — re-encrypt with a new password (double protection)
- GET  /shares/{slug}/encryption-info — get encryption metadata for a share
- POST /encryption/generate-key — generate a new encryption key bundle (for client-side use)
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.dependencies import User, get_client_ip, get_current_user, get_optional_user
from app.internal.content_swap import (
    finishes_once_started,
    new_content_key,
    remove_object,
    write_then_switch,
)
from app.internal.plain_leftovers import forget, record_plain_past
from app.public._share_auth import authorize_owner, require_share_visible
from app.v1.document_helpers import (
    content_gone_410,
    content_is_gone,
    content_moved,
    guard_content_not_gone,
    share_gone_now,
)
from core.encryption import (
    _b64decode,
    _b64encode,
    build_share_url_with_key,
    decrypt_with_password,
    derive_key_from_password,
    encrypt_data,
    encrypt_with_password,
    generate_encryption_key,
    generate_iv,
    generate_salt,
)
from core.rate_limit import (
    check_password_rate_limit,
    check_public_read_rate_limit,
    rate_limit_exceeded,
)
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class EncryptShareRequest(BaseModel):
    """Encrypt an existing (unencrypted) share with a password."""
    password: str = Field(min_length=1, max_length=128, description="Password to encrypt with")
    delete_token: str | None = None


class ReencryptShareRequest(BaseModel):
    """Re-encrypt an encrypted share with a new password (double protection)."""
    old_password: str = Field(min_length=1, max_length=128, description="Current password")
    new_password: str = Field(min_length=1, max_length=128, description="New password")
    delete_token: str | None = None


class EncryptionInfoResponse(BaseModel):
    """Encryption metadata for a share."""
    encrypted: bool
    encryption_iv: str | None = None
    encryption_salt: str | None = None
    has_password: bool = False


class KeyBundleResponse(BaseModel):
    """Generated encryption key bundle for client-side use."""
    key: str = Field(description="Base64url-encoded 256-bit AES key")
    iv: str = Field(description="Base64url-encoded 96-bit IV")
    salt: str = Field(description="Base64url-encoded 128-bit salt")


class EncryptResponse(BaseModel):
    """Response after encrypting a share."""
    slug: str
    encrypted: bool = True
    encryption_iv: str
    encryption_salt: str
    share_url: str = Field(description="Share URL with encryption key in fragment")
    detail: str = "Share encrypted successfully"
    cleanup_pending: bool = Field(
        default=False,
        description="True when a readable older copy may still be stored for a short time; the server removes it by itself",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _fetch_share_for_encrypt(slug: str) -> dict:
    """Fetch a share row by slug. Raises 404 if not found."""
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("shares")
        .select("*")
        .eq("slug", slug)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Share not found")
    # Legacy server-side password encryption never touches a DXE1 row (design §4):
    # the two schemes must not be mixed on one share.
    if rows[0].get("enc_version") is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "encrypted_share_conflict",
                "message": "Encrypted (DXE1) shares do not support the legacy server-side password endpoints",
            },
        )
    return rows[0]


# ---------------------------------------------------------------------------
# POST /encryption/generate-key — generate key bundle for client
# ---------------------------------------------------------------------------

@router.post(
    "/encryption/generate-key",
    tags=["Encryption"],
    summary="Generate encryption key bundle",
)
async def generate_key_endpoint():
    """Generate a random AES-256-GCM key + IV + salt for client-side encryption.

    The key is returned once — the client uses it to encrypt data before upload.
    Only IV and salt are stored on the server; the key stays in the URL fragment.
    """
    bundle = generate_encryption_key()
    return KeyBundleResponse(key=bundle.key, iv=bundle.iv, salt=bundle.salt)


# ---------------------------------------------------------------------------
# GET /shares/{slug}/encryption-info
# ---------------------------------------------------------------------------

@router.get(
    "/shares/{slug}/encryption-info",
    tags=["Encryption"],
    summary="Get share encryption info",
)
async def get_encryption_info(
    slug: str,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """Return encryption metadata for a share (IV, salt, password status).

    Does NOT return any keys — zero-knowledge model. A private share is 404 for
    everyone but its owner.
    """
    ip = get_client_ip(request)
    rate = check_public_read_rate_limit(ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    row = await _fetch_share_for_encrypt(slug)
    require_share_visible(row, user)
    return EncryptionInfoResponse(
        encrypted=row.get("encrypted", False),
        encryption_iv=row.get("encryption_iv"),
        encryption_salt=row.get("encryption_salt"),
        has_password=bool(row.get("password_hash")),
    )


# ---------------------------------------------------------------------------
# POST /shares/{slug}/encrypt — encrypt existing share with password
# ---------------------------------------------------------------------------

async def _switch_to_ciphertext(
    client, slug: str, row: dict, bucket: str, key: str, ciphertext: bytes,
    expected_updated_at, *,
    encrypted: bool | None = None,
    encryption_iv: str | None = None,
    encryption_salt: str | None = None,
    password_hash: str | None = None,
    file_size: int | None = None,
    storage_path: str | None = None,
    clear_plain_content: bool = False,
) -> None:
    """Store `ciphertext` at `key` and point the row at it, or change nothing.

    The update requires the row not gone, and its updated_at and storage_path
    to still be what the handler read: the trigger stamps every update, so any
    owner write in between, including one during this request's own upload,
    matches nothing and answers 409. Of two writers exactly one wins, and each
    only ever removes its own new object.
    """
    # Built here as a literal so the schema inventory can read the columns.
    update_data: dict = {
        "storage_path": storage_path,
        "file_size": file_size,
    }
    if encryption_iv is not None:
        update_data["encryption_iv"] = encryption_iv
        update_data["encryption_salt"] = encryption_salt
    if encrypted is not None:
        update_data["encrypted"] = encrypted
    if password_hash is not None:
        update_data["password_hash"] = password_hash
    if clear_plain_content:
        update_data["content"] = None
        update_data["content_html"] = None
        update_data["content_text"] = None
    cond = client.table("shares").update(update_data).eq("id", row["id"])
    cond = guard_content_not_gone(cond)
    cond = cond.eq("updated_at", expected_updated_at).eq("storage_path", row["storage_path"])
    try:
        switched = await write_then_switch(
            slug=slug,
            bucket=bucket,
            key=key,
            put=lambda: client.storage.from_(bucket).upload(
                key,
                ciphertext,
                file_options={"content-type": "application/octet-stream", "upsert": "true"},
            ),
            switch=cond.execute,
        )
    except Exception as exc:
        logger.error("Failed to store the encrypted content of slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to store encrypted content") from exc
    if switched is None:
        if await share_gone_now(client, slug):
            await remove_object(bucket, row["storage_path"])
            raise content_gone_410()
        from app.public.versions import _share_state_conflict
        raise _share_state_conflict()


async def _remove_plain_past(client, slug: str, row: dict, bucket: str, record: str) -> bool:
    """Remove what was readable before this write: the replaced object and its
    thumbnail, the plain version snapshots and the revisions. False when some of
    it is still stored; the caller then says so in its answer (NEX-65).

    The page's uploaded images stay: the decrypted page still shows them.
    """
    from app.internal.e2ee import _purge_plain_history
    removed = await _purge_plain_history(
        client, slug, row["id"],
        list(dict.fromkeys([row["storage_path"], f"shares/{slug}.html"])), bucket,
    )
    if removed:
        removed = await forget(client, record)
    if not removed:
        logger.error(
            "Share slug=%s is encrypted but a readable copy from before could not be removed", slug
        )
    return removed


@router.post(
    "/shares/{slug}/encrypt",
    tags=["Encryption"],
    summary="Encrypt share with password",
    response_model=EncryptResponse,
)
@finishes_once_started
async def encrypt_share(
    slug: str,
    body: EncryptShareRequest,
    user: User | None = Depends(get_optional_user),
):
    """Encrypt an existing unencrypted share with a password.

    Flow:
    1. Fetches the share's plaintext content from storage
    2. Derives AES-256 key from password via PBKDF2
    3. Encrypts content with AES-256-GCM
    4. Stores the ciphertext under a new key
    5. Moves the row to it and saves the metadata (encrypted, iv, salt) in one
       update, which also sets the share as password-protected
    6. Removes what was readable before: the older unencrypted versions,
       revisions and the thumbnail — permanently, this cannot be undone. The
       page's uploaded images are not removed, because the decrypted page
       still shows them. Their public URLs keep working for anyone who has
       them. When an older copy cannot be removed the answer is still a
       success with `cleanup_pending` true: a readable copy may remain stored
       for a short time and the server removes it by itself

    Returns the share URL — caller should append the encryption key fragment.

    The row is read again right before the upload and the row write requires
    the `updated_at` and `storage_path` the handler read to be unchanged, so an
    owner write that ran in between answers 409 `share_state_conflict`. The
    ciphertext has its own key until that update, so a request that fails or
    loses the race changes nothing (NEX-65).
    """
    if user is None and not body.delete_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    row = await _fetch_share_for_encrypt(slug)

    authorize_owner(row, user, body.delete_token)

    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): encrypting it would write
    # uncounted bytes. Checked after authorization: a wrong delete token keeps
    # its 401/403/404.
    if content_is_gone(row):
        raise HTTPException(status_code=410, detail="This share's content is gone")

    # A share with member rows in share_files is not a single page: encrypting
    # it would overwrite the first member's object and row while the account
    # is counted by the members' sizes. Refused before anything is read,
    # uploaded or written, with the same shape as PUT /api/encrypted/{slug}.
    client = get_admin_client()
    member_files = await asyncio.to_thread(
        lambda: client.table("share_files")
        .select("id")
        .eq("share_id", row["id"])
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

    if row.get("encrypted"):
        raise HTTPException(
            status_code=400,
            detail="Share is already encrypted. Use /reencrypt to change password.",
        )

    # The state this request read: the row write below requires the row's
    # updated_at to still be this value (the trigger stamps every update, so
    # any owner write in between moves it).
    expected_updated_at = row.get("updated_at")

    # Fetch current plaintext content from storage
    storage_path = row["storage_path"]
    source = row.get("source", "")
    bucket = "html-files" if source in ("upload", "editor") else "shares"

    try:
        resp = await asyncio.to_thread(
            lambda: client.storage.from_(bucket).download(storage_path),
        )
        plaintext = resp if isinstance(resp, bytes) else str(resp).encode("utf-8")
    except Exception as exc:
        if await content_moved(client, row):
            from app.public.versions import _share_state_conflict
            raise _share_state_conflict() from exc
        logger.error("Failed to download content for encryption: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to read share content") from exc

    # Encrypt with password
    result = encrypt_with_password(plaintext, body.password)

    # The row is read again right before the upload: an owner write that
    # landed since the handler's read (a plain publish, a turn-off) moves
    # updated_at, and this request refuses before anything is stored.
    try:
        fresh_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("updated_at")
            .eq("id", row["id"])
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to re-read the row of slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to update share") from exc
    fresh_updated_at = (fresh_resp.data or [{}])[0].get("updated_at")
    if fresh_updated_at != expected_updated_at:
        from app.public.versions import _share_state_conflict
        raise _share_state_conflict()

    # Storage capacity (PR 3), before anything is stored: the ciphertext
    # replaces the plaintext object, so its bytes are replaced.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(
        get_admin_client(), row.get("user_id"),
        len(result.ciphertext), replaced_bytes=len(plaintext),
    )

    # The ciphertext goes to a key of its own and the row moves to it with one
    # update, so the plain object is untouched until the row holds the iv and
    # salt that open the new one (NEX-65).
    from core.security import hash_password
    key = new_content_key(slug, storage_path)
    record = await record_plain_past(
        client, row, [row["storage_path"], f"shares/{slug}.html"]
    )
    await _switch_to_ciphertext(
        client, slug, row, bucket, key, result.ciphertext, expected_updated_at,
        encrypted=True,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        password_hash=hash_password(body.password),
        file_size=len(result.ciphertext),
        storage_path=key,
        clear_plain_content=True,
    )
    cleanup_pending = not await _remove_plain_past(client, slug, row, bucket, record)

    # Build share URL
    from core.config import settings
    share_url = f"{settings.frontend_url}/s/{slug}"

    logger.info("Share %s encrypted with password", slug)

    return EncryptResponse(
        slug=slug,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        share_url=share_url,
        cleanup_pending=cleanup_pending,
    )


# ---------------------------------------------------------------------------
# POST /shares/{slug}/reencrypt — re-encrypt with new password
# ---------------------------------------------------------------------------

@router.post(
    "/shares/{slug}/reencrypt",
    tags=["Encryption"],
    summary="Re-encrypt share with new password",
    response_model=EncryptResponse,
)
@finishes_once_started
async def reencrypt_share(
    slug: str,
    request: Request,
    body: ReencryptShareRequest,
    user: User | None = Depends(get_optional_user),
):
    """Re-encrypt an encrypted share with a new password.

    Decrypts with old password, re-encrypts with new password.
    Useful for password rotation or adding double protection.
    Auth: share owner OR delete_token.

    Like encrypt, this removes what was readable before — the older
    unencrypted versions, revisions, the thumbnail and the replaced
    ciphertext — permanently, and this cannot be undone. The old password
    stops working. The page's uploaded images are not removed, because the
    decrypted page still shows them. Their public URLs keep working for
    anyone who has them.

    The row is read again right before the upload and the row write requires
    the `updated_at` and `storage_path` the handler read to be unchanged, so an
    owner write that ran in between answers 409 `share_state_conflict`. The
    ciphertext has its own key until that update, so a request that fails or
    loses the race changes nothing (NEX-65).
    """
    if user is None and not body.delete_token:
        raise HTTPException(status_code=401, detail="Authentication required")

    ip = get_client_ip(request)
    rate = check_password_rate_limit(ip, slug)
    if not rate.success:
        raise rate_limit_exceeded(rate, "Too many attempts. Try again later.")

    row = await _fetch_share_for_encrypt(slug)

    authorize_owner(row, user, body.delete_token)

    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): re-encrypting it would write
    # uncounted bytes. Checked after authorization: a wrong delete token keeps
    # its 401/403/404.
    if content_is_gone(row):
        raise HTTPException(status_code=410, detail="This share's content is gone")

    # A share with member rows in share_files is not a single page: re-encrypting
    # it would overwrite the first member's object and row while the account is
    # counted by the members' sizes. Refused before anything is read, uploaded
    # or written, with the same shape as PUT /api/encrypted/{slug}.
    member_files = await asyncio.to_thread(
        lambda: get_admin_client()
        .table("share_files")
        .select("id")
        .eq("share_id", row["id"])
        .limit(1)
        .execute()
    )
    if member_files.data:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "multipart_share_unsupported",
                "message": "A share with multiple files cannot be re-encrypted in Stage 1",
            },
        )

    if not row.get("encrypted"):
        raise HTTPException(
            status_code=400,
            detail="Share is not encrypted. Use /encrypt first.",
        )

    # The state this request read: the row write below requires the row's
    # updated_at to still be this value (the trigger stamps every update, so
    # any owner write in between moves it).
    expected_updated_at = row.get("updated_at")

    client = get_admin_client()
    storage_path = row["storage_path"]
    source = row.get("source", "")
    bucket = "html-files" if source in ("upload", "editor") else "shares"

    # Fetch encrypted content
    try:
        resp = await asyncio.to_thread(
            lambda: client.storage.from_(bucket).download(storage_path),
        )
        ciphertext = resp if isinstance(resp, bytes) else str(resp).encode("utf-8")
    except Exception as exc:
        if await content_moved(client, row):
            from app.public.versions import _share_state_conflict
            raise _share_state_conflict() from exc
        logger.error("Failed to download encrypted content: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to read encrypted content") from exc

    # Decrypt with old password
    try:
        plaintext = decrypt_with_password(
            ciphertext,
            body.old_password,
            row["encryption_iv"],
            row["encryption_salt"],
        )
    except Exception as exc:
        logger.warning("Decryption failed during re-encrypt for %s: %s", slug, exc)
        raise HTTPException(status_code=401, detail="Incorrect old password") from exc

    # Re-encrypt with new password
    result = encrypt_with_password(plaintext, body.new_password)

    # The row is read again right before the upload: an owner write that
    # landed since the handler's read moves updated_at, and this request
    # refuses before anything is stored.
    try:
        fresh_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("updated_at")
            .eq("id", row["id"])
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to re-read the row of slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to update share") from exc
    fresh_updated_at = (fresh_resp.data or [{}])[0].get("updated_at")
    if fresh_updated_at != expected_updated_at:
        from app.public.versions import _share_state_conflict
        raise _share_state_conflict()

    # Storage capacity (PR 3), before anything is stored: the new ciphertext
    # replaces the old one on the same key.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(
        get_admin_client(), row.get("user_id"),
        len(result.ciphertext), replaced_bytes=len(ciphertext),
    )

    # As in encrypt_share: a new key, then one update. The old ciphertext and
    # the iv and salt that open it stay together until that update.
    from core.security import hash_password
    key = new_content_key(slug, storage_path)
    record = await record_plain_past(
        client, row, [row["storage_path"], f"shares/{slug}.html"]
    )
    await _switch_to_ciphertext(
        client, slug, row, bucket, key, result.ciphertext, expected_updated_at,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        password_hash=hash_password(body.new_password),
        file_size=len(result.ciphertext),
        storage_path=key,
    )
    cleanup_pending = not await _remove_plain_past(client, slug, row, bucket, record)

    from core.config import settings
    share_url = f"{settings.frontend_url}/s/{slug}"

    logger.info("Share %s re-encrypted with new password", slug)

    return EncryptResponse(
        slug=slug,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        share_url=share_url,
        cleanup_pending=cleanup_pending,
    )
