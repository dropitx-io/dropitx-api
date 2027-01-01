"""Readable copies a share still holds after it became encrypted (NEX-65).

The row switches to the ciphertext first and the plain copies are removed
after, so a failed removal can leave some behind. Before the switch, the write
records what was readable in a small private object. It removes the copies and
then the record. While a record is there, the owner's history routes hide what
it lists, and the cleanup loop removes it on a later run. No table and no
migration.

Only what a record lists is ever removed: a share's state alone cannot tell a
leftover from history it is meant to keep.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from fastapi import HTTPException

from core.db import db_error
from core.supabase import get_admin_client
from core.thumbnail import thumbnail_key

logger = logging.getLogger(__name__)

_BUCKET = "html-files"
_PREFIX = "cleanup/plain/"
# A record whose row is still plain this long after it was written belongs to a
# write that never switched the share.
_STALE_AFTER = 3600


def _is_encrypted(row: dict) -> bool:
    return bool(row.get("encrypted")) or row.get("enc_version") is not None


async def record_plain_past(
    client, share: dict, live_paths: list[str], image_keys: list[str] | None = None
) -> str:
    """Call before the switch. Records everything readable now, including
    the public thumbnails: they are listed in the record's `thumbnails`
    field and removed after the switch and by the cleanup loop — never
    here, so a failed or cancelled write keeps a plain share's thumbnails
    (NEX-65 3A). Raises 500, with the share unchanged, when the record
    cannot be written."""
    slug, share_id = share["slug"], share["id"]
    store = client.storage.from_(_BUCKET)
    try:
        revisions = await asyncio.to_thread(
            lambda: client.table("share_revisions").select("id").eq("share_id", share_id).execute()
        )
        versions = await asyncio.to_thread(
            lambda: client.table("share_versions")
            .select("id, storage_path")
            .eq("share_slug", slug)
            .is_("enc_version", "null")
            .execute()
        )
        orphans = await asyncio.to_thread(store.list, f"versions/{slug}/")
        paths = list(dict.fromkeys(
            [p for p in live_paths if p]
            + [v["storage_path"] for v in versions.data or [] if v.get("storage_path")]
            + [k for k in orphans if not k.endswith(".dxe")]
        ))
        # The public thumbnails are only listed here, never removed before the
        # switch: a failed or cancelled write keeps a plain share's thumbnails.
        # They go first after the switch (_purge_plain_history), and a record
        # that is left behind has the cleanup loop remove them (NEX-65 3A).
        key = f"{_PREFIX}{share_id}/{secrets.token_hex(8)}.json"
        body = json.dumps({
            "share": {k: share.get(k) for k in ("id", "slug", "user_id", "source")},
            "paths": paths,
            "version_ids": [v["id"] for v in versions.data or []],
            "revision_ids": [r["id"] for r in revisions.data or []],
            "image_keys": image_keys or [],
            "thumbnails": [thumbnail_key(p) for p in paths],
            "written": time.time(),
        }).encode()
        await asyncio.to_thread(
            store.upload, key, body, file_options={"content-type": "application/json"}
        )
    except Exception as exc:
        logger.error("Could not prepare slug=%s for encryption: %s", slug, db_error(exc))
        raise HTTPException(
            status_code=500, detail="Failed to prepare the share for encryption; retry the request"
        ) from exc
    return key


async def record_late_images(client, key: str, extra: list[str]) -> bool:
    """Write images the second collect found into an existing record, so the
    cleanup loop retries them. False when the record could not be updated:
    the caller must not answer a clean success (NEX-65 3A)."""
    try:
        record = await _load(client, key)
        record["image_keys"] = list(dict.fromkeys(
            list(record.get("image_keys") or []) + list(extra or [])
        ))
        await asyncio.to_thread(
            client.storage.from_(_BUCKET).upload, key,
            json.dumps(record).encode(), file_options={"content-type": "application/json"},
        )
    except Exception:
        logger.warning("Failed to record the late images of %s", key, exc_info=True)
        return False
    return True


async def forget(client, key: str) -> bool:
    """Drop a record whose copies are gone. False when it stays behind: the
    cleanup loop retries it, and the caller answers cleanup_pending."""
    try:
        await asyncio.to_thread(client.storage.from_(_BUCKET).remove, [key])
    except Exception:
        logger.warning("Failed to remove the cleanup record %s", key, exc_info=True)
        return False
    return True


async def _load(client, key: str) -> dict:
    return json.loads(await asyncio.to_thread(client.storage.from_(_BUCKET).download, key))


async def hidden_history(client, share: dict) -> tuple[set, set]:
    """(version ids, revision ids) of an encrypted share that wait for removal
    and must not be served. `share` needs id, encrypted and enc_version."""
    versions: set = set()
    revisions: set = set()
    if not _is_encrypted(share):
        return versions, revisions
    try:
        keys = await asyncio.to_thread(
            client.storage.from_(_BUCKET).list, f"{_PREFIX}{share['id']}/"
        )
        for key in keys:
            record = await _load(client, key)
            versions.update(record["version_ids"])
            revisions.update(record["revision_ids"])
    except Exception as exc:
        # Not knowing what is left over, serving history could show it.
        # Fail closed with a retryable status, not an unhandled 500 (NEX-65 3A).
        logger.error("Failed to read the cleanup records of share %s: %s", share["id"], exc)
        raise HTTPException(
            status_code=503,
            detail="History is temporarily unavailable; the cleanup records could not be read",
        ) from exc
    return versions, revisions


async def _remove_recorded(client, record: dict) -> bool:
    """Remove what one record lists. False when some of it is still stored."""
    from app.internal.content_swap import retire_object
    from app.internal.page_images import retire_page_images
    from app.v1.document_helpers import bucket_for

    share = record["share"]
    # The public thumbnails go first: no route can hide them (NEX-65 3A).
    # Records written before 3A have no `thumbnails` field; their thumbnails
    # were already removed at prepare time by that code.
    thumbs_ok = True
    thumbs = list(dict.fromkeys(record.get("thumbnails") or []))
    if thumbs:
        try:
            await asyncio.to_thread(
                client.storage.from_(_BUCKET).remove, thumbs,
            )
        except Exception:
            thumbs_ok = False
            logger.error("Failed to remove the recorded thumbnails of %s", share.get("id"), exc_info=True)
    # Rows first: they name the objects, and an object a row names stays.
    # Two literal deletes: the schema inventory reads literal table names.
    if record["revision_ids"]:
        await asyncio.to_thread(
            lambda: client.table("share_revisions")
            .delete()
            .in_("id", record["revision_ids"])
            .execute()
        )
    if record["version_ids"]:
        await asyncio.to_thread(
            lambda: client.table("share_versions")
            .delete()
            .in_("id", record["version_ids"])
            .execute()
        )
    removed = thumbs_ok
    for bucket in dict.fromkeys([bucket_for(share), _BUCKET]):
        for path in record["paths"]:
            removed = await retire_object(bucket, path) and removed
    return await retire_page_images(client, share, record["image_keys"]) and removed


async def cleanup_plain_leftovers() -> int:
    """Finish the removals that failed. Returns the number of records cleared."""
    client = get_admin_client()
    try:
        # Pages past the first 1000 keys: the shared list caps at MaxKeys with
        # no continuation (NEX-65 3A, Mamori's L-3).
        keys = await asyncio.to_thread(client.storage.from_(_BUCKET).list_paginated, _PREFIX)
    except Exception as exc:
        logger.error("Failed to list the plain copies to remove: %s", exc)
        return 0

    cleared = 0
    for key in keys:
        try:
            record = await _load(client, key)
            share_id = record["share"]["id"]
            found = await asyncio.to_thread(
                lambda: client.table("shares")
                .select("encrypted, enc_version")
                .eq("id", share_id)
                .execute()
            )
            if found.data and not _is_encrypted(found.data[0]):
                # Still plain: nothing here is a leftover.
                if time.time() - record["written"] > _STALE_AFTER:
                    await forget(client, key)
                continue
            if await _remove_recorded(client, record):
                await forget(client, key)
                cleared += 1
        except Exception as exc:
            logger.error("Failed to remove the plain copies of %s: %s", key, db_error(exc))
    return cleared
