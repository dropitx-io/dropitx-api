"""Live-DB tests: the rules on share grants added after the PR #67 reviews.

- a delete ends an item's shares, and a restore does not bring them back;
- a sharer has a limit on active shares, in total and to one recipient;
- both share lists are paged;
- a grant counts against the account as well as the address;
- no database call of the sharing routes runs on the event-loop thread;
- the schema file and its live-database twin are the same and apply twice.
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from pathlib import Path

import asyncpg
import pytest

import app.internal.share_grants as share_grants
from core.config import settings
from core.db import QueryBuilder, RPCBuilder
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip
from tests.test_share_grants import (
    _put_key,
    _recipient_with_key,
    b64url,
    container,
    create_vault,
    fingerprint_key,
    grant,
    key_body,
    put_item,
    wrapped,
)

ROOT = Path(__file__).resolve().parent.parent
INIT_SQL = ROOT / "infra" / "init" / "14_share_grant_rules.sql"
MIGRATION_SQL = ROOT / "migrations" / "017_share_grant_rules.sql"


def _owner_with_items(client, seed, count: int = 1):
    """(owner, vault_id, [item ids]); the caller stays the owner."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    return owner, vault["id"], [put_item(client, vault["id"]) for _ in range(count)]


def _delete_item(client, vault_id, item_id, revision: int = 1):
    resp = client.delete(
        f"/api/vaults/{vault_id}/items/{item_id}",
        params={"expected_revision": revision},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text


def _restore_item(client, vault_id, item_id, revision: int = 2):
    resp = client.put(
        f"/api/vaults/{vault_id}/items/{item_id}",
        files={"file": ("item.dxe", container(), "application/octet-stream")},
        data={"dek_wrapped": wrapped(), "expected_revision": str(revision)},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text


def _shares_path(vault_id, item_id) -> str:
    return f"/api/vaults/{vault_id}/items/{item_id}/shares"


def _incoming(client, **params) -> dict:
    resp = client.get("/api/share-grants/incoming", params=params, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rows(seed, granter_id: str) -> list[dict]:
    return (
        seed.db.table("vault_item_keys")
        .select("id, item_id, status, revoked_at")
        .eq("granter_id", granter_id)
        .execute()
    ).data


def _sql(statement: str, *args):
    async def go():
        conn = await asyncpg.connect(settings.database_url)
        try:
            return await conn.fetch(statement, *args)
        finally:
            await conn.close()

    return asyncio.run(go())


# ---------------------------------------------------------------------------
# A rerun within a minute must not meet the earlier run's limiter rows
# ---------------------------------------------------------------------------

@pytest.fixture
def leftover_bucket():
    """A limiter row left by an earlier test or run."""
    key = f"sharekey:left-over-{uuid.uuid4().hex}"
    get_admin_client().table("rate_limits").insert({"key": key, "count": 30}).execute()
    return key


def test_a_seeded_test_starts_with_no_limiter_rows(leftover_bucket, seed):
    rows = seed.db.table("rate_limits").select("key").eq("key", leftover_bucket).execute()
    assert rows.data == []


# ---------------------------------------------------------------------------
# A delete ends the shares
# ---------------------------------------------------------------------------

def test_deleting_an_item_ends_its_shares_and_a_restore_leaves_them_ended(client, seed):
    owner, vault_id, (item_id, other_item) = _owner_with_items(client, seed, 2)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    ended = grant(client, vault_id, item_id, name).json()["id"]
    kept = grant(client, vault_id, other_item, name).json()["id"]

    _delete_item(client, vault_id, item_id)
    by_id = {r["id"]: r for r in _rows(seed, owner.id)}
    assert by_id[ended]["status"] == "revoked" and by_id[ended]["revoked_at"]
    assert by_id[kept]["status"] == "active"
    act_as(recipient)
    assert [g["id"] for g in _incoming(client)["grants"]] == [kept]

    act_as(owner)
    _restore_item(client, vault_id, item_id)
    listed = client.get(_shares_path(vault_id, item_id), headers=unique_ip()).json()["grants"]
    assert [(g["id"], g["status"]) for g in listed] == [(ended, "revoked")]
    act_as(recipient)
    assert client.get(f"/api/share-grants/{ended}/item", headers=unique_ip()).status_code == 404
    assert [g["id"] for g in _incoming(client)["grants"]] == [kept]

    # The owner grants again: a new share.
    act_as(owner)
    again = grant(client, vault_id, item_id, name)
    assert again.status_code == 201, again.text
    assert again.json()["id"] != ended


# ---------------------------------------------------------------------------
# Limits on the sharer's own active shares
# ---------------------------------------------------------------------------

def test_the_limits_are_1000_per_sharer_and_100_per_recipient():
    assert share_grants.MAX_ACTIVE_SHARES_PER_SHARER == 1000
    assert share_grants.MAX_ACTIVE_SHARES_PER_RECIPIENT == 100


def test_the_limit_to_one_recipient(client, seed, monkeypatch):
    monkeypatch.setattr(share_grants, "MAX_ACTIVE_SHARES_PER_RECIPIENT", 2)
    owner, vault_id, items = _owner_with_items(client, seed, 5)
    first, first_name = _recipient_with_key(client, seed)
    second, second_name = _recipient_with_key(client, seed)
    act_as(owner)
    one = grant(client, vault_id, items[0], first_name).json()["id"]
    assert grant(client, vault_id, items[1], first_name).status_code == 201

    refused = grant(client, vault_id, items[2], first_name)
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": {"code": "share_limit_per_recipient"}}
    # An existing share is still "exists", not "limit".
    assert grant(client, vault_id, items[0], first_name).json() == {"detail": {"code": "grant_exists"}}
    # Another recipient is not affected.
    assert grant(client, vault_id, items[2], second_name).status_code == 201

    # A revoke frees a place.
    path = f"{_shares_path(vault_id, items[0])}/{one}"
    assert client.delete(path, headers=unique_ip()).status_code == 204
    assert grant(client, vault_id, items[2], first_name).status_code == 201
    assert grant(client, vault_id, items[3], first_name).status_code == 409
    # So does the delete of a shared item.
    _delete_item(client, vault_id, items[1])
    assert grant(client, vault_id, items[3], first_name).status_code == 201
    # Existing shares keep working.
    act_as(first)
    for g in _incoming(client)["grants"]:
        assert client.get(f"/api/share-grants/{g['id']}/item", headers=unique_ip()).status_code == 200


def test_the_total_limit_counts_only_the_sharers_own_shares(client, seed, monkeypatch):
    monkeypatch.setattr(share_grants, "MAX_ACTIVE_SHARES_PER_SHARER", 2)
    owner, vault_id, items = _owner_with_items(client, seed, 3)
    other, other_vault, other_items = _owner_with_items(client, seed, 1)
    first, first_name = _recipient_with_key(client, seed)
    second, second_name = _recipient_with_key(client, seed)

    act_as(other)
    assert grant(client, other_vault, other_items[0], first_name).status_code == 201

    act_as(owner)
    assert grant(client, vault_id, items[0], first_name).status_code == 201
    assert grant(client, vault_id, items[1], second_name).status_code == 201
    refused = grant(client, vault_id, items[2], first_name)
    assert refused.status_code == 409, refused.text
    assert refused.json() == {"detail": {"code": "share_limit_total"}}
    assert len([r for r in _rows(seed, owner.id) if r["status"] == "active"]) == 2


_GRANT_SQL = (
    "SELECT vault_grant_item(p_user_id => $1, p_vault_id => $2, p_item_id => $3, "
    "p_recipient_id => $4, p_revision => $5, p_sender_public_key => $6, "
    "p_recipient_key_id => $7, p_wrap => $8, p_request_id => $9, "
    "p_max_total => $10, p_max_per_recipient => $11) AS r"
)


def _probe_grant_args(owner, recipient, vault_id, item_id, *, wrap, sender_key,
                      recipient_key_id, max_total, max_per_recipient):
    """The direct-RPC probe's arguments: the caller has put a share key on
    both sides (the function checks them under lock) and names a request_id
    of its own."""
    return (
        owner.id, uuid.UUID(vault_id), uuid.UUID(item_id), recipient, 1,
        sender_key, recipient_key_id, wrap, uuid.uuid4().hex, max_total, max_per_recipient,
    )


@pytest.mark.parametrize(
    "max_total, max_per_recipient, refusal",
    [(1, 100, "limit_total"), (1000, 1, "limit_per_recipient")],
)
def test_two_grants_at_the_same_moment_cannot_pass_a_limit(
    client, seed, max_total, max_per_recipient, refusal
):
    """The first grant is not committed yet: the second must wait for it, then
    count it."""
    owner, vault_id, items = _owner_with_items(client, seed, 2)
    act_as(owner)
    sender_key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=sender_key, share_privkey_wrapped=wrapped())).status_code == 201
    recipient = seed.user()
    act_as(recipient)
    recipient_key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=recipient_key, share_privkey_wrapped=wrapped())).status_code == 201

    async def go():
        a = await asyncpg.connect(settings.database_url)
        b = await asyncpg.connect(settings.database_url)
        try:
            def args(item_id):
                return _probe_grant_args(
                    owner, recipient.id, vault_id, item_id, wrap=wrapped(),
                    sender_key=sender_key, recipient_key_id=fingerprint_key(recipient_key),
                    max_total=max_total, max_per_recipient=max_per_recipient,
                )

            tx = a.transaction()
            await tx.start()
            first = await a.fetchval(_GRANT_SQL, *args(items[0]))
            second = asyncio.create_task(b.fetchval(_GRANT_SQL, *args(items[1])))
            done, _ = await asyncio.wait({second}, timeout=0.5)
            waited = not done
            await tx.commit()
            return first, waited, await asyncio.wait_for(second, timeout=10)
        finally:
            await a.close()
            await b.close()

    first, waited, second = asyncio.run(go())
    assert '"created"' in first
    assert waited, "the second grant did not wait for the first"
    assert f'"{refusal}"' in second
    assert len(_rows(seed, owner.id)) == 1


