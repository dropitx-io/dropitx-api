"""No route that serves a stored file holds the whole file in memory (NEX-63).

The prod API (512 Mi) was OOMKilled serving a 61 MB video: download read the
object whole, /content also built its base64 copy and the JSON around it. These
tests put a fake object behind the S3 client, call the real app, throw the
answer away as it arrives and measure the peak Python memory of the request.

Needs no database and no storage: the share row and the rate limits are stubbed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import tracemalloc
import zipfile

import pytest
from botocore.exceptions import ClientError
from fastapi.responses import JSONResponse

from app.dependencies import User, get_current_user, get_optional_user
from app.internal import download as group_mod
from app.main import app
from app.public import preview as preview_mod
from app.public import shares as shares_mod
from app.public import versions as versions_mod
from app.v1 import document_helpers
from core.db import StorageBucket

VIDEO_SIZE = 61_040_403  # the upload that took the API down
MAX_SIZE = 500 * 1024 * 1024  # the largest file one upload accepts
SIZES = [VIDEO_SIZE, MAX_SIZE]
PEAK_LIMIT = 16 * 1024 * 1024

BINARY = bytes(range(255, -1, -1))  # not UTF-8 from its first byte
TEXT = b"x" * 99 + b"\n"


# ---------------------------------------------------------------------------
# A stored object that exists only as far as it is read
# ---------------------------------------------------------------------------

class FakeObject:
    def __init__(self, size: int, pattern: bytes = BINARY):
        self.size = size
        self.pattern = pattern

    def slice(self, first: int, length: int) -> bytes:
        offset = first % len(self.pattern)
        repeats = (offset + length) // len(self.pattern) + 1
        return (self.pattern * repeats)[offset : offset + length]

    def sha256(self, first: int = 0, length: int | None = None) -> str:
        length = self.size - first if length is None else length
        digest = hashlib.sha256()
        while length:
            piece = self.slice(first, min(length, 1024 * 1024))
            digest.update(piece)
            first += len(piece)
            length -= len(piece)
        return digest.hexdigest()


class FakeBody:
    def __init__(self, obj: FakeObject, first: int, end: int):
        self.obj, self.position, self.end = obj, first, end

    def read(self, amount: int | None = None) -> bytes:
        left = self.end - self.position
        length = left if amount is None else min(amount, left)
        data = self.obj.slice(self.position, length) if length else b""
        self.position += length
        return data

    def iter_chunks(self, chunk_size: int):
        while data := self.read(chunk_size):
            yield data

    def close(self):
        pass


class FakeS3:
    def __init__(self, obj: FakeObject):
        self.obj = obj

    def head_object(self, Bucket, Key):
        return {"ContentLength": self.obj.size, "ETag": '"etag"'}

    def get_object(self, Bucket, Key, Range=None, IfMatch=None):
        first, end = 0, self.obj.size
        if Range:
            low, high = Range.removeprefix("bytes=").split("-")
            first, end = int(low), min(int(high) + 1, self.obj.size)
        return {"Body": FakeBody(self.obj, first, end)}


def store(monkeypatch, obj: FakeObject) -> FakeObject:
    monkeypatch.setattr(StorageBucket, "_client", lambda self: FakeS3(obj))
    return obj


# ---------------------------------------------------------------------------
# Stubs for the row and the limits, and an ASGI caller that keeps nothing
# ---------------------------------------------------------------------------

class Allowed:
    success = True


def make_row(**overrides) -> dict:
    row = {
        "id": "id-1",
        "slug": "s1",
        "title": "A video",
        "filename": "BidMirror_intro.mp4",
        "storage_path": "uploads/s1.mp4",
        "mime_type": "video/mp4",
        "source": "upload",
        "user_id": "owner",
    }
    row.update(overrides)
    return row


@pytest.fixture
def share(monkeypatch):
    """The one share every public route below finds; change the dict to change it."""
    row = make_row()

    async def fetch(slug, **kwargs):
        return row

    async def nothing(*args, **kwargs):
        return None

    for module in (shares_mod, preview_mod):
        monkeypatch.setattr(module, "_fetch_share", fetch)
        monkeypatch.setattr(module, "check_public_read_rate_limit", lambda ip: Allowed)
    monkeypatch.setattr(shares_mod, "check_media_read_rate_limit", lambda ip: Allowed, raising=False)
    monkeypatch.setattr(shares_mod, "check_password_rate_limit", lambda ip, slug: Allowed)
    monkeypatch.setattr(shares_mod, "verify_password", lambda password, stored: True)
    monkeypatch.setattr(shares_mod, "_increment_view_count", nothing)
    monkeypatch.setattr(shares_mod, "_increment_download_count", nothing)
    monkeypatch.setattr(shares_mod, "_retire_share_content", nothing)
    app.dependency_overrides[get_optional_user] = lambda: None
    yield row
    app.dependency_overrides.clear()


class Answer:
    def __init__(self, keep: bool):
        self.keep = keep
        self.status = 0
        self.headers: dict[str, str] = {}
        self.length = 0
        self.digest = hashlib.sha256()
        self.body = bytearray()

    async def send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode(): v.decode("latin-1") for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            data = message.get("body", b"")
            self.length += len(data)
            self.digest.update(data)
            if self.keep:
                self.body += data


def asgi_scope(path: str, *, method="GET", headers=None) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }


def call(path: str, *, method="GET", headers=None, body=b"", keep=False) -> Answer:
    answer = Answer(keep)
    scope = asgi_scope(path, method=method, headers=headers)

    async def run():
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()  # the client stays connected

        await app(scope, receive, answer.send)

    asyncio.run(run())
    return answer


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


# ---------------------------------------------------------------------------
# Bounded memory, route by route
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_download_streams_the_file(share, monkeypatch, size):
    obj = store(monkeypatch, FakeObject(size))
    answer, peak = peak_of(lambda: call("/api/shares/s1/download"))
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.length == size
    assert answer.digest.hexdigest() == obj.sha256()
    assert answer.headers["content-length"] == str(size)
    assert answer.headers["content-type"] == "video/mp4"
    assert answer.headers["cache-control"] == "no-transform"
    assert answer.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("flag", ["one_time_download", "burn_after_reading"])
def test_download_of_a_self_deleting_share_streams_a_copy(share, monkeypatch, flag):
    share[flag] = True
    obj = store(monkeypatch, FakeObject(VIDEO_SIZE))

    async def retire(row, **kwargs):
        obj.size = 0  # the object is gone before the answer is sent

    monkeypatch.setattr(shares_mod, "_retire_share_content", retire)
    expected = obj.sha256()
    answer, peak = peak_of(lambda: call("/api/shares/s1/download"))
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.length == VIDEO_SIZE
    assert answer.digest.hexdigest() == expected


def content_length_of_base64(size: int, empty_body: int) -> int:
    return empty_body + 4 * ((size + 2) // 3)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("route", ["content", "unlock"])
def test_content_and_unlock_stream_a_binary_file(share, monkeypatch, route, size):
    if route == "unlock":
        share["password_hash"] = "hash"
        request = dict(
            path="/api/shares/s1/unlock",
            method="POST",
            headers={"content-type": "application/json"},
            body=b'{"password": "pw"}',
        )
    else:
        request = dict(path="/api/shares/s1/content")
    store(monkeypatch, FakeObject(0))
    empty = call(**request, keep=True)
    empty_length = len(empty.body) + len("base64") - len("utf8")

    store(monkeypatch, FakeObject(size))
    answer, peak = peak_of(lambda: call(**request))
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.headers["content-type"] == "application/json"
    assert answer.length == content_length_of_base64(size, empty_length)
    assert answer.headers["content-length"] == str(answer.length)


@pytest.mark.parametrize("size", SIZES)
def test_raw_streams_the_file_and_a_range_of_it(share, monkeypatch, size):
    obj = store(monkeypatch, FakeObject(size))
    answer, peak = peak_of(lambda: call("/api/shares/s1/raw"))
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.digest.hexdigest() == obj.sha256()
    assert answer.headers["content-length"] == str(size)
    assert answer.headers["accept-ranges"] == "bytes"
    assert answer.headers["content-type"] == "video/mp4"
    assert answer.headers["content-disposition"].startswith("inline;")
    assert answer.headers["x-content-type-options"] == "nosniff"

    part, peak = peak_of(
        lambda: call("/api/shares/s1/raw", headers={"Range": "bytes=1000-"})
    )
    assert part.status == 206
    assert_bounded(peak)
    assert part.headers["content-range"] == f"bytes 1000-{size - 1}/{size}"
    assert part.headers["content-length"] == str(size - 1000)
    assert part.digest.hexdigest() == obj.sha256(1000)


class FakeVersionsClient:
    """shares and share_versions as get_version_content reads them; real storage client."""

    def __init__(self, storage):
        self.storage = storage

    def table(self, name):
        rows = {
            "shares": [{"user_id": "owner"}],
            "share_versions": [
                {"storage_path": "versions/s1/1.dxe", "enc_version": 1, "dek_wrapped_owner": "dek"}
            ],
        }[name]

        class Query:
            data = rows

            def select(self, *args):
                return self

            def eq(self, *args):
                return self

            def execute(self):
                return self

        return Query()


@pytest.mark.parametrize("size", SIZES)
def test_version_content_streams_the_container(monkeypatch, size):
    fake = FakeVersionsClient(versions_mod.get_admin_client().storage)
    monkeypatch.setattr(versions_mod, "get_admin_client", lambda: fake)
    app.dependency_overrides[get_current_user] = lambda: User(id="owner", email="o@example.com")
    try:
        store(monkeypatch, FakeObject(size))
        answer, peak = peak_of(lambda: call("/api/shares/s1/versions/1/content"))
    finally:
        app.dependency_overrides.clear()
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.length > 4 * (size // 3)
    assert answer.headers["content-length"] == str(answer.length)


@pytest.mark.parametrize("size", SIZES)
def test_group_zip_is_not_built_in_memory(monkeypatch, size):
    rows = [make_row(filename="a.mp4"), make_row(filename="b.mp4")]

    async def group(slug):
        return {"slug": slug}

    async def group_shares(slug, user):
        return rows

    monkeypatch.setattr(group_mod, "_fetch_group", group)
    monkeypatch.setattr(group_mod, "_fetch_group_shares", group_shares)
    monkeypatch.setattr(group_mod, "check_bulk_download_rate_limit", lambda ip: Allowed)
    obj = store(monkeypatch, FakeObject(size // 2))
    answer, peak = peak_of(lambda: call("/api/download/group/g1", keep=False))
    assert answer.status == 200
    assert_bounded(peak)
    assert answer.headers["content-type"] == "application/zip"
    assert answer.headers["content-length"] == str(answer.length)

    # A small group again, to read the archive itself.
    obj = store(monkeypatch, FakeObject(3000))
    small = call("/api/download/group/g1", keep=True)
    archive = zipfile.ZipFile(io.BytesIO(bytes(small.body)))
    assert archive.namelist() == ["a.mp4", "b.mp4"]
    assert archive.read("b.mp4") == obj.slice(0, obj.size)


@pytest.mark.parametrize("size", SIZES)
def test_preview_reads_a_text_file_in_pieces(share, monkeypatch, size):
    share.update(filename="big.py", mime_type="text/x-python")
    store(monkeypatch, FakeObject(size, TEXT))
    answer, peak = peak_of(lambda: call("/api/shares/s1/preview", keep=True))
    assert answer.status == 200
    assert_bounded(peak)
    preview = json.loads(bytes(answer.body))
    assert preview["lines_total"] == size // len(TEXT) + 1
    assert preview["content"].split("\n")[0] == "x" * 99


@pytest.mark.parametrize("size", SIZES)
def test_a_document_read_gives_up_on_a_binary_file_early(monkeypatch, size):
    store(monkeypatch, FakeObject(size))
    client = versions_mod.get_admin_client()
    content, peak = peak_of(
        lambda: asyncio.run(
            document_helpers.fetch_content(client, make_row(), binary_as_empty=True)
        )
    )
    assert content == ""
    assert_bounded(peak)


# ---------------------------------------------------------------------------
# The answers are what they were
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "stored",
    [
        b"",
        b'<h1>"quoted" \\ back\\slash</h1>\r\n\t\x00\x1f',
        "tiếng Việt, 日本語, 🎬 across chunks\u2028".encode() * 7,
        bytes(range(256)) * 3,
        b"text then a cut-off character \xf0\x9f",
    ],
    ids=["empty", "escapes", "multibyte", "binary", "truncated-utf8"],
)
def test_content_bytes_match_a_json_response_of_the_whole_file(share, monkeypatch, stored):
    from app.internal import stored_file

    # Small pieces, so characters and base64 groups cross chunk edges.
    monkeypatch.setattr(stored_file, "CHUNK", 5)
    monkeypatch.setattr(stored_file, "_TEXT_CHUNK", 5)
    monkeypatch.setattr(stored_file, "_BASE64_CHUNK", 6)
    store(monkeypatch, FakeObject(len(stored), stored or b"-"))
    answer = call("/api/shares/s1/content", keep=True)

    try:
        content, encoding = stored.decode("utf-8"), "utf8"
    except UnicodeDecodeError:
        content, encoding = base64.b64encode(stored).decode(), "base64"
    expected = shares_mod.ShareContentResponse(
        slug="s1",
        filename=share["filename"],
        title=share["title"],
        content=content,
        encoding=encoding,
    ).model_dump()
    assert bytes(answer.body) == JSONResponse(content=expected).body
    assert answer.headers["content-length"] == str(len(answer.body))


@pytest.mark.parametrize(
    "header, status, content_range",
    [
        ("bytes=0-0", 206, "bytes 0-0/100"),
        ("bytes=10-19", 206, "bytes 10-19/100"),
        ("bytes=90-500", 206, "bytes 90-99/100"),
        ("bytes=-10", 206, "bytes 90-99/100"),
        ("bytes=-500", 206, "bytes 0-99/100"),
        ("bytes=100-", 416, "bytes */100"),
        ("bytes=-0", 416, "bytes */100"),
        ("bytes=5-1", 200, None),
        ("bytes=0-1,5-9", 200, None),
        ("lines=1-2", 200, None),
    ],
)
def test_raw_ranges(share, monkeypatch, header, status, content_range):
    obj = store(monkeypatch, FakeObject(100))
    answer = call("/api/shares/s1/raw", headers={"Range": header}, keep=True)
    assert answer.status == status
    assert answer.headers.get("content-range") == content_range
    if status == 206:
        first, last = map(int, content_range.split()[1].split("/")[0].split("-"))
        assert bytes(answer.body) == obj.slice(first, last - first + 1)


@pytest.mark.parametrize(
    "change, status",
    [
        ({"mime_type": "text/html"}, 415),
        ({"mime_type": "image/svg+xml"}, 415),
        ({"mime_type": None}, 415),
        ({"encrypted": True}, 415),
        ({"enc_version": 1}, 415),
        ({"burn_after_reading": True}, 409),
        ({"one_time_download": True}, 409),
        ({"password_hash": "hash"}, 403),
        ({"max_downloads": 1, "download_count": 1}, 410),
        ({"mime_type": "Video/MP4; codecs=avc1"}, 200),
    ],
)
def test_raw_serves_only_what_may_be_shown_inline(share, monkeypatch, change, status):
    share.update(change)
    store(monkeypatch, FakeObject(100))
    assert call("/api/shares/s1/raw").status == status


def test_raw_counts_a_view_once_per_whole_file_answer(share, monkeypatch):
    seen = []

    async def count(share_id):
        seen.append(share_id)

    monkeypatch.setattr(shares_mod, "_increment_view_count", count)
    store(monkeypatch, FakeObject(100))
    for header in ({}, {"Range": "bytes=0-"}, {"Range": "bytes=0-1"}, {"Range": "bytes=50-"}):
        call("/api/shares/s1/raw", headers=header)
    assert len(seen) == 2


# ---------------------------------------------------------------------------
# Many clients that stop reading
# ---------------------------------------------------------------------------

READERS = 60


def held_by_paused_readers(path: str, messages: int) -> int:
    """Python memory held while READERS clients each stop after `messages` body messages."""

    async def run() -> int:
        paused, release = asyncio.Semaphore(0), asyncio.Event()

        async def reader():
            sent, seen = False, 0

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.Event().wait()

            async def send(message):
                nonlocal seen
                if message["type"] == "http.response.body" and message.get("body"):
                    seen += 1
                    if seen == messages:
                        paused.release()
                        await release.wait()
                        raise ConnectionError("client gave up")

            await app(asgi_scope(path), receive, send)

        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            tasks = [asyncio.create_task(reader()) for _ in range(READERS)]
            try:
                async with asyncio.timeout(60):
                    for _ in range(READERS):
                        await paused.acquire()
                return tracemalloc.get_traced_memory()[0] - before
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            tracemalloc.stop()

    return asyncio.run(run())


# /content sends the JSON head first, so its second message is the first piece of the file.
@pytest.mark.parametrize(
    "route, messages, size, limit",
    [
        ("raw", 1, VIDEO_SIZE, 40),
        ("download", 1, VIDEO_SIZE, 40),
        ("content", 2, 2 * 1024 * 1024, 56),
    ],
)
def test_paused_readers_do_not_pile_up_memory(share, monkeypatch, route, messages, size, limit):
    """A paused video player keeps its request open; 60 of them killed the 512 Mi API."""
    store(monkeypatch, FakeObject(size))

    held = held_by_paused_readers(f"/api/shares/s1/{route}", messages)

    assert held < limit * 1024 * 1024, f"{held / 1024 / 1024:.0f} MiB held"


# ---------------------------------------------------------------------------
# A read that fails costs the share nothing
# ---------------------------------------------------------------------------

class BrokenS3(FakeS3):
    """Storage that stops answering at byte `fail_from`, after the HEAD was fine.

    With 0 it is an object replaced between the HEAD and the first read.
    """

    def __init__(self, obj: FakeObject, fail_from: int):
        super().__init__(obj)
        self.fail_from = fail_from

    def get_object(self, Bucket, Key, Range=None, IfMatch=None):
        answer = super().get_object(Bucket, Key, Range=Range, IfMatch=IfMatch)
        body, fail_from = answer["Body"], self.fail_from
        read = body.read

        def read_or_fail(amount=None):
            if body.position >= fail_from:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "GetObject")
            return read(amount)

        body.read = read_or_fail
        return answer


@pytest.fixture
def counted(monkeypatch):
    """Every view and download the request counted."""
    seen = []

    def recorder(kind):
        async def record(share_id):
            seen.append(kind)

        return record

    monkeypatch.setattr(shares_mod, "_increment_view_count", recorder("view"))
    monkeypatch.setattr(shares_mod, "_increment_download_count", recorder("download"))
    return seen


def break_storage(monkeypatch, fail_from: int):
    broken = BrokenS3(FakeObject(VIDEO_SIZE), fail_from)
    monkeypatch.setattr(StorageBucket, "_client", lambda self: broken)


@pytest.mark.parametrize(
    "route, change",
    [("download", {}), ("download", {"max_downloads": 1}), ("raw", {})],
    ids=["download", "limited-download", "raw"],
)
def test_a_read_that_fails_at_the_first_byte_counts_nothing(share, counted, monkeypatch, route, change):
    share.update(change)
    break_storage(monkeypatch, fail_from=0)

    assert call(f"/api/shares/s1/{route}").status == 500
    assert counted == []


def test_a_limited_download_that_fails_midway_uses_no_allowance(share, counted, monkeypatch):
    share["max_downloads"] = 1
    break_storage(monkeypatch, fail_from=shares_mod.CHUNK)

    assert call("/api/shares/s1/download").status == 500
    assert counted == []


def test_a_limited_download_streams_the_whole_file_and_counts_once(share, counted, monkeypatch):
    share["max_downloads"] = 1
    obj = store(monkeypatch, FakeObject(VIDEO_SIZE))

    answer, peak = peak_of(lambda: call("/api/shares/s1/download"))

    assert answer.status == 200
    assert_bounded(peak)
    assert answer.digest.hexdigest() == obj.sha256()
    assert sorted(counted) == ["download", "view"]
