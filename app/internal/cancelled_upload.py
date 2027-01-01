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
cleanup fails keeps its row (the objectless-row sweep removes a kept row
once its grace has passed unless a put for it is still registered as
running; the expiry sweep or the owner remove it later); a row whose upload
has started is never deleted alone. The undo waits
for the thread at most ``UPLOAD_UNDO_WAIT`` on the caller's clock; past the
cap it keeps the row (the row is the slug's claim on its key) and goes on
waiting in a task of its own, so a put that is slow can never land on a
slug another request has taken, and a cancelled caller never hangs on it.

The insert has the same hole one step earlier: a caller cancelled after the
insert commits and before its answer is back never reaches the upload, so
the row would stay with no file. ``insert_with_cancel_rollback`` closes it.
Nothing is stored at that point, so there the row alone is removed.

``remove_own_share_rows`` is also the undo of a multi-file or batch upload
that fails partway.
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


def _own_token(row: dict) -> str:
    """The row's ``delete_token``; without one, no delete can be sure that the
    share under this slug is the caller's own."""
    token = row.get("delete_token")
    if not token:
        raise ValueError("a share row needs its own delete_token")
    return token


async def _remove_own_share_row(row: dict) -> bool:
    """Delete the share this request made, found by its slug and its own
    ``delete_token``. True when there was one."""
    token = _own_token(row)
    removed = await asyncio.to_thread(
        lambda: get_admin_client()
        .table("shares")
        .delete()
        .eq("slug", row["slug"])
        .eq("delete_token", token)
        .execute(),
    )
    return bool(removed.data)


async def own_insert_state(client, row: dict) -> tuple[str, dict | None]:
    """Re-read whether this request's shares insert committed.

    Found by the row's slug and its own ``delete_token`` — a fresh token
    never matches another request's share. Answers ``"committed"`` with the
    stored row, ``"not_committed"`` when there is none, and ``"in_doubt"``
    when the re-read itself failed: the caller keeps the row and answers
    500, because removing a row that may have committed would strand a
    reader, and answering success without proof would strand the upload.
    """
    _own_token(row)
    try:
        found = await asyncio.to_thread(
            lambda: client.table("shares")
            .select("*")
            .eq("slug", row["slug"])
            .eq("delete_token", row["delete_token"])
            .execute(),
        )
    except Exception:
        return "in_doubt", None
    if found.data:
        return "committed", found.data[0]
    return "not_committed", None


async def remove_own_share_rows(rows: list[dict]) -> list[dict]:
    """Undo the shares of an upload that failed partway; the answer is the
    rows that could not be removed. Their files must stay: a share without its
    file is broken. A row whose insert failed belongs in ``rows`` too, because
    that insert can have committed."""
    kept = []
    for row in rows:
        try:
            await _remove_own_share_row(row)
        except Exception as exc:
            logger.error(
                "Share slug=%s of a failed upload could not be deleted (%s);"
                " its row may be kept, and its file is.",
                row["slug"],
                db_error(exc),
            )
            kept.append(row)
    return kept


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
        removed = await _remove_own_share_row(row)
    except Exception as exc:
        logger.error(
            "Insert of share slug=%s was cancelled and the row could not be"
            " deleted (%s); a row may be kept.",
            slug,
            db_error(exc),
        )
        return
    if removed:
        logger.warning("Removed share slug=%s, cancelled before its upload.", slug)


async def insert_with_cancel_rollback(insert_call, *, row: dict):
    """Run `insert_call` in a thread; on a cancelled caller, leave no row.

    ``insert_call`` is a zero-argument callable (the site's shares insert) and
    ``row`` is what it inserts, with its slug and fresh ``delete_token``; the
    answer is returned and its ``Exception`` moves on to the site. On a
    ``CancelledError`` the row is removed in a task of its own, so a second
    cancel ends the wait here but not the removal.
    """
    _own_token(row)
    fut = asyncio.ensure_future(asyncio.to_thread(insert_call))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        undo = asyncio.create_task(_undo_insert(fut, row))
        _undo_tasks.add(undo)
        undo.add_done_callback(_undo_tasks.discard)
        await asyncio.shield(undo)
        raise


UPLOAD_UNDO_WAIT = 10
"""Seconds the undo waits for a cancelled caller's upload thread."""

RUNNING_PUT_ROW_IDS: set[str] = set()
"""Row ids whose upload thread is in flight, in this process. The API runs
one uvicorn process, so one set covers every put: a sweep in the same
process checks it when it collects candidates and again right before each
delete, and never takes a row whose put can still land. An id enters before
the put thread starts and leaves only when the thread has settled — on the
cancel road when the undo that holds the claim has ended."""


def _release_running_put(row_id: str) -> None:
    RUNNING_PUT_ROW_IDS.discard(row_id)


SLUG_TAKEN_DETAIL = "Slug already taken — pick another; slugs free up when shares expire."
"""One sentence for every share-slug claim: the old words plus the harmless
pointer. No countdown, no data about the share holding the slug."""


async def _delete_share_row(row_id: str, slug: str) -> bool:
    """Delete a cancelled share's row by id; every failure keeps the row."""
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
        return False
    return True


async def _undo_upload(fut, *, bucket: str, key: str, row_id: str, slug: str) -> None:
    """Wait a cancelled caller's upload thread, then take the object and the
    row down. Runs in a task of its own: a cancellation that arrives twice
    would otherwise be re-delivered at this undo's next await, which used to
    cut it short and leave both the object and the row behind (measured on
    0e8a66b). A fresh task has no cancellation to deliver.

    The key is the slug's, so the row is the claim that keeps the key
    unwritable by anyone else: the slug is never free while a put for its
    key can still land. At the cap with the put still running, the undo
    therefore deletes nothing — it logs and goes on waiting for the thread
    (the cancelled caller stopped waiting at the cap; this task runs on in
    _undo_tasks). When the thread has settled, the order is the one every
    cancel undo ships: object first, then row. If the process stops while
    the undo waits, both leftovers are safe: with an object there is a
    complete share that expires or can be deleted by its owner; with no
    object the objectless-row sweep removes the row after 30 minutes."""
    try:
        await asyncio.wait([fut], timeout=UPLOAD_UNDO_WAIT)
    except Exception:
        pass
    if not fut.done():
        logger.warning(
            "Upload for share slug=%s was cancelled and its upload is still in"
            " flight after %s s; the row keeps the slug until the put settles.",
            slug,
            UPLOAD_UNDO_WAIT,
        )
        try:
            await fut
        except Exception:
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
        return
    if not await _delete_share_row(row_id, slug):
        return
    logger.warning("Removed share slug=%s after its request was cancelled.", slug)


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
    A ``CancelledError`` from the await is handled here: the undo takes the
    object down through the app's own remove and only then deletes the row
    — every failure keeps the row and is logged, and the caller's
    ``CancelledError`` re-raises. The caller waits for the undo at most
    ``UPLOAD_UNDO_WAIT``: if the put is still running at the cap, the row
    stays (it is the slug's claim on its key) and the undo goes on alone in
    ``_undo_tasks`` until the thread has settled.
    """
    RUNNING_PUT_ROW_IDS.add(row_id)
    fut = asyncio.ensure_future(asyncio.to_thread(upload_call))
    fut.add_done_callback(_retrieve_outcome)
    try:
        await asyncio.shield(fut)
    except asyncio.CancelledError as cancel:
        undo = asyncio.create_task(
            _undo_upload(fut, bucket=bucket, key=key, row_id=row_id, slug=slug)
        )
        _undo_tasks.add(undo)
        undo.add_done_callback(_undo_tasks.discard)
        undo.add_done_callback(lambda _fut: _release_running_put(row_id))
        try:
            await asyncio.wait([undo], timeout=UPLOAD_UNDO_WAIT)
        except asyncio.CancelledError:
            # The undo survives this re-delivery: it runs in its own task
            # and is kept alive in _undo_tasks until it is done.
            pass
        if not undo.done():
            logger.warning(
                "Upload for share slug=%s: its undo continues in the background.",
                slug,
            )
        raise cancel
    except Exception:
        # The put settled with a failure: the exception moves on to the
        # site's own failed-put handling, and the id leaves at the settle.
        _release_running_put(row_id)
        raise
    _release_running_put(row_id)