def test_a_grant_does_not_slip_past_a_delete_that_is_not_committed(client, seed):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    act_as(owner)
    sender_key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=sender_key, share_privkey_wrapped=wrapped())).status_code == 201
    recipient = seed.user()
    act_as(recipient)
    recipient_key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=recipient_key, share_privkey_wrapped=wrapped())).status_code == 201

    async def go():
        a = await asyncpg.connect(settings.database_url)
        b = await asyncpg.connect(settings.database_url)
        try:
            tx = a.transaction()
            await tx.start()
            await a.fetchval(
                "SELECT vault_delete_item(p_user_id => $1, p_vault_id => $2, p_item_id => $3, "
                "p_expected_revision => 1)",
                owner.id, uuid.UUID(vault_id), uuid.UUID(item_id),
            )
            second = asyncio.create_task(b.fetchval(
                _GRANT_SQL,
                *_probe_grant_args(
                    owner, recipient.id, vault_id, item_id, wrap=wrapped(),
                    sender_key=sender_key, recipient_key_id=fingerprint_key(recipient_key),
                    max_total=1000, max_per_recipient=100,
                ),
            ))
            await asyncio.wait({second}, timeout=0.5)
            await tx.commit()
            return await asyncio.wait_for(second, timeout=10)
        finally:
            await a.close()
            await b.close()

    assert '"not_found"' in asyncio.run(go())
    assert _rows(seed, owner.id) == []


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------

