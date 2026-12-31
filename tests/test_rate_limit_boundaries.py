"""Boundary tests for core/rate_limit.py against a live local Postgres.

Requires `docker compose up -d` — these tests call the real Supabase-style
RPC `check_rate_limit` directly, no HTTP layer involved.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg

from core.config import settings
from core.rate_limit import (
    check_password_rate_limit,
    check_bulk_download_rate_limit,
    check_public_read_rate_limit,
    check_domain_resolve_rate_limit,
)


def _fresh_ip_slug() -> tuple[str, str]:
    token = uuid.uuid4().hex
    return f"203.0.113.{int(token[:2], 16) % 255}-{token}", f"slug-{token}"


def _fresh_ip() -> str:
    token = uuid.uuid4().hex
    return f"198.51.100.{int(token[:2], 16) % 255}-{token}"


class TestPasswordRateLimitBoundary:
    def test_nth_succeeds_and_n_plus_1th_rejected(self):
        ip, slug = _fresh_ip_slug()

        for attempt in range(1, 6):
            result = check_password_rate_limit(ip, slug)
            assert result.success is True, f"attempt {attempt} should succeed"

        sixth = check_password_rate_limit(ip, slug)
        assert sixth.success is False


class TestBulkDownloadRateLimitBoundary:
    def test_nth_succeeds_and_n_plus_1th_rejected(self):
        ip = _fresh_ip()

        for attempt in range(1, 11):
            result = check_bulk_download_rate_limit(ip)
            assert result.success is True, f"attempt {attempt} should succeed"

        eleventh = check_bulk_download_rate_limit(ip)
        assert eleventh.success is False


class TestPublicReadRateLimitBoundary:
    def test_nth_succeeds_and_n_plus_1th_rejected(self):
        ip = _fresh_ip()

        for attempt in range(1, 61):
            result = check_public_read_rate_limit(ip)
            assert result.success is True, f"attempt {attempt} should succeed"

        sixty_first = check_public_read_rate_limit(ip)
        assert sixty_first.success is False


class TestDomainResolveRateLimitBoundary:
    def test_nth_succeeds_and_n_plus_1th_rejected(self):
        ip = _fresh_ip()

        for attempt in range(1, 61):
            result = check_domain_resolve_rate_limit(ip)
            assert result.success is True, f"attempt {attempt} should succeed"

        sixty_first = check_domain_resolve_rate_limit(ip)
        assert sixty_first.success is False


# ---------------------------------------------------------------------------
# check_rate_limit itself: the same answers as before, also when calls arrive
# at the same moment
# ---------------------------------------------------------------------------

_CHECK = "SELECT success, remaining, reset_at FROM check_rate_limit($1, $2, $3)"
_ROW = "SELECT count, window_start FROM rate_limits WHERE key = $1"


def _with_connections(number: int, work):
    async def go():
        connections = [await asyncpg.connect(settings.database_url) for _ in range(number)]
        try:
            return await work(connections)
        finally:
            for connection in connections:
                await connection.close()

    return asyncio.run(go())


def test_remaining_reset_refusal_and_window_reset():
    key = f"t:{uuid.uuid4().hex}"
    window = timedelta(seconds=60)

    async def work(connections):
        conn = connections[0]
        first = await conn.fetchrow(_CHECK, key, 3, 60)
        start = await conn.fetchval("SELECT window_start FROM rate_limits WHERE key = $1", key)
        assert (first["success"], first["remaining"], first["reset_at"]) == (True, 2, start + window)
        for remaining in (1, 0):
            row = await conn.fetchrow(_CHECK, key, 3, 60)
            assert (row["success"], row["remaining"], row["reset_at"]) == (True, remaining, start + window)
        for _ in range(2):
            row = await conn.fetchrow(_CHECK, key, 3, 60)
            assert (row["success"], row["remaining"], row["reset_at"]) == (False, 0, start + window)
        # A refused call is not counted.
        assert (await conn.fetchrow(_ROW, key))["count"] == 3

        old = datetime.now(timezone.utc) - timedelta(seconds=61)
        await conn.execute("UPDATE rate_limits SET window_start = $2 WHERE key = $1", key, old)
        row = await conn.fetchrow(_CHECK, key, 3, 60)
        state = await conn.fetchrow(_ROW, key)
        assert (row["success"], row["remaining"]) == (True, 2)
        assert state["count"] == 1 and row["reset_at"] == state["window_start"] + window

    _with_connections(1, work)


def _burst(prepare_count: int | None, *, expired: bool = False) -> list:
    """40 calls at once against a limit of 30, five times over. `prepare_count`
    is the count already in the row (None: no row yet)."""

    async def work(connections):
        allowed = []
        for _ in range(5):
            key = f"t:{uuid.uuid4().hex}"
            if prepare_count is not None:
                started = datetime.now(timezone.utc) - timedelta(seconds=61 if expired else 0)
                await connections[0].execute(
                    "INSERT INTO rate_limits (key, count, window_start) VALUES ($1, $2, $3)",
                    key, prepare_count, started,
                )
            rows = await asyncio.gather(*(c.fetchrow(_CHECK, key, 30, 60) for c in connections))
            allowed.append(sum(row["success"] for row in rows))
        return allowed

    return _with_connections(40, work)


def test_parallel_first_calls_pass_no_more_than_the_limit():
    assert _burst(None) == [30] * 5


def test_parallel_calls_on_an_open_window_pass_no_more_than_the_limit():
    assert _burst(20) == [10] * 5


def test_parallel_calls_after_a_window_pass_no_more_than_the_limit():
    assert _burst(30, expired=True) == [30] * 5


def test_the_last_place_is_given_once():
    """The first call is not committed yet: the second must wait, then refuse."""
    key = f"t:{uuid.uuid4().hex}"

    async def work(connections):
        a, b = connections
        await a.execute("INSERT INTO rate_limits (key, count) VALUES ($1, 29)", key)
        tx = a.transaction()
        await tx.start()
        first = await a.fetchrow(_CHECK, key, 30, 60)
        second = asyncio.create_task(b.fetchrow(_CHECK, key, 30, 60))
        await asyncio.wait({second}, timeout=0.5)
        await tx.commit()
        return first["success"], (await asyncio.wait_for(second, timeout=10))["success"]

    assert _with_connections(2, work) == (True, False)


def test_a_refused_call_neither_waits_for_the_row_nor_writes():
    """A flood over the limit must not queue on the row or cost a disk write."""
    key = f"t:{uuid.uuid4().hex}"

    async def work(connections):
        holder, caller = connections
        await holder.execute("INSERT INTO rate_limits (key, count) VALUES ($1, 30)", key)
        async with holder.transaction():
            await holder.execute("SELECT 1 FROM rate_limits WHERE key = $1 FOR UPDATE", key)
            await caller.execute("SET lock_timeout = '2s'")
            async with caller.transaction():
                row = await caller.fetchrow(_CHECK, key, 30, 60)
                wrote_as = await caller.fetchval("SELECT pg_current_xact_id_if_assigned()::text")
        return row["success"], row["remaining"], wrote_as

    assert _with_connections(2, work) == (False, 0, None)
