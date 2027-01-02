"""Gap tests for the share grants (Stage 3 A3), from the PR #67 security review.

Each one turns red on a wrong form of the grant code that the first tests left
green:
  - who may grant, list and revoke on a real vault, item and grant;
  - the incoming list and the item fetch are the recipient's alone;
  - a tombstoned item is not served, also through a row that is still active;
  - the log rule on the grant routes (no username, no wrap);
  - the read / write scopes on grant and list;
  - the grant bucket folds IPv6 to /64, is not the lookup bucket, and lasts a
    minute; it refuses when the limiter cannot count;
  - the username as echoed, trimmed and bounded;
  - the owner's list never reads the wrap;
  - the no-store rule for /api/share-grants/* on the answers raised before
    the handler;
  - the wrap CHECK refuses 81 characters and '+' by direct SQL.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid

import asyncpg
import pytest

from app.internal.share_keys import resolve_share_target
from core.config import settings
from core.db import QueryBuilder
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip
from tests.test_share_grants import _recipient_with_key, b64url, create_vault, grant, key_body, put_item


def _slash_64() -> str:
    """A made-up IPv6 /64 prefix, different on every call (the limiter rows live a minute)."""
    n = uuid.uuid4().int
    return f"2001:db8:{n & 0xffff:x}:{(n >> 16) & 0xffff:x}::"


def _grant_to_recipient(client, seed):
    """A grant by an owner with a profile to a recipient: (owner, vault, item_id, recipient, name, grant_id)."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    created = grant(client, vault["id"], item_id, name)
    assert created.status_code == 201, created.text
    return owner, vault, item_id, recipient, name, created.json()["id"]


def test_a_stranger_cannot_grant_list_or_revoke_a_real_vault_item_and_grant(client, seed):
    """The PR's test names a random item of the other vault; here every id is real."""
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    stranger = seed.user()
    act_as(stranger)
    refused = grant(client, vault["id"], item_id, name)
    assert refused.status_code == 404 and refused.json() == {"detail": {"code": "not_found"}}, refused.text
    listed = client.get(f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip())
    assert listed.status_code == 404, listed.text
    revoked = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares/{grant_id}", headers=unique_ip()
    )
    assert revoked.status_code == 404, revoked.text
    act_as(recipient)
    assert len(client.get("/api/share-grants/incoming", headers=unique_ip()).json()["grants"]) == 1
    assert client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip()).status_code == 200


def test_incoming_and_item_are_the_recipients_alone(client, seed):
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    third = seed.user()
    act_as(third)
    assert client.get("/api/share-grants/incoming", headers=unique_ip()).json()["grants"] == []
    got = client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip())
    assert got.status_code == 404 and got.json() == {"detail": {"code": "not_found"}}, got.text
    act_as(owner)
    assert client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip()).status_code == 404


def test_a_tombstone_stops_the_item_fetch(client, seed):
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    act_as(owner)
    deleted = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}", params={"expected_revision": 1}, headers=unique_ip()
    )
    assert deleted.status_code == 200, deleted.text
    act_as(recipient)
    got = client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip())
    assert got.status_code == 404 and got.json() == {"detail": {"code": "not_found"}}, got.text


def test_the_grant_log_names_neither_the_username_nor_the_wrap(client, seed, caplog):
    canary = f"u{uuid.uuid4().hex[:10]}"
    recipient = seed.user()
    act_as(recipient)
    name = seed.username(recipient, canary)
    assert client.put(
        "/api/account/key", json=key_body(public_key=b64url(os.urandom(32))), headers=unique_ip()
    ).status_code == 201
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    wrap = b64url(os.urandom(60))
    unknown = f"n0such{uuid.uuid4().hex[:8]}"
    with caplog.at_level(logging.INFO, logger="app.internal.share_grants"):
        created = grant(client, vault["id"], item_id, name, wrap=wrap)
        assert created.status_code == 201, created.text
        grant_id = created.json()["id"]
        assert grant(client, vault["id"], item_id, unknown, wrap=wrap).status_code == 404
        assert grant(client, vault["id"], item_id, name, wrap=wrap).status_code == 409
        act_as(recipient)
        assert client.get("/api/share-grants/incoming", headers=unique_ip()).status_code == 200
        act_as(owner)
        assert client.delete(
            f"/api/vaults/{vault['id']}/items/{item_id}/shares/{grant_id}", headers=unique_ip()
        ).status_code == 204
    text = caplog.text
    assert "share grant created" in text and "share grant revoked" in text
    for word in (canary, wrap):
        assert word not in text, word


