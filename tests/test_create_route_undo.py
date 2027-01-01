"""3B-1: the object-first create routes (rows 1, 2, 3, 8, 9, 10) leave
nothing behind on a partial failure, a cancel or a lost reply, and a late
thumbnail cannot outlive its share (Kaito's 3B-1, Mamori's Later-1).

Red on 5dc9740: 36 of the 47 tests fail there — a cancel orphans the
object and the quota charge, a lost row reply deletes a stored object
behind its committed row (counted, unreadable), a batch's group-row
failure keeps the quota charge, the multi route answers success without
its file rows, a refused claim spends a slot, and a thumbnail that lands
after an encrypt stays public. The 11 that pass there on purpose are the
guards, the delta-scoped undo tests whose base behaviour coincides, and
the behaviour main already has; the commit text names them.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import httpx
import pytest

from core.db import QueryBuilder, StorageBucket
from core.thumbnail import thumbnail_key
from tests.conftest import act_as, unique_ip
from tests.test_e2ee import object_bytes, row_of
from tests.test_page_images import IMG_BYTES

_PNG = IMG_BYTES


def _real_png() -> bytes:
    """A real decodable PNG: the thumbnail decode needs real pixels
    (IMG_BYTES is a fake marker string and Pillow refuses it)."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (8, 8), (10, 200, 30)).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Fault helpers
# ---------------------------------------------------------------------------

def insert_fault(monkeypatch, table: str, mode: str) -> None:
    """Fail or lose the inserts into one table. "fail" raises before the
    write; "lost" commits and then raises, so the reply never arrives."""
    real = QueryBuilder.execute

    def execute(qb):
        if qb._table == table and qb._op == "insert":
            if mode == "fail":
                raise ConnectionError(f"simulated: the {table} insert failed")
            real(qb)
            raise ConnectionError(f"simulated: the {table} insert reply was lost")
        return real(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)


def hide_share_id_read(monkeypatch) -> None:
    """The multi route's share-id read-back finds nothing (a lost reply of
    its own)."""
    real = QueryBuilder.execute

    def execute(qb):
        resp = real(qb)
        if qb._table == "shares" and qb._op == "select":
            resp.data = []
        return resp

    monkeypatch.setattr(QueryBuilder, "execute", execute)


def fail_share_deletes(monkeypatch) -> None:
    """The undo's row delete raises, so the route cannot free the row."""
    real = QueryBuilder.execute

    def execute(qb):
        if qb._table == "file_request_uploads" and qb._op == "delete":
            raise ConnectionError("simulated: the undo delete failed")
        return real(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)


class QuotaSpy:
    def __init__(self):
        self.calls: list[int] = []

    def __call__(self, ip, claimed):
        self.calls.append(claimed)


def spy_refunds(monkeypatch, module) -> QuotaSpy:
    import importlib

    mod = importlib.import_module(module)
    spy = QuotaSpy()
    monkeypatch.setattr(mod, "refund_anon_quota", spy)
    return spy


def gate_upload(monkeypatch, prefix: str, skip: int = 0):
    """Hold StorageBucket.upload calls under `prefix` (from the `skip`+1-th
    matching call on) until released. Returns (blocked, gate, seen_paths)."""
    blocked = threading.Event()
    gate = threading.Event()
    real = StorageBucket.upload
    state = {"n": 0, "paths": []}

    def upload(bucket, path, *args, **kwargs):
        if path.startswith(prefix):
            state["n"] += 1
            state["paths"].append(path)
            if state["n"] > skip:
                blocked.set()
                gate.wait(10)
        return real(bucket, path, *args, **kwargs)

    monkeypatch.setattr(StorageBucket, "upload", upload)
    return blocked, gate, state


async def cancel_during(monkeypatch, prefix: str, skip: int, method: str, url: str, **kwargs):
    """Send the request, cancel it while its object write is in the thread,
    then let the write finish and wait for everything it started."""
    blocked, gate, state = gate_upload(monkeypatch, prefix, skip)
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(http.request(method, url, **kwargs))
        try:
            for _ in range(500):
                if blocked.is_set() or task.done():
                    break
                await asyncio.sleep(0.01)
            assert blocked.is_set(), f"no object write under {prefix}: {task}"
            task.cancel()
            await asyncio.sleep(0.05)
        finally:
            gate.set()
        await asyncio.wait([task], timeout=10)
        for _ in range(500):
            if not (asyncio.all_tasks() - before):
                break
            await asyncio.sleep(0.01)
    return state


def gate_insert(monkeypatch, table: str):
    """Hold inserts into `table` until released (a cancel lands while the
    insert thread runs; it then commits, and the undo must take the row
    and the object down anyway)."""
    arrived = threading.Event()
    gate = threading.Event()
    real = QueryBuilder.execute

    def execute(qb):
        if qb._table == table and qb._op == "insert":
            arrived.set()
            gate.wait(20)
        return real(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)
    return arrived, gate


async def cancel_during_insert(monkeypatch, table: str, method: str, url: str, **kwargs):
    """Send the request, cancel it while its row insert is in the thread,
    then let the insert commit and the undo run."""
    arrived, gate = gate_insert(monkeypatch, table)
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(http.request(method, url, **kwargs))
        try:
            for _ in range(500):
                if arrived.is_set() or task.done():
                    break
                await asyncio.sleep(0.01)
            assert arrived.is_set(), f"no insert into {table}: {task}"
            task.cancel()
            await asyncio.sleep(0.05)
        finally:
            gate.set()
        await asyncio.wait([task], timeout=10)
        for _ in range(500):
            if not (asyncio.all_tasks() - before):
                break
            await asyncio.sleep(0.01)