def _walk(client, path: str, limit: int) -> list[list[str]]:
    """Every page of a share list, as ids."""
    pages, cursor = [], None
    for _ in range(20):
        params = {"limit": limit, **({"before": cursor} if cursor else {})}
        resp = client.get(path, params=params, headers=unique_ip())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pages.append([g["id"] for g in body["grants"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the pages never end")


@pytest.mark.parametrize("same_time", [False, True])
def test_the_incoming_list_is_paged(client, seed, same_time):
    owner, vault_id, items = _owner_with_items(client, seed, 5)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    ids = [grant(client, vault_id, item_id, name).json()["id"] for item_id in items]
    if same_time:
        # Equal times are settled by the id: none lost, none twice.
        _sql("UPDATE vault_item_keys SET created_at = now() WHERE granter_id = $1", owner.id)
    act_as(recipient)
    pages = _walk(client, "/api/share-grants/incoming", 2)
    assert [len(p) for p in pages] == [2, 2, 1]
    seen = [i for p in pages for i in p]
    assert seen == (sorted(ids, reverse=True) if same_time else list(reversed(ids)))
    whole = _incoming(client)
    assert [g["id"] for g in whole["grants"]] == seen and whole["next_cursor"] is None


def test_the_owners_list_of_one_item_is_paged(client, seed):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    names = [_recipient_with_key(client, seed)[1] for _ in range(3)]
    act_as(owner)
    ids = [grant(client, vault_id, item_id, name).json()["id"] for name in names]
    pages = _walk(client, _shares_path(vault_id, item_id), 2)
    assert pages == [[ids[2], ids[1]], [ids[0]]]


def test_a_full_last_page_has_no_next_cursor(client, seed):
    owner, vault_id, items = _owner_with_items(client, seed, 2)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    for item_id in items:
        grant(client, vault_id, item_id, name)
    act_as(recipient)
    assert _incoming(client, limit=2)["next_cursor"] is None
    assert _incoming(client, limit=1)["next_cursor"]


def test_a_list_answers_100_at_most_by_default(client, seed):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    recipient = seed.user()
    # 101 ended shares of one item, written directly.
    _sql(
        "INSERT INTO vault_item_keys (vault_id, item_id, granter_id, recipient_id, wrap, status, revoked_at) "
        "SELECT $1, $2, $3, $4, $5, 'revoked', now() FROM generate_series(1, 101)",
        uuid.UUID(vault_id), uuid.UUID(item_id), owner.id, recipient.id, wrapped(),
    )
    body = client.get(_shares_path(vault_id, item_id), headers=unique_ip()).json()
    assert len(body["grants"]) == 100 and body["next_cursor"]


def test_a_hand_made_cursor_shows_only_the_callers_own_active_rows(client, seed):
    """The rows that share the cursor's time are filtered like the rest."""
    owner, vault_id, items = _owner_with_items(client, seed, 3)
    _, first_name = _recipient_with_key(client, seed)
    second, second_name = _recipient_with_key(client, seed)
    act_as(owner)
    of_first = grant(client, vault_id, items[0], first_name).json()["id"]
    of_second = grant(client, vault_id, items[1], second_name).json()["id"]
    ended = grant(client, vault_id, items[2], second_name).json()["id"]
    assert client.delete(f"{_shares_path(vault_id, items[2])}/{ended}", headers=unique_ip()).status_code == 204
    _sql("UPDATE vault_item_keys SET created_at = '2026-01-01T00:00:00Z' WHERE granter_id = $1", owner.id)
    cursor = _cursor("2026-01-01T00:00:00+00:00", uuid.UUID(int=2**128 - 1))

    act_as(second)
    assert [g["id"] for g in _incoming(client, before=cursor)["grants"]] == [of_second]
    act_as(owner)
    page = client.get(_shares_path(vault_id, items[0]), params={"before": cursor}, headers=unique_ip())
    assert [g["id"] for g in page.json()["grants"]] == [of_first]


def _cursor(created_at: str, grant_id: uuid.UUID = uuid.UUID(int=0)) -> str:
    """A `before` value written by hand, in the shape of the server's own."""
    return base64.urlsafe_b64encode(f"{created_at}|{grant_id}".encode()).rstrip(b"=").decode()


@pytest.mark.parametrize(
    "params, code",
    [
        ({"limit": "0"}, "invalid_limit"),
        ({"limit": "201"}, "invalid_limit"),
        ({"limit": "ten"}, "invalid_limit"),
        ({"before": "not-a-cursor"}, "invalid_cursor"),
        ({"before": "AAAA"}, "invalid_cursor"),
        # A time that Python reads but that falls outside the years 1 to 9999 in UTC.
        ({"before": _cursor("0001-01-01T00:00:00+23:59")}, "invalid_cursor"),
        ({"before": _cursor("9999-12-31T23:59:59-23:59")}, "invalid_cursor"),
    ],
)
def test_a_bad_page_request_is_refused(client, seed, params, code):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    for path in ("/api/share-grants/incoming", _shares_path(vault_id, item_id)):
        resp = client.get(path, params=params, headers=unique_ip())
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"]["code"] == code
        assert resp.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# The grant limit counts the account too
# ---------------------------------------------------------------------------

def test_the_grant_limit_counts_the_account_across_addresses(client, seed):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)

    def miss():
        return grant(client, vault_id, item_id, f"n0such{uuid.uuid4().hex[:6]}").status_code

    assert [miss() for _ in range(30)] == [404] * 30  # each from its own address
    refused = grant(client, vault_id, item_id, "n0suchagain")
    assert refused.status_code == 429, refused.text
    assert 30 < int(refused.headers["retry-after"]) <= 60
    # Another account is not affected.
    other, other_vault, (other_item,) = _owner_with_items(client, seed)
    assert grant(client, other_vault, other_item, "n0suchagain").status_code == 404


# ---------------------------------------------------------------------------
# No database call on the event-loop thread
# ---------------------------------------------------------------------------

def _on_the_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_no_database_call_of_the_sharing_routes_runs_on_the_event_loop(client, seed, monkeypatch):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)

    calls: list[str] = []
    on_loop: list[str] = []

    def spy(cls, label):
        real = cls.execute

        def execute(self):
            what = label(self)
            calls.append(what)
            if _on_the_event_loop():
                on_loop.append(what)
            return real(self)

        monkeypatch.setattr(cls, "execute", execute)

    spy(QueryBuilder, lambda q: f"{q._op} {q._table}")
    spy(RPCBuilder, lambda r: f"rpc {r._func}")

    path = _shares_path(vault_id, item_id)
    created = grant(client, vault_id, item_id, name)
    assert created.status_code == 201, created.text
    grant_id = created.json()["id"]
    assert grant(client, vault_id, item_id, name).status_code == 409
    assert grant(client, vault_id, item_id, "n0suchuser").status_code == 404
    assert client.get(path, headers=unique_ip()).status_code == 200
    act_as(recipient)
    assert len(_incoming(client)["grants"]) == 1
    assert client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip()).status_code == 200
    assert client.get(f"/api/share-grants/{uuid.uuid4()}/item", headers=unique_ip()).status_code == 404
    act_as(owner)
    for _ in range(2):
        assert client.delete(f"{path}/{grant_id}", headers=unique_ip()).status_code == 204
    assert client.delete(f"{path}/{uuid.uuid4()}", headers=unique_ip()).status_code == 404

    assert calls
    assert on_loop == []


