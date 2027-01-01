"""3B-2: the row-first create routes (rows 4-7: CLI upload, CLI text,
publish, encrypted) leave nothing behind on a partial failure, and a lost
insert reply no longer strands the slug (Kaito's 3B-2 plan, approved).

Red on 0e8a66b, measured: 10 failed, 6 passed. A lost insert reply answers
500 and strands the row (every retry for that slug gets 409) instead of
running to its end, and a failed put after the claim deletes the row but
leaves the stored object orphaned. The in-doubt re-read keeps the row and
logs the slug with a request id, which main does not. And the cancel
guard — written to pin the undo that was believed to exist — exposed a
real gap instead: on main the cancelled undo is cut short by a
re-delivered cancellation, leaving both the object and the row behind
(fixed in cancelled_upload.py, the undo runs in a task of its own now).
The guards that pass on main on purpose: the slug-taken 409, the plain
insert failure and row 7's put-failure removal, which main already does.

Rows without objects are NOT covered by the #79 leftover cleanup (the PR
says so): the kept in-doubt row holds its slug until its expires_at.
"""

from __future__ import annotations

import logging
import os
import re
import time

import pytest

from tests.conftest import act_as, unique_ip
from tests.test_create_route_undo import (
    cancel_during,
    insert_fault,
    put_stores_then_raises,
    wait_for,
)
from tests.test_e2ee import object_bytes, row_of
from tests.test_page_images import IMG_BYTES

_PNG = IMG_BYTES


def _snapshot(seed):
    """Everything this test could leave behind, before it starts."""
    bucket = seed.db.storage.from_("html-files")
    return {
        "objs": set(bucket.list(prefix="shares/")),
        "rows": {r["id"] for r in seed.db.table("shares").select("id").execute().data},
    }


def _back_to(seed, snap):
    """True once the bucket and the shares table hold exactly the snapshot —
    nothing added (and, for the undo tests, nothing of ours left)."""
    bucket = seed.db.storage.from_("html-files")
    return set(bucket.list(prefix="shares/")) == snap["objs"] and {
        r["id"] for r in seed.db.table("shares").select("id").execute().data
    } == snap["rows"]


def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ---------------------------------------------------------------------------
# Isolation: several tests complete real uploads by design; the delta goes
# at every test's end regardless of tracking (same shape as 3B-1's fixture).
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_strays_left_behind(seed):
    html = seed.db.storage.from_("html-files")
    prefixes = ("shares/", "public/thumbnails/")

    def _list(prefix: str) -> set:
        # MinIO can close the connection between the loop's containers
        # (measured): a snapshot that cannot be taken after three tries
        # simply starts empty — the deltas then over-remove, which is safe.
        for attempt in range(3):
            try:
                return set(html.list(prefix=prefix))
            except Exception:
                time.sleep(0.5)
        return set()

    before_objs = {p: _list(p) for p in prefixes}
    before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    yield
    try:
        for row in seed.db.table("shares").select("id").execute().data:
            if row["id"] not in before:
                try:
                    seed.db.table("shares").delete().eq("id", row["id"]).execute()
                except Exception:
                    pass
        for p in prefixes:
            delta = sorted(set(html.list(prefix=p)) - before_objs[p])
            if delta:
                try:
                    html.remove(delta)
                except Exception:
                    pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Row 4: POST /api/cli/upload
# ---------------------------------------------------------------------------