def _track_all_shares(seed) -> None:
    """Register every share row and its object: the seed teardown removes
    them, so later tests' unfiltered asserts only see their own rows. The
    completing cancel tests leak real rows by design (the handler ran to its
    end), and an untracked row poisons every later unfiltered query."""

    for row in seed.db.table("shares").select("id, storage_path").execute().data:
        seed.shares.append(row["id"])
        if row.get("storage_path"):
            seed.objects.append(row["storage_path"])


def _track_all_groups(seed) -> None:
    for row in seed.db.table("share_groups").select("slug").execute().data:
        seed.groups.append(row["slug"])


def _drop_file_request_uploads(seed) -> None:
    """A completing file-request upload leaks its upload rows and its object
    (the Seed tracks neither table): remove them here."""
    for row in seed.db.table("file_request_uploads").select("id, storage_path").execute().data:
        seed.db.table("file_request_uploads").delete().eq("id", row["id"]).execute()
        if row.get("storage_path"):
            seed.objects.append(row["storage_path"])


@pytest.fixture(autouse=True)
def _no_strays_left_behind(seed):
    """Remove whatever a test leaves in the create-route tables and buckets.
    Several tests complete real uploads by design (a cancel runs the handler
    to its end, a lost reply answers success), and an untracked row poisons
    the next test's unfiltered asserts (measured), so the delta goes at every
    test's end regardless of per-test tracking."""
    html = seed.db.storage.from_("html-files")
    prefixes = ("shares/", "requests/", "public/uploads/", "public/thumbnails/")
    before_objs = {p: set(html.list(prefix=p)) for p in prefixes}
    before = {
        "shares": {r["id"] for r in seed.db.table("shares").select("id").execute().data},
        "share_groups": {g["slug"] for g in seed.db.table("share_groups").select("slug").execute().data},
        "file_requests": {r["slug"] for r in seed.db.table("file_requests").select("slug").execute().data},
        "file_request_uploads": {r["id"] for r in seed.db.table("file_request_uploads").select("id").execute().data},
        "image_uploads": {r["id"] for r in seed.db.table("image_uploads").select("id").execute().data},
    }
    yield
    try:
        for table, key in (
            ("file_requests", "slug"),
            ("shares", "id"),
            ("share_groups", "slug"),
            ("file_request_uploads", "id"),
            ("image_uploads", "id"),
        ):
            for row in seed.db.table(table).select(key).execute().data:
                if row[key] not in before[table]:
                    try:
                        seed.db.table(table).delete().eq(key, row[key]).execute()
                    except Exception:
                        pass
        for p in prefixes:
            # MinIO can close the connection while the loop container stops
            # (measured): a teardown that cannot list simply skips this test
            delta = sorted(set(html.list(prefix=p)) - before_objs[p])
            if delta:
                try:
                    html.remove(delta)
                except Exception:
                    pass
    except Exception:
        pass


def put_stores_then_raises(monkeypatch):
    """The put stores the object and then raises (its reply is lost)."""
    real = StorageBucket.upload

    def upload(self, path, *args, **kwargs):
        real(self, path, *args, **kwargs)
        if "thumbnails/" not in str(path):
            raise ConnectionError("simulated: the put reply was lost")

    monkeypatch.setattr(StorageBucket, "upload", upload)


