"""The page-image scan reads stored objects in bounded chunks (OOM guard).

The prod image was OOMKilled at 512 Mi because collect_page_images and
_keys_other_plain_shares_use downloaded each stored object WHOLE (objects
can be 500 MB) before running the key regex. These tests pin the bounded
behavior:

a   a 64 MiB object is scanned for both of its keys with a peak Python
    memory far below the object size (tracemalloc);
a2  the streaming scan returns exactly what the old whole-read text scan
    returns, for keys placed at every offset around a chunk boundary and
    for multi-chunk objects; one regex window never sees more than
    _SCAN_CHUNK + _SCAN_CARRY bytes; the end-of-window rule keeps the
    "…/abc" + "def.png" case equal to the whole scan; a longer key whose
    boundary falls past the carry is the documented miss;
b   the other-share read stops at _MAX_OTHER_OBJECT_BYTES plus one chunk:
    a larger object keeps every undecided key (same reason text), an
    object of the cap is scanned, cap + 1 byte keeps everything, and no
    whole-object download happens anymore;
c   a failure in the middle of the stream is a read failure (strict
    raises, lenient warns once with a traceback, the other-share scan
    keeps every key); StorageBucket.iter_chunks closes the boto body on a
    normal end, an early stop and a stream raise; a real empty object
    yields nothing and a missing key raises the same ClientError as
    download.

On the unmodified base (39ffc39, where objects are read whole) every test
of a, b and c fails on its own assertion, or — for the tests of the
branch-only streaming API — on pytest.fail("no streaming scan in this
code"); the storage tests patch StorageBucket.iter_chunks with
raising=False so the file imports and runs there too.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import tempfile
import time
import tracemalloc
import uuid

import pytest

from core.db import StorageBucket
from app.internal import page_images as page_images_mod
from app.internal.page_images import (
    _keys_other_plain_shares_use,
    collect_page_images,
    page_image_keys,
    retire_page_images,
)
from tests.conftest import unique_ip

logger = logging.getLogger(__name__)

# Forced-high-byte table: any byte mapped through it is >= 0x80, so filler
# built with it is never valid UTF-8 and can never contain ASCII key text.
_HIGH = bytes((b | 0x80) & 0xFF for b in range(256))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _require_scan_parts():
    """The branch-only names; on the base this is the sanctioned stop."""
    from app.internal import page_images as pi

    parts = (
        getattr(pi, "_keys_from_chunks", None),
        getattr(pi, "_SCAN_CHUNK", None),
        getattr(pi, "_SCAN_CARRY", None),
        getattr(pi, "_IMAGE_KEY_RE_B", None),
    )
    if None in parts:
        pytest.fail("no streaming scan in this code")
    return (pi,) + parts


def _token(n: int = 16) -> str:
    return uuid.uuid4().hex[:n]


def _key(owner_id: str, n: int = 16) -> str:
    return f"public/uploads/{owner_id}/{_token(n)}.png"


def _filler(n: int, rng: random.Random) -> bytes:
    return rng.randbytes(n).translate(_HIGH)


def _plain_row(owner_id: str, storage_path: str, **overrides) -> dict:
    row = {
        "user_id": owner_id,
        "slug": f"qa-oom-{_token(12)}",
        "source": "editor",  # bucket_for → html-files
        "storage_path": storage_path,
        "enc_version": None,
        "content": None,
        "content_html": None,
        "content_text": None,
    }
    row.update(overrides)
    return row


def _record(seed, owner_id: str, key: str) -> None:
    seed.db.table("image_uploads").insert({
        "user_id": owner_id,
        "storage_path": key,
        "file_size": 3,
    }).execute()


def _drop_image_rows(seed, owner_id: str) -> None:
    seed.db.table("image_uploads").delete().eq("user_id", owner_id).execute()


def _put_object(seed, bucket: str, key: str, body: bytes) -> None:
    seed.db.storage.from_(bucket).upload(
        key, body, file_options={"content-type": "application/octet-stream"}
    )


def _remove_objects(seed, keys: list[str]) -> None:
    for key in keys:
        try:
            seed.db.storage.from_("html-files").remove([key])
        except Exception:
            pass


def _chunkify(data: bytes, size: int) -> list[bytes]:
    return [data[i:i + size] for i in range(0, len(data), size)]


def _crafted_keys(owner_id: str, count: int) -> bytes:
    """`count` distinct keys of one owner, one per ~52-56 bytes, separated
    by a space (the whole-read text scan finds every one of them)."""
    return "".join(
        f"public/uploads/{owner_id}/K{i:020d}.png " for i in range(count)
    ).encode("ascii")


class _CountingChunks:
    """Hands the object out in `size`-byte chunks and counts the bytes it
    handed out — a small proxy for what the scan pulled from the stream."""

    def __init__(self, data: bytes, size: int):
        self.data = data
        self.size = size
        self.handed = 0

    def __iter__(self):
        for i in range(0, len(self.data), self.size):
            chunk = self.data[i:i + self.size]
            self.handed += len(chunk)
            yield chunk


def _lazy_long_key_chunks(owner_id: str, count: int, key_len: int, size: int):
    """Yields `size`-byte chunks of an object made of `count` distinct keys
    of `key_len` bytes each, one key built at a time — the object itself is
    never held in memory."""
    prefix = f"public/uploads/{owner_id}/L"
    tail_len = key_len - len(prefix) - 20 - 4
    buf = bytearray()
    for i in range(count):
        key = f"{prefix}{i:020d}{'m' * tail_len}.png".encode("ascii")
        assert len(key) == key_len
        buf += key + b"\n"
        while len(buf) >= size:
            yield bytes(buf[:size])
            del buf[:size]
    if buf:
        yield bytes(buf)


def _other_share_pointing_at(seed, owner, obj_key: str) -> dict:
    """A live plain text share of the owner whose stored object is obj_key."""
    body = "no keys in here"
    other = seed.share(
        owner, body=body, content=body, content_text=body
    )
    seed.db.table("shares").update(
        {"storage_path": obj_key}
    ).eq("id", other["id"]).execute()
    return other


def _count_reads(monkeypatch, real_iter, real_download) -> dict:
    """Count the bytes storage hands out through iter_chunks and download."""
    handed = {"iter": 0, "download": 0, "max_chunk": 0}

    if real_iter is not None:
        def iter_counting(self, path, chunk_size):
            gen = real_iter(self, path, chunk_size)

            def wrapped():
                try:
                    for chunk in gen:
                        handed["iter"] += len(chunk)
                        handed["max_chunk"] = max(handed["max_chunk"], len(chunk))
                        yield chunk
                finally:
                    gen.close()

            return wrapped()

        monkeypatch.setattr(StorageBucket, "iter_chunks", iter_counting, raising=False)

    if real_download is not None:
        def download_counting(self, path):
            raw = real_download(self, path)
            handed["download"] += len(raw)
            return raw

        monkeypatch.setattr(StorageBucket, "download", download_counting)

    return handed


class _FakeBody:
    """A boto StreamingBody stand-in with a close counter."""

    def __init__(self, chunks, error=None):
        self.chunks = list(chunks)
        self.error = error
        self.closes = 0

    def iter_chunks(self, chunk_size):
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error

    def close(self):
        self.closes += 1


class _FakeS3:
    def __init__(self, body):
        self.body = body

    def get_object(self, Bucket, Key):
        return {"Body": self.body}


# ---------------------------------------------------------------------------
# a: a 64 MiB object is scanned in bounded memory
# ---------------------------------------------------------------------------

def test_a_large_object_is_scanned_in_bounded_windows(client, seed):
    """A 64 MiB non-UTF-8 object with two recorded keys of its owner — one
    straddling the first chunk boundary, one in the last 4 KiB — comes back
    with both keys, and the whole call peaks far below the object size."""
    # only the documented chunk size is needed here, so the control run on
    # the unmodified base fails on its own memory assertion, not on the
    # branch-only guard
    chunk = getattr(page_images_mod, "_SCAN_CHUNK", 1024 * 1024)
    owner = seed.user()
    key1 = _key(owner.id)
    key2 = _key(owner.id)
    page_key = f"qa-oom/{_token()}.html"
    total_chunks = 64  # 64 MiB at the real 1 MiB scan chunk
    rng = random.Random(20261219)

    fd, tmp_path = tempfile.mkstemp(suffix=".bin")
    try:
        block = _filler(chunk, rng)  # 1 MiB of non-UTF-8 filler
        with os.fdopen(fd, "wb") as f:
            for _ in range(total_chunks):
                f.write(block)
        # key1 straddles the first chunk boundary; key2 in the last 4 KiB
        with open(tmp_path, "r+b") as f:
            f.seek(chunk - len(key1) // 2)
            f.write(key1.encode("ascii"))
            f.seek(total_chunks * chunk - 200)
            f.write(key2.encode("ascii"))
        with open(tmp_path, "rb") as f:
            # streaming upload: the file object is read in blocks, never whole
            seed.db.storage.from_("html-files")._client().put_object(
                Bucket="html-files",
                Key=page_key,
                Body=f,
                ContentType="application/octet-stream",
            )

        _record(seed, owner.id, key1)
        _record(seed, owner.id, key2)
        row = _plain_row(owner.id, page_key)

        tracemalloc.start()
        start = time.monotonic()
        try:
            keys = asyncio.run(collect_page_images(seed.db, row))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        elapsed = time.monotonic() - start

        print(
            f"[bounded-read] 64 MiB object: {elapsed:.2f}s, "
            f"tracemalloc peak {peak / 1048576:.1f} MiB"
        )
        assert set(keys) == {key1, key2}, keys
        # 32 MiB is 30 times the 1 MiB scan chunk: the scan works in windows
        # of _SCAN_CHUNK + _SCAN_CARRY bytes, so nothing here may scale with
        # the 64 MiB object (the whole read it replaced holds the object
        # bytes plus their decoded string, far past this bound).
        assert peak < 32 * 1024 * 1024, (
            f"peak {peak / 1048576:.1f} MiB is not bounded away from the "
            "object size"
        )
    finally:
        _remove_objects(seed, [page_key])
        _drop_image_rows(seed, owner.id)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# a2: the streaming scan equals the whole-read text scan
# ---------------------------------------------------------------------------

def test_a2_scan_equals_the_whole_scan_around_a_boundary(monkeypatch):
    """Keys placed at every offset around a chunk boundary — two- and
    three-chunk objects, random non-UTF-8 filler — come out exactly as the
    old whole-read scan (page_image_keys on the decoded text)."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    rng = random.Random(42)
    owner = "uid-QA-123"
    other_owner = "uid-someone-else"
    key = _key(owner, 16).encode("ascii")
    other_key = _key(other_owner, 16).encode("ascii")
    # half-window: the buffer spans one carry + key on each side of the split
    w = carry + len(key) + 8

    cases = 0
    for layout in ("two", "three"):
        if layout == "two":
            total, splits = 2 * w, [w]
        else:
            total, splits = 3 * w, [w, 2 * w]
        for boundary in splits:
            # the boundary falls at every offset in and around the key
            for delta in range(-carry - 3, len(key) + carry + 4):
                start = boundary - delta
                if start < 0 or start + len(key) > boundary + w:
                    continue
                buf = bytearray(_filler(total, rng))
                buf[start:start + len(key)] = key
                ostart = total - len(other_key) - 1  # away from the boundary
                buf[ostart:ostart + len(other_key)] = other_key
                data = bytes(buf)
                if layout == "two":
                    chunks = [data[:w], data[w:]]
                else:
                    chunks = [data[:w], data[w:2 * w], data[2 * w:]]
                got = fn(chunks, owner)
                want = page_image_keys(data.decode("utf-8", "replace"), owner)
                cases += 1
                assert got == want, (
                    f"layout={layout} boundary={boundary} delta={delta} "
                    f"start={start}: got={got} want={want}"
                )
    assert cases > 1000, cases


