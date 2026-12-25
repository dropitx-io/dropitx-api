"""The rollback of an upload whose caller was cancelled.

Four flows insert the ``shares`` row first and upload the object after it,
so the unique slug is the claim on the name; the upload is awaited inside
``try/except Exception``, whose rollback never runs for
``asyncio.CancelledError``. This module exists for exactly that hole, which
is why it sits under ``app/internal/`` beside the four flows it serves: the
upload starts in its thread and is awaited through a shield, so the handler
stays attached when the task is cancelled; when the thread has ended and the
caller is gone, the share is removed the way the app's own delete does —
object first, then the row — and the ``CancelledError`` moves on. A request
that completes normally never takes the rollback path, and a request whose
cleanup fails keeps its row (the expiry sweep or the owner can still remove
it); a row whose upload has started is never deleted alone.

The insert has the same hole one step earlier: a caller cancelled after the
insert commits and before its answer is back never reaches the upload, so
the row would stay with no file. ``insert_with_cancel_rollback`` closes it.
Nothing is stored at that point, so there the row alone is removed.
"""

from __future__ import annotations

import asyncio
import logging

from core.db import db_error
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)


def _retrieve_outcome(fut: asyncio.Future) -> None:
    """Read a future's outcome so a thread that fails unwatched never logs
    "exception was never retrieved"."""
    try:
        fut.exception()
    except asyncio.CancelledError:
        pass


# The loop keeps only weak references to tasks; these must live to their end.
_undo_tasks: set[asyncio.Task] = set()


async def _undo_insert(fut: asyncio.Future, row: dict) -> None:
    """Wait for a cancelled caller's insert and remove the row it made.

    The row is found by its slug and its own ``delete_token``, not by the
    insert's answer: an insert can commit and still fail here when its answer
    is lost, and the token never matches another request's share.
    """
    slug = row["slug"]
    try:
        await fut
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":  # unique_violation: slug taken, no row
            return
        logger.error("Insert of share slug=%s failed after its request was cancelled: %s", slug, db_error(exc))
    try:
        removed = await asyncio.to_thread(
            lambda: get_admin_client()
            .table("shares")
            .delete()
            .eq("slug", slug)
            .eq("delete_token", row["delete_token"])
            .execute(),
        )
    except Exception as exc:
        logger.error(
            "Insert of share slug=%s was cancelled and the row could not be"
            " deleted (%s); a row may be kept.",
            slug,
            db_error(exc),
        )
        return
    if removed.data:
        logger.warning("Removed share slug=%s, cancelled before its upload.", slug)


async def insert_with_cancel_rollback(insert_call, *, row: dict):
    """Run `insert_call` in a thread; on a cancelled caller, leave no row.

    ``insert_call`` is a zero-argument callable (the site's shares insert) and
    ``row`` is what it inserts, with its slug and fresh ``delete_token``; the
    answer is returned and its ``Exception`` moves on to the site. On a
    ``CancelledError`` the row is removed in a task of its own, so a second
    cancel ends the wait here but not the removal.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(insert_call))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        undo = asyncio.create_task(_undo_insert(fut, row))
        _undo_tasks.add(undo)
        undo.add_done_callback(_undo_tasks.discard)
        await asyncio.shield(undo)
        raise


async def upload_with_cancel_rollback(
    upload_call,
    *,
    bucket: str,
    key: str,
    row_id: str,
    slug: str,
) -> None:
    """Run `upload_call` in a thread; on a cancelled caller, leave nothing.

    ``upload_call`` is a zero-argument callable (the site's storage upload).
    An ``Exception`` from it moves on to the site's own ``except Exception``
    branch, which keeps today's behaviour for a caller that is still there.
    A ``CancelledError`` from the await is handled here: wait for the thread
    through a shield, take the object down through the app's own remove, and
    only then delete the row; every failure keeps the row and re-raises the
    ``CancelledError``.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(upload_call))
    fut.add_done_callback(_retrieve_outcome)
    try:
        await asyncio.shield(fut)
    except asyncio.CancelledError as cancel:
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            logger.warning(
                "Upload for share slug=%s: its end was not awaited, the row is kept.",
                slug,
            )
            raise cancel
        except Exception:
            # The thread failed after the cancel: the key holds nothing or a
            # partial object. The remove below still runs — it is not an
            # error for a key that is not there.
            pass
        try:
            await asyncio.to_thread(
                lambda: get_admin_client().storage.from_(bucket).remove([key]),
            )
        except Exception as exc:
            logger.error(
                "Upload for share slug=%s was cancelled and the object could not"
                " be taken down (%s); the row is kept.",
                slug,
                type(exc).__name__,
            )
            raise cancel
        try:
            await asyncio.to_thread(
                lambda: get_admin_client().table("shares").delete().eq("id", row_id).execute(),
            )
        except Exception as exc:
            logger.error(
                "Upload for share slug=%s was cancelled and the row could not be"
                " deleted (%s); the row is kept.",
                slug,
                type(exc).__name__,
            )
            raise cancel
        logger.warning("Removed share slug=%s after its request was cancelled.", slug)
        raise cancel
