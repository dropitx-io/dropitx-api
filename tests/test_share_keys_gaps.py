"""Gap tests for the share-key lookup, folded in from Mamori's PR #66 security review (draft/test_share_key_gaps.py).

Green at the PR #66 head; each one turns red if a lookup change that the
PR's own tests leave green is made (statement columns, log lines, the JSON
500, the no-store rule with a query string, the fail-open limiter).
"""
from __future__ import annotations

import base64
import logging
import os
import uuid

import pytest

import core.db as dbm
import core.rate_limit as rl
from app.main import app  # noqa: F401 — the app fixture wires the routes
from tests.conftest import act_as, unique_ip


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def key_body(**overrides) -> dict:
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    body.update(overrides)
    return body


def _lookup(client, username, **kwargs):
    headers = {**unique_ip(), **kwargs.pop("headers", {}), **kwargs.pop("extra_headers", {})}
    return client.get(f"/api/users/{username}/share-key", headers=headers, **kwargs)


def _owner_with_key(client, seed, name=None, key=None) -> str:
    """A user with a profile (named `name` when given) and a share public key (`key` when given) set through the real PUT."""
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner, name)
    key = key or b64url(os.urandom(32))
    assert client.put("/api/account/key", json=key_body(public_key=key), headers=unique_ip()).status_code == 201
    return name


class Recorder:
    """A call-through wrapper on QueryBuilder.execute that remembers (table, operation, columns) of every statement,
    and can make one table's SELECT raise inside the test."""

    def __init__(self, monkeypatch, fail_tables=()):
        self.items: list[tuple[str, str, str]] = []
        self.fail_tables = set(fail_tables)
        original = dbm.QueryBuilder.execute
        items, fail_tables = self.items, self.fail_tables

        def execute(builder):
            items.append((builder._table, builder._op, builder._columns))
            if builder._table in fail_tables and builder._op == "select":
                raise RuntimeError("probe: the statement cannot reach the database")
            return original(builder)

        monkeypatch.setattr(dbm.QueryBuilder, "execute", execute)


# --- the rate limit -------------------------------------------------------------------------


def test_a_refused_lookup_reads_nothing_from_the_database(client, seed, monkeypatch):
    """The limiter runs before the database work: the 31st lookup of a minute from one address costs no statement."""
    requester = seed.user()
    name = _owner_with_key(client, seed)
    act_as(requester)
    rec = Recorder(monkeypatch)
    ip = unique_ip()
    codes = [_lookup(client, name, headers=ip).status_code for _ in range(30)]
    assert codes == [200] * 30
    rec.items.clear()
    refused = _lookup(client, name, headers=ip)
    assert refused.status_code == 429
    assert rec.items == [], rec.items


def test_the_limiter_fails_open(client, seed, monkeypatch):
    """When the limiter's statement cannot run, lookups still answer (the documented fail-open)."""
    requester = seed.user()
    act_as(requester)

    def unreachable():
        raise ConnectionError("probe: the database client cannot be built")

    monkeypatch.setattr(rl, "get_admin_client", unreachable)
    ip = unique_ip()
    codes = [_lookup(client, "someuser", headers=ip).status_code for _ in range(40)]
    assert codes == [404] * 40


# --- what the lookup reads and writes down ---------------------------------------------------


def test_the_lookup_selects_only_what_it_serves(client, seed, monkeypatch):
    """user_profiles is read for user_id and username, account_keys for the two public keys: never `*`, so a
    later line cannot start carrying the wraps or the salt by accident."""
    requester = seed.user()
    name = _owner_with_key(client, seed)
    act_as(requester)
    rec = Recorder(monkeypatch)
    got = _lookup(client, name)
    assert got.status_code == 200
    selects = {(table, cols) for table, op, cols in rec.items if op == "select"}
    assert ("user_profiles", "user_id, username") in selects
    assert ("account_keys", "public_key, previous_public_key") in selects
    assert all(cols != "*" for table, op, cols in rec.items if op == "select" and table in ("user_profiles", "account_keys"))


@pytest.mark.parametrize("failed_table", ["user_profiles", "account_keys"])
def test_the_log_names_neither_the_username_nor_the_key(client, seed, caplog, monkeypatch, failed_table):
    """The app's own lines carry the requester and the outcome only: not the username looked up (a hit, a profile
    without a key, an unknown name) and not the key, on the served line, the miss line and the failed line."""
    canary = f"u{uuid.uuid4().hex[:10]}"
    key = b64url(os.urandom(32))
    name = _owner_with_key(client, seed, canary, key)
    nokey = f"u{uuid.uuid4().hex[:10]}"
    seed.username(seed.user(), nokey)
    act_as(seed.user())
    unknown = f"n0such{uuid.uuid4().hex[:8]}"
    with caplog.at_level(logging.INFO, logger="app.internal.share_keys"):
        got = _lookup(client, name)
        assert got.status_code == 200 and got.json()["public_key"] == key
        assert _lookup(client, nokey).status_code == 404
        assert _lookup(client, unknown).status_code == 404
        failing = Recorder(monkeypatch, fail_tables=(failed_table,))
        # an unknown name never reaches the second read, so only the first-read case asks for it
        for asked in ((name, nokey, unknown) if failed_table == "user_profiles" else (name, nokey)):
            assert _lookup(client, asked).status_code == 500
    text = caplog.text
    assert "served" in text and "found no usable key" in text and "failed" in text
    for word in (canary, nokey, unknown, key):
        assert word not in text, word


def test_a_failed_read_answers_the_json_500_with_no_store(client, seed, monkeypatch):
    """Both reads: a failure of either is the caught 500 (the JSON code, not the bare page), with no-store."""
    requester = seed.user()
    name = _owner_with_key(client, seed)
    act_as(requester)
    for tables in (("user_profiles",), ("account_keys",)):
        rec = Recorder(monkeypatch, fail_tables=tables)
        for asked in (name, "someuser"):
            got = _lookup(client, asked)
            assert got.status_code == 500, (tables, asked, got.status_code)
            assert got.json() == {"detail": {"code": "lookup_failed"}}
            assert got.headers["cache-control"] == "no-store"


# --- the no-store rule on paths a client can send ---------------------------------------------


@pytest.mark.parametrize("path", ["/api/users/someuser/share-key", "/api/users/someuser/share-key?x=1", "/api/users/someuser/share-key/?x=1&y=2"])
def test_no_store_with_a_query_string_on_401_and_429(client, seed, path):
    requester = seed.user()
    act_as(None)
    anonymous = client.get(path, headers=unique_ip())
    assert anonymous.status_code == 401
    assert anonymous.headers["cache-control"] == "no-store"
    act_as(requester)
    ip = unique_ip()
    last = None
    for _ in range(31):
        last = client.get(path, headers=ip)
    assert last.status_code == 429
    assert last.headers["cache-control"] == "no-store"
    assert last.headers.get("retry-after")


def test_no_store_on_the_403_of_a_key_without_read_with_a_query_string(client, seed):
    requester = seed.user()
    raw = seed.api_key(requester, "writer", scopes=["write"])
    act_as(None)
    got = client.get("/api/users/someuser/share-key?x=1", headers={**unique_ip(), "Authorization": f"Bearer {raw}"})
    assert got.status_code == 403
    assert got.headers["cache-control"] == "no-store"