def test_a2_case_c_prefix_at_boundary_is_never_taken(monkeypatch):
    """The end-of-window rule: "…/abc" ending exactly at a chunk boundary
    with "def.png" in the next chunk is one key ("…/abcdef.png"), exactly
    as the whole scan says — never the truncated prefix key."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-QA-123"
    small = 64
    prefix = f"public/uploads/{owner}/abc".encode("ascii")
    buf = bytearray(_filler(3 * small, random.Random(7)))
    # the prefix ends exactly at the first chunk boundary
    start = small - len(prefix)
    buf[start:start + len(prefix)] = prefix
    buf[small:small + len(b"def.png")] = b"def.png"
    data = bytes(buf)
    chunks = [data[:small], data[small:2 * small], data[2 * small:]]

    got = fn(chunks, owner)
    want = page_image_keys(data.decode("utf-8", "replace"), owner)
    whole = f"public/uploads/{owner}/abcdef.png"
    assert got == want, (got, want)
    assert got == [whole], got
    assert f"public/uploads/{owner}/abc" not in got


def test_a2_case_d_a_longer_run_is_never_a_candidate(monkeypatch):
    """The length rule: a run longer than _MAX_KEY_BYTES is not a candidate,
    whatever a boundary does — the whole scan would return it; the bounded
    scan never does."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-QA-123"
    split = carry + 32
    long_key = f"public/uploads/{owner}/{'n' * (carry + 12)}.png".encode("ascii")
    buf = bytearray(_filler(3 * split, random.Random(8)))
    start = split - carry - 2  # the boundary falls carry + 2 bytes after the start
    buf[start:start + len(long_key)] = long_key
    data = bytes(buf)
    chunks = [data[:split], data[split:2 * split], data[2 * split:]]

    assert fn(chunks, owner) == []
    assert page_image_keys(data.decode("utf-8", "replace"), owner) == [
        long_key.decode("ascii")
    ]


