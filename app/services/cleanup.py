"""Background cleanup service for expired shares and old revisions."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from app.internal.plain_leftovers import cleanup_plain_leftovers
from core.anon_quota import prune_old_anon_quota_rows
from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

# How often to run cleanup (seconds)
CLEANUP_INTERVAL = 300  # 5 minutes


async def cleanup_expired_file_requests() -> int:
    """Delete the uploads of expired file requests and deactivate the requests.

    The file_requests row itself is kept (for history), but uploaded files
    in storage and their file_request_uploads rows are removed to save space.
    A request whose uploads could not all be removed stays active, so the next
    run retries it.
    Returns the number of file requests cleaned up.
    """
    client = get_admin_client()
    now = datetime.now(timezone.utc).isoformat()

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("file_requests")
            .select("id")
            .not_.is_("expires_at", "null")
            .lt("expires_at", now)
            .eq("is_active", True)
            .limit(50)
            .execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to query expired file requests: %s", exc)
        return 0

    cleaned = 0
    for row in rows:
        rid = row["id"]
        try:
            uploads_resp = await asyncio.to_thread(
                lambda: client.table("file_request_uploads")
                .select("storage_path")
                .eq("file_request_id", rid)
                .execute(),
            )
            paths = [u["storage_path"] for u in uploads_resp.data or []]
            if paths:
                await asyncio.to_thread(
                    lambda: client.storage.from_("html-files").remove(paths),
                )
                await asyncio.to_thread(
                    lambda: client.table("file_request_uploads")
                    .delete()
                    .eq("file_request_id", rid)
                    .execute(),
                )
            await asyncio.to_thread(
                lambda: client.table("file_requests")
                .update({"is_active": False})
                .eq("id", rid)
                .execute(),
            )
            cleaned += 1
            logger.info("Cleaned up expired file request %s (%d uploads)", rid, len(paths))
        except Exception as exc:
            logger.error("Failed to clean up expired file request %s: %s", rid, exc)

    return cleaned


async def cleanup_expired_shares() -> int:
    """Delete shares that have passed their expires_at timestamp.

    Returns the number of shares deleted.
    """
    client = get_admin_client()
    now = datetime.now(timezone.utc).isoformat()

    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("*")
            .lt("expires_at", now)
            .limit(100)
            .execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to query expired shares: %s", exc)
        return 0

    if not rows:
        return 0

    from app.public.shares import delete_share_row

    deleted = 0
    for row in rows:
        try:
            await delete_share_row(row)
            deleted += 1
            logger.info("Deleted expired share %s (slug=%s)", row["id"], row.get("slug"))
        except Exception as exc:
            logger.error("Failed to delete expired share %s: %s", row.get("id"), db_error(exc))

    return deleted


# NEX-65 3B-3: a create route that kept its row in doubt (insert committed,
# then the re-read or the undo failed) leaves a row whose object never
# appeared; it holds the slug until expires_at. This sweep frees it after a
# grace window. The pass only looks inside a bounded age window, oldest
# first, and carries a brake: storage that answers but holds nothing (a
# fresh disk, a restore still in flight) must delete nothing.
OBJECTLESS_GRACE_MINUTES = 30
OBJECTLESS_WINDOW_HOURS = 24
OBJECTLESS_BATCH = 50
OBJECTLESS_MAX_PAGES = 4
OBJECTLESS_BRAKE = 3


async def cleanup_objectless_shares() -> int:
    """Delete old share rows whose object never appeared.

    A row counts when it names a file (``storage_path`` set), is not a
    burned tombstone, and was created inside the sweep's age window and
    outside the grace window — long past any request that could still
    store the file. ``content_is_gone`` skips the rows that keep no file
    on purpose: a burned share, and a consumed one-time download whose
    link must go on answering 410 with its slug taken.

    The object is looked up under the row's own bucket (``bucket_for``:
    v1 API documents live in ``shares``, everything else in
    ``html-files``) by listing its exact key. An empty listing makes the
    row a candidate; a failed listing is never an empty one — the row is
    kept and logged. When more than a few candidates turn up in one pass,
    storage is answering empty across the board: nothing is deleted and
    one error is logged.

    Before any delete, each candidate's own bucket is asked for one object
    of any name: a bucket that answers empty — or fails the check — proves
    nothing, so nothing is deleted from it and one error is logged. A
    candidate is deleted by id AND the checked ``storage_path``,
    ``burned = false`` and the read ``download_count``, so a row whose
    content moved to a fresh key — or whose one-time link was used — while
    the sweep was listing is left alone: the stale evidence no longer
    binds it. ``share_files`` go with the row (ON DELETE CASCADE).
    Returns the number of shares deleted.
    """
    # Local import: document_helpers sits on the v1 side of the app graph,
    # and app/services is imported at startup (plain_leftovers does the same).
    from app.v1.document_helpers import bucket_for, content_is_gone

    # The running-put registry: a row whose put is in flight keeps its claim
    # even when the object has not landed yet (a put has no upper bound).
    from app.internal.cancelled_upload import RUNNING_PUT_ROW_IDS

    client = get_admin_client()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=OBJECTLESS_GRACE_MINUTES)).isoformat()
    horizon = (now - timedelta(hours=OBJECTLESS_WINDOW_HOURS)).isoformat()

    candidates: list[dict] = []
    cursor = horizon
    for _page in range(OBJECTLESS_MAX_PAGES):
        try:
            resp = await asyncio.to_thread(
                lambda c=cursor: client.table("shares")
                .select("id, slug, storage_path, source, one_time_download, download_count, created_at")
                .not_.is_("storage_path", "null")
                .eq("burned", False)
                .lt("created_at", cutoff)
                .gt("created_at", c)
                .order("created_at")
                .limit(OBJECTLESS_BATCH)
                .execute(),
            )
            rows = resp.data or []
        except Exception as exc:
            logger.error("Failed to query objectless shares: %s", exc)
            return 0

        if not rows:
            break
        for row in rows:
            if content_is_gone(row):
                continue
            if row["id"] in RUNNING_PUT_ROW_IDS:
                continue
            try:
                found = await asyncio.to_thread(
                    lambda b=bucket_for(row), key=row["storage_path"]: client.storage.from_(b).list(prefix=key),
                )
            except Exception as exc:
                logger.error(
                    "Objectless sweep: the object check for slug=%s failed (%s);"
                    " the row is kept. request_id=%s",
                    row["slug"],
                    type(exc).__name__,
                    uuid.uuid4().hex[:12],
                )
                continue
            if found:
                continue
            candidates.append(row)
        if len(rows) < OBJECTLESS_BATCH:
            break
        cursor = rows[-1]["created_at"]

    if len(candidates) > OBJECTLESS_BRAKE:
        buckets = ", ".join(sorted({bucket_for(row) for row in candidates}))
        logger.error(
            "Objectless sweep stopped: %d rows in this pass name a file storage"
            " does not have, buckets %s (%s). Storage may be answering empty"
            " after a restore; nothing is deleted. request_id=%s",
            len(candidates),
            buckets,
            ", ".join(row["slug"] for row in candidates[:5]),
            uuid.uuid4().hex[:12],
        )
        return 0

    # Before any delete, ask each candidate's own bucket for one object of
    # any name. A bucket that answers empty — or fails — has nothing to
    # compare against: its empty listings prove nothing, so nothing is
    # deleted from it and one error is logged.
    alive_buckets: set[str] = set()
    for bucket in sorted({bucket_for(row) for row in candidates}):
        try:
            probe = await asyncio.to_thread(
                lambda b=bucket: client.storage.from_(b).list(prefix="", limit=1),
            )
        except Exception as exc:
            logger.error(
                "Objectless sweep stopped for bucket %s: the liveness check"
                " failed (%s); nothing is deleted from it. request_id=%s",
                bucket,
                type(exc).__name__,
                uuid.uuid4().hex[:12],
            )
            continue
        if not probe:
            logger.error(
                "Objectless sweep stopped for bucket %s: it answers empty, %d"
                " candidate(s) would be deleted; nothing is deleted from it."
                " request_id=%s",
                bucket,
                sum(1 for row in candidates if bucket_for(row) == bucket),
                uuid.uuid4().hex[:12],
            )
            continue
        alive_buckets.add(bucket)

    deleted = 0
    for row in candidates:
        if bucket_for(row) not in alive_buckets:
            continue
        if row["id"] in RUNNING_PUT_ROW_IDS:
            # The listing is older than the delete: a put may have started
            # since it was collected, so the claim is re-checked here.
            logger.info(
                "Objectless sweep keeps slug=%s: a put for it started while"
                " the sweep ran.",
                row["slug"],
            )
            continue
        rid, key, count = row["id"], row["storage_path"], row["download_count"] or 0
        try:
            resp = await asyncio.to_thread(
                lambda: client.table("shares")
                .delete()
                .eq("id", rid)
                .eq("storage_path", key)
                .eq("burned", False)
                .eq("download_count", count)
                .execute(),
            )
        except Exception as exc:
            logger.error(
                "Failed to delete objectless share %s (slug=%s): %s",
                row["id"],
                row["slug"],
                db_error(exc),
            )
            continue
        if not resp.data:
            # The row moved or went since the listing: the checked evidence no
            # longer binds it, and it may hold a file under its new key.
            continue
        deleted += 1
        logger.info("Deleted objectless share %s (slug=%s)", row["id"], row["slug"])

    return deleted


async def cleanup_old_revisions(keep_per_share: int = 50) -> int:
    """Remove old revisions beyond the limit per share.

    Returns the number of revisions deleted.
    """
    client = get_admin_client()

    try:
        # Get all share_ids that have more than keep_per_share revisions
        resp = await asyncio.to_thread(
            lambda: client.table("share_revisions")
            .select("share_id")
            .execute(),
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Failed to query revisions for cleanup: %s", exc)
        return 0

    if not rows:
        return 0

    # Group by share_id
    share_ids = list(set(r["share_id"] for r in rows))
    deleted = 0

    for share_id in share_ids:
        try:
            # Get revisions beyond the limit
            resp = await asyncio.to_thread(
                lambda sid=share_id: client.table("share_revisions")
                .select("id")
                .eq("share_id", sid)
                .order("revision", desc=True)
                .range(keep_per_share, keep_per_share + 999)
                .execute(),
            )
            old_rows = resp.data or []

            for old in old_rows:
                await asyncio.to_thread(
                    lambda rid=old["id"]: client.table("share_revisions")
                    .delete()
                    .eq("id", rid)
                    .execute(),
                )
                deleted += 1
        except Exception as exc:
            logger.error(
                "Failed to cleanup revisions for share %s: %s", share_id, db_error(exc),
            )

    if deleted:
        logger.info("Cleaned up %d old revisions", deleted)
    return deleted


async def run_cleanup_loop() -> None:
    """Background loop that periodically cleans up expired shares and old revisions."""
    logger.info("Starting cleanup service (interval=%ds)", CLEANUP_INTERVAL)
    while True:
        try:
            expired = await cleanup_expired_shares()
            if expired:
                logger.info("Cleanup: deleted %d expired shares", expired)

            revisions = await cleanup_old_revisions()
            if revisions:
                logger.info("Cleanup: deleted %d old revisions", revisions)

            file_requests = await cleanup_expired_file_requests()
            if file_requests:
                logger.info("Cleanup: deactivated %d expired file requests", file_requests)

            # NEX-65 3B-3: rows kept in doubt whose object never appeared.
            objectless = await cleanup_objectless_shares()
            if objectless:
                logger.info("Cleanup: deleted %d objectless shares", objectless)

            # NEX-65: readable copies a share still holds after it was encrypted.
            leftovers = await cleanup_plain_leftovers()
            if leftovers:
                logger.info("Cleanup: removed %d sets of plain copies", leftovers)

            # F-2: the anonymous upload quota keeps two days of counts and no
            # address longer than that.
            await prune_old_anon_quota_rows()
        except Exception as exc:
            logger.error("Cleanup loop error: %s", exc, exc_info=True)

        await asyncio.sleep(CLEANUP_INTERVAL)