@pytest.mark.parametrize("listing", ["incoming", "item"])
def test_a_failed_name_lookup_answers_grant_failed(client, seed, monkeypatch, listing):
    owner, vault_id, (item_id,) = _owner_with_items(client, seed)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    assert grant(client, vault_id, item_id, name).status_code == 201
    path = _shares_path(vault_id, item_id)
    if listing == "incoming":
        path = "/api/share-grants/incoming"
        act_as(recipient)
    real = QueryBuilder.execute

    def broken(self):
        if self._table == "user_profiles":
            raise RuntimeError("down")
        return real(self)

    monkeypatch.setattr(QueryBuilder, "execute", broken)
    resp = client.get(path, headers=unique_ip())
    assert resp.status_code == 500, resp.text
    assert resp.json() == {"detail": {"code": "grant_failed"}}


# ---------------------------------------------------------------------------
# The schema file and the live-database patch
# ---------------------------------------------------------------------------

def _body(path: Path) -> str:
    text = path.read_text()
    return text[text.index("-- ========================================================================="):]


def test_the_migration_is_the_same_sql_as_the_init_file():
    assert _body(INIT_SQL) == _body(MIGRATION_SQL)


def test_the_migration_applies_twice_and_ends_shares_already_on_tombstones(client, seed):
    owner, vault_id, (dead, alive) = _owner_with_items(client, seed, 2)
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    stale = grant(client, vault_id, dead, name).json()["id"]
    live = grant(client, vault_id, alive, name).json()["id"]
    # A row from before the rule: active on a tombstone. Under the snapshot
    # shape an active row carries its stored copy, so the fake row gets the
    # columns back (the delete freed its blob) — 017's apply knows nothing
    # of them and revokes it all the same.
    _delete_item(client, vault_id, dead)
    _sql(
        "UPDATE vault_item_keys SET status = 'active', revoked_at = NULL, blob = $2, revision = $3 WHERE id = $1",
        uuid.UUID(stale), b"DXE1" + b"\x00" * 96, 1,
    )

    sql = MIGRATION_SQL.read_text()

    later = [
        ROOT / "infra" / "init" / "15_share_grant_snapshots.sql",
        ROOT / "infra" / "init" / "16_share_key_history.sql",
    ]

    async def apply_twice():
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(sql)
            first = await conn.fetchval("SELECT revoked_at FROM vault_item_keys WHERE id = $1", uuid.UUID(stale))
            await conn.execute(sql)
            second = await conn.fetchval("SELECT revoked_at FROM vault_item_keys WHERE id = $1", uuid.UUID(stale))
            # A live database applies the files in numeric order and the last
            # definition of each object is the one in force: put 018 and 019
            # back, so this run ends in the production state (the revoke
            # trigger that frees the stored copy, among the rest).
            for path in later:
                if path.exists():
                    await conn.execute(path.read_text())
            return first, second
        finally:
            await conn.close()

    first, second = asyncio.run(apply_twice())
    assert first is not None and first == second
    status = {r["id"]: r["status"] for r in _rows(seed, owner.id)}
    assert status == {stale: "revoked", live: "active"}
