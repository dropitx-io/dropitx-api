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
it); the row is never deleted alone.
"""

from __future__ import annotations

import asyncio
import logging

from core.supabase import get_admin_client

logger = logging.getLogger(__name__)


def _retrieve_outcome(fut: asyncio.Future) -> None:
    """Read a future's outcome so a thread that fails unwatched never logs
    "exception was never retrieved"."""
    try:
        fut.exception()
    except asyncio.CancelledError:
        pass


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
