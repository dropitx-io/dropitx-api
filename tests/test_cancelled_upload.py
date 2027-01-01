"""Regression tests: a cancelled upload leaves nothing behind (the four
row-first flows: cli_upload, cli_upload_text, publish, create_encrypted_share).

Driven with plain asyncio: the route function runs in ``asyncio.create_task``
and is cancelled with ``task.cancel()`` while ``StorageBucket.upload`` blocks
on a threading.Event. The brief warns against driving these through a test
client or anyio — a cancel scope cancels again and again inside its scope, so
the handler would always take the "second cancel" road. The first draft of
this file drove the routes through httpx's ASGI transport and did exactly
that: the helper logged "its end was not awaited" on a single cancel (the
brief was right; that draft was discarded).

On main all four kept the row (``asyncio.CancelledError`` is not an
``Exception``, so the rollback never ran).
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import secrets
import threading
import uuid

import pytest
from fastapi import HTTPException
from fastapi.datastructures import UploadFile
from starlette.requests import Request

from app.dependencies import User
from app.internal import cancelled_upload
from app.internal.cancelled_upload import insert_with_cancel_rollback
from app.internal.cli_upload import cli_upload, cli_upload_text
from app.internal.e2ee import AccountIdentity, create_encrypted_share
from app.internal.publish import PublishRequest, PublishResponse, publish
from core.db import QueryBuilder, StorageBucket, StorageRemoveError
from core.supabase import get_admin_client
from tests.conftest import seed  # noqa: F401 — fixtures come from conftest

LOG_NAME = "app.internal.cancelled_upload"


def _ip() -> str:
    """A fresh address per call: a fixed one meets the upload limit when the
    tests are repeated on the same database."""
    return f"10.{secrets.randbelow(256)}.{secrets.randbelow(256)}.{secrets.randbelow(256)}"


def _fake_request(ip: str) -> Request:
    return Request(
        scope={
            "type": "http",
            "client": (ip, 5000),
            "headers": [],
            "method": "POST",
            "path": "/",
            "query_string": b"",
        }
    )


class _Gate:
    """Holds a stubbed call in its thread: `entered` says the call is in there,
    `set` lets it go on."""

    def __init__(self):
        self.entered = threading.Event()
        self._open = threading.Event()

    def set(self):
        self._open.set()

    def wait(self, timeout):
        self.entered.set()
        return self._open.wait(timeout=timeout)


def _gate_upload(monkeypatch):
    """StorageBucket.upload blocks on the gate, then stores for real."""
    gate = _Gate()
    real_upload = StorageBucket.upload

    def blocking_upload(self, path, file, file_options=None):
        if not gate.wait(timeout=30):
            raise RuntimeError("the gate never opened")
        return real_upload(self, path, file, file_options=file_options)

    monkeypatch.setattr(StorageBucket, "upload", blocking_upload)
    return gate


def _fail_after_gate_upload(monkeypatch):
    gate = _Gate()

    def failing_upload(self, path, file, file_options=None):
        if not gate.wait(timeout=30):
            raise RuntimeError("the gate never opened")
        raise OSError("simulated storage failure after the cancel")

    monkeypatch.setattr(StorageBucket, "upload", failing_upload)
    return gate


def _gate_insert(monkeypatch):
    """The shares insert commits, and its answer is held until the gate opens."""
    gate = _Gate()
    real_execute = QueryBuilder.execute

    def held_execute(self):
        result = real_execute(self)
        if self._op == "insert" and self._table == "shares":
            if not gate.wait(timeout=30):
                raise RuntimeError("the gate never opened")
        return result

    monkeypatch.setattr(QueryBuilder, "execute", held_execute)
    return gate


def _row_for(slug: str):
    rows = get_admin_client().table("shares").select("*").eq("slug", slug).execute().data
    return rows[0] if rows else None


async def _row_at_gate(gate: _Gate, slug: str) -> dict:
    """Wait until the call is held at the gate, then read the row.

    Waiting for the row alone is a race: the row is visible as soon as the
    insert commits, which can be before the flow has moved on to its upload.
    """
    assert await asyncio.to_thread(gate.entered.wait, 10), "the call never reached the gate"
    row = _row_for(slug)
    assert row is not None, f"no share row for slug={slug} at the gate"
    return row


def _key_empty(key: str) -> bool:
    """The exact key holds no object. Prefix-based emptiness would let a
    longer sibling key stand in for the object."""
    return key not in get_admin_client().storage.from_("html-files").list(prefix=key)


def _read_back(key: str) -> bytes:
    return get_admin_client().storage.from_("html-files").download(key)


def _publish_call(user: User, slug: str, ip: str):
    async def run():
        return await publish(
            PublishRequest(content="<h1>cancelled</h1>", custom_slug=slug),
            _fake_request(ip),
            user=user,
        )

    return run


def _cli_text_call(slug: str, ip: str):
    async def run():
        return await cli_upload_text(
            _fake_request(ip),
            content="cancelled text",
            filename=None,
            password=None,
            expires=None,
            burn=False,
            slug=slug,
            x_api_key=None,
        )

    return run


def _cli_file_call(slug: str, ip: str):
    async def run():
        return await cli_upload(
            _fake_request(ip),
            file=UploadFile(file=io.BytesIO(b"<p>cancelled</p>"), filename="x.html"),
            password=None,
            expires=None,
            burn=False,
            slug=slug,
            x_api_key=None,
        )

    return run


def _e2ee_call(user: User, slug: str, ip: str):
    async def run():
        return await create_encrypted_share(
            _fake_request(ip),
            file=UploadFile(file=io.BytesIO(b"DXE1" + b"\x00" * 60), filename="x.dxe1"),
            dek_wrapped_owner=base64.urlsafe_b64encode(b"\x01" * 60).decode(),
            is_private=False,
            expires_in=None,
            burn_after_reading=False,
            one_time_download=False,
            password=None,
            max_downloads=None,
            custom_slug=slug,
            identity=AccountIdentity(user_id=user.id, key=None),
        )

    return run


async def _cancelled_x1(call, slug: str, gate, caplog) -> dict:
    """Start the call, cancel it while the upload blocks, release, await."""
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    task = asyncio.create_task(call())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    await asyncio.sleep(0.3)
    assert _row_for(slug) is not None, "the handler stopped waiting for its thread"
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is None
    assert _key_empty(row["storage_path"])
    assert slug in caplog.text
    return row


# ---------------------------------------------------------------------------
# X1 — cancelled, then the thread succeeds: nothing left (per flow)
# ---------------------------------------------------------------------------

async def test_x1_publish_cancelled_leaves_nothing(client, seed, monkeypatch, caplog):
    gate = _gate_upload(monkeypatch)
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    await _cancelled_x1(_publish_call(seed.user(), slug, _ip()), slug, gate, caplog)


async def test_x1_cli_text_cancelled_leaves_nothing(client, seed, monkeypatch, caplog):
    gate = _gate_upload(monkeypatch)
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    await _cancelled_x1(_cli_text_call(slug, _ip()), slug, gate, caplog)


async def test_x1_cli_file_cancelled_leaves_nothing(client, seed, monkeypatch, caplog):
    gate = _gate_upload(monkeypatch)
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    await _cancelled_x1(_cli_file_call(slug, _ip()), slug, gate, caplog)


async def test_x1_e2ee_cancelled_leaves_nothing(client, seed, monkeypatch, caplog):
    gate = _gate_upload(monkeypatch)
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    await _cancelled_x1(_e2ee_call(seed.user(), slug, _ip()), slug, gate, caplog)


# ---------------------------------------------------------------------------
# X2 — cancelled, then the thread fails: nothing left (publish)
# ---------------------------------------------------------------------------

async def test_x2_publish_cancelled_thread_fails_leaves_nothing(client, seed, monkeypatch, caplog):
    user = seed.user()
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    gate = _fail_after_gate_upload(monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    task = asyncio.create_task(_publish_call(user, slug, _ip())())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is None
    assert _key_empty(row["storage_path"])
    assert slug in caplog.text


# ---------------------------------------------------------------------------
# X3 — the cleanup fails: the row is kept (publish)
# ---------------------------------------------------------------------------

async def test_x3_publish_cancelled_cleanup_failure_keeps_the_row(client, seed, monkeypatch, caplog):
    user = seed.user()
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    gate = _gate_upload(monkeypatch)

    def failing_remove(self, paths):
        raise StorageRemoveError(self._bucket, list(paths))

    monkeypatch.setattr(StorageBucket, "remove", failing_remove)
    caplog.set_level(logging.ERROR, logger=LOG_NAME)
    task = asyncio.create_task(_publish_call(user, slug, _ip())())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is not None, "a failed cleanup must keep the row"
    assert slug in caplog.text
    # Leave the pair as the rule wants: clean both here for the test run.
    monkeypatch.undo()
    get_admin_client().storage.from_("html-files").remove([row["storage_path"]])
    get_admin_client().table("shares").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# X4 — a second cancel while the handler waits: the undo still runs (publish)
# ---------------------------------------------------------------------------

async def test_x4_publish_second_cancel_does_not_stop_the_undo(client, seed, monkeypatch, caplog):
    """A second cancel while the handler waits cannot strand the pair: the
    undo runs in a task of its own and finishes once the thread is out of
    its gate. (3B-2 reworded X4: the short-circuit it pinned — row kept,
    'its end was not awaited' — was the bug the cancel guard in
    test_row_first_create_undo.py caught; red on 0e8a66b.)"""
    user = seed.user()
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    gate = _gate_upload(monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    task = asyncio.create_task(_publish_call(user, slug, _ip())())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    await asyncio.sleep(0.3)  # the handler now waits for the thread
    task.cancel()  # the second cancel, as at the end of a graceful shutdown
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()  # release the stub; the undo takes the pair down
    for _ in range(50):
        if _row_for(slug) is None:
            break
        await asyncio.sleep(0.2)
    assert _row_for(slug) is None, "the second cancel stranded the row"
    bucket = get_admin_client().storage.from_("html-files")
    for _ in range(50):
        if not bucket.list(prefix=row["storage_path"]):
            break
        await asyncio.sleep(0.2)
    assert not bucket.list(prefix=row["storage_path"]), "the second cancel left the object"


# ---------------------------------------------------------------------------
# X5 — cancelled after the insert commits, before its answer is back: the
# upload never starts and the row goes (per flow)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flow", ["publish", "cli_text", "cli_file", "e2ee"])
async def test_x5_cancelled_at_the_insert_leaves_nothing(flow, client, seed, monkeypatch, caplog):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    call = {
        "publish": lambda: _publish_call(seed.user(), slug, _ip()),
        "cli_text": lambda: _cli_text_call(slug, _ip()),
        "cli_file": lambda: _cli_file_call(slug, _ip()),
        "e2ee": lambda: _e2ee_call(seed.user(), slug, _ip()),
    }[flow]()
    uploads = []
    monkeypatch.setattr(StorageBucket, "upload", lambda self, path, *a, **k: uploads.append(path))
    gate = _gate_insert(monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    task = asyncio.create_task(call())
    await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is None, "a share row with no file was left behind"
    assert uploads == []
    assert slug in caplog.text


# ---------------------------------------------------------------------------
# X6 — a second cancel at the insert: the row still goes (publish)
# ---------------------------------------------------------------------------

async def test_x6_second_cancel_at_the_insert_still_removes_the_row(client, seed, monkeypatch):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    call = _publish_call(seed.user(), slug, _ip())
    gate = _gate_insert(monkeypatch)
    task = asyncio.create_task(call())
    await _row_at_gate(gate, slug)
    task.cancel()
    await asyncio.sleep(0.1)  # the handler now waits for the insert
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    for _ in range(50):
        if _row_for(slug) is None:
            break
        await asyncio.sleep(0.1)
    assert _row_for(slug) is None, "a share row with no file was left behind"


# ---------------------------------------------------------------------------
# X7 — cancelled at the insert and the delete fails: the row is kept and the
# log names it (publish)
# ---------------------------------------------------------------------------

async def test_x7_cancelled_at_the_insert_failed_delete_is_logged(client, seed, monkeypatch, caplog):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    call = _publish_call(seed.user(), slug, _ip())
    gate = _gate_insert(monkeypatch)
    held_execute = QueryBuilder.execute

    def failing_delete(self):
        if self._op == "delete" and self._table == "shares":
            raise RuntimeError("simulated database failure")
        return held_execute(self)

    monkeypatch.setattr(QueryBuilder, "execute", failing_delete)
    caplog.set_level(logging.ERROR, logger=LOG_NAME)
    task = asyncio.create_task(call())
    await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is not None
    assert slug in caplog.text
    monkeypatch.undo()
    get_admin_client().table("shares").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# X8 — cancelled at the insert, and the insert itself fails: the failure is
# logged and no row stays, also when it had committed (per flow)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("committed", [True, False], ids=["committed", "not_committed"])
@pytest.mark.parametrize("flow", ["publish", "cli_text", "cli_file", "e2ee"])
async def test_x8_cancelled_at_a_failing_insert(flow, committed, client, seed, monkeypatch, caplog):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    call = {
        "publish": lambda: _publish_call(seed.user(), slug, _ip()),
        "cli_text": lambda: _cli_text_call(slug, _ip()),
        "cli_file": lambda: _cli_file_call(slug, _ip()),
        "e2ee": lambda: _e2ee_call(seed.user(), slug, _ip()),
    }[flow]()
    gate = _Gate()
    real_execute = QueryBuilder.execute

    def lost_answer(self):
        if self._op != "insert" or self._table != "shares":
            return real_execute(self)
        if committed:
            real_execute(self)
        gate.wait(timeout=30)
        raise ConnectionError("simulated lost answer")

    monkeypatch.setattr(QueryBuilder, "execute", lost_answer)
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    task = asyncio.create_task(call())
    assert await asyncio.to_thread(gate.entered.wait, 10), "the call never reached the gate"
    assert (_row_for(slug) is not None) is committed
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is None, "a share row with no file was left behind"
    assert "ConnectionError" in caplog.text and slug in caplog.text
    assert ("Removed share" in caplog.text) is committed


# ---------------------------------------------------------------------------
# X9 — cancelled while the insert finds the slug taken: the other share, which
# holds the slug, is not touched (publish)
# ---------------------------------------------------------------------------

async def test_x9_cancelled_at_a_taken_slug_keeps_the_other_share(client, seed, monkeypatch):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    gate = _Gate()
    real_execute = QueryBuilder.execute
    other = {}

    def lose_the_race(self):
        if self._op == "insert" and self._table == "shares" and not other:
            other.update(slug=slug, storage_path=f"other/{slug}", delete_token=secrets.token_hex(16))
            get_admin_client().table("shares").insert(dict(other)).execute()
            gate.wait(timeout=30)
        return real_execute(self)

    call = _publish_call(seed.user(), slug, _ip())
    monkeypatch.setattr(QueryBuilder, "execute", lose_the_race)
    task = asyncio.create_task(call())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) == row
    get_admin_client().table("shares").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# X10 — cancelled at an insert that failed for another reason than a taken
# slug, while another share holds the slug: only the delete token tells the
# two apart, and the other share stays (publish)
# ---------------------------------------------------------------------------

async def test_x10_the_undo_never_removes_another_share(client, seed, monkeypatch):
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    gate = _Gate()
    real_execute = QueryBuilder.execute

    def other_share_then_failure(self):
        if self._op == "insert" and self._table == "shares" and self._payload.get("storage_path") != "other":
            get_admin_client().table("shares").insert(
                {"slug": slug, "storage_path": "other", "delete_token": secrets.token_hex(16)}
            ).execute()
            gate.wait(timeout=30)
            raise ConnectionError("simulated failure, not a taken slug")
        return real_execute(self)

    call = _publish_call(seed.user(), slug, _ip())
    monkeypatch.setattr(QueryBuilder, "execute", other_share_then_failure)
    task = asyncio.create_task(call())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) == row, "the undo removed another request's share"
    get_admin_client().table("shares").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# X11 — a row without its own delete token is refused before the insert
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("row", [{"delete_token": ""}, {"delete_token": None}, {}], ids=["empty", "none", "missing"])
async def test_x11_a_row_without_a_delete_token_is_refused(row):
    calls = []
    with pytest.raises(ValueError, match="delete_token"):
        await insert_with_cancel_rollback(lambda: calls.append(1), row={"slug": "cx-no-token", **row})
    assert calls == []

# ---------------------------------------------------------------------------
# X13/X14 — cancelled, and the put outlives the undo's wait cap. The key is
# the slug's and the put has upsert, so the row is the claim that keeps the
# key unwritable by anyone else: at the cap the row stays, the cancelled
# caller stops waiting, and the undo goes on alone until the put settles
# (publish)
# ---------------------------------------------------------------------------

async def _wait_row_gone(slug: str) -> None:
    deadline = asyncio.get_event_loop().time() + 10
    while _row_for(slug) is not None and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.1)
    assert _row_for(slug) is None, f"the row for slug={slug} outlived its settled put"


async def test_x13_a_put_running_past_the_cap_keeps_the_slug_claimed(client, seed, monkeypatch, caplog):
    """The cap bounds the cancelled caller's wait, not the claim. At the cap
    with the put still running, the row stays — so a second publish on the
    slug answers 409 — and the undo goes on alone: when the put settles it
    removes the object and then the row, and the slug becomes free. A share
    taken after that serves only its own content, never the cancelled one.

    Red on 14179ef and on 8e034cb: the cap deleted the row while the put
    ran, the second publish took the slug (200), and A's late put landed
    under B's claim."""
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    # raising=False: on the pre-PR-B heads the constant does not exist and
    # the fixed 10 s cap applies, so this goes red on the behaviour itself.
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    gate = _gate_upload(monkeypatch)

    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task_a = asyncio.create_task(_publish_call(seed.user(), slug, _ip())())
    row = await _row_at_gate(gate, slug)

    task_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_a
    assert _row_for(slug) is not None, "the cap deleted the row while the put ran"

    # The route is called directly here, so its 409 arrives raised.
    with pytest.raises(HTTPException) as taken_slug:
        await _publish_call(seed.user(), slug, _ip())()
    assert taken_slug.value.status_code == 409, taken_slug.value.detail
    assert taken_slug.value.detail == (
        "Slug already taken — pick another; slugs free up when shares expire."
    ), taken_slug.value.detail

    gate.set()
    await _wait_row_gone(slug)
    assert _key_empty(row["storage_path"]), "the settled put's object stayed behind with no row"

    taken = await publish(
        PublishRequest(content="<h1>the next share</h1>", custom_slug=slug),
        _fake_request(_ip()),
        user=seed.user(),
    )
    assert isinstance(taken, PublishResponse), taken
    assert _read_back(row["storage_path"]) == b"<h1>the next share</h1>", (
        f"a share taken after the cancel serves someone else's content: {_read_back(row['storage_path'])!r}"
    )
    assert slug in caplog.text


async def test_x14_a_put_failing_after_the_cap_still_takes_the_row_down(client, seed, monkeypatch, caplog):
    """Same road as X13 with the put failing when it finally runs: the undo
    removes the object (nothing landed), then the row, and nothing stays.

    Red on 14179ef and on 8e034cb: the cap deleted the row before the put
    failed — the claim was dropped while a put for the key could still
    run."""
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    gate = _fail_after_gate_upload(monkeypatch)

    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task = asyncio.create_task(_publish_call(seed.user(), slug, _ip())())
    row = await _row_at_gate(gate, slug)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is not None, "the cap deleted the row while the put ran"

    gate.set()
    await _wait_row_gone(slug)
    assert _key_empty(row["storage_path"]), "an object stayed behind the failed put"
    assert slug in caplog.text
