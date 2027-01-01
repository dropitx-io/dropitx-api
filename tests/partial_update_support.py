"""Faults and state checks for the partial-rewrite tests (NEX-65).

The faults break the calls every rewrite makes: the storage write of the new
content, and the update that moves the row. "Lost" means the call committed and
only its answer was lost.
"""

from __future__ import annotations

import asyncio
import threading

import httpx

from app.main import app
from core.db import QueryBuilder, StorageBucket

BUCKETS = ("html-files", "shares")


class Faults:
    def __init__(self, monkeypatch):
        self.upload: str | None = None  # "fail" | "lost"
        self.switch: str | None = None  # "fail" | "lost"
        self.remove_fails = False
        self.gate: threading.Event | None = None  # holds the content write
        self.blocked = threading.Event()
        self.written = threading.Event()
        self.fired: list[str] = []
        real_execute = QueryBuilder.execute
        real_upload, real_remove = StorageBucket.upload, StorageBucket.remove
        faults = self

        def execute(qb):
            is_switch = qb._table == "shares" and qb._op == "update" and "file_size" in qb._payload
            if not is_switch or faults.switch is None:
                return real_execute(qb)
            mode, faults.switch = faults.switch, None
            faults.fired.append("switch")
            if mode == "lost":
                real_execute(qb)
            raise ConnectionError("simulated: the row update failed")

        def upload(bucket, path, *args, **kwargs):
            # Version snapshots have their own tests; this is the live content.
            if path.startswith(("versions/", "public/", "cleanup/")):
                return real_upload(bucket, path, *args, **kwargs)
            if faults.gate is not None:
                gate, faults.gate = faults.gate, None
                faults.blocked.set()
                gate.wait(10)
                try:
                    return real_upload(bucket, path, *args, **kwargs)
                finally:
                    faults.written.set()
            if faults.upload is None:
                return real_upload(bucket, path, *args, **kwargs)
            mode, faults.upload = faults.upload, None
            faults.fired.append("upload")
            if mode == "lost":
                real_upload(bucket, path, *args, **kwargs)
            raise OSError("simulated: the storage write failed")

        def remove(bucket, paths):
            # Thumbnails go before the switch and have a test of their own.
            if faults.remove_fails and not any("thumbnails/" in p for p in paths):
                faults.fired.append("remove")
                raise OSError("simulated: the removal failed")
            return real_remove(bucket, paths)

        monkeypatch.setattr(QueryBuilder, "execute", execute)
        monkeypatch.setattr(StorageBucket, "upload", upload)
        monkeypatch.setattr(StorageBucket, "remove", remove)


def stored(seed, bucket: str, path: str) -> bytes | None:
    try:
        return seed.db.storage.from_(bucket).download(path)
    except Exception:
        return None


def keys_of(seed, slug: str) -> list[tuple[str, str]]:
    """Every stored object under the slug's live-content and version prefixes."""
    found = []
    for bucket in BUCKETS:
        for prefix in (f"shares/{slug}", f"versions/{slug}/"):
            found += [(bucket, k) for k in seed.db.storage.from_(bucket).list(prefix=prefix)]
    return found


def sweep(seed, slug: str) -> None:
    for bucket, key in keys_of(seed, slug):
        seed.db.storage.from_(bucket).remove([key])


async def cancel_during_content_write(faults: Faults, method: str, url: str, **kwargs) -> None:
    """Send the request, cancel it while its content write is in the thread,
    then let the write finish and wait for everything it started."""
    gate = faults.gate = threading.Event()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        before = asyncio.all_tasks()
        task = asyncio.ensure_future(http.request(method, url, **kwargs))
        try:
            for _ in range(500):
                if faults.blocked.is_set() or task.done():
                    break
                await asyncio.sleep(0.01)
            assert faults.blocked.is_set(), f"no content write: {task}"
            task.cancel()
            await asyncio.sleep(0.05)
        finally:
            gate.set()
        await asyncio.wait([task], timeout=10)
        assert await asyncio.to_thread(faults.written.wait, 10)
        for _ in range(500):
            if not (asyncio.all_tasks() - before):
                break
            await asyncio.sleep(0.01)


async def overtaken(faults: Faults, first: tuple, second: tuple) -> tuple:
    """Send `first`, hold its content write, run `second` to its end, then let
    `first` go on. Each is (method, url, kwargs); returns both responses."""
    gate = faults.gate = threading.Event()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        task = asyncio.ensure_future(http.request(first[0], first[1], **first[2]))
        try:
            for _ in range(500):
                if faults.blocked.is_set() or task.done():
                    break
                await asyncio.sleep(0.01)
            assert faults.blocked.is_set(), f"no content write: {task}"
            winner = await http.request(second[0], second[1], **second[2])
        finally:
            gate.set()
        return await task, winner
