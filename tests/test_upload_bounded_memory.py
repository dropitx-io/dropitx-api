"""No route that takes a file holds the whole file in memory (NEX-64).

The prod API (512 Mi) was OOMKilled by a 61 MB upload arriving while it served
views: every upload route turned the file into one `bytes` before storing it.
These tests send a body that is made as it is read to the real app, put a fake
S3 behind the storage client that keeps only a digest, and measure the peak
Python memory of the request.

Needs no database and no storage: rows, rate limits and quotas are in memory.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import importlib
import io
import json
import os
import threading
import tracemalloc

import pytest

from app.dependencies import User, get_current_user, get_optional_user
from app.internal import storage as storage_mod
from app.main import app
from app.public import versions as versions_mod
from core.db import StorageBucket

VIDEO_SIZE = 61_040_403  # the upload that took the API down
MAX_SIZE = 500 * 1024 * 1024  # the largest file one upload accepts
SIZES = [VIDEO_SIZE, MAX_SIZE]
MB = 1024 * 1024
PEAK_LIMIT = 16 * MB
LATER = "2999-01-01T00:00:00+00:00"

# Blocks a body is made of. Allocated once, so only what the app keeps is counted.
BINARY = bytes(range(255, -1, -1)) * 256  # 64 KiB, not UTF-8 from its first byte
TEXT = (b"word " * 19 + b"word\n") * 655  # 65,500 bytes of markdown
BOUNDARY = "nex64boundary"


def blocks(size: int, block: bytes = BINARY, head: bytes = b""):
    """`size` bytes of file content: `head`, then `block` over and over."""
    if head:
        yield head
    left = size - len(head)
    while left:
        piece = block if left >= len(block) else block[:left]
        yield piece
        left -= len(piece)


def sha(size: int, block: bytes = BINARY, head: bytes = b"") -> str:
    digest = hashlib.sha256()
    for piece in blocks(size, block, head):
        digest.update(piece)
    return digest.hexdigest()


class File:
    def __init__(self, size, name="clip.mp4", mime="video/mp4", *, field="file", block=BINARY, head=b""):
        self.size, self.name, self.mime, self.field = size, name, mime, field
        self.block, self.head = block, head

    def sha(self) -> str:
        return sha(self.size, self.block, self.head)


class Body:
    """A request body and its headers, made piece by piece."""

    def __init__(self, pieces, length: int, content_type: str):
        self.pieces, self.length, self.content_type = pieces, length, content_type


def multipart(*files: File, **fields) -> Body:
    def part(disposition: str, extra: str = "") -> bytes:
        return f"--{BOUNDARY}\r\nContent-Disposition: form-data; {disposition}\r\n{extra}\r\n".encode()

    heads = [
        part(f'name="{f.field}"; filename="{f.name}"', f"Content-Type: {f.mime}\r\n") for f in files
    ]
    texts = [part(f'name="{name}"') + str(value).encode() + b"\r\n" for name, value in fields.items()]
    tail = f"--{BOUNDARY}--\r\n".encode()

    def pieces():
        yield from texts
        for head, file in zip(heads, files):
            yield head
            yield from blocks(file.size, file.block, file.head)
            yield b"\r\n"
        yield tail

    length = sum(map(len, texts)) + sum(len(h) + f.size + 2 for h, f in zip(heads, files)) + len(tail)
    return Body(pieces, length, f"multipart/form-data; boundary={BOUNDARY}")


def raw(size: int, content_type: str, block: bytes = BINARY) -> Body:
    return Body(lambda: blocks(size, block), size, content_type)


# ---------------------------------------------------------------------------
# A storage that keeps a digest, and rows in memory
# ---------------------------------------------------------------------------

class SeededBody:
    def __init__(self, size: int):
        self.pieces = blocks(size)

    def iter_chunks(self, chunk_size: int):
        yield from self.pieces

    def read(self, amount: int | None = None) -> bytes:
        return b"".join(self.pieces) if amount is None else next(self.pieces, b"")

    def close(self):
        pass


class FakeS3:
    def __init__(self):
        self.seeded: dict[str, int] = {}  # objects there before the test: key -> size
        self.stored: dict[str, tuple[int, str]] = {}  # written by the app: size, sha256
        self.removed: list[str] = []
        self.puts = 0
        self.fail_put: int | None = None  # the number of the put that fails
        self.hold: threading.Event | None = None  # a put waits for this halfway
        self.holding = threading.Event()

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.puts += 1
        digest, size = hashlib.sha256(), 0
        reader = io.BytesIO(Body) if isinstance(Body, bytes) else Body
        while piece := reader.read(256 * 1024):
            digest.update(piece)
            size += len(piece)
            if self.hold is not None and not self.holding.is_set():
                self.holding.set()
                assert self.hold.wait(30)
        if self.puts == self.fail_put:
            raise OSError("storage is down")
        self.stored[Key] = (size, digest.hexdigest())

    def get_object(self, Bucket, Key, Range=None, IfMatch=None):
        return {"Body": SeededBody(self.seeded[Key])}

    def head_object(self, Bucket, Key):
        return {"ContentLength": self.seeded[Key], "ETag": '"etag"'}

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.removed.append(item["Key"])
            self.stored.pop(item["Key"], None)
        return {}


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.op, self.payload, self.filters = "select", None, []

    def insert(self, rows):
        self.op, self.payload = "insert", rows
        return self

    def update(self, values):
        self.op, self.payload = "update", values
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def __getattr__(self, name):  # select, order, limit, is_, ...
        return lambda *args, **kwargs: self

    def execute(self):
        rows = self.db.rows.setdefault(self.name, [])
        if self.op == "insert":
            payload = self.payload if isinstance(self.payload, list) else [self.payload]
            added = [{"id": f"{self.name}-{len(rows) + n}", **row} for n, row in enumerate(payload)]
            rows.extend(added)
            return Result(added)
        found = [r for r in rows if all(r.get(c) == v for c, v in self.filters)]
        if self.op == "update":
            for row in found:
                row.update(self.payload)
        if self.op == "delete":
            self.db.rows[self.name] = [r for r in rows if r not in found]
        return Result(found)


class FakeDB:
    def __init__(self):
        self.rows: dict[str, list[dict]] = {}
        self.storage = self

    def table(self, name):
        return Query(self, name)

    def from_(self, bucket):
        return StorageBucket(bucket)


class Allowed:
    success = True


class World:
    def __init__(self):
        self.db, self.s3 = FakeDB(), FakeS3()
        self.used, self.limit = 0, 100 * 1024 * MB  # the account's storage
        self.anon_left: int | None = None  # None: no anonymous ceiling
        self.claims: list[int] = []
        self.refunds: list[int] = []

    def sign_in(self) -> User:
        user = User(id="owner", email="owner@example.com")
        app.dependency_overrides[get_optional_user] = lambda: user
        app.dependency_overrides[get_current_user] = lambda: user
        return user

    def assert_nothing_stored(self):
        assert self.s3.stored == {}
        for table in ("shares", "share_files", "share_groups", "file_request_uploads", "image_uploads"):
            assert self.db.rows.get(table, []) == [], table


MODULES = (
    "app.internal.upload",
    "app.internal.cli_upload",
    "app.internal.multi_upload",
    "app.internal.e2ee",
    "app.internal.images",
    "app.internal.cancelled_upload",
    "app.internal.upload_body",
    "app.public.file_requests",
    "app.public.versions",
)


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(StorageBucket, "_client", lambda self: w.s3)

    async def usage(client, user_id, *, locked=False):
        return {"storage_used_bytes": w.used, "storage_limit_bytes": w.limit}

    def claim(ip, size):
        if w.anon_left is not None and size > w.anon_left:
            return False
        w.claims.append(size)
        return True

    monkeypatch.setattr(storage_mod, "read_account_usage", usage)
    for name in MODULES:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError:  # upload_body is new with this change
            continue
        for attribute, value in (
            ("get_admin_client", lambda: w.db),
            ("check_upload_rate_limit", lambda ip: Allowed),
            ("claim_anon_quota", claim),
            ("refund_anon_quota", lambda ip, size: w.refunds.append(size)),
            ("anon_quota_left", lambda ip: w.anon_left),
            ("read_account_usage", usage),
        ):
            if hasattr(module, attribute):
                monkeypatch.setattr(module, attribute, value)
    app.dependency_overrides[get_optional_user] = lambda: None
    yield w
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# An ASGI caller that keeps only the answer
# ---------------------------------------------------------------------------

class Answer:
    def __init__(self):
        self.status = 0
        self.body = bytearray()
        self.received = 0  # body bytes the app asked for and got

    def json(self):
        return json.loads(bytes(self.body))


async def send_request(
    path, body: Body, *, method="POST", declare=True, hang_up_after=None, headers=None, answer=None
) -> Answer:
    answer = answer or Answer()
    all_headers = {"content-type": body.content_type, **(headers or {})}
    if declare:
        all_headers["content-length"] = str(body.length)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in all_headers.items()],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    pieces = body.pieces()
    finished = False

    async def receive():
        nonlocal finished
        if hang_up_after is not None and answer.received >= hang_up_after:
            return {"type": "http.disconnect"}
        if finished:
            await asyncio.Event().wait()  # the client stays connected
        piece = next(pieces, None)
        if piece is None:
            finished = True
            return {"type": "http.request", "body": b"", "more_body": False}
        answer.received += len(piece)
        return {"type": "http.request", "body": piece, "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            answer.status = message["status"]
        elif message["type"] == "http.response.body":
            answer.body += message.get("body", b"")

    await app(scope, receive, send)
    return answer


def call(path, body: Body, **kwargs) -> Answer:
    return asyncio.run(send_request(path, body, **kwargs))


def peak_of(work):
    """What `work()` returns, and the most memory it held above what was held before."""
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        result = work()
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


def assert_bounded(peak: int):
    assert peak < PEAK_LIMIT, f"held {peak:,} bytes at once"


def upload_measured(path, body, **kwargs) -> Answer:
    answer, peak = peak_of(lambda: call(path, body, **kwargs))
    assert_bounded(peak)
    return answer


def open_files() -> int:
    gc.collect()  # what only a traceback still holds is closed, not leaked
    return len(os.listdir("/dev/fd"))


# ---------------------------------------------------------------------------
# Bounded memory, route by route
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_web_upload(world, size):
    file = File(size)
    answer = upload_measured("/api/upload", multipart(file))
    assert answer.status == 200, answer.body
    [row] = world.db.rows["shares"]
    assert row["file_size"] == size
    assert world.s3.stored == {row["storage_path"]: (size, file.sha())}


@pytest.mark.parametrize("size", SIZES)
def test_web_upload_without_a_content_length(world, size):
    world.sign_in()
    file = File(size)
    answer = upload_measured("/api/upload", multipart(file), declare=False)
    assert answer.status == 200, answer.body
    assert list(world.s3.stored.values()) == [(size, file.sha())]


@pytest.mark.parametrize("size", SIZES)
def test_cli_upload_of_a_form(world, size):
    file = File(size)
    answer = upload_measured("/api/cli/upload", multipart(file))
    assert answer.status == 200, answer.body
    assert answer.json()["size"] == size
    assert list(world.s3.stored.values()) == [(size, file.sha())]


# `curl --data-binary @-` labels the pipe as a urlencoded form.
@pytest.mark.parametrize("content_type", ["application/x-www-form-urlencoded", "application/octet-stream"])
@pytest.mark.parametrize("size", SIZES)
def test_cli_upload_of_a_piped_body(world, size, content_type):
    answer = upload_measured("/api/cli/upload", raw(size, content_type))
    assert answer.status == 200, answer.body
    assert answer.json()["size"] == size
    assert list(world.s3.stored.values()) == [(size, sha(size))]


def test_cli_upload_of_a_small_piped_text(world):
    """The documented `echo hello | curl --data-binary @-`, which answered 500."""
    body = Body(lambda: iter([b"hello\n"]), 6, "application/x-www-form-urlencoded")
    answer = call("/api/cli/upload", body)
    assert answer.status == 200, answer.body
    assert list(world.s3.stored.values()) == [(6, hashlib.sha256(b"hello\n").hexdigest())]


def test_cli_upload_of_nothing(world):
    answer = call("/api/cli/upload", raw(0, "application/x-www-form-urlencoded"))
    assert answer.status == 400
    world.assert_nothing_stored()


@pytest.mark.parametrize("size", SIZES)
def test_file_request_upload(world, size):
    world.db.rows["file_requests"] = [{
        "id": "req-1", "slug": "r1", "user_id": "owner", "is_active": True, "expires_at": LATER,
        "max_file_size_mb": 500, "max_files": 5, "upload_count": 0, "total_size_bytes": 0,
        "require_name": False, "require_email": False,
    }]
    file = File(size)
    answer = upload_measured("/api/requests/r1/upload", multipart(file))
    assert answer.status == 200, answer.body
    assert world.db.rows["file_requests"][0]["total_size_bytes"] == size
    assert list(world.s3.stored.values()) == [(size, file.sha())]


@pytest.mark.parametrize("sizes", [[VIDEO_SIZE] * 3, [MAX_SIZE]], ids=["3x61MB", "500MB"])
def test_batch_upload(world, sizes):
    files = [File(size, f"clip{n}.mp4", field="files") for n, size in enumerate(sizes)]
    answer = upload_measured("/api/upload/batch", multipart(*files))
    assert answer.status == 200, answer.body
    assert sorted(world.s3.stored.values()) == sorted((f.size, f.sha()) for f in files)


@pytest.mark.parametrize("count", [2, 20], ids=["100MB", "1000MB"])
def test_multi_file_upload(world, count):
    files = [
        File(50 * MB, f"page{n}.md", "text/markdown", field="files", block=TEXT) for n in range(count)
    ]
    answer = upload_measured("/api/upload/multi", multipart(*files))
    assert answer.status == 200, answer.body
    assert list(world.s3.stored.values()) == [(50 * MB, files[0].sha())] * count


@pytest.mark.parametrize("size", [20 * MB, 54_067_216], ids=["20MB", "max"])
def test_encrypted_upload(world, size):
    world.sign_in()
    wrap = base64.urlsafe_b64encode(bytes(60)).decode().rstrip("=")
    file = File(size, "container", "application/octet-stream", head=b"DXE1")
    answer = upload_measured("/api/encrypted", multipart(file, dek_wrapped_owner=wrap))
    assert answer.status in (200, 201), answer.body
    assert list(world.s3.stored.values()) == [(size, file.sha())]


@pytest.mark.parametrize("size", SIZES)
def test_an_image_over_the_limit_is_not_read(world, size):
    world.sign_in()
    body = multipart(File(size, "big.png", "image/png"))
    answer = upload_measured("/api/images/upload", body)
    assert answer.status == 413, answer.body
    assert answer.received == 0
    world.assert_nothing_stored()


@pytest.mark.parametrize("size", SIZES)
def test_saving_a_version_copies_through_a_file(world, size):
    world.s3.seeded["shares/s1.mp4"] = size
    row, peak = peak_of(lambda: asyncio.run(versions_mod.save_version("s1", None, "shares/s1.mp4")))
    assert_bounded(peak)
    assert row["file_size"] == size
    assert world.s3.stored == {row["storage_path"]: (size, sha(size))}


@pytest.mark.parametrize("size", SIZES)
def test_restoring_a_version_copies_through_a_file(world, size):
    world.sign_in()
    world.db.rows["shares"] = [{
        "id": "id-1", "slug": "s1", "user_id": "owner", "storage_path": "shares/s1.mp4",
        "mime_type": "video/mp4", "source": "upload", "file_size": size, "burned": False,
    }]
    world.db.rows["share_versions"] = [{
        "id": "v1", "share_slug": "s1", "version_num": 1, "storage_path": "versions/s1/1",
        "content_text": None,
    }]
    world.s3.seeded["versions/s1/1"] = size
    world.s3.seeded["shares/s1.mp4"] = size
    answer = upload_measured("/api/shares/s1/versions/1/restore", raw(0, "application/json"))
    assert answer.status == 200, answer.body
    final_path = world.db.rows["shares"][0]["storage_path"]
    assert world.s3.stored[final_path] == (size, sha(size))


# ---------------------------------------------------------------------------
# Refusals: over the size limit, over the quota
# ---------------------------------------------------------------------------

UPLOAD_PATHS = ["/api/upload", "/api/upload/batch", "/api/cli/upload"]


def over_the_limit(monkeypatch, limit: int):
    for name in ("app.internal.upload", "app.internal.cli_upload"):
        monkeypatch.setattr(importlib.import_module(name), "_MAX_SIZE_BINARY", limit)


@pytest.mark.parametrize("path", UPLOAD_PATHS)
def test_a_declared_body_over_the_size_limit_is_not_read(world, path):
    files = 20 if path.endswith("batch") else 1
    body = Body(lambda: iter(()), files * MAX_SIZE + 3 * MB, f"multipart/form-data; boundary={BOUNDARY}")
    answer = call(path, body)
    assert answer.status == 413, answer.body
    assert answer.received == 0
    world.assert_nothing_stored()


@pytest.mark.parametrize("content_type", ["multipart", "application/x-www-form-urlencoded"])
def test_a_streamed_body_over_the_size_limit_stops_there(world, monkeypatch, content_type):
    over_the_limit(monkeypatch, 8 * MB)
    body = multipart(File(40 * MB)) if content_type == "multipart" else raw(40 * MB, content_type)
    before = open_files()
    answer = call("/api/cli/upload", body, declare=False)
    assert answer.status == 413, answer.body
    assert answer.received <= 11 * MB
    assert open_files() <= before
    world.assert_nothing_stored()


@pytest.mark.parametrize("declare", [True, False], ids=["declared", "streamed"])
@pytest.mark.parametrize("path", ["/api/upload", "/api/upload/batch", "/api/upload/multi"])
def test_over_the_account_quota(world, path, declare):
    world.sign_in()
    world.used = world.limit - 4 * MB
    field = "file" if path == "/api/upload" else "files"
    body = multipart(File(40 * MB, "a.md", "text/markdown", field=field, block=TEXT))
    before = open_files()
    answer = call(path, body, declare=declare)
    assert answer.status == 413, answer.body
    assert answer.json()["detail"]["code"] == "storage_limit"
    assert answer.received == 0 if declare else answer.received <= 7 * MB
    assert open_files() <= before
    world.assert_nothing_stored()


@pytest.mark.parametrize("declare", [True, False], ids=["declared", "streamed"])
def test_over_the_anonymous_daily_quota(world, declare):
    world.anon_left = 4 * MB
    answer = call("/api/upload", multipart(File(40 * MB)), declare=declare)
    assert answer.status == 429, answer.body
    assert answer.received == 0 if declare else answer.received <= 7 * MB
    assert world.claims == []
    world.assert_nothing_stored()


def test_a_small_body_over_the_quota_is_refused_by_the_handler(world):
    world.sign_in()
    world.used = world.limit - MB
    answer = call("/api/upload", multipart(File(2 * MB)))
    assert answer.status == 413, answer.body
    world.assert_nothing_stored()


@pytest.mark.parametrize("state,status", [
    ({"is_active": False}, 410),
    ({"max_file_size_mb": 10}, 413),
    ({"slug": "other"}, 404),
], ids=["inactive", "over-its-limit", "unknown"])
def test_a_file_request_that_cannot_take_the_file_does_not_read_it(world, state, status):
    world.db.rows["file_requests"] = [{
        "slug": "r1", "user_id": "owner", "is_active": True, "expires_at": LATER,
        "max_file_size_mb": 500, **state,
    }]
    answer = call("/api/requests/r1/upload", multipart(File(40 * MB)))
    assert answer.status == status, answer.body
    assert answer.received == 0
    world.assert_nothing_stored()


def test_a_file_request_over_the_owners_quota_says_nothing_about_them(world):
    world.used = world.limit - 4 * MB
    world.db.rows["file_requests"] = [{
        "slug": "r1", "user_id": "owner", "is_active": True, "expires_at": LATER, "max_file_size_mb": 500,
    }]
    answer = call("/api/requests/r1/upload", multipart(File(40 * MB)))
    assert answer.status == 413, answer.body
    assert set(answer.json()["detail"]) == {"code", "message"}
    assert answer.received == 0
    world.assert_nothing_stored()


def test_a_document_body_over_the_cap_is_not_read(world):
    body = Body(lambda: iter(()), 65 * MB, "application/json")
    for path in ("/api/publish", "/api/v1/documents"):
        answer = call(path, body)
        assert answer.status == 413, answer.body
        assert answer.received == 0


# ---------------------------------------------------------------------------
# What a form holds beside its large files: text fields and small files
# ---------------------------------------------------------------------------

def urlencoded(**fields) -> Body:
    data = "&".join(f"{name}={value}" for name, value in fields.items()).encode()

    def pieces():
        for start in range(0, len(data), 64 * 1024):
            yield data[start : start + 64 * 1024]

    return Body(pieces, len(data), "application/x-www-form-urlencoded")


FORM_ROUTES = [
    "/api/upload",
    "/api/upload/batch",
    "/api/upload/multi",
    "/api/cli/upload",
    "/api/encrypted",
]


@pytest.mark.parametrize("path", FORM_ROUTES)
def test_a_large_text_field_is_refused_as_it_arrives(world, path):
    world.sign_in()
    body = multipart(File(10), **{f"field{n}": "x" * MB for n in range(31)})
    answer = call(path, body)
    assert answer.status == 400, answer.body
    assert answer.received <= 2 * MB
    world.assert_nothing_stored()


# /api/cli/upload reads such a body as the file itself, not as a form.
@pytest.mark.parametrize("path", [p for p in FORM_ROUTES if p != "/api/cli/upload"])
def test_a_large_urlencoded_field_is_refused_as_it_arrives(world, path):
    world.sign_in()
    body = urlencoded(**{f"field{n}": "x" * (MB - 64) for n in range(7)})
    answer = call(path, body)
    assert answer.status == 400, answer.body
    assert answer.received <= 128 * 1024
    world.assert_nothing_stored()


@pytest.mark.parametrize("encode", [urlencoded, lambda **f: multipart(**f)], ids=["urlencoded", "form"])
def test_the_text_route_still_takes_a_field_of_nearly_1MB(world, encode):
    content = "x" * (MB - 64)
    answer = call("/api/cli/upload/text", encode(content=content))
    assert answer.status == 200, answer.body
    assert [size for size, _ in world.s3.stored.values()] == [len(content)]


def test_the_text_route_does_not_read_a_form_of_many_large_fields(world):
    body = multipart(content="hello", **{f"field{n}": "x" * MB for n in range(8)})
    answer = call("/api/cli/upload/text", body)
    assert answer.status == 413, answer.body
    assert answer.received == 0
    world.assert_nothing_stored()


def test_many_small_files_are_not_held_in_memory(world):
    files = [File(MB, f"clip{n}.mp4", field="files") for n in range(20)]
    answer = upload_measured("/api/upload/batch", multipart(*files))
    assert answer.status == 200, answer.body
    assert sorted(world.s3.stored.values()) == sorted((f.size, f.sha()) for f in files)


# ---------------------------------------------------------------------------
# Cancel and failure: nothing is left behind (#70, #71)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    multipart(File(40 * MB)),
    raw(40 * MB, "application/x-www-form-urlencoded"),
], ids=["form", "pipe"])
def test_a_client_that_hangs_up_mid_body_leaves_nothing(world, body):
    before = open_files()
    answer = call("/api/cli/upload", body, hang_up_after=20 * MB)
    assert answer.status != 200
    assert open_files() <= before
    world.assert_nothing_stored()


def test_a_request_cancelled_mid_body_leaves_nothing(world):
    async def run():
        answer = Answer()
        task = asyncio.create_task(send_request("/api/cli/upload", raw(MAX_SIZE, "video/mp4"), answer=answer))
        while answer.received < 8 * MB and not task.done():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return answer

    before = open_files()
    answer = asyncio.run(run())
    assert answer.received < MAX_SIZE
    assert open_files() <= before
    world.assert_nothing_stored()


@pytest.mark.parametrize("path", ["/api/cli/upload", "/api/encrypted"])
def test_the_store_of_a_cancelled_request_still_reads_the_whole_file(world, path):
    """The storage thread outlives a cancelled request, whose cleanup closes the
    temporary file: the thread reads its own handle to the end, so what it
    stores is never cut short. The row keeps its file (#70: a row whose upload
    has started is never removed alone)."""
    size = 20 * MB
    if path == "/api/encrypted":
        world.sign_in()
        wrap = base64.urlsafe_b64encode(bytes(60)).decode().rstrip("=")
        file = File(size, "container", "application/octet-stream", head=b"DXE1")
        body = multipart(file, dek_wrapped_owner=wrap)
    else:
        file = File(size)
        body = multipart(file)
    world.s3.hold = threading.Event()

    async def run():
        task = asyncio.create_task(send_request(path, body))
        while not world.s3.holding.is_set():
            assert not task.done(), "the upload ended before it was stored"
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        world.s3.hold.set()  # the request is gone before the file is read on

    before = open_files()
    asyncio.run(run())  # returns when the storage thread has ended
    [row] = world.db.rows["shares"]
    assert world.s3.stored == {row["storage_path"]: (size, file.sha())}
    assert open_files() <= before


def test_a_batch_that_fails_partway_leaves_nothing(world):
    world.s3.fail_put = 2
    files = [File(10 * MB, f"clip{n}.mp4", field="files") for n in range(3)]
    before = open_files()
    answer = call("/api/upload/batch", multipart(*files))
    assert answer.status == 500, answer.body
    assert open_files() <= before
    assert world.s3.stored == {}
    assert world.db.rows["shares"] == []
    assert world.db.rows.get("share_groups", []) == []
    assert world.refunds == world.claims == [30 * MB]
