"""Live-DB tests: code paths that broke because infra/init lacked what they use.

Runs against the real Postgres from CI. Only authentication is overridden.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest

from app.dependencies import User, get_current_user, get_optional_user
from app.internal.publish import _resolve_custom_slug
from app.main import app
from app.v1.revisions import save_revision
from core.supabase import get_admin_client


def _tag() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture
def db():
    return get_admin_client()


@pytest.fixture
def seed(db):
    """Create rows; remove them (and their cascades) on teardown."""
    made: list[tuple[str, str, str]] = []  # (table, key column, value)

    def add(table: str, row: dict, key: str = "id") -> dict:
        created = db.table(table).insert(row).execute().data[0]
        made.append((table, key, created[key]))
        return created

    yield add
    for table, key, value in reversed(made):
        db.table(table).delete().eq(key, value).execute()


def _act_as(uid: str) -> None:
    user = User(id=uid, email=f"{uid}@example.com")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_optional_user] = lambda: user


def test_new_team_is_on_the_free_plan_which_allows_one_domain(client, seed):
    uid = f"u-{_tag()}"
    seed("auth.users", {"id": uid})
    team = seed("teams", {"name": "T", "slug": f"t-{_tag()}", "owner_id": uid})
    seed("team_members", {"team_id": team["id"], "user_id": uid, "role": "owner"})
    _act_as(uid)
    url = f"/api/dashboard/teams/{team['slug']}/domains"

    first = client.post(url, json={"domain": f"{_tag()}.example.com"})
    second = client.post(url, json={"domain": f"{_tag()}.example.com"})

    assert team["plan"] == "free"
    assert first.status_code == 201
    assert second.status_code == 403
    assert "Pro plan" in second.json()["detail"]


def test_create_team_invite_stores_token_inviter_and_expiry_as_named(db, seed):
    uid = f"u-{_tag()}"
    seed("auth.users", {"id": uid})
    team = seed("teams", {"name": "T", "slug": f"t-{_tag()}", "owner_id": uid})
    token = f"tok-{_tag()}"
    expiry = datetime(2031, 5, 6, 7, 8, 9, tzinfo=timezone.utc)

    # Same parameter order as app/dashboard/team_invites.py.
    db.rpc("create_team_invite", {
        "p_team_id": team["id"],
        "p_email": "invitee@example.com",
        "p_role": "editor",
        "p_token": token,
        "p_invited_by": uid,
        "p_expires_at": expiry.isoformat(),
    }).execute()

    (row,) = db.table("team_invitations").select("*").eq("team_id", team["id"]).execute().data
    assert (row["token"], row["invited_by"], row["role"]) == (token, uid, "editor")
    assert datetime.fromisoformat(row["expires_at"]) == expiry


def test_create_team_invite_defaults_expiry_to_seven_days(db, seed):
    uid = f"u-{_tag()}"
    seed("auth.users", {"id": uid})
    team = seed("teams", {"name": "T", "slug": f"t-{_tag()}", "owner_id": uid})

    db.rpc("create_team_invite", {
        "p_team_id": team["id"], "p_email": "x@example.com", "p_role": "viewer",
        "p_invited_by": uid, "p_token": f"tok-{_tag()}",
    }).execute()

    (row,) = db.table("team_invitations").select("expires_at, created_at").eq("team_id", team["id"]).execute().data
    # The comparison uses the database's clock, not the host's: the row's own
    # created_at carries the `now()` default stamped in the same statement the
    # expiry was computed in, so host-database clock skew cannot flake.
    left = datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(row["created_at"])
    assert timedelta(days=6, hours=23) < left <= timedelta(days=7)


def test_share_revisions_are_numbered_per_share(db, seed):
    """A snapshot carries the number of the revision it replaced; saving a number twice keeps the first."""
    share = seed("shares", {"slug": f"rev-{_tag()}"})

    asyncio.run(save_revision(share["id"], "v1 body", revision=1, filename="a.md", title="A"))
    asyncio.run(save_revision(share["id"], "v2 body", revision=2))
    asyncio.run(save_revision(share["id"], "late duplicate", revision=2))

    rows = db.table("share_revisions").select("*").eq("share_id", share["id"]).order("revision").execute().data
    assert [(r["revision"], r["content"], r["filename"], r["title"]) for r in rows] == [
        (1, "v1 body", "a.md", "A"),
        (2, "v2 body", None, None),
    ]


def test_comment_reply_keeps_its_parent(client, seed):
    share = seed("shares", {"slug": f"cmt-{_tag()}"})
    app.dependency_overrides[get_optional_user] = lambda: None
    n = uuid.uuid4().int
    ip = {"cf-connecting-ip": f"10.{n % 256}.{(n >> 8) % 256}.{(n >> 16) % 256}"}  # own rate-limit bucket

    parent = client.post(f"/api/shares/{share['slug']}/comments", json={"content": "first"}, headers=ip)
    reply = client.post(
        f"/api/shares/{share['slug']}/comments",
        json={"content": "reply", "parent_id": parent.json()["id"]},
        headers=ip,
    )
    listed = client.get(f"/api/shares/{share['slug']}/comments").json()["comments"]

    assert parent.status_code == reply.status_code == 200
    assert {c["content"]: c["parent_id"] for c in listed} == {"first": None, "reply": parent.json()["id"]}


def test_custom_slug_is_not_prefixed_with_the_owners_username(seed):
    """A 'handle/slug' slug would be unreachable: /api/shares/{slug} matches one path segment."""
    uid = f"u-{_tag()}"
    seed("auth.users", {"id": uid})
    seed("user_profiles", {"user_id": uid, "username": f"alice{_tag()}"})
    custom = f"my-doc-{_tag()}"

    assert asyncio.run(_resolve_custom_slug(custom)) == custom


def test_accept_team_invite_adds_the_member_and_names_the_team(db, seed):
    owner, invitee = f"u-{_tag()}", f"u-{_tag()}"
    seed("auth.users", {"id": owner})
    seed("auth.users", {"id": invitee})
    team = seed("teams", {"name": "Team Accept", "slug": f"t-{_tag()}", "owner_id": owner})
    token = f"tok-{_tag()}"
    db.rpc("create_team_invite", {
        "p_team_id": team["id"], "p_email": "i@example.com", "p_role": "editor",
        "p_invited_by": owner, "p_token": token,
    }).execute()

    resp = db.rpc("accept_team_invite", {"p_token": token, "p_user_id": invitee}).execute()

    assert resp.data == [{"team_id": team["id"], "team_name": "Team Accept"}]
    (member,) = db.table("team_members").select("role").eq("team_id", team["id"]).eq("user_id", invitee).execute().data
    assert member["role"] == "editor"


# ---------------------------------------------------------------------------
# E2EE (08_e2ee.sql): applied twice it errors nowhere and changes nothing.
# infra/init runs only on an empty data directory; a live database gets the
# same SQL as migrations/010, applied by hand, until Stage 1 PR 8 adds the
# migration step.
# ---------------------------------------------------------------------------

_E2EE_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "08_e2ee.sql"


def _e2ee_schema_state() -> list[tuple]:
    async def read():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            constraints = await conn.fetch(
                "SELECT conrelid::regclass::text AS tbl, conname, pg_get_constraintdef(oid) AS def "
                "FROM pg_constraint "
                "WHERE conname IN ('shares_e2ee_ciphertext_only', 'share_versions_e2ee_ciphertext_only', "
                "'account_keys_share_key_shape') "
                "ORDER BY 1, 2"
            )
            columns = await conn.fetch(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_name IN ('account_keys', 'shares', 'share_versions') "
                "AND column_name IN ('enc_version', 'dek_wrapped_owner', 'file_size', 'user_id', "
                "'public_key', 'previous_public_key', 'share_privkey_wrapped') "
                "ORDER BY 1, 2"
            )
            guards = await conn.fetch(
                "SELECT c.relname, pg_get_viewdef(c.oid) AS def FROM pg_class c "
                "WHERE c.relname IN ('public_shares', 'trending_shares') ORDER BY 1"
            )
            search = await conn.fetch(
                "SELECT pg_get_functiondef('search_shares(text,integer,integer)'::regprocedure) AS def"
            )
            return (
                [tuple(r.values()) for r in constraints],
                [tuple(r.values()) for r in columns],
                [tuple(r.values()) for r in guards],
                [tuple(r.values()) for r in search],
            )
        finally:
            await conn.close()

    return asyncio.run(read())


def test_08_e2ee_sql_applied_twice_changes_nothing():
    _run_sql_file = _E2EE_FILE.read_text()

    async def apply():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            await conn.execute(_run_sql_file)
        finally:
            await conn.close()

    asyncio.run(apply())
    first = _e2ee_schema_state()
    asyncio.run(apply())
    second = _e2ee_schema_state()

    assert first == second
    # And the state is the intended one: exactly one of each guard, the new
    # columns present, and the public surface filtered to plain rows.
    assert (tbl := [c for c in second[0] if c[1] == "shares_e2ee_ciphertext_only"]) and len(tbl) == 1
    assert (ver := [c for c in second[0] if c[1] == "share_versions_e2ee_ciphertext_only"]) and len(ver) == 1
    assert ("account_keys", "user_id") in {(c[0], c[1]) for c in second[1]}
    # Stage 3: the three share key columns exist, and the shape CHECK is the
    # canonical-base64url one (not the length-only first round, PR #65 review
    # Low-1/Low-2 S2).
    cols = {(c[0], c[1]) for c in second[1]}
    for column in ("public_key", "previous_public_key", "share_privkey_wrapped"):
        assert ("account_keys", column) in cols
    shape = [c for c in second[0] if c[1] == "account_keys_share_key_shape"]
    assert len(shape) == 1
    assert "~" in shape[0][2]
    for viewdef in second[2]:
        assert "enc_version" in viewdef[1]
    assert "enc_version" in second[3][0][0]


# ---------------------------------------------------------------------------
# migrations/010 — the live-database patch for the schema change above
# (infra/init only runs on an empty data directory, so a live database gets
# this file applied by hand until Stage 1 PR 8 adds the migration step).
# ---------------------------------------------------------------------------

_MIGRATIONS_010 = (
    Path(__file__).resolve().parent.parent
    / "migrations" / "010_e2ee_account_keys_encrypted_items.sql"
)


def _executable_sql(path: Path) -> str:
    """The SQL the database runs from a file: comment-only and blank lines dropped."""
    lines = [
        line for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    return "\n".join(lines)


def test_010_is_the_same_sql_as_08_apart_from_its_header():
    assert _executable_sql(_MIGRATIONS_010) == _executable_sql(_E2EE_FILE)


async def _apply_sql_file(path: Path) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        await conn.execute(path.read_text())
    finally:
        await conn.close()


def test_010_and_08_converge_on_a_live_database_in_either_order():
    """A live database that gets 08 then 010, and one that gets 010 then 08,
    both end in the schema state that 08 alone produces."""
    baseline = _e2ee_schema_state()            # 08 alone: infra/init applied it
    asyncio.run(_apply_sql_file(_MIGRATIONS_010))   # … then 010
    after_08_then_010 = _e2ee_schema_state()
    asyncio.run(_apply_sql_file(_E2EE_FILE))        # … then 08 again
    after_010_then_08 = _e2ee_schema_state()

    assert after_08_then_010 == baseline
    assert after_010_then_08 == baseline


# ---------------------------------------------------------------------------
# PayPal billing (11_paypal_billing.sql): applied twice it errors nowhere and
# changes nothing; 013 is the same SQL; both converge, like 08/010 and 09/011.
# ---------------------------------------------------------------------------

_BILLING_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "11_paypal_billing.sql"
_MIGRATIONS_013 = Path(__file__).resolve().parent.parent / "migrations" / "013_paypal_billing.sql"


def _billing_schema_state() -> tuple:
    async def read():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            columns = await conn.fetch(
                "SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_name IN ('paypal_subscriptions', 'paypal_webhook_events') ORDER BY 1, 2"
            )
            function = await conn.fetch(
                "SELECT pg_get_functiondef('apply_paypal_event(text,text,text,text,timestamptz)'::regprocedure) AS def"
            )
            indexes = await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE tablename IN ('paypal_subscriptions', 'paypal_webhook_events') ORDER BY 1"
            )
            triggers = await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = 'paypal_subscriptions'::regclass "
                "AND NOT tgisinternal ORDER BY 1"
            )
            return (
                [tuple(r.values()) for r in columns],
                [tuple(r.values()) for r in function],
                [tuple(r.values()) for r in indexes],
                [tuple(r.values()) for r in triggers],
            )
        finally:
            await conn.close()

    return asyncio.run(read())


def test_013_is_the_same_sql_as_11_apart_from_its_header():
    assert _executable_sql(_MIGRATIONS_013) == _executable_sql(_BILLING_FILE)


def test_11_paypal_billing_sql_applied_twice_changes_nothing():
    asyncio.run(_apply_sql_file(_BILLING_FILE))
    first = _billing_schema_state()
    asyncio.run(_apply_sql_file(_BILLING_FILE))
    second = _billing_schema_state()

    assert first == second
    # And the state is the intended one: the updated_at trigger and the
    # one-live-subscription index are there, once.
    assert [t[0] for t in second[3]] == ["trigger_paypal_subscriptions_updated_at"]
    partial = [i for i in second[2] if "WHERE" in i[1]]
    assert len(partial) == 1 and "UNIQUE" in partial[0][1] and "(user_id)" in partial[0][1]


def test_013_and_11_converge_on_a_live_database_in_either_order():
    baseline = _billing_schema_state()                 # 11, as infra/init applied it
    asyncio.run(_apply_sql_file(_MIGRATIONS_013))      # ... then 013
    after_11_then_013 = _billing_schema_state()
    asyncio.run(_apply_sql_file(_BILLING_FILE))        # ... then 11 again
    after_013_then_11 = _billing_schema_state()

    assert after_11_then_013 == baseline
    assert after_013_then_11 == baseline
