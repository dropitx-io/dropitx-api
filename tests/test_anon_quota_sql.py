"""The anon-quota SQL gives PUBLIC no EXECUTE and names its schema.

``infra/init/12_anon_quota.sql`` (and its byte-equal twin
``migrations/014_anon_upload_quota.sql``) must follow the same rule as
``apply_paypal_event`` in ``11_paypal_billing.sql``: Postgres grants every
function EXECUTE to PUBLIC by default, and the tables give PUBLIC nothing,
so an RPC left open is one wall where the app's other walls are two. The
table is named with its schema (``public.anon_upload_quota``). The file
stays idempotent: a second run over a database that already has the table
and the functions must not raise.

Red on main: the file had no REVOKE, so PUBLIC kept EXECUTE on both RPCs,
and the table was named without its schema.

The file a live database gets, applied by hand, is
``infra/init/12_anon_quota.sql``; it has not run on the live database yet.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg
import pytest

from core.config import settings

REPO = Path(__file__).resolve().parent.parent
SQL_PATH = REPO / "infra" / "init" / "12_anon_quota.sql"

PROBE_HMAC = "0" * 64  # a count row the app can never collide with
DAY_PAST = "1970-01-01"


def _sql() -> str:
    return SQL_PATH.read_text()


def test_the_file_names_the_schema_and_revokes_public():
    sql = _sql()
    assert "CREATE TABLE IF NOT EXISTS public.anon_upload_quota" in sql, (
        "the table is created without its schema"
    )
    assert "REVOKE ALL ON FUNCTION anon_quota_try_add(TEXT, TEXT, BIGINT, BIGINT) FROM PUBLIC" in sql
    assert "REVOKE ALL ON FUNCTION anon_quota_prune(TEXT) FROM PUBLIC" in sql


def test_the_patch_twin_stays_byte_equal():
    """migrations/014_anon_upload_quota.sql keeps the same SQL, byte-equal
    apart from its header, as both file headers promise."""
    banner = "-- ========================================================================="
    init_body = _sql()[_sql().index(banner):]
    twin = (REPO / "migrations" / "014_anon_upload_quota.sql").read_text()
    twin_body = twin[twin.index(banner):]
    assert init_body == twin_body


async def test_the_sql_applies_twice_public_has_no_execute_the_rpc_answers():
    conn = await asyncpg.connect(settings.database_url)
    try:
        sql = _sql()
        await conn.execute(sql)  # first run
        await conn.execute(sql)  # second run: idempotent, must not raise

        try_add = await conn.fetchval(
            "SELECT has_function_privilege('public', 'anon_quota_try_add(TEXT, TEXT, BIGINT, BIGINT)', 'EXECUTE')"
        )
        prune = await conn.fetchval(
            "SELECT has_function_privilege('public', 'anon_quota_prune(TEXT)', 'EXECUTE')"
        )
        # The connection role (the app's own) keeps its EXECUTE: the claim RPC
        # answers, and the probe row is removed again below.
        works = await conn.fetchval(
            "SELECT public.anon_quota_try_add($1, $2, $3, $4)",
            PROBE_HMAC, DAY_PAST, 1, 9223372036854775807,
        )
        assert try_add is False, "PUBLIC still has EXECUTE on anon_quota_try_add"
        assert prune is False, "PUBLIC still has EXECUTE on anon_quota_prune"
        assert works is True, "the claim RPC no longer answers the app's own role"
    finally:
        await conn.execute("DELETE FROM public.anon_upload_quota WHERE ip_hmac = $1", PROBE_HMAC)
        await conn.close()