def test_cli_lost_row_reply_completes_and_answers_200(client, seed, monkeypatch):
    """The row insert commits but its reply is lost: the re-read finds the
    row, so the handler runs to its end and the share is complete."""
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post(
        "/api/cli/upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) == b"hello world"
    seed.adopt(slug)


def test_cli_lost_put_reply_removes_row_and_object(client, seed, monkeypatch):
    """The put stores the object and then raises: both the row and the
    stored object are gone — no orphan byte behind a dead link."""
    snap = _snapshot(seed)
    put_stores_then_raises(monkeypatch)
    resp = client.post(
        "/api/cli/upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert wait_for(lambda: _back_to(seed, snap)), "the object or the row stayed"


def test_cli_in_doubt_re_read_keeps_row_and_logs_it(client, seed, monkeypatch, caplog):
    """The insert commits, its reply is lost and the re-read fails: the row
    is kept (fail closed) and the log names the slug and a request id."""
    snap = _snapshot(seed)
    insert_fault(monkeypatch, "shares", "lost")
    # make the re-read's shares select raise, without touching the insert
    from core.db import QueryBuilder

    real_exec = QueryBuilder.execute

    def execute(qb):
        if qb._table == "shares" and qb._op == "select":
            raise ConnectionError("simulated: the re-read failed")
        return real_exec(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)
    with caplog.at_level(logging.ERROR, logger="app.internal.cli_upload"):
        resp = client.post(
            "/api/cli/upload",
            files={"file": ("a.txt", b"hello world", "text/plain")},
            headers=unique_ip(),
        )
    monkeypatch.undo()
    assert resp.status_code == 500
    new = {
        r["id"] for r in seed.db.table("shares").select("id").execute().data
    } - snap["rows"]
    assert len(new) == 1, "the kept row was removed"
    assert caplog.records, "nothing was logged"
    text = caplog.records[-1].getMessage()
    assert "slug=" in text and "request_id=" in text, text
    for row_id in new:
        seed.db.table("shares").delete().eq("id", row_id).execute()


def test_cli_slug_taken_answers_409_and_touches_nothing(client, seed):
    """A taken slug answers 409 before any write; the existing share and its
    object are untouched."""
    existing = seed.share(seed.user())
    bucket = seed.db.storage.from_("html-files")
    objs_before = set(bucket.list(prefix="shares/"))
    resp = client.post(
        "/api/cli/upload",
        files={"file": ("a.txt", b"other content", "text/plain")},
        data={"slug": existing["slug"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 409
    assert set(bucket.list(prefix="shares/")) == objs_before, "the existing object changed"


def test_cli_failed_row_insert_leaves_nothing(client, seed, monkeypatch):
    """A plain insert failure (no commit): nothing stored, nothing left."""
    snap = _snapshot(seed)
    insert_fault(monkeypatch, "shares", "fail")
    resp = client.post(
        "/api/cli/upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert wait_for(lambda: _back_to(seed, snap)), "something was left behind"


async def test_cli_cancelled_during_upload_removes_row_and_object(client, seed, monkeypatch):
    """A cancel during the object write: the undo takes both down. Red on
    0e8a66b — the undo there was cut short by a re-delivered cancellation
    and left both behind; fixed in cancelled_upload.py."""
    snap = _snapshot(seed)
    state = await cancel_during(
        monkeypatch, "shares/", 0, "POST", "/api/cli/upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    assert wait_for(lambda: _back_to(seed, snap)), "the object or the row stayed"


# ---------------------------------------------------------------------------
# Row 5: POST /api/cli/upload/text
# ---------------------------------------------------------------------------

def test_cli_text_lost_row_reply_completes_and_answers_200(client, seed, monkeypatch):
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post(
        "/api/cli/upload/text",
        data={"content": "hello from text"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) == b"hello from text"
    seed.adopt(slug)


def test_cli_text_lost_put_reply_removes_row_and_object(client, seed, monkeypatch):
    snap = _snapshot(seed)
    put_stores_then_raises(monkeypatch)
    resp = client.post(
        "/api/cli/upload/text",
        data={"content": "hello from text"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert wait_for(lambda: _back_to(seed, snap)), "the object or the row stayed"


def test_cli_text_slug_taken_answers_409_and_touches_nothing(client, seed):
    existing = seed.share(seed.user())
    bucket = seed.db.storage.from_("html-files")
    objs_before = set(bucket.list(prefix="shares/"))
    resp = client.post(
        "/api/cli/upload/text",
        data={"content": "other content", "slug": existing["slug"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 409
    assert set(bucket.list(prefix="shares/")) == objs_before


# ---------------------------------------------------------------------------
# Row 6: POST /api/publish
# ---------------------------------------------------------------------------

def test_publish_lost_row_reply_completes_and_answers_200(client, seed, monkeypatch):
    act_as(seed.user())
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post("/api/publish", json={"content": "<p>hello</p>"}, headers=unique_ip())
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    stored = object_bytes(seed.db.storage.from_("html-files"), row["storage_path"])
    assert stored is not None and b"<p>hello</p>" in stored
    seed.adopt(slug)


def test_publish_lost_put_reply_removes_row_and_object(client, seed, monkeypatch):
    act_as(seed.user())
    snap = _snapshot(seed)
    put_stores_then_raises(monkeypatch)
    resp = client.post("/api/publish", json={"content": "<p>hello</p>"}, headers=unique_ip())
    monkeypatch.undo()
    assert resp.status_code == 500
    assert wait_for(lambda: _back_to(seed, snap)), "the object or the row stayed"


def test_publish_slug_taken_answers_409_and_touches_nothing(client, seed):
    act_as(seed.user())
    existing = seed.share(seed.user())
    bucket = seed.db.storage.from_("html-files")
    objs_before = set(bucket.list(prefix="shares/"))
    resp = client.post(
        "/api/publish",
        json={"content": "<p>other</p>", "custom_slug": existing["slug"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 409
    assert set(bucket.list(prefix="shares/")) == objs_before


# ---------------------------------------------------------------------------
# Row 7: POST /api/encrypted
# ---------------------------------------------------------------------------

def test_encrypted_lost_row_reply_completes_and_answers_200(client, seed, monkeypatch):
    act_as(seed.user())
    container = b"DXE1" + os.urandom(200)
    dek = _b64url(os.urandom(60))
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    assert re.fullmatch(rf"shares/{slug}/[0-9a-f]{{32}}\.dxe", row["storage_path"])
    assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) == container
    seed.adopt(slug)


def test_encrypted_lost_put_reply_removes_row_and_container(client, seed, monkeypatch):
    """Row 7's put-failure path already takes both down (main's behaviour,
    kept — this pins it through the rework)."""
    act_as(seed.user())
    snap = _snapshot(seed)
    put_stores_then_raises(monkeypatch)
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", b"DXE1" + os.urandom(200), "application/octet-stream")},
        data={"dek_wrapped_owner": _b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert wait_for(lambda: _back_to(seed, snap)), "the container or the row stayed"


def test_encrypted_in_doubt_re_read_keeps_row_and_logs_it(client, seed, monkeypatch, caplog):
    act_as(seed.user())
    snap = _snapshot(seed)
    insert_fault(monkeypatch, "shares", "lost")
    from core.db import QueryBuilder

    real_exec = QueryBuilder.execute

    def execute(qb):
        if qb._table == "shares" and qb._op == "select":
            raise ConnectionError("simulated: the re-read failed")
        return real_exec(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)
    with caplog.at_level(logging.ERROR, logger="app.internal.e2ee"):
        resp = client.post(
            "/api/encrypted",
            files={"file": ("item.dxe", b"DXE1" + os.urandom(200), "application/octet-stream")},
            data={"dek_wrapped_owner": _b64url(os.urandom(60))},
            headers=unique_ip(),
        )
    monkeypatch.undo()
    assert resp.status_code == 500
    new = {
        r["id"] for r in seed.db.table("shares").select("id").execute().data
    } - snap["rows"]
    assert len(new) == 1, "the kept row was removed"
    assert caplog.records, "nothing was logged"
    text = caplog.records[-1].getMessage()
    assert "slug=" in text and "request_id=" in text, text
    for row_id in new:
        seed.db.table("shares").delete().eq("id", row_id).execute()


def test_encrypted_slug_taken_answers_409_and_touches_nothing(client, seed):
    act_as(seed.user())
    existing = seed.share(seed.user())
    bucket = seed.db.storage.from_("html-files")
    objs_before = set(bucket.list(prefix="shares/"))
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", b"DXE1" + os.urandom(200), "application/octet-stream")},
        data={"dek_wrapped_owner": _b64url(os.urandom(60)), "custom_slug": existing["slug"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 409
    assert set(bucket.list(prefix="shares/")) == objs_before
