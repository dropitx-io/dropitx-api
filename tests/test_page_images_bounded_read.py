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
)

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


def test_a2_case_d_key_past_the_carry_is_the_documented_miss(monkeypatch):
    """A longer key whose chunk boundary falls more than _SCAN_CARRY bytes
    after its start is missed — the documented carry limit (the whole scan
    finds it; the streaming scan is allowed not to)."""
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
