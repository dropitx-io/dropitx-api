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
from app.public._share_auth import authorize_owner, require_share_visible
from app.v1.document_helpers import (
    content_gone_410,
    content_is_gone,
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
from core.thumbnail import remove_thumbnail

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

@router.post(
    "/shares/{slug}/encrypt",
    tags=["Encryption"],
    summary="Encrypt share with password",
    response_model=EncryptResponse,
)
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
    4. Overwrites the storage blob with encrypted content
    5. Updates share metadata (encrypted, iv, salt)
    6. Also sets the share as password-protected

    Returns the share URL — caller should append the encryption key fragment.

    The row is read again right before the upload and the row write requires
    the `updated_at` the handler read to be unchanged, so an owner write that
    ran in between answers 409 `share_state_conflict`. What that 409 path
    cannot undo: the object was already overwritten in place at the row's own
    key, so a lost race leaves the winner's row pointing at this request's
    ciphertext until the owner writes again.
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

    # Upload encrypted blob back to storage
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(bucket).update(
                storage_path,
                result.ciphertext,
                file_options={"content-type": "application/octet-stream", "upsert": "true"},
            ),
        )
    except Exception as exc:
        logger.error("Failed to upload encrypted content: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to store encrypted content") from exc

    # Update share metadata
    from core.security import hash_password
    await remove_thumbnail(storage_path)
    update_data = {
        "encrypted": True,
        "encryption_iv": result.iv,
        "encryption_salt": result.salt,
        "password_hash": hash_password(body.password),
        "content_text": None,  # Clear searchable plaintext
        "file_size": len(result.ciphertext),  # the row matches its object (PR 3)
    }
    # The write also requires the row not gone: the object write above races
    # the retire like every other writer's (security review finding 2) — on a
    # tombstone the update matches nothing and the ciphertext comes back down.
    # And it requires the row's updated_at to still be the value the handler
    # read: the trigger stamps every update, so any owner write that ran since
    # — including one during this request's own upload — moves it, the update
    # matches nothing and the answer is 409 share_state_conflict (the
    # docstring records what that 409 path cannot undo).
    cond = client.table("shares").update(update_data).eq("id", row["id"])
    cond = guard_content_not_gone(cond)
    cond = cond.eq("updated_at", expected_updated_at)
    try:
        updated = await asyncio.to_thread(cond.execute)
    except Exception as exc:
        logger.error("Failed to update share slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to update share") from exc
    if not (updated.data or []):
        if await share_gone_now(client, slug):
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_(bucket).remove([storage_path])
                )
            except Exception:
                logger.warning(
                    "Failed to remove the raced object of slug=%s", slug, exc_info=True
                )
            raise content_gone_410()
        from app.public.versions import _share_state_conflict
        raise _share_state_conflict()

    # Build share URL
    from core.config import settings
    share_url = f"{settings.frontend_url}/s/{slug}"

    logger.info("Share %s encrypted with password", slug)

    return EncryptResponse(
        slug=slug,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        share_url=share_url,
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

    The row is read again right before the upload and the row write requires
    the `updated_at` the handler read to be unchanged, so an owner write that
    ran in between answers 409 `share_state_conflict`. What that 409 path
    cannot undo: the object was already overwritten in place at the row's own
    key, so a lost race leaves the winner's row pointing at this request's
    ciphertext until the owner writes again.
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

    # Upload re-encrypted blob
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(bucket).update(
                storage_path,
                result.ciphertext,
                file_options={"content-type": "application/octet-stream", "upsert": "true"},
            ),
        )
    except Exception as exc:
        logger.error("Failed to upload re-encrypted content: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to store re-encrypted content") from exc

    # Update metadata
    from core.security import hash_password
    await remove_thumbnail(storage_path)
    update_data = {
        "encryption_iv": result.iv,
        "encryption_salt": result.salt,
        "password_hash": hash_password(body.new_password),
        "file_size": len(result.ciphertext),  # the row matches its object (PR 3)
    }
    # The write also requires the row not gone: the object write above races
    # the retire like every other writer's (security review finding 2) — on a
    # tombstone the update matches nothing and the ciphertext comes back down.
    # And it requires the row's updated_at to still be the value the handler
    # read: any owner write that ran since — including one during this
    # request's own upload — moves it, the update matches nothing and the
    # answer is 409 share_state_conflict (the docstring records what that 409
    # path cannot undo).
    cond = client.table("shares").update(update_data).eq("id", row["id"])
    cond = guard_content_not_gone(cond)
    cond = cond.eq("updated_at", expected_updated_at)
    try:
        updated = await asyncio.to_thread(cond.execute)
    except Exception as exc:
        logger.error("Failed to update share slug=%s: %s", slug, db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to update share") from exc
    if not (updated.data or []):
        if await share_gone_now(client, slug):
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_(bucket).remove([storage_path])
                )
            except Exception:
                logger.warning(
                    "Failed to remove the raced object of slug=%s", slug, exc_info=True
                )
            raise content_gone_410()
        from app.public.versions import _share_state_conflict
        raise _share_state_conflict()

    from core.config import settings
    share_url = f"{settings.frontend_url}/s/{slug}"

    logger.info("Share %s re-encrypted with new password", slug)

    return EncryptResponse(
        slug=slug,
        encryption_iv=result.iv,
        encryption_salt=result.salt,
        share_url=share_url,
    )
