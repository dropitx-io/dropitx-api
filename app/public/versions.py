"""Version history endpoints (A8)."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.dependencies import User, get_current_user
from app.internal.stored_file import content_json_response, file_size as handle_size, spool
from app.internal.upload_body import put_stored, stored_body
from app.v1.document_helpers import (
    content_gone_410,
    content_is_gone,
    guard_content_not_gone,
    share_gone_now,
)
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()

_BUCKET = "html-files"


def _version_storage_path(slug: str, version_num: int, *, encrypted: bool = False) -> str:
    """Storage key of a version's own copy of the share content."""
    suffix = "dxe" if encrypted else "html"
    return f"versions/{slug}/{version_num}.{suffix}"


class VersionItem(BaseModel):
    """A single version snapshot."""
    id: str
    share_slug: str
    content_text: str | None = None
    storage_path: str | None = None
    version_num: int
    created_at: str
    # E2EE: an encrypted version lists its wrapped data key and size, never content.
    enc_version: int | None = None
    dek_wrapped_owner: str | None = None
    file_size: int | None = None

    @property
    def encrypted(self) -> bool:
        return self.enc_version is not None


def _version_from_row(r: dict) -> VersionItem:
    return VersionItem(
        id=r["id"],
        share_slug=r["share_slug"],
        content_text=r.get("content_text"),
        storage_path=r.get("storage_path"),
        version_num=r["version_num"],
        created_at=r["created_at"],
        enc_version=r.get("enc_version"),
        dek_wrapped_owner=r.get("dek_wrapped_owner"),
        file_size=r.get("file_size"),
    )


class VersionListResponse(BaseModel):
    """Paginated list of versions."""
    versions: list[VersionItem]
    total: int