def test_the_scopes_on_grant_and_list(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, name = _recipient_with_key(client, seed)
    read_key = seed.api_key(owner, scopes=["read"])
    write_key = seed.api_key(owner, scopes=["write"])
    act_as(None)
    refused = grant(client, vault["id"], item_id, name, headers={"Authorization": f"Bearer {read_key}"})
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "insufficient_scope"
    assert grant(client, vault["id"], item_id, name, headers={"Authorization": f"Bearer {write_key}"}).status_code == 201
    path = f"/api/vaults/{vault['id']}/items/{item_id}/shares"
    assert client.get(path, headers={"Authorization": f"Bearer {write_key}", **unique_ip()}).status_code == 403
    assert client.get(path, headers={"Authorization": f"Bearer {read_key}", **unique_ip()}).status_code == 200


def _miss(client, owned, ip: str) -> int:
    """One grant to an unknown username by `owned` = (owner, vault, item_id), from `ip`."""
    owner, vault, item_id = owned
    act_as(owner)
    return grant(
        client, vault["id"], item_id, f"n0such{uuid.uuid4().hex[:6]}", headers={"cf-connecting-ip": ip}
    ).status_code


def _owned(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    return owner, vault, put_item(client, vault["id"])


def test_the_grant_bucket_folds_ipv6_to_its_slash_64(client, seed):
    """Two accounts, so that only the address is at its limit."""
    first, second = _owned(client, seed), _owned(client, seed)
    prefix = _slash_64()
    assert [_miss(client, first, f"{prefix}1") for _ in range(30)] == [404] * 30
    assert _miss(client, second, f"{prefix}2") == 429
    other = _slash_64()
    assert other != prefix
    assert _miss(client, second, f"{other}1") == 404


def test_the_grant_bucket_is_not_the_lookup_bucket(client, seed):
    target, name = _recipient_with_key(client, seed)
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    ip = _slash_64() + "1"
    codes = [client.get(f"/api/users/{name}/share-key", headers={"cf-connecting-ip": ip}).status_code for _ in range(30)]
    assert codes == [200] * 30
    assert client.get(f"/api/users/{name}/share-key", headers={"cf-connecting-ip": ip}).status_code == 429
    got = grant(client, vault["id"], item_id, f"n0such{uuid.uuid4().hex[:6]}", headers={"cf-connecting-ip": ip})
    assert got.status_code == 404, got.text


def test_no_store_on_the_answers_raised_before_the_handler_on_the_grant_paths(client, seed):
    act_as(None)
    paths = (
        "/api/share-grants/incoming",
        "/api/share-grants/incoming?x=1",
        f"/api/share-grants/{uuid.uuid4()}/item",
        f"/api/vaults/{uuid.uuid4()}/items/{uuid.uuid4()}/shares",
    )
    for path in paths:
        got = client.get(path, headers=unique_ip())
        assert got.status_code == 401, path
        assert got.headers["cache-control"] == "no-store", path
    user = seed.user()
    slug = f"acl-team-{uuid.uuid4().hex[:10]}"
    team = seed.db.table("teams").insert({"name": "ACL team", "slug": slug, "owner_id": user.id}).execute().data[0]
    seed.teams.append(team["id"])
    seed.db.table("team_members").insert({"team_id": team["id"], "user_id": user.id, "role": "owner"}).execute()
    key = seed.api_key(user, "team", team_id=team["id"])
    for path in paths[:2]:
        got = client.get(path, headers={"Authorization": f"Bearer {key}", **unique_ip()})
        assert got.status_code == 403 and got.headers["cache-control"] == "no-store", path


def test_the_wrap_shape_check_refuses_81_characters_and_a_plus_by_sql(client, seed):
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)

    async def probe():
        conn = await asyncpg.connect(settings.database_url)
        try:
            for bad in ("A" * 81, b64url(os.urandom(60))[:-1] + "+"):
                with pytest.raises(asyncpg.exceptions.CheckViolationError):
                    await conn.execute("UPDATE vault_item_keys SET wrap = $1 WHERE id = $2", bad, uuid.UUID(grant_id))
            # controls: every character of the alphabet is accepted, 80 characters exactly
            for good in ("A" * 80, "z" * 80, "0" * 80, "-" * 80, "_" * 80):
                await conn.execute(
                    "UPDATE vault_item_keys SET wrap = $1 WHERE id = $2", good, uuid.UUID(grant_id)
                )
        finally:
            await conn.close()

    asyncio.run(probe())


def test_a_new_grant_after_a_revoke_is_a_new_active_grant(client, seed):
    """The index covers active rows only: a revoked row never blocks the next grant to the same recipient."""
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    act_as(owner)
    path = f"/api/vaults/{vault['id']}/items/{item_id}/shares/{grant_id}"
    assert client.delete(path, headers=unique_ip()).status_code == 204
    again = grant(client, vault["id"], item_id, name)
    assert again.status_code == 201, again.text
    assert uuid.UUID(again.json()["id"]) != uuid.UUID(grant_id)
    act_as(recipient)
    assert client.get(f"/api/share-grants/{again.json()['id']}/item", headers=unique_ip()).status_code == 200


def test_deleting_the_vault_removes_its_grants(client, seed):
    """The grant follows its item and its vault: nothing is left to serve, and the delete is not blocked."""
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    act_as(owner)
    deleted = client.delete(f"/api/vaults/{vault['id']}", headers=unique_ip())
    assert deleted.status_code == 204, deleted.text
    act_as(recipient)
    assert client.get("/api/share-grants/incoming", headers=unique_ip()).json()["grants"] == []
    assert client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip()).status_code == 404