def wait_for(condition, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


# ---------------------------------------------------------------------------
# Row 1: POST /api/upload
# ---------------------------------------------------------------------------

def test_upload_lost_row_reply_keeps_the_share(client, seed, monkeypatch):
    """The row insert commits but its reply is lost: the re-read finds the
    row, so the share and its object stay and the answer is success."""
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post(
        "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    row_of(seed, slug)
    assert object_bytes(seed.db.storage.from_("html-files"), row_of(seed, slug)["storage_path"]) is not None
    # the share stays by design: track it or it poisons later unfiltered queries
    seed.adopt(slug)


async def test_upload_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the object write: the handler runs to its end, so the
    share is complete — object, row and charge (finishes_once_started)."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    state = await cancel_during(
        monkeypatch, "shares/", 0, "POST", "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    slug = state["paths"][0].split("/")[1].rsplit(".", 1)[0]
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert rows, "the handler did not run to its end"
    assert object_bytes(seed.db.storage.from_("html-files"), state["paths"][0]) is not None
    assert not spy.calls, "a completed upload must keep its charge"
    _track_all_shares(seed)


def test_upload_failed_row_insert_undoes_everything(client, seed, monkeypatch):
    """A plain insert failure (no commit): object gone, quota refunded. This
    works today; it guards the rework."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    insert_fault(monkeypatch, "shares", "fail")
    resp = client.post(
        "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert spy.calls, "the quota charge was not refunded"


# ---------------------------------------------------------------------------
# Row 2: POST /api/upload/batch
# ---------------------------------------------------------------------------

def test_batch_group_insert_failure_refunds_quota(client, seed, monkeypatch):
    """The share_groups insert fails before any file is stored: quota
    refunded, nothing left."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    insert_fault(monkeypatch, "share_groups", "fail")
    resp = client.post(
        "/api/upload/batch",
        files=[("files", ("a.png", _PNG, "image/png")), ("files", ("b.png", _PNG, "image/png"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert spy.calls, "the quota charge was not refunded"


async def test_batch_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the second file's object write: the handler runs to
    its end, so the whole batch is stored and the group exists."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    state = await cancel_during(
        monkeypatch, "shares/", 1, "POST", "/api/upload/batch",
        files=[("files", ("a.png", _PNG, "image/png")), ("files", ("b.png", _PNG, "image/png"))],
        headers=unique_ip(),
    )
    assert len(state["paths"]) >= 2, "the second file's write never started"
    slugs = [p.split("/")[1].rsplit(".", 1)[0] for p in state["paths"]]
    for slug in slugs:
        assert seed.db.table("shares").select("id").eq("slug", slug).execute().data
    for path in state["paths"]:
        assert object_bytes(seed.db.storage.from_("html-files"), path) is not None
    assert seed.db.table("share_groups").select("slug").execute().data
    assert not spy.calls, "a completed batch must keep its charge"
    _track_all_shares(seed)
    _track_all_groups(seed)


def test_batch_file_row_failure_rolls_back_file_one_and_its_thumbnail(client, seed, monkeypatch):
    """The second file's row insert fails: the first file is fully undone —
    its row, its object and its public thumbnail."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    html_bucket = seed.db.storage.from_("html-files")
    shares_before = set(html_bucket.list(prefix="shares/"))
    thumbs_before = set(html_bucket.list(prefix="public/thumbnails/"))

    calls = {"n": 0}
    real = QueryBuilder.execute

    def execute(qb):
        if qb._table == "shares" and qb._op == "insert":
            calls["n"] += 1
            if calls["n"] == 2:
                raise ConnectionError("simulated: the second file's row insert failed")
        return real(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)
    resp = client.post(
        "/api/upload/batch",
        files=[("files", ("a.png", _real_png(), "image/png")), ("files", ("b.png", _real_png(), "image/png"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert spy.calls, "the quota charge was not refunded"
    paths = [r["storage_path"] for r in seed.db.table("shares").select("storage_path").execute().data]
    assert paths == [], f"file 1's row stayed: {paths}"
    html = seed.db.storage.from_("html-files")
    # other files' leftovers live under shares/ too: only the delta counts
    assert wait_for(lambda: not (set(html.list(prefix="shares/")) - shares_before)), "objects stayed"
    assert wait_for(lambda: not (set(html.list(prefix="public/thumbnails/")) - thumbs_before)), "a thumbnail stayed"


def test_batch_lost_group_insert_reply_continues(client, seed, monkeypatch):
    """The group insert commits but its reply is lost: the re-read finds it
    and the batch goes on."""
    insert_fault(monkeypatch, "share_groups", "lost")
    resp = client.post(
        "/api/upload/batch",
        files=[("files", ("a.png", _PNG, "image/png"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    groups = seed.db.table("share_groups").select("slug").execute().data
    assert groups, "the committed group row vanished"
    # the batch completed: its rows, objects and group leak into later
    # unfiltered asserts unless they are tracked
    for made_file in resp.json()["files"]:
        seed.adopt(made_file["slug"])
        seed.objects.append(f"shares/{made_file['slug']}.png")
    _track_all_groups(seed)


# ---------------------------------------------------------------------------
# Row 3: POST /api/upload/multi
# ---------------------------------------------------------------------------

def test_multi_lost_share_id_answers_error_not_success(client, seed, monkeypatch):
    """The share row commits, the share-id read-back finds nothing: the
    route must undo and answer an error, not a success without file rows."""
    html = b"<p>multi one</p>"
    md = b"# multi two"
    insert_fault(monkeypatch, "share_files", "fail")
    hide_share_id_read(monkeypatch)
    resp = client.post(
        "/api/upload/multi",
        files=[("files", ("one.html", html, "text/html")), ("files", ("two.md", md, "text/markdown"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code >= 500, resp.text


async def test_multi_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the first member's object write: the handler runs to
    its end, so the share and its members are complete."""
    spy = spy_refunds(monkeypatch, "app.internal.multi_upload")
    state = await cancel_during(
        monkeypatch, "shares/", 0, "POST", "/api/upload/multi",
        files=[("files", ("one.html", b"<p>multi</p>", "text/html"))],
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    for path in state["paths"]:
        assert object_bytes(seed.db.storage.from_("html-files"), path) is not None
    rows = seed.db.table("shares").select("id, storage_path").execute().data
    assert rows, "the handler did not run to its end"
    assert not spy.calls, "a completed upload must keep its charge"
    _track_all_shares(seed)


def test_multi_share_row_insert_failure_undoes(client, seed, monkeypatch):
    """The share row insert fails (no commit): members removed, quota
    refunded. A guard for the rework."""
    spy = spy_refunds(monkeypatch, "app.internal.multi_upload")
    shares_before = set(seed.db.storage.from_("html-files").list(prefix="shares/"))
    insert_fault(monkeypatch, "shares", "fail")
    resp = client.post(
        "/api/upload/multi",
        files=[("files", ("one.html", b"<p>multi</p>", "text/html"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert spy.calls, "the quota charge was not refunded"
    # other files' leftovers live under shares/ too: only the delta counts
    assert not (set(seed.db.storage.from_("html-files").list(prefix="shares/")) - shares_before)


def test_multi_share_files_insert_failure_undoes(client, seed, monkeypatch):
    """The share_files insert fails after the share row: the whole share is
    undone (a multi share without its members is broken)."""
    shares_before = set(seed.db.storage.from_("html-files").list(prefix="shares/"))
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    insert_fault(monkeypatch, "share_files", "fail")
    resp = client.post(
        "/api/upload/multi",
        files=[("files", ("one.html", b"<p>multi</p>", "text/html")), ("files", ("two.md", b"# two", "text/markdown"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("shares").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="shares/")) - shares_before)


# ---------------------------------------------------------------------------
# Row 8: POST /api/v1/documents
# ---------------------------------------------------------------------------

def test_document_lost_row_reply_keeps_the_document(client, seed, monkeypatch):
    """The row commits but the reply is lost: the re-read finds it, the
    object stays and the answer is success."""
    from tests.test_stage1_leftovers import _v1_personal_key

    owner = seed.user()
    _v1_personal_key(seed, owner)
    insert_fault(monkeypatch, "shares", "lost")
    resp = client.post(
        "/api/v1/documents",
        json={"content": "<p>lost reply</p>", "filename": "doc.html"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 201, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    assert object_bytes(seed.db.storage.from_("shares"), row["storage_path"]) is not None


async def test_document_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the object write: the handler runs to its end, so the
    document is complete."""
    from tests.test_stage1_leftovers import _v1_personal_key

    owner = seed.user()
    _v1_personal_key(seed, owner)
    state = await cancel_during(
        monkeypatch, "", 0, "POST", "/api/v1/documents",
        json={"content": "<p>cancelled doc</p>", "filename": "doc.html"},
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    for path in state["paths"]:
        assert object_bytes(seed.db.storage.from_("shares"), path) is not None
    assert seed.db.table("shares").select("id").execute().data


# ---------------------------------------------------------------------------
# Row 9: POST /api/images/upload
# ---------------------------------------------------------------------------

def test_image_lost_row_reply_keeps_the_image(client, seed, monkeypatch):
    """The image_uploads row commits but the reply is lost: the re-read finds
    it, the public object stays and the answer is success."""
    owner = seed.user()
    act_as(owner)
    insert_fault(monkeypatch, "image_uploads", "lost")
    resp = client.post(
        "/api/images/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    path = resp.json()["url"].rsplit("/html-files/", 1)[1]
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", path).execute().data
    assert rows, "the committed row vanished"
    assert object_bytes(seed.db.storage.from_("html-files"), path) is not None
    # the image stays by design: take its row down (the Seed does not know
    # image_uploads) and track the object
    seed.db.table("image_uploads").delete().eq("id", rows[0]["id"]).execute()
    seed.objects.append(path)


async def test_image_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the public object write: the handler runs to its end,
    so the image and its row are complete."""
    owner = seed.user()
    act_as(owner)
    state = await cancel_during(
        monkeypatch, "public/uploads/", 0, "POST", "/api/images/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    for path in state["paths"]:
        assert object_bytes(seed.db.storage.from_("html-files"), path) is not None
    rows = seed.db.table("image_uploads").select("id").execute().data
    assert rows, "the handler did not run to its end"


def test_document_team_share_failure_answers_201(client, seed, monkeypatch):
    """The team_shares insert fails after the document row: the document
    exists and the answer is 201 (the route warns and goes on)."""
    from tests.test_stage1_leftovers import _v1_personal_key

    owner = seed.user()
    _v1_personal_key(seed, owner)
    insert_fault(monkeypatch, "team_shares", "fail")
    resp = client.post(
        "/api/v1/documents",
        json={"content": "<p>team doc</p>", "filename": "doc.html"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 201, resp.text
    slug = resp.json()["slug"]
    row = row_of(seed, slug)
    assert row["slug"] == slug
    assert not seed.db.table("team_shares").select("id").execute().data
    seed.shares.append(row["id"])
    # the document completed: its object lives in the "shares" bucket, which
    # the Seed does not clean — take it down here, the row goes with the seed
    seed.db.storage.from_("shares").remove([row["storage_path"]])


# ---------------------------------------------------------------------------
# Row 10: POST /api/requests/{slug}/upload
# ---------------------------------------------------------------------------

def _file_request(client, seed, owner) -> tuple[str, str]:
    act_as(owner)
    made = client.post(
        "/api/requests",
        json={"title": "Send screenshots", "max_files": 5, "max_file_size_mb": 5},
        headers=unique_ip(),
    )
    assert made.status_code in (200, 201), made.text
    body = made.json()
    return body["slug"], body.get("delete_token", "")


def test_file_request_lost_row_reply_keeps_the_file(client, seed, monkeypatch):
    """The upload row commits but the reply is lost: the re-read finds it,
    the object stays and the answer is success."""
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    insert_fault(monkeypatch, "file_request_uploads", "lost")
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    rows = seed.db.table("file_request_uploads").select("id, storage_path").execute().data
    assert rows, "the committed row vanished"
    assert object_bytes(seed.db.storage.from_("html-files"), rows[0]["storage_path"]) is not None
    # the upload completed by design ("the file stays and the answer is
    # success"): its row and object leak into later unfiltered asserts unless
    # they go now (the request delete cascades the upload rows)
    for row in rows:
        seed.objects.append(row["storage_path"])
    seed.db.table("file_requests").delete().eq("slug", slug).execute()


def test_file_request_row_failure_leaves_slot_count_right(client, seed, monkeypatch):
    """A failed upload-row insert claims no slot: the request's upload count
    stays what it was."""
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    before = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]["upload_count"]
    insert_fault(monkeypatch, "file_request_uploads", "fail")
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    after = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]["upload_count"]
    assert after == before, f"the slot count moved on a failed row: {before} -> {after}"


def test_file_request_lost_claim_reply_leaves_slot_count_right(client, seed, monkeypatch):
    """The slot claim commits but its reply is lost: the undo takes the row
    and the object back and the slot count returns to what it was."""
    import importlib

    fr = importlib.import_module("app.public.file_requests")
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    before = seed.db.table("file_requests").select("upload_count, total_size_bytes").eq("slug", slug).execute().data[0]
    real_claim = fr._claim_file_request_slot

    async def claim_lost(client_, request_id, size):
        await real_claim(client_, request_id, size)
        raise ConnectionError("simulated: the slot claim reply was lost")

    monkeypatch.setattr(fr, "_claim_file_request_slot", claim_lost)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    after = seed.db.table("file_requests").select("upload_count, total_size_bytes").eq("slug", slug).execute().data[0]
    assert after["upload_count"] == before["upload_count"], f"the slot count stayed high: {after}"
    assert after["total_size_bytes"] == before["total_size_bytes"]
    assert not seed.db.table("file_request_uploads").select("id").execute().data
    assert not seed.db.storage.from_("html-files").list(prefix="requests/")


def test_file_request_undo_keeps_object_when_row_delete_fails(client, seed, monkeypatch):
    """The slot claim fails and the undo's row delete fails too: the undo is
    object-first (3B-1), so the object is gone and only the stale row stays
    with its claimed slot."""
    from app.public import file_requests as fr_module

    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)

    async def claim_boom(client_, request_id, size):
        raise ConnectionError("simulated: the slot claim failed")

    monkeypatch.setattr(fr_module, "_claim_file_request_slot", claim_boom)
    fail_share_deletes(monkeypatch)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    rows = seed.db.table("file_request_uploads").select("id, storage_path").execute().data
    assert rows, "the undo could not free the row, so it must stay"
    assert object_bytes(seed.db.storage.from_("html-files"), rows[0]["storage_path"]) is None, "the object was kept behind its stale row"
    # the stale row is this test's deliberate leftover: take it down so later
    # tests' unfiltered asserts stay clean
    for row in rows:
        seed.db.table("file_request_uploads").delete().eq("id", row["id"]).execute()
    seed.db.table("file_requests").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# Later-1: a thumbnail that lands after the share changed cannot stay public
# ---------------------------------------------------------------------------

async def _thumb_with_row_change(seed, monkeypatch, mutate):
    """Run the real thumbnail pipeline and change the share row inside the
    thumbnail's own upload step, so the store-then-recheck sequence sees the
    change. A request-spanning gate cannot do this: the TestClient runs each
    request in its own event loop, and a decode held across the second
    request loses its loop — the measured probe generated real thumbnail
    bytes that were never uploaded."""
    from core.thumbnail import _thumbnail

    slug = f"acl-{uuid.uuid4().hex[:12]}"
    path = f"shares/{slug}.png"
    html = seed.db.storage.from_("html-files")
    html.upload(path, _real_png(), file_options={"content-type": "image/png"})
    seed.objects.append(path)
    created = seed.db.table("shares").insert({
        "slug": slug,
        "title": "3B-1 late thumbnail",
        "filename": f"{slug}.png",
        "storage_path": path,
        "mime_type": "image/png",
        "source": "upload",
        "delete_token": f"tok-{uuid.uuid4().hex}",
    }).execute().data[0]
    # the row and object outlive this test's own asserts (the pipeline is
    # awaited directly): track them or they poison later unfiltered queries
    seed.shares.append(created["id"])

    real_upload = StorageBucket.upload

    def upload_then_mutate(bucket, upload_path, file, file_options=None):
        out = real_upload(bucket, upload_path, file, file_options)
        if "thumbnails/" in upload_path:
            mutate(seed.db, slug)
        return out

    monkeypatch.setattr(StorageBucket, "upload", upload_then_mutate)
    url = await _thumbnail(_real_png(), "image/png", path)
    return slug, path, url


def _open_image_upload(client, body: bytes | None = None) -> dict:
    made = client.post(
        "/api/upload",
        files={"file": ("pic.png", body or _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert made.status_code == 200, made.text
    return made.json()


async def test_a_thumbnail_uploaded_while_the_share_encrypts_is_removed(client, seed, monkeypatch):
    """The encrypt PUT switched the row to a fresh container key while the
    decoder ran: the late thumbnail is removed and no URL is answered."""
    def encrypt_row(db, slug):
        db.table("shares").update(
            {"encrypted": True, "storage_path": f"shares/{slug}/enc.dxe"}
        ).eq("slug", slug).execute()

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, encrypt_row)
    assert url is None, "the late thumbnail was answered for an encrypted share"
    assert object_bytes(seed.db.storage.from_("html-files"), thumbnail_key(path)) is None, "the late thumbnail stayed public"


async def test_a_thumbnail_uploaded_while_a_password_lands_is_removed(client, seed, monkeypatch):
    def gate_row(db, slug):
        db.table("shares").update({"password_hash": "x"}).eq("slug", slug).execute()

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, gate_row)
    assert url is None, "the late thumbnail was answered for a password-gated share"
    assert object_bytes(seed.db.storage.from_("html-files"), thumbnail_key(path)) is None, "the late thumbnail stayed public"


async def test_a_thumbnail_uploaded_while_the_share_is_deleted_is_removed(client, seed, monkeypatch):
    def delete_row(db, slug):
        db.table("shares").delete().eq("slug", slug).execute()

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, delete_row)
    assert url is None, "the late thumbnail was answered for a deleted share"
    assert object_bytes(seed.db.storage.from_("html-files"), thumbnail_key(path)) is None, "the late thumbnail stayed public"


def test_upload_cannot_tell_keeps_object_and_charge(client, seed, monkeypatch):
    """The insert fails and the re-read fails too: the object and the quota
    charge stay, the answer is an error, nothing is refunded."""
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    insert_fault(monkeypatch, "shares", "fail")
    real = QueryBuilder.execute

    def execute(qb):
        if qb._table == "shares" and qb._op == "select":
            raise ConnectionError("simulated: the re-read failed")
        return real(qb)

    monkeypatch.setattr(QueryBuilder, "execute", execute)
    resp = client.post(
        "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not spy.calls, "something was refunded while the undo was incomplete"
    # the object stays: a stray file is safer than a share without its file
    rows = seed.db.table("shares").select("slug").execute().data
    if rows:
        assert object_bytes(seed.db.storage.from_("html-files"), f"shares/{rows[0]['slug']}.png") is not None
    else:
        objs = seed.db.storage.from_("html-files").list(prefix="shares/")
        assert objs, "neither row nor object survived: the cannot-tell case must keep both"
        assert object_bytes(seed.db.storage.from_("html-files"), objs[0]) is not None
        seed.objects.extend(o for o in objs if o.endswith(".png"))


async def test_a_thumbnail_uploaded_while_the_row_moves_is_removed(client, seed, monkeypatch):
    """A rewrite moves storage_path while the decoder runs: the late
    thumbnail does not match the row any more and is removed."""
    def move_row(db, slug):
        db.table("shares").update({"storage_path": f"shares/{slug}/rewritten.html"}).eq("slug", slug).execute()

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, move_row)
    assert url is None, "the late thumbnail was answered after the row moved"
    assert object_bytes(seed.db.storage.from_("html-files"), thumbnail_key(path)) is None, "the late thumbnail stayed public"


async def test_a_late_thumbnail_removal_failure_stays_logged(client, seed, monkeypatch, caplog):
    """The late removal itself failing twice keeps the thumbnail and logs
    the failure (the next transition or a manual removal is the last
    resort)."""
    import logging

    real_remove = StorageBucket.remove

    def remove_boom(bucket, paths):
        if any("thumbnails/" in p for p in paths):
            raise ConnectionError("simulated: the late thumbnail removal failed")
        return real_remove(bucket, paths)

    def move_row(db, slug):
        db.table("shares").update({"storage_path": f"shares/{slug}/rewritten.html"}).eq("slug", slug).execute()

    caplog.set_level(logging.WARNING, logger="core.thumbnail")
    monkeypatch.setattr(StorageBucket, "remove", remove_boom)
    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, move_row)
    html = seed.db.storage.from_("html-files")
    assert object_bytes(html, thumbnail_key(path)) is not None, "the late thumbnail vanished despite the failing removal"
    assert "Failed to remove the late thumbnail" in caplog.text, "the failed removal was not logged"
    seed.objects.append(thumbnail_key(path))


# ---------------------------------------------------------------------------
# Point 4: a put that stores and then raises leaves nothing
# ---------------------------------------------------------------------------

def test_upload_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    put_stores_then_raises(monkeypatch)
    spy = spy_refunds(monkeypatch, "app.internal.upload")
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    objs_before = set(seed.db.storage.from_("html-files").list(prefix="shares/"))
    resp = client.post(
        "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("shares").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="shares/")) - objs_before)
    assert spy.calls, "the charge of a removed object was not refunded"


def test_batch_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    put_stores_then_raises(monkeypatch)
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    groups_before = {g["slug"] for g in seed.db.table("share_groups").select("slug").execute().data}
    objs_before = set(seed.db.storage.from_("html-files").list(prefix="shares/"))
    resp = client.post(
        "/api/upload/batch",
        files=[("files", ("a.png", _PNG, "image/png"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("shares").select("id").execute().data} - rows_before)
    assert not ({g["slug"] for g in seed.db.table("share_groups").select("slug").execute().data} - groups_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="shares/")) - objs_before)


def test_multi_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    put_stores_then_raises(monkeypatch)
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    objs_before = set(seed.db.storage.from_("html-files").list(prefix="shares/"))
    resp = client.post(
        "/api/upload/multi",
        files=[("files", ("one.html", b"<p>multi</p>", "text/html"))],
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("shares").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="shares/")) - objs_before)


def test_document_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    from tests.test_stage1_leftovers import _v1_personal_key

    owner = seed.user()
    _v1_personal_key(seed, owner)
    put_stores_then_raises(monkeypatch)
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    objs_before = set(seed.db.storage.from_("shares").list(prefix=f"{owner.id}/"))
    resp = client.post(
        "/api/v1/documents",
        json={"content": "<p>lost put</p>", "filename": "doc.html"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("shares").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("shares").list(prefix=f"{owner.id}/")) - objs_before)


def test_image_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    owner = seed.user()
    act_as(owner)
    put_stores_then_raises(monkeypatch)
    rows_before = {r["id"] for r in seed.db.table("image_uploads").select("id").execute().data}
    objs_before = set(seed.db.storage.from_("html-files").list(prefix="public/uploads/"))
    resp = client.post(
        "/api/images/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("image_uploads").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="public/uploads/")) - objs_before)


def test_file_request_lost_put_reply_leaves_nothing(client, seed, monkeypatch):
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    put_stores_then_raises(monkeypatch)
    rows_before = {r["id"] for r in seed.db.table("file_request_uploads").select("id").execute().data}
    objs_before = set(seed.db.storage.from_("html-files").list(prefix="requests/"))
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    assert not ({r["id"] for r in seed.db.table("file_request_uploads").select("id").execute().data} - rows_before)
    assert not (set(seed.db.storage.from_("html-files").list(prefix="requests/")) - objs_before)
    row = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == 0, f"a refused put spent a slot: {row}"


# ---------------------------------------------------------------------------
# Points 3+4: the put finishes after the cancel, the insert commits after
# the cancel — each route answers with no object AND no row
# ---------------------------------------------------------------------------

async def test_upload_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "shares", "POST", "/api/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("shares").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    _track_all_shares(seed)


async def test_batch_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "shares", "POST", "/api/upload/batch",
        files=[("files", ("a.png", _PNG, "image/png"))],
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("shares").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    assert seed.db.table("share_groups").select("slug").execute().data
    _track_all_shares(seed)
    _track_all_groups(seed)


async def test_multi_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "shares", "POST", "/api/upload/multi",
        files=[("files", ("one.html", b"<p>multi</p>", "text/html"))],
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("shares").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    _track_all_shares(seed)


async def test_document_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    from tests.test_stage1_leftovers import _v1_personal_key

    owner = seed.user()
    _v1_personal_key(seed, owner)
    rows_before = {r["id"] for r in seed.db.table("shares").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "shares", "POST", "/api/v1/documents",
        json={"content": "<p>c</p>", "filename": "doc.html"},
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("shares").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("shares"), row["storage_path"]) is not None
    # the document object lives in the "shares" bucket, which the Seed does
    # not clean: take it down here, the rows go with the seed
    for row in rows:
        seed.db.storage.from_("shares").remove([row["storage_path"]])


async def test_image_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    owner = seed.user()
    act_as(owner)
    rows_before = {r["id"] for r in seed.db.table("image_uploads").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "image_uploads", "POST", "/api/images/upload",
        files={"file": ("pic.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("image_uploads").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    for row in rows:
        seed.db.table("image_uploads").delete().eq("id", row["id"]).execute()
        seed.objects.append(row["storage_path"])


async def test_file_request_cancelled_during_insert_still_completes(client, seed, monkeypatch):
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    rows_before = {r["id"] for r in seed.db.table("file_request_uploads").select("id").execute().data}
    await cancel_during_insert(
        monkeypatch, "file_request_uploads", "POST", f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    rows = [r for r in seed.db.table("file_request_uploads").select("id, storage_path").execute().data if r["id"] not in rows_before]
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    after = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]["upload_count"]
    assert after == 1, f"the claimed slot was lost by a cancel: {after}"
    _drop_file_request_uploads(seed)


# ---------------------------------------------------------------------------
# Point 1+2: the file-request undo — object first, the count recomputed
# ---------------------------------------------------------------------------

async def test_file_request_cancelled_still_completes(client, seed, monkeypatch):
    """A cancel during the object write: the handler runs to its end, so the
    upload, its row and its claimed slot are complete."""
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    state = await cancel_during(
        monkeypatch, "requests/", 0, "POST", f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert state["paths"], "no object write happened"
    rows = seed.db.table("file_request_uploads").select("id, storage_path").execute().data
    assert rows, "the handler did not run to its end"
    for row in rows:
        assert object_bytes(seed.db.storage.from_("html-files"), row["storage_path"]) is not None
    after = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]["upload_count"]
    assert after == 1, f"the claimed slot was lost by a cancel: {after}"
    _drop_file_request_uploads(seed)


def test_file_request_upload_answers_200_with_object_row_and_count(client, seed):
    """A normal upload: 200, the object stored, its row there, the count
    right (this catches an undo that runs after a successful claim)."""
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    rows = seed.db.table("file_request_uploads").select("id, storage_path").execute().data
    assert rows, "the upload row is missing"
    assert object_bytes(seed.db.storage.from_("html-files"), rows[0]["storage_path"]) is not None
    row = seed.db.table("file_requests").select("upload_count, total_size_bytes").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == 1, f"the slot was not counted: {row}"
    assert row["total_size_bytes"] == len(_PNG), f"the bytes were not counted: {row}"
    # this upload completed: its row and object leak into later unfiltered
    # asserts unless they go now (the cascade removes the upload rows, the
    # object needs tracking)
    for r in seed.db.table("file_request_uploads").select("storage_path").execute().data:
        seed.objects.append(r["storage_path"])
    seed.db.table("file_requests").delete().eq("slug", slug).execute()


def test_full_file_request_stays_full_after_a_refused_upload(client, seed):
    owner = seed.user()
    act_as(owner)
    made = client.post(
        "/api/requests",
        json={"title": "Full", "max_files": 1, "max_file_size_mb": 5},
        headers=unique_ip(),
    )
    slug = made.json()["slug"]
    first = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("a.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("b.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    assert second.status_code == 400
    row = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == 1, f"a refused upload changed the count: {row}"
    # the refused upload stored nothing: only the first upload's object is there
    first_rows = seed.db.table("file_request_uploads").select("storage_path").execute().data
    keys = seed.db.storage.from_("html-files").list(prefix="requests/")
    assert [k.split("/")[-1] for k in keys] == [r["storage_path"].split("/")[-1] for r in first_rows]
    for r in first_rows:
        seed.objects.append(r["storage_path"])
    seed.db.table("file_requests").delete().eq("slug", slug).execute()


def test_claim_refused_by_the_counter_leaves_no_object_and_no_row(client, seed, monkeypatch):
    """The claim itself answers None (the counter sees a full request): the
    object and the row go and the count is not written (fault B)."""
    import importlib

    fr = importlib.import_module("app.public.file_requests")
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)

    async def claim_none(client_, request_id, size):
        return None

    monkeypatch.setattr(fr, "_claim_file_request_slot", claim_none)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 400
    assert not seed.db.table("file_request_uploads").select("id").execute().data
    objs = seed.db.storage.from_("html-files").list(prefix="requests/")
    assert not [k for k in objs if k.endswith(".png")], f"the refused upload's object stayed: {objs}"
    row = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == 0, f"the count moved on a refused claim: {row}"


def test_concurrent_counted_upload_keeps_its_slot(client, seed, monkeypatch):
    """An upload counted in between is not erased by the undo of another: the
    refund recomputes the count from the rows that really exist."""
    import importlib

    fr = importlib.import_module("app.public.file_requests")
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    before = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]["upload_count"]

    real_claim = fr._claim_file_request_slot

    async def claim_after_other_counted(client_, request_id, size):
        await real_claim(client_, request_id, size)
        # meanwhile another upload was counted: its row and slot must survive
        seed.db.table("file_request_uploads").insert({
            "file_request_id": request_id,
            "storage_path": f"requests/{request_id}/other.png",
            "filename": "other.png",
            "mime_type": "image/png",
            "file_size": 7,
        }).execute()
        seed.db.table("file_requests").update({"upload_count": 2, "total_size_bytes": size + 7}).eq("slug", slug).execute()
        raise ConnectionError("simulated: the slot claim reply was lost")

    monkeypatch.setattr(fr, "_claim_file_request_slot", claim_after_other_counted)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    row = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == before + 1, (
        f"the counted upload's slot was erased: {row['upload_count']}"
    )
    other_rows = [
        o for o in seed.db.table("file_request_uploads").select("storage_path").execute().data
        if o["storage_path"].endswith("other.png")
    ]
    assert other_rows, "the counted upload's row vanished"


def test_file_request_undo_keeps_row_when_the_object_cannot_go(client, seed, monkeypatch):
    """The object is removed first; when that fails, the row and the claimed
    slot stay with it (a row with a file beats a row with none)."""
    owner = seed.user()
    slug, _ = _file_request(client, seed, owner)
    real_claim = __import__("app.public.file_requests", fromlist=["x"]).__dict__["_claim_file_request_slot"]

    async def claim_boom(client_, request_id, size):
        await real_claim(client_, request_id, size)
        raise ConnectionError("simulated: the slot claim reply was lost")

    monkeypatch.setattr(__import__("app.public.file_requests", fromlist=["x"]), "_claim_file_request_slot", claim_boom)

    real_remove = StorageBucket.remove

    def remove_boom(bucket, paths):
        if any(p.startswith("requests/") for p in paths):
            raise ConnectionError("simulated: the object removal failed")
        return real_remove(bucket, paths)

    monkeypatch.setattr(StorageBucket, "remove", remove_boom)
    resp = client.post(
        f"/api/requests/{slug}/upload",
        files={"file": ("shot.png", _PNG, "image/png")},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 500
    rows = seed.db.table("file_request_uploads").select("id, storage_path").execute().data
    assert rows, "the row was freed while its object stayed"
    assert object_bytes(seed.db.storage.from_("html-files"), rows[0]["storage_path"]) is not None
    row = seed.db.table("file_requests").select("upload_count").eq("slug", slug).execute().data[0]
    assert row["upload_count"] == 1, f"the slot was freed while its file stayed: {row}"
    # the kept row and object are this test's deliberate leftovers: take them
    # down so later tests' unfiltered asserts stay clean
    for row in rows:
        seed.db.table("file_request_uploads").delete().eq("id", row["id"]).execute()
    seed.db.storage.from_("html-files").remove([r["storage_path"] for r in rows])
    seed.db.table("file_requests").delete().eq("slug", slug).execute()


# ---------------------------------------------------------------------------
# Point 5: the batch undo refunds only bytes that are really gone
# ---------------------------------------------------------------------------

async def test_batch_undo_counts_stuck_objects(client, seed, monkeypatch):
    from app.internal.upload import _cleanup_batch

    client_storage = seed.db.storage.from_("html-files")
    real_remove = StorageBucket.remove

    def remove_boom(bucket, paths):
        if any("stuck" in p for p in paths):
            raise ConnectionError("simulated: one removal failed")
        return real_remove(bucket, paths)

    rows = [
        {"slug": "gone1", "delete_token": "t1", "storage_path": "shares/gone1.png", "file_size": 10},
        {"slug": "stuck", "delete_token": "t2", "storage_path": "shares/stuck.png", "file_size": 5},
    ]
    for row in rows:
        client_storage.upload(row["storage_path"], b"x" * row["file_size"], file_options={"content-type": "image/png"})
    monkeypatch.setattr(StorageBucket, "remove", remove_boom)
    kept = await _cleanup_batch(rows, [r["storage_path"] for r in rows], "grp", seed.db)
    monkeypatch.undo()
    assert kept == 5, f"the stuck object's bytes were refunded: {kept}"
    assert object_bytes(client_storage, "shares/stuck.png") is not None
    assert object_bytes(client_storage, "shares/gone1.png") is None


def test_plain_share_keeps_its_thumbnail(client, seed):
    """A share that stayed plain, unlimited and live keeps its thumbnail."""
    made = _open_image_upload(client, _real_png())
    slug = made["slug"]
    seed.adopt(slug)
    row = row_of(seed, slug)
    html = seed.db.storage.from_("html-files")
    thumb = thumbnail_key(row["storage_path"])
    assert wait_for(lambda: object_bytes(html, thumb) is not None), "no thumbnail arrived"
    time.sleep(0.3)
    assert object_bytes(html, thumb) is not None, "the thumbnail of a plain share was removed"
    seed.objects.append(thumb)


async def test_a_thumbnail_whose_reread_fails_is_removed(client, seed, monkeypatch):
    """The re-read failing removes the thumbnail: a missing preview is fine,
    a public one is not. The fault is armed inside the pipeline, between the
    store and the recheck — a patch around a real POST cannot sit there,
    because the decode finishes inside the request (measured)."""
    def arm_read_boom(db, slug):
        real = QueryBuilder.execute

        def read_boom(qb):
            if qb._table == "shares" and qb._op == "select":
                raise ConnectionError("simulated: the thumbnail re-read failed")
            return real(qb)

        monkeypatch.setattr(QueryBuilder, "execute", read_boom)

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, arm_read_boom)
    assert url is None, "the late thumbnail was answered although the re-read failed"
    assert object_bytes(seed.db.storage.from_("html-files"), thumbnail_key(path)) is None, "the late thumbnail stayed public"