def test_a2_non_ascii_owner_id_finds_nothing_and_never_raises(monkeypatch):
    """An owner id with a non-ASCII character: no exception, no key — the
    same answer the whole-read text scan gives. This test can only exist on
    this branch: the old code calls page_image_keys on text, which already
    returns no key for such an id, so there the test fails only with
    "no streaming scan in this code"."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-ünïcode"  # a non-ASCII character in the owner id
    key = _key("uid-plain-owner", 16).encode("ascii")  # a key-looking run
    buf = bytearray(_filler(2 * 64, random.Random(11)))
    buf[20:20 + len(key)] = key
    data = bytes(buf)
    chunks = [data[:64], data[64:]]
    assert fn(chunks, owner) == []  # must not raise UnicodeEncodeError


def test_a2_real_chunk_windows_stay_bounded_and_equal(monkeypatch):
    """At the real _SCAN_CHUNK: the regex never sees more than
    _SCAN_CHUNK + _SCAN_CARRY bytes, and the result still equals the whole
    scan for real-size objects (straddling, end-at-boundary, tail and
    mid-chunk keys, and another owner's key)."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    rng = random.Random(2026)
    owner = "uid-QA-123"
    sizes: list[int] = []

    class _WindowProxy:
        def __init__(self, real):
            self.real = real

        def finditer(self, window):
            sizes.append(len(window))
            return self.real.finditer(window)

    monkeypatch.setattr(pi, "_IMAGE_KEY_RE_B", _WindowProxy(re_b))

    total = 3 * chunk + 200_000
    buf = bytearray(_filler(total, rng))
    placed = []
    key_straddle = _key(owner, 16).encode("ascii")
    start = chunk - len(key_straddle) // 2
    buf[start:start + len(key_straddle)] = key_straddle
    placed.append(key_straddle)
    key_end = _key(owner, 16).encode("ascii")
    start = 2 * chunk - len(key_end)  # ends exactly at the second boundary
    buf[start:start + len(key_end)] = key_end
    placed.append(key_end)
    key_mid = _key(owner, 16).encode("ascii")
    start = 2 * chunk + 500_000  # well inside a chunk
    buf[start:start + len(key_mid)] = key_mid
    placed.append(key_mid)
    tail = _key(owner, 16).encode("ascii")  # in the last 1 KiB
    buf[total - 1000:total - 1000 + len(tail)] = tail
    placed.append(tail)
    stray = _key("uid-someone-else", 16).encode("ascii")
    buf[500:500 + len(stray)] = stray
    data = bytes(buf)
    chunks = _chunkify(data, chunk)

    got = fn(chunks, owner)
    want = page_image_keys(data.decode("utf-8", "replace"), owner)
    assert sizes, "the proxy saw no window"
    assert max(sizes) <= chunk + carry, max(sizes)
    assert got == want, (got, want)
    assert set(got) == {k.decode("ascii") for k in placed}, got


# ---------------------------------------------------------------------------
# b: the other-share object read stops at the cap plus one chunk
# ---------------------------------------------------------------------------

def test_b_object_beyond_the_cap_keeps_every_key_and_reads_bounded(
    client, seed, monkeypatch, caplog
):
    """An 8 MiB object (twice the cap) on another live plain share that
    names no key: every undecided key is kept, with today's reason text,
    and storage hands out at most the cap plus one chunk — never a whole
    download."""
    cap = page_images_mod._MAX_OTHER_OBJECT_BYTES
    chunk = getattr(page_images_mod, "_SCAN_CHUNK", 1024 * 1024)
    owner = seed.user()
    k1, k2 = _key(owner.id), _key(owner.id)
    obj_key = f"qa-oom/{_token()}.html"

    real_iter = getattr(StorageBucket, "iter_chunks", None)
    real_download = StorageBucket.download
    handed = _count_reads(monkeypatch, real_iter, real_download)

    try:
        _other_share_pointing_at(seed, owner, obj_key)
        seed.objects.append(obj_key)
        _put_object(seed, "html-files", obj_key, _filler(2 * cap, random.Random(1)))
        row = seed.share(owner)  # the transitioning row: a distinct share id

        with caplog.at_level(logging.INFO):
            res = asyncio.run(_keys_other_plain_shares_use(seed.db, row, [k1, k2]))
    finally:
        _remove_objects(seed, [obj_key])

    assert res == {k1, k2}, res
    assert "larger than" in caplog.text
    # streaming, never a whole-object download
    assert handed["download"] == 0, handed
    assert handed["iter"] > 0, handed
    assert handed["iter"] <= cap + chunk, handed
    assert handed["max_chunk"] <= chunk, handed


def test_b_object_of_exactly_the_cap_is_scanned(client, seed, monkeypatch):
    """An object of exactly the cap is scanned: its key comes back as
    referenced, and the read is still the bounded stream."""
    cap = page_images_mod._MAX_OTHER_OBJECT_BYTES
    chunk = getattr(page_images_mod, "_SCAN_CHUNK", 1024 * 1024)
    owner = seed.user()
    found = _key(owner.id)
    other_key = _key(owner.id)
    rng = random.Random(2)
    obj_key = f"qa-oom/{_token()}.html"

    real_iter = getattr(StorageBucket, "iter_chunks", None)
    handed = _count_reads(monkeypatch, real_iter, StorageBucket.download)

    try:
        _other_share_pointing_at(seed, owner, obj_key)
        seed.objects.append(obj_key)
        body = bytearray(_filler(cap, rng))
        body[cap - 1000:cap - 1000 + len(found)] = found.encode("ascii")
        _put_object(seed, "html-files", obj_key, bytes(body))
        row = seed.share(owner)

        res = asyncio.run(
            _keys_other_plain_shares_use(seed.db, row, [found, other_key])
        )
    finally:
        _remove_objects(seed, [obj_key])

    assert res == {found}, res
    assert handed["download"] == 0, handed
    assert handed["iter"] > 0, handed
    assert handed["iter"] <= cap + chunk, handed
    assert handed["max_chunk"] <= chunk, handed


def test_b_cap_plus_one_byte_keeps_everything(client, seed, monkeypatch, caplog):
    """One byte past the cap: every undecided key is kept (the key inside
    the object is NOT taken as referenced), with today's reason text."""
    cap = page_images_mod._MAX_OTHER_OBJECT_BYTES
    chunk = getattr(page_images_mod, "_SCAN_CHUNK", 1024 * 1024)
    owner = seed.user()
    inside = _key(owner.id)
    other_key = _key(owner.id)
    rng = random.Random(3)
    obj_key = f"qa-oom/{_token()}.html"

    real_iter = getattr(StorageBucket, "iter_chunks", None)
    handed = _count_reads(monkeypatch, real_iter, StorageBucket.download)

    try:
        _other_share_pointing_at(seed, owner, obj_key)
        seed.objects.append(obj_key)
        body = bytearray(_filler(cap + 1, rng))
        body[cap - 500:cap - 500 + len(inside)] = inside.encode("ascii")
        _put_object(seed, "html-files", obj_key, bytes(body))
        row = seed.share(owner)

        with caplog.at_level(logging.INFO):
            res = asyncio.run(
                _keys_other_plain_shares_use(seed.db, row, [inside, other_key])
            )
    finally:
        _remove_objects(seed, [obj_key])

    assert res == {inside, other_key}, res
    assert "larger than" in caplog.text
    assert handed["download"] == 0, handed
    assert handed["iter"] > 0, handed
    assert handed["iter"] <= cap + chunk, handed


# ---------------------------------------------------------------------------
# c: mid-stream failures and body closing
# ---------------------------------------------------------------------------

def test_c_collect_mid_stream_failure_strict_raises(client, seed, monkeypatch):
    """A stream that yields one chunk and then fails is a read failure:
    strict=True raises it (never 'no keys')."""
    owner = seed.user()
    col_key = _key(owner.id)
    page_key = f"qa-oom/{_token()}.html"
    _record(seed, owner.id, col_key)
    try:
        _put_object(seed, "html-files", page_key, b"\xff" * 1000)
        seed.objects.append(page_key)
        row = _plain_row(
            owner.id, page_key, content=f'<img src="{col_key}">'
        )

        def fake_iter(self, path, chunk_size):
            yield b"\xff" * 10
            raise RuntimeError("mid-stream failure")

        monkeypatch.setattr(StorageBucket, "iter_chunks", fake_iter, raising=False)
        with pytest.raises(RuntimeError):
            asyncio.run(collect_page_images(seed.db, row, strict=True))
    finally:
        _remove_objects(seed, [page_key])
        _drop_image_rows(seed, owner.id)


def test_c_collect_mid_stream_failure_lenient_warns_once(
    client, seed, monkeypatch, caplog
):
    """Lenient: one warning with a traceback, and the collect still returns
    the column candidates."""
    owner = seed.user()
    col_key = _key(owner.id)
    page_key = f"qa-oom/{_token()}.html"
    _record(seed, owner.id, col_key)
    try:
        _put_object(seed, "html-files", page_key, b"\xff" * 1000)
        seed.objects.append(page_key)
        row = _plain_row(
            owner.id, page_key, content=f'<img src="{col_key}">'
        )

        def fake_iter(self, path, chunk_size):
            yield b"\xff" * 10
            raise RuntimeError("mid-stream failure")

        monkeypatch.setattr(StorageBucket, "iter_chunks", fake_iter, raising=False)
        with caplog.at_level(logging.WARNING):
            keys = asyncio.run(collect_page_images(seed.db, row, strict=False))
    finally:
        _remove_objects(seed, [page_key])
        _drop_image_rows(seed, owner.id)

    assert col_key in keys, keys
    warnings = [
        r for r in caplog.records
        if "could not read the object" in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    assert warnings[0].exc_info is not None


def test_c_other_share_mid_stream_failure_keeps_every_key(
    client, seed, monkeypatch, caplog
):
    """A mid-stream failure on another share's object: one warning with a
    traceback and every undecided key is kept."""
    owner = seed.user()
    k1, k2 = _key(owner.id), _key(owner.id)
    obj_key = f"qa-oom/{_token()}.html"

    try:
        other = _other_share_pointing_at(seed, owner, obj_key)
        seed.objects.append(obj_key)
        _put_object(seed, "html-files", obj_key, b"\xff" * 1000)
        row = seed.share(owner)

        def fake_iter(self, path, chunk_size):
            yield b"\xff" * 10
            raise RuntimeError("mid-stream failure")

        monkeypatch.setattr(StorageBucket, "iter_chunks", fake_iter, raising=False)
        with caplog.at_level(logging.WARNING):
            res = asyncio.run(_keys_other_plain_shares_use(seed.db, row, [k1, k2]))
    finally:
        _remove_objects(seed, [obj_key])

    assert res == {k1, k2}, res
    warnings = [
        r for r in caplog.records
        if "could not read the object of another share" in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    assert warnings[0].exc_info is not None


def test_c_iter_chunks_closes_the_body(monkeypatch):
    """The streaming read closes the boto body on a normal end, when the
    consumer stops early, and when the stream raises; every chunk stays
    within chunk_size and an empty object yields nothing."""
    _require_scan_parts()

    def run_with(body):
        fake = _FakeS3(body)
        # stays patched until monkeypatch undoes it at test end: the
        # generator is lazy and calls get_object on its first next()
        monkeypatch.setattr(StorageBucket, "_client", lambda self: fake)
        return StorageBucket("html-files")

    # normal end
    body = _FakeBody([b"a" * 4, b"b" * 3])
    bucket = run_with(body)
    with contextlib.closing(bucket.iter_chunks("k", 4)) as gen:
        out = list(gen)
    assert out == [b"a" * 4, b"b" * 3], out
    assert all(len(c) <= 4 for c in out)
    assert body.closes == 1, body.closes

    # consumer stops early
    body = _FakeBody([b"a" * 4, b"b" * 3])
    bucket = run_with(body)
    gen = bucket.iter_chunks("k", 4)
    try:
        first = next(gen)
        assert first == b"a" * 4
        assert body.closes == 0
    finally:
        gen.close()
    assert body.closes == 1, body.closes

    # the stream raises
    body = _FakeBody([b"a" * 4], error=RuntimeError("boom"))
    bucket = run_with(body)
    with contextlib.closing(bucket.iter_chunks("k", 4)) as gen:
        with pytest.raises(RuntimeError):
            list(gen)
    assert body.closes == 1, body.closes

    # an empty object yields nothing
    body = _FakeBody([])
    bucket = run_with(body)
    with contextlib.closing(bucket.iter_chunks("k", 4)) as gen:
        assert list(gen) == []
    assert body.closes == 1, body.closes


def test_c_real_empty_object_and_missing_key_match_download(client, seed):
    """Against the real bucket: an empty object yields nothing, and a
    missing key raises the same ClientError from get_object that download
    raises."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    from botocore.exceptions import ClientError

    bucket = seed.db.storage.from_("html-files")
    empty_key = f"qa-oom/empty-{_token()}.bin"
    try:
        _put_object(seed, "html-files", empty_key, b"")
        with contextlib.closing(bucket.iter_chunks(empty_key, chunk)) as gen:
            assert list(gen) == []
    finally:
        _remove_objects(seed, [empty_key])

    missing = f"qa-oom/missing-{_token()}.bin"
    with pytest.raises(ClientError) as from_download:
        bucket.download(missing)
    with pytest.raises(ClientError) as from_stream:
        with contextlib.closing(bucket.iter_chunks(missing, chunk)) as gen:
            list(gen)
    code_d = (from_download.value.response.get("Error") or {}).get("Code")
    code_s = (from_stream.value.response.get("Error") or {}).get("Code")
    assert type(from_download.value) is type(from_stream.value)
    assert code_s == code_d, (code_d, code_s)
    assert code_s in ("NoSuchKey", "404"), code_s


# ---------------------------------------------------------------------------
# candidate caps: at most _MAX_CANDIDATES distinct keys of one object, no
# candidate longer than _MAX_KEY_BYTES bytes
# ---------------------------------------------------------------------------

def test_a_too_many_short_keys_pure_helper_stops_at_the_cap(monkeypatch):
    """300,000 distinct short keys (about 15 MB, one per ~52 bytes): the
    scan raises _TooManyCandidateKeys at the 10,001st distinct key, long
    before the object is fully read, and its peak memory stays far below
    the object size."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-QA-123"
    data = _crafted_keys(owner, 300_000)  # built before the measuring starts
    counter = _CountingChunks(data, chunk)
    raised_exc = None
    tracemalloc.start()
    try:
        try:
            fn(counter, owner)
        except Exception as exc:  # the cap's own exception on the new code
            raised_exc = exc
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # memory first: on uncapped code the peak grows with the object
    assert peak < 32 * 1024 * 1024, (
        f"peak {peak / 1048576:.1f} MiB is not bounded away from the object"
    )
    cap_cls = getattr(pi, "_TooManyCandidateKeys", None)
    assert raised_exc is not None, "the scan did not stop at the cap"
    assert cap_cls is not None and isinstance(raised_exc, cap_cls), raised_exc
    assert counter.handed < len(data) // 4, (
        f"the scan pulled {counter.handed} of {len(data)} bytes"
    )


def test_a_too_many_short_keys_real_bucket_stops_at_the_cap(
    client, seed, monkeypatch
):
    """The same object on the real bucket through _stream_object_keys
    (generated one key at a time into a temp file, streamed up): the
    exception comes out, only about the first chunk leaves the stream, and
    the peak stays far below the object size."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = seed.user()
    obj_key = f"qa-oom/{_token()}.html"
    real_iter = getattr(StorageBucket, "iter_chunks", None)
    handed = _count_reads(monkeypatch, real_iter, StorageBucket.download)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".bin")
        with os.fdopen(fd, "w") as f:
            for i in range(200_000):  # one key at a time: bounded memory
                f.write(f"public/uploads/{owner.id}/K{i:020d}.png ")
        with open(tmp_path, "rb") as f:
            seed.db.storage.from_("html-files")._client().put_object(
                Bucket="html-files",
                Key=obj_key,
                Body=f,
                ContentType="application/octet-stream",
            )
        stream_keys = getattr(page_images_mod, "_stream_object_keys", None)
        raised_exc = None
        tracemalloc.start()
        try:
            try:
                asyncio.run(stream_keys(seed.db, "html-files", obj_key, owner.id))
            except Exception as exc:
                raised_exc = exc
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 32 * 1024 * 1024, (
            f"peak {peak / 1048576:.1f} MiB is not bounded away from the object"
        )
        cap_cls = getattr(pi, "_TooManyCandidateKeys", None)
        assert raised_exc is not None, "the scan did not stop at the cap"
        assert cap_cls is not None and isinstance(raised_exc, cap_cls), raised_exc
        assert handed["download"] == 0, handed
        assert handed["iter"] <= 2 * chunk, handed
    finally:
        _remove_objects(seed, [obj_key])
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def test_b_long_keys_are_never_candidates(monkeypatch):
    """600 distinct keys of 64 KiB each, the object built lazily (never
    held whole): no key is a candidate, the result is [], and the peak
    stays far below what the returned keys would have weighed."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-QA-123"
    result = None
    raised_exc = None
    tracemalloc.start()
    try:
        try:
            result = fn(
                _lazy_long_key_chunks(owner, 600, 64 * 1024, chunk), owner
            )
        except Exception as exc:
            raised_exc = exc
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # memory first: on uncapped code the 600 returned keys hold 38 MiB
    assert peak < 32 * 1024 * 1024, (
        f"peak {peak / 1048576:.1f} MiB is not bounded away from the keys"
    )
    assert result == [], f"{len(result or [])} long keys came back"
    assert raised_exc is None, raised_exc


def test_b_key_length_edge_512_in_513_out(monkeypatch):
    """The edge of the length rule: a key of _MAX_KEY_BYTES bytes is a
    candidate, one byte more is not — inside one chunk and across a chunk
    boundary (the old code returned the long key)."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    limit = getattr(pi, "_MAX_KEY_BYTES", 512)  # the documented bound
    owner = "uid-QA-123"
    size = 1024

    def make_key(length: int) -> bytes:
        return f"public/uploads/{owner}/K{'m' * (length - 31)}.png".encode(
            "ascii"
        )

    for placement in ("inside", "across"):
        for length in (limit, limit + 1):
            key = make_key(length)
            buf = bytearray(b"\xff" * (3 * size))
            start = 100 if placement == "inside" else size - length // 2
            buf[start:start + length] = key
            data = bytes(buf)
            chunks = [data[:size], data[size:2 * size], data[2 * size:]]
            got = fn(chunks, owner)
            if length <= limit:
                assert got == [key.decode("ascii")], (placement, length, got)
            else:
                assert got == [], (placement, length, got)


def _too_many_share(seed, owner, tail_key: str) -> tuple[dict, str, bytes]:
    """A live share whose stored object names more than _MAX_CANDIDATES
    distinct keys of the owner and holds `tail_key` in its last 4 KiB."""
    obj_key = f"qa-oom/{_token()}.html"
    body = _crafted_keys(owner.id, 10_050)
    body += b"\n" + b"\xff" * 100 + tail_key.encode("ascii")
    _put_object(seed, "html-files", obj_key, body)
    row = seed.share(owner, body="no keys", content="no keys", content_text="no keys")
    seed.db.table("shares").update(
        {"storage_path": obj_key}
    ).eq("id", row["id"]).execute()
    row = {**row, "storage_path": obj_key}
    return row, obj_key, body


def test_c_collect_too_many_keys_warns_once_and_adds_nothing(
    client, seed, caplog
):
    """A collect on an object past the key cap: no exception, strict or
    not; the result is [] (the scan stopped before the tail key); exactly
    one WARNING naming the slug and 10000; and the retire that follows
    touches nothing — the image row and the image's object stay."""
    owner = seed.user()
    tail = _key(owner.id)
    _record(seed, owner.id, tail)
    _put_object(seed, "html-files", tail, b"tail-image-bytes")
    try:
        row, obj_key, body = _too_many_share(seed, owner, tail)
        seed.objects.append(obj_key)
        seed.objects.append(tail)

        with caplog.at_level(logging.WARNING):
            got_strict = asyncio.run(collect_page_images(seed.db, row, strict=True))
        assert got_strict == [], got_strict
        named = [r for r in caplog.records if "names more than" in r.getMessage()]
        assert len(named) == 1, [r.getMessage() for r in caplog.records]
        assert f"slug={row['slug']}" in named[0].getMessage()
        assert "10000" in named[0].getMessage()
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            got_lenient = asyncio.run(collect_page_images(seed.db, row, strict=False))
        assert got_lenient == [], got_lenient
        named = [r for r in caplog.records if "names more than" in r.getMessage()]
        assert len(named) == 1, [r.getMessage() for r in caplog.records]

        asyncio.run(retire_page_images(seed.db, row, got_strict))
        rows = (
            seed.db.table("image_uploads").select("id")
            .eq("storage_path", tail).eq("user_id", owner.id).execute().data
        )
        assert len(rows) == 1, rows  # the recorded tail image is untouched
        assert seed.db.storage.from_("html-files").download(tail) == (
            b"tail-image-bytes"
        )  # the image's own object is untouched
        back = seed.db.storage.from_("html-files").download(obj_key)
        assert len(back) == len(body)  # the crafted object is untouched
    finally:
        _drop_image_rows(seed, owner.id)
        _remove_objects(seed, [obj_key, tail])


def test_c_real_delete_still_answers_on_such_a_share(client, seed):
    """A real DELETE on a share past the key cap answers and removes the
    share — and retires nothing: the image row and the image's object stay
    (only the share's own content object goes with the delete)."""
    owner = seed.user()
    tail = _key(owner.id)
    _record(seed, owner.id, tail)
    _put_object(seed, "html-files", tail, b"tail-image-bytes")
    try:
        share, obj_key, _body = _too_many_share(seed, owner, tail)
        seed.objects.append(obj_key)
        seed.objects.append(tail)
        resp = client.request(
            "DELETE",
            f"/api/shares/{share['slug']}",
            json={"delete_token": share["delete_token"]},
            headers=unique_ip(),
        )
        assert resp.status_code in (200, 204), resp.text
        assert (
            seed.db.table("shares").select("id").eq("id", share["id"]).execute().data
            == []
        )  # the delete itself went through
        rows = (
            seed.db.table("image_uploads").select("id")
            .eq("storage_path", tail).eq("user_id", owner.id).execute().data
        )
        assert len(rows) == 1, rows  # the cap added no candidate to retire
        assert seed.db.storage.from_("html-files").download(tail) == (
            b"tail-image-bytes"
        )  # the image's own object is still stored
    finally:
        _drop_image_rows(seed, owner.id)
        _remove_objects(seed, [obj_key, tail])


def test_d_other_share_too_many_keys_keeps_every_undecided(
    client, seed, caplog
):
    """Another live plain share whose object names 20,000 distinct keys in
    about 1 MB (under the 4 MiB cap, so not oversized): every undecided
    key is kept, with the cap reason — not the larger-than reason."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = seed.user()
    k1, k2 = _key(owner.id), _key(owner.id)
    obj_key = f"qa-oom/{_token()}.html"
    try:
        _other_share_pointing_at(seed, owner, obj_key)
        seed.objects.append(obj_key)
        _put_object(seed, "html-files", obj_key, _crafted_keys(owner.id, 20_000))
        row = seed.share(owner)
        with caplog.at_level(logging.INFO):
            res = asyncio.run(_keys_other_plain_shares_use(seed.db, row, [k1, k2]))
    finally:
        _remove_objects(seed, [obj_key])

    assert res == {k1, k2}, res
    assert (
        "another share's object names more than 10000 candidate keys; "
        "every undecided key is kept"
    ) in caplog.text
    assert "larger than" not in caplog.text


def test_e_exactly_the_cap_comes_back_and_one_more_raises(monkeypatch):
    """Exactly _MAX_CANDIDATES distinct keys come back as keys (no
    exception); one more raises _TooManyCandidateKeys."""
    pi, fn, chunk, carry, re_b = _require_scan_parts()
    owner = "uid-QA-123"
    data = _crafted_keys(owner, 10_000)
    got = fn(_chunkify(data, chunk), owner)
    want = [f"public/uploads/{owner}/K{i:020d}.png" for i in range(10_000)]
    assert got == want  # holds on the branch and on the uncapped head alike
    cap_cls = getattr(pi, "_TooManyCandidateKeys", None)
    if cap_cls is None:
        pytest.fail("no candidate cap in this code")
    more = _crafted_keys(owner, 10_001)
    with pytest.raises(cap_cls):
        fn(_chunkify(more, chunk), owner)