def test_the_schema_refuses_a_self_grant_and_a_revoked_row_without_a_time(client, seed):
    """The two CHECKs the API never exercises: granter <> recipient, and revoked needs revoked_at."""
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)

    async def probe():
        conn = await asyncpg.connect(settings.database_url)
        try:
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute("UPDATE vault_item_keys SET granter_id = recipient_id WHERE id = $1", uuid.UUID(grant_id))
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute("UPDATE vault_item_keys SET status = 'revoked' WHERE id = $1", uuid.UUID(grant_id))
        finally:
            await conn.close()

    asyncio.run(probe())


def test_an_active_row_on_a_tombstone_is_still_not_served(client, seed):
    """A delete revokes the grants; the fetch refuses a tombstone on its own
    too — the snapshot read still checks the item, because the contract
    answers 404 for a deleted note whatever the grant row says."""
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    act_as(owner)
    deleted = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}", params={"expected_revision": 1}, headers=unique_ip()
    )
    assert deleted.status_code == 200, deleted.text

    # Put the row back to active, as a complete snapshot row (the delete
    # freed its stored copy): the tombstone alone must refuse the read.
    async def reactivate():
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(
                "UPDATE vault_item_keys SET status = 'active', revoked_at = NULL, blob = $2, revision = 1 "
                "WHERE id = $1",
                uuid.UUID(grant_id), b"DXE1" + b"\x00" * 96,
            )
        finally:
            await conn.close()

    asyncio.run(reactivate())
    act_as(recipient)
    got = client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip())
    assert got.status_code == 404 and got.json() == {"detail": {"code": "not_found"}}, got.text


def test_a_padded_upper_case_username_resolves_and_is_echoed_normalized(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    created = grant(client, vault["id"], item_id, f"  {name.upper()} \t")
    assert created.status_code == 201, created.text
    assert created.json()["username"] == name.lower()


def test_an_over_long_username_is_a_miss_before_any_query():
    class NoDatabase:
        def table(self, name):
            raise AssertionError(f"queried {name}")

    assert resolve_share_target(NoDatabase(), "a" * 101) is None


def test_the_owners_list_never_reads_the_wrap(client, seed, monkeypatch):
    owner, vault, item_id, recipient, name, grant_id = _grant_to_recipient(client, seed)
    act_as(owner)
    selected: list[str] = []
    real = QueryBuilder.execute

    def spy(self):
        if self._table == "vault_item_keys" and self._op == "select":
            selected.append(self._columns)
        return real(self)

    monkeypatch.setattr(QueryBuilder, "execute", spy)
    listed = client.get(f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip())
    assert listed.status_code == 200, listed.text
    assert set(listed.json()["grants"][0]) == {"id", "username", "status", "created_at", "revoked_at"}
    assert selected
    for columns in selected:
        assert columns != "*" and "wrap" not in columns, columns


def test_the_grant_bucket_lasts_a_minute(client, seed):
    """Two accounts, so that only the address is at its limit."""
    first, second = _owned(client, seed), _owned(client, seed)
    ip = _slash_64() + "1"
    for _ in range(30):
        _miss(client, first, ip)
    act_as(second[0])
    refused = grant(client, second[1]["id"], second[2], "n0suchagain", headers={"cf-connecting-ip": ip})
    assert refused.status_code == 429, refused.text
    assert 30 < int(refused.headers["retry-after"]) <= 60


class _BrokenBucket:
    """The database, with the limiter failing for keys that start with `prefix`."""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self.real = get_admin_client()

    def rpc(self, func, params):
        if params["p_key"].startswith(self.prefix):
            raise RuntimeError("the limiter is down")
        return self.real.rpc(func, params)


@pytest.mark.parametrize("bucket", ["grant:", "grant-user:"])
def test_a_grant_is_refused_when_the_limiter_cannot_count(client, seed, monkeypatch, bucket):
    """Writing a share fails closed; the other limiters keep what they had."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, name = _recipient_with_key(client, seed)
    act_as(owner)
    broken = _BrokenBucket(bucket)
    monkeypatch.setattr("core.rate_limit.get_admin_client", lambda: broken)
    refused = grant(client, vault["id"], item_id, name)
    assert refused.status_code == 429, refused.text
    rows = seed.db.table("vault_item_keys").select("id").eq("granter_id", owner.id).execute()
    assert rows.data == []
    # The username lookup stays fail-open.
    broken.prefix = ""
    assert client.get(f"/api/users/{name}/share-key", headers=unique_ip()).status_code == 200