@router.get("/shares/{slug}/versions", response_model=VersionListResponse, tags=["Shares"])
async def list_versions(
    slug: str,
    user: User = Depends(get_current_user),
):
    """List all versions for a share. Requires auth (owner only)."""
    client = get_admin_client()

    # Verify ownership
    try:
        share_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("user_id, enc_version")
            .eq("slug", slug)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to verify share ownership: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load versions") from exc

    if not share_resp.data:
        raise HTTPException(status_code=404, detail="Share not found")

    if share_resp.data[0].get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    # A DXE1 row keeps no plain version history: the plain-past purge owns
    # every plain version row, and a raced one survives only a failed
    # best-effort sweep. A plain row's `content_text` must never be listed
    # beside an encrypted share, so only encrypted versions are listed there.
    encrypted_share = share_resp.data[0].get("enc_version") is not None

    # Fetch versions
    try:
        query = client.table("share_versions")
        if encrypted_share:
            query = query.not_.is_("enc_version", "null")
        resp = await asyncio.to_thread(
            lambda: query.select("*", count="exact")
            .eq("share_slug", slug)
            .order("version_num", desc=True)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to fetch versions: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load versions") from exc

    rows = resp.data or []
    total = resp.count or 0

    versions = [_version_from_row(r) for r in rows]

    return VersionListResponse(versions=versions, total=total)


@router.get("/shares/{slug}/versions/{version_num}", response_model=VersionItem, tags=["Shares"])
async def get_version(
    slug: str,
    version_num: int,
    user: User = Depends(get_current_user),
):
    """Get a specific version of a share. Requires auth (owner only)."""
    client = get_admin_client()

    # Verify ownership
    try:
        share_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("user_id, enc_version")
            .eq("slug", slug)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to verify share ownership: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load version") from exc

    if not share_resp.data:
        raise HTTPException(status_code=404, detail="Share not found")

    if share_resp.data[0].get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    # As in the listing: on a DXE1 row a plain version row (a raced leftover)
    # is not part of the history and its `content_text` is never served.
    encrypted_share = share_resp.data[0].get("enc_version") is not None

    # Fetch specific version
    try:
        query = client.table("share_versions")
        if encrypted_share:
            query = query.not_.is_("enc_version", "null")
        resp = await asyncio.to_thread(
            lambda: query.select("*")
            .eq("share_slug", slug)
            .eq("version_num", version_num)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to fetch version: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load version") from exc

    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Version not found")

    r = rows[0]
    return _version_from_row(r)


class RestoreResponse(BaseModel):
    """Response after restoring a version."""
    id: str
    slug: str
    version_num: int
    detail: str


def _share_state_conflict() -> HTTPException:
    """409: the row this request read was changed by a concurrent owner write."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "share_state_conflict",
            "message": "The share changed while it was being saved; reload it and try again",
        },
    )


async def _discard_saved_version(client, saved_version_row: dict | None) -> None:
    """Roll back the version snapshot this request saved, by its id — never by
    (share_slug, version_num): nothing stops two rows with the same number, and
    a concurrent turn-off keeps its pre-turn-off container only in its own
    snapshot row. After the row delete the snapshot's object comes down only
    when no share_versions row names its key any more: every writer inserts its
    version row before its row write, so the race winner's row exists and
    names the same key the loser's snapshot was saved under — the winner's
    snapshot must survive. The re-read runs twice when it fails: a transient
    failure of one read must not leave the object uncounted. After the object
    is removed, one more re-read: a row that landed on the now-removed key in
    between has its `storage_path` set to NULL — a plain row keeps its text
    column, so the account is still counted, and no row points at a gone
    object. The plain case keeps today's remove behaviour, now behind the same
    re-read; a failed re-read keeps the object (when in doubt, keep), a failed
    removal is a warning."""
    if not saved_version_row:
        return
    try:
        await asyncio.to_thread(
            lambda: client.table("share_versions")
            .delete()
            .eq("id", saved_version_row["id"])
            .execute()
        )
    except Exception:
        logger.warning(
            "Failed to remove the superseded version row id=%s",
            saved_version_row.get("id"), exc_info=True,
        )
    path = saved_version_row.get("storage_path")
    if not path:
        return
    named = None
    for attempt in range(2):
        try:
            resp = await asyncio.to_thread(
                lambda: client.table("share_versions")
                .select("id")
                .eq("storage_path", path)
                .limit(1)
                .execute()
            )
        except Exception:
            logger.warning(
                "Failed to re-read the version rows for the snapshot %s (read %d)",
                path, attempt + 1,
                exc_info=True,
            )
            continue
        named = resp.data
        break
    if named is None:
        return  # both re-reads failed: when in doubt, keep
    if named:
        return
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(_BUCKET).remove([path])
        )
    except Exception:
        logger.warning("Failed to remove the superseded snapshot %s", path, exc_info=True)
        return
    # One more read: a row that landed on the removed key while the removal
    # was in flight must stop pointing at it — the object is gone.
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_versions")
            .select("id")
            .eq("storage_path", path)
            .execute()
        )
        for landed in resp.data or []:
            await asyncio.to_thread(
                lambda lid=landed["id"]: client.table("share_versions")
                .update({"storage_path": None})
                .eq("id", lid)
                .execute()
            )
            logger.info(
                "snapshot row id=%s pointed at the removed key %s; its "
                "storage_path was set to NULL", landed["id"], path,
            )
    except Exception:
        logger.warning(
            "Failed to re-read the version rows landing on the removed snapshot %s",
            path, exc_info=True,
        )


async def _remove_upload_if_unreferenced(client, slug: str, uploaded_path: str | None) -> None:
    """Remove the object this request uploaded, unless the row points at that
    key now (the write may have landed after all). A gone row means remove.
    Keys are per write, so the row names this key only if this request won.
    The deciding re-read runs twice when it fails (a transient failure must
    not leave an uncounted object behind), and after the object is removed
    one more re-read sets `storage_path` to NULL on a row that landed on the
    now-removed key in between — a plain row keeps its text column, so the
    account is still counted."""
    if not uploaded_path:
        return
    _UNSET = object()
    current: object = _UNSET
    for attempt in range(2):
        try:
            resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("storage_path")
                .eq("slug", slug)
                .execute()
            )
        except Exception:
            logger.warning(
                "Failed to re-read the row of slug=%s (read %d)", slug, attempt + 1,
                exc_info=True,
            )
            continue
        current = (resp.data or [{}])[0].get("storage_path")
        break
    if current is _UNSET:
        return  # both re-reads failed: when in doubt, keep
    if current == uploaded_path:
        return
    try:
        await asyncio.to_thread(
            lambda: client.storage.from_(_BUCKET).remove([uploaded_path])
        )
    except Exception:
        logger.warning("Failed to remove the raced upload %s", uploaded_path, exc_info=True)
        return
    # One more read: a row that landed on the removed key while the removal
    # was in flight must stop pointing at it — the object is gone.
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("id, storage_path")
            .eq("slug", slug)
            .execute()
        )
        for landed in resp.data or []:
            if landed.get("storage_path") != uploaded_path:
                continue
            await asyncio.to_thread(
                lambda lid=landed["id"]: client.table("shares")
                .update({"storage_path": None})
                .eq("id", lid)
                .execute()
            )
            logger.info(
                "share row id=%s pointed at the removed upload %s of "
                "slug=%s; its storage_path was set to NULL",
                landed["id"], uploaded_path, slug,
            )
    except Exception:
        logger.warning(
            "Failed to re-read the row landing on the removed upload of slug=%s",
            slug, exc_info=True,
        )


@router.post("/shares/{slug}/versions/{version_num}/restore", response_model=RestoreResponse, tags=["Shares"])
async def restore_version(
    slug: str,
    version_num: int,
    user: User = Depends(get_current_user),
):
    """Restore a share to a specific version.

    Saves the current state as a new version, then overwrites the share
    with the content from the target version.
    """
    client = get_admin_client()

    # Verify ownership
    try:
        share_resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("*")
            .eq("slug", slug)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to verify share ownership: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to load share") from exc

    if not share_resp.data:
        raise HTTPException(status_code=404, detail="Share not found")

    share_row = share_resp.data[0]
    if share_row.get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    # A retired row (burned, or a consumed one-time download) holds no content
    # and counts nothing (PR 3, security round): a restore would write
    # uncounted bytes. After the owner check, so a non-owner learns nothing
    # about the row's state.
    if content_is_gone(share_row):
        raise HTTPException(status_code=410, detail="This share's content is gone")

    # Fetch the target version
    try:
        version_resp = await asyncio.to_thread(
            lambda: client.table("share_versions")
            .select("*")
            .eq("share_slug", slug)
            .eq("version_num", version_num)
            .execute()
        )
    except Exception as exc:
        logger.error("Failed to fetch version %d for restore: %s", version_num, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch version") from exc

    version_rows = version_resp.data or []
    if not version_rows:
        raise HTTPException(status_code=404, detail="Version not found")

    version_row = version_rows[0]
    restored_content_text = version_row.get("content_text")
    restored_storage_path = version_row.get("storage_path")
    restored_enc = version_row.get("enc_version")
    # The state this request read: the row update below is conditional on both
    # columns, so an owner write that raced this restore cannot be clobbered.
    expected_enc = share_row.get("enc_version")
    expected_path = share_row.get("storage_path")
    from app.internal.e2ee import _new_container_path
    if restored_enc is not None:
        # A fresh container key per write: the restore uploads to its own key
        # and never overwrites a live container; the key the row pointed at
        # is removed after the row update, its content saved in the snapshot
        # below.
        share_storage_path = _new_container_path(slug)
    elif expected_enc is not None:
        # A plain version restored onto an encrypted row gives the share its
        # plain identity back (security review S1).
        share_storage_path = f"shares/{slug}.html"
    else:
        share_storage_path = expected_path or f"shares/{slug}.html"

    # Versions saved before snapshots existed point at the live object: nothing to restore from.
    if not restored_storage_path or restored_storage_path == share_storage_path:
        raise HTTPException(status_code=409, detail="This version has no saved content to restore")

    # Copy the version's own snapshot over the share's live object
    if restored_enc is not None:
        content_type = "application/octet-stream"
    else:
        content_type = f"{share_row.get('mime_type') or 'text/html'}; charset=utf-8"
    try:
        # Through a temporary file: a saved upload can be 500 MB (NEX-64).
        handle = await asyncio.to_thread(spool, client.storage.from_(_BUCKET), restored_storage_path)
        restored_size = handle_size(handle)
        restored_body = stored_body(handle, restored_size)  # a reader of its own
        handle.close()
    except Exception as exc:
        logger.error("Storage update failed during restore: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to restore content") from exc
    # Storage capacity (PR 3), before anything is stored — before the snapshot
    # below as well: the current content stays counted (it becomes the
    # snapshot), so only the restored bytes are new.
    from app.internal.storage import ensure_storage_capacity
    await ensure_storage_capacity(client, share_row.get("user_id"), restored_size)

    # Save current state as a new version before restoring (an encrypted current
    # state keeps its own wrapped data key). The inserted row comes back so a
    # lost race can delete exactly this snapshot.
    # An encrypted version restored onto a plain row is a plain → encrypted
    # transition: the plain page's uploaded images are collected while the
    # plain object can still be read, and retired after the row update has
    # been won, like the plain-history purge.
    restore_page_image_keys: list[str] = []
    if restored_enc is not None and expected_enc is None:
        # Strict, like the transition's collect: an unexpected failure of the
        # page read fails the restore with the same retryable JSON detail.
        # Nothing has been saved or removed at this point — the snapshot, the
        # upload and the row write are all still ahead.
        from app.internal.page_images import collect_page_images
        try:
            restore_page_image_keys = await collect_page_images(client, share_row, strict=True)
        except Exception as read_exc:
            logger.warning(
                "Failed to read the page of slug=%s before its restore; "
                "nothing has been saved or removed", slug, exc_info=True,
            )
            raise HTTPException(
                status_code=500,
                detail="Failed to read the page before encrypting it; retry the request",
            ) from read_exc
    saved_version_row = await save_version(
        slug=slug,
        content_text=share_row.get("content_text"),
        storage_path=share_row.get("storage_path"),
        enc_version=share_row.get("enc_version"),
        dek_wrapped_owner=share_row.get("dek_wrapped_owner"),
        file_size=share_row.get("file_size"),
    )

    try:
        await asyncio.to_thread(
            lambda: put_stored(
                client.storage.from_(_BUCKET),
                share_storage_path,
                restored_body,
                {"content-type": content_type, "upsert": "true"},
            ),
        )
    except Exception as exc:
        logger.error("Storage update failed during restore: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to restore content") from exc

    # Restoring an encrypted version keeps the share encrypted (the row shape
    # comes from the one encrypted write path); a plain version restores plain.
    update_data: dict = {"file_size": restored_size}
    if restored_enc is not None:
        from app.internal.e2ee import apply_encrypted_row_fields
        apply_encrypted_row_fields(
            update_data,
            slug,
            dek_wrapped_owner=version_row.get("dek_wrapped_owner"),
            file_size=restored_size,
            storage_path=share_storage_path,
        )
    else:
        update_data["encrypted"] = False
        update_data["enc_version"] = None
        update_data["dek_wrapped_owner"] = None
        if restored_content_text is not None:
            update_data["content_text"] = restored_content_text
        if expected_enc is not None:
            # Plain identity again: the object the row points at, its type and
            # its filename come from the plain version (security review S1).
            update_data["storage_path"] = share_storage_path
            update_data["mime_type"] = "text/html"
            update_data["filename"] = f"{slug}.html"

    # The update is conditional on the state read above; a mismatch means an
    # owner write raced this restore and must not be clobbered. It also
    # requires the row not gone: a retire that ran while this request was
    # saving must win over the write (security review finding 2).
    cond = client.table("shares").update(update_data).eq("slug", slug)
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
        logger.error("DB update failed during restore: %s", db_error(exc))
        raise HTTPException(status_code=500, detail="Failed to update share") from exc

    if not (updated.data or []):
        gone = await share_gone_now(client, slug)
        # Lost the race: take this request's snapshot and its uploaded object
        # back down, then ask the client to reload — a gone row answers 410
        # and must hold nothing, so its object comes down whatever the row
        # points at (the plain restore overwrites the live key the row still
        # names).
        await _discard_saved_version(client, saved_version_row)
        if gone:
            try:
                await asyncio.to_thread(
                    lambda: client.storage.from_(_BUCKET).remove([share_storage_path])
                )
            except Exception:
                logger.warning(
                    "Failed to remove the raced upload of slug=%s", slug, exc_info=True
                )
            raise content_gone_410()
        await _remove_upload_if_unreferenced(client, slug, share_storage_path)
        raise _share_state_conflict()

    if restored_enc is not None and expected_enc is None:
        # The row was plain and is encrypted again: the plain history the
        # turned-off period left beside it must go, exactly as the
        # plain-to-encrypted transition removes it — the one purge helper, so
        # the two paths cannot drift. Best effort after the row update: a
        # failure logs a warning and never fails the request. Encrypted
        # version rows and .dxe snapshots stay. A restore of an encrypted
        # version onto an already-encrypted row has no plain past, and the
        # key the row points at is a container key, not a plain one — the
        # purge must not run there.
        from app.internal.e2ee import _purge_plain_history
        from app.v1.document_helpers import bucket_for
        await _purge_plain_history(
            client,
            slug,
            share_row["id"],
            [expected_path] if expected_path else [],
            bucket_for(share_row),
        )
        from app.internal.page_images import retire_page_images
        await retire_page_images(client, share_row, restore_page_image_keys)

    # The restore won: drop the superseded live object. In both directions the
    # key the row pointed at differs from the target now (a container restored
    # onto a turned-off row leaves the plain .html behind; a plain version
    # restored onto an encrypted row leaves the container behind). The state
    # was saved as a version snapshot above, so nothing is lost. The thumbnail
    # of the superseded path goes here too, in this step's own try: the purge's
    # best-effort block B is the only other remover of it, and a failure there
    # must not leave the plain thumbnail of the turned-off period readable
    # (review note L4).
    if expected_path and expected_path != share_storage_path:
        from app.v1.document_helpers import bucket_for
        from core.thumbnail import thumbnail_key
        superseded = list(dict.fromkeys(
            [expected_path, thumbnail_key(expected_path)]
        ))
        sup_buckets = list(dict.fromkeys([bucket_for(share_row), _BUCKET]))
        try:
            for bucket in sup_buckets:
                await asyncio.to_thread(
                    lambda b=bucket: client.storage.from_(b).remove(superseded)
                )
        except Exception:
            logger.warning(
                "Failed to remove the superseded object %s of slug=%s",
                expected_path, slug, exc_info=True,
            )

    return RestoreResponse(
        id=share_row["id"],
        slug=slug,
        version_num=version_num,
        detail=f"Restored to version {version_num}",
    )


async def save_version(
    slug: str,
    content_text: str | None,
    storage_path: str | None,
    *,
    enc_version: int | None = None,
    dek_wrapped_owner: str | None = None,
    file_size: int | None = None,
) -> dict | None:
    """Save a version snapshot for a share (called on publish/update). A8.

    The live object at ``storage_path`` is copied to the version's own key, because
    the live object is overwritten by the update that follows. An encrypted state
    (``enc_version`` set) is snapshotted as its own DXE1 container with its own
    wrapped data key — never any extracted text.

    Returns the row the database gave back for its insert, or None when nothing
    was saved, so a caller that loses a race can delete exactly this snapshot.
    Callers that do not race ignore the return value.
    """
    client = get_admin_client()
    is_encrypted = enc_version is not None

    # Get current max version_num
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_versions")
            .select("version_num")
            .eq("share_slug", slug)
            .order("version_num", desc=True)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        next_version = (rows[0]["version_num"] + 1) if rows else 1
    except Exception:
        logger.warning("Failed to get max version for slug=%s, defaulting to 1", slug)
        next_version = 1

    snapshot_path = None
    snapshot_size = None
    if storage_path:
        candidate = _version_storage_path(slug, next_version, encrypted=is_encrypted)
        try:
            handle = await asyncio.to_thread(spool, client.storage.from_(_BUCKET), storage_path)
            size = handle_size(handle)
            body = stored_body(handle, size)  # a reader of its own
            handle.close()
            await asyncio.to_thread(
                lambda: put_stored(
                    client.storage.from_(_BUCKET),
                    candidate,
                    body,
                    {
                        "content-type": (
                            "application/octet-stream" if is_encrypted
                            else "text/html; charset=utf-8"
                        )
                    },
                ),
            )
            # The snapshot's own byte length (PR 3), recorded only after the
            # snapshot upload succeeded: no object, no row, no size (security
            # review note on the over-count edge).
            snapshot_size = size
            snapshot_path = candidate
        except Exception:
            logger.warning("Failed to snapshot %s for version %d of slug=%s",
                           storage_path, next_version, slug, exc_info=True)

    # Insert version record
    if is_encrypted and storage_path and snapshot_path is None:
        # No object means nothing to restore for an encrypted version, and the
        # CHECK requires the container key: no row (security review).
        logger.warning("Snapshot of %s failed; no version row recorded for slug=%s",
                       storage_path, slug)
        return None
    record: dict = {
        "share_slug": slug,
        "content_text": None if is_encrypted else content_text,
        "storage_path": snapshot_path,
        "version_num": next_version,
    }
    if is_encrypted:
        record["enc_version"] = enc_version
        record["dek_wrapped_owner"] = dek_wrapped_owner
        record["file_size"] = file_size
    elif snapshot_size is not None:
        # A plain snapshot carries the size of the object it stored (PR 3).
        record["file_size"] = snapshot_size
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("share_versions").insert(record).execute()
        )
        return (resp.data or [None])[0]
    except Exception:
        logger.warning("Failed to save version for slug=%s", slug, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# GET /shares/{slug}/versions/{version_num}/content — the container of an
# encrypted version (owner only). Plain versions have no content endpoint:
# their text lives in the version row itself.
# ---------------------------------------------------------------------------

class VersionContentResponse(BaseModel):
    slug: str
    version_num: int
    content: str
    encoding: str = "base64"
    encrypted: bool = False
    enc_version: int | None = None
    dek_wrapped_owner: str | None = None


@router.get(
    "/shares/{slug}/versions/{version_num}/content",
    response_model=VersionContentResponse,
    tags=["Shares"],
)
async def get_version_content(
    slug: str,
    version_num: int,
    user: User = Depends(get_current_user),
):
    """Read an encrypted version's DXE1 container (base64) and its wrapped DEK."""
    client = get_admin_client()

    share_resp = await asyncio.to_thread(
        lambda: client.table("shares").select("user_id").eq("slug", slug).execute()
    )
    if not share_resp.data:
        raise HTTPException(status_code=404, detail="Share not found")
    if share_resp.data[0].get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    resp = await asyncio.to_thread(
        lambda: client.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .eq("version_num", version_num)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Version not found")

    version = rows[0]
    if version.get("enc_version") is None:
        raise HTTPException(
            status_code=409,
            detail="Version content reads are only available for encrypted versions",
        )

    storage_path = version.get("storage_path")
    if not storage_path:
        raise HTTPException(status_code=404, detail="Version has no stored container")

    try:
        stored = await asyncio.to_thread(spool, client.storage.from_(_BUCKET), storage_path)
    except Exception as exc:
        logger.error("Version content download failed for %s v%d: %s", slug, version_num, exc)
        raise HTTPException(status_code=500, detail="Failed to fetch version content") from exc

    payload = VersionContentResponse(
        slug=slug,
        version_num=version_num,
        content="",
        encoding="base64",
        encrypted=True,
        enc_version=version.get("enc_version"),
        dek_wrapped_owner=version.get("dek_wrapped_owner"),
    ).model_dump()
    return await asyncio.to_thread(content_json_response, payload, stored, encoding="base64")
