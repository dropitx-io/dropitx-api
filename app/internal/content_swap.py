"""Rewriting a share's content without ever writing over the live object (NEX-65).

A rewrite stores the new content under a key of its own, then moves the row's
``storage_path`` to it with one conditional update. Before that update the share
is untouched; after it the share is whole. So a rewrite that fails, is cancelled
or loses its answer can leave an unused object, never a share without its
content. The old object is removed only after the switch, and only when no
share and no version names it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import posixpath
import secrets

from fastapi import HTTPException

from core.db import db_error
from core.supabase import get_admin_client
from core.thumbnail import remove_thumbnail, thumbnail_key

logger = logging.getLogger(__name__)


def new_content_key(slug: str, current_path: str | None, ext: str | None = None) -> str:
    """A key no write has used: shares/<slug>/<random token><extension>."""
    if ext is None:
        ext = posixpath.splitext(current_path or "")[1] or ".html"
    return f"shares/{slug}/{secrets.token_hex(16)}{ext}"


def history_not_saved() -> HTTPException:
    """503: the content being replaced could not be kept, so it was not replaced."""
    return HTTPException(
        status_code=503,
        detail={
            "code": "history_not_saved",
            "message": "The previous version could not be saved, so nothing was changed. Try again.",
        },
    )


# The loop keeps only weak references to tasks; these must live to their end.
_running: set[asyncio.Task] = set()


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled():
        task.exception()  # read, so an unwatched failure is not reported twice


def finishes_once_started(handler):
    """A rewrite that started runs to its end although its caller is cancelled.

    A storage or database call runs in a thread that a cancel cannot stop, so
    cleaning up on a cancel could remove an object the row is about to name.
    Run to the end, the rewrite has either switched the row or removed its own
    object. A second cancel ends the wait, not the rewrite.
    """

    @functools.wraps(handler)
    async def wrapper(*args, **kwargs):
        task = asyncio.ensure_future(handler(*args, **kwargs))
        _running.add(task)
        task.add_done_callback(_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait([task])
            raise

    return wrapper


async def remove_object(bucket: str, key: str) -> bool:
    """Best effort removal of one object. False when it is still stored."""
    try:
        await asyncio.to_thread(lambda: get_admin_client().storage.from_(bucket).remove([key]))
    except Exception:
        logger.error("Failed to remove the object %s from %s", key, bucket, exc_info=True)
        return False
    return True


async def write_then_switch(*, slug: str, bucket: str, key: str, put, switch) -> dict | None:
    """Store the new content at `key`, then point the share's row at it.

    ``put`` is the blocking storage write of `key`; ``switch`` is the blocking
    conditional update that names `key` in the row. The answer is the row after
    the switch, or None when the row had moved on (this request's object is
    removed). An Exception from either moves on after the same removal, unless
    the update turns out to have committed, which is a success.
    """
    try:
        await asyncio.to_thread(put)
    except Exception as exc:
        # Nothing names the key; a write that only lost its answer has stored it.
        await remove_object(bucket, key)
        exc.content_not_stored = True  # for a route that words the two failures apart
        raise
    try:
        switched = await asyncio.to_thread(switch)
    except TimeoutError:
        # The query may still be running and commit later: the object stays.
        logger.error("The row update of slug=%s timed out; %s is kept", slug, key)
        raise
    except Exception as exc:
        try:
            resp = await asyncio.to_thread(
                lambda: get_admin_client().table("shares").select("*").eq("slug", slug).execute()
            )
        except Exception as read_exc:
            logger.error(
                "The row of slug=%s could not be read after a failed update (%s); %s is kept",
                slug, db_error(read_exc), key,
            )
            raise exc
        row = (resp.data or [None])[0]
        if row is not None and row.get("storage_path") == key:
            logger.warning("The row update of slug=%s committed and lost its answer", slug)
            return row
        await remove_object(bucket, key)
        raise
    rows = switched.data or []
    if not rows:
        await remove_object(bucket, key)
        return None
    return rows[0]


async def _is_named(key: str) -> bool | None:
    """Whether a share or a version row points at `key`; None when that cannot be read."""
    try:
        # Two literal reads: the schema inventory reads literal table names.
        shares = await asyncio.to_thread(
            lambda: get_admin_client()
            .table("shares")
            .select("id")
            .eq("storage_path", key)
            .limit(1)
            .execute()
        )
        if shares.data:
            return True
        versions = await asyncio.to_thread(
            lambda: get_admin_client()
            .table("share_versions")
            .select("id")
            .eq("storage_path", key)
            .limit(1)
            .execute()
        )
        if versions.data:
            return True
    except Exception:
        logger.warning("Failed to read who names %s", key, exc_info=True)
        return None
    return False


async def retire_object(bucket: str, key: str | None) -> bool:
    """Remove an object a rewrite replaced, with its public thumbnail.

    The object stays while a share or a version still names it, and when that
    cannot be read. False when it should have gone and is still stored.
    """
    if not key:
        return True
    await remove_thumbnail(key)
    named = await _is_named(key)
    if named is None:
        logger.error("The replaced object %s is kept: its users could not be read", key)
        return False
    if named:
        return True
    return await remove_object(bucket, key)


async def sweep_share_objects(slug: str) -> None:
    """Remove every content object a share's slug ever had, live or version
    snapshot, for a share that is being deleted or retired: what an interrupted
    rewrite or a failed removal left behind goes with it. Only call while the row
    still holds the slug.

    The fixed-key era objects are removed by exact key, never by a ``.``-suffix
    prefix: slugs may contain a dot, and ``shares/x.`` also matches
    ``shares/x.v2.html`` and ``shares/x.v2/``, the live objects of the other
    share ``x.v2`` (security High-1 of PR #77). A slug cannot carry ``/``, so
    the directory prefixes match this slug only."""
    # A local import: app.internal.upload imports this module for
    # finishes_once_started, so a module-level import would be circular.
    from app.internal.upload import ALLOWED_TYPES, EXT_MAP

    store = get_admin_client().storage
    exact = sorted(
        {
            f"shares/{slug}.html",
            f"shares/{slug}.bin",
            *(f"shares/{slug}{ext}" for ext in EXT_MAP),
            *(f"shares/{slug}.{ext}" for ext in ALLOWED_TYPES.values()),
        }
    )
    all_keys: list[str] = []
    for bucket in ("html-files", "shares"):
        try:
            keys = list(exact)
            for prefix in (f"shares/{slug}/", f"versions/{slug}/"):
                keys += await asyncio.to_thread(
                    lambda b=bucket, p=prefix: store.from_(b).list(prefix=p)
                )
            if keys:
                await asyncio.to_thread(lambda b=bucket, k=keys: store.from_(b).remove(k))
                all_keys += keys
        except Exception:
            logger.warning("Failed to sweep the objects of slug=%s in %s", slug, bucket, exc_info=True)
    # Every swept object's public thumbnail goes too: thumbnail_key maps every
    # shares/<slug>.<ext> to one key, so a swept image left a readable thumb
    # behind (NEX-65 3A, Mamori's L-4). The slug cannot carry a slash, so a
    # thumbnail under these keys belongs to this slug alone — except a dotted
    # neighbour with no extension (`x`'s sweep maps `x.v2`, whose thumbnail
    # collides with `x`'s own key); no current route creates that case
    # (Kensa's I-2).
    thumbs = list(dict.fromkeys(thumbnail_key(k) for k in all_keys))
    if thumbs:
        try:
            await asyncio.to_thread(lambda t=thumbs: store.from_("html-files").remove(t))
        except Exception:
            logger.warning("Failed to sweep the thumbnails of slug=%s", slug, exc_info=True)


async def remove_moved_content(row: dict, deleted: list[dict] | None) -> None:
    """After a row delete: a rewrite may have switched the row between the read
    the removal worked from and the delete. The deleted row names that object."""
    for gone in deleted or []:
        key = gone.get("storage_path")
        if key and key != row.get("storage_path"):
            await remove_thumbnail(key)
            bucket = "html-files" if gone.get("source") in ("upload", "editor") else "shares"
            await remove_object(bucket, key)
