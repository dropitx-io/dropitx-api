"""Live-DB tests: share key lookup (Stage 3 A2).

GET /api/users/{username}/share-key serves another user's canonical share
public_key and previous_public_key by exact username. Every miss — unknown or
malformed username, profile without a share key, stored key unusable for
sharing — answers the same 404 share_key_unavailable, so the answer never
tells the caller whether a username exists. 30 lookups per minute per IP.
"""

from __future__ import annotations

import base64
import os
import uuid

import pytest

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


def _put_key(client, body, **kwargs):
    headers = {**unique_ip(), **kwargs.pop("headers", {})}
    return client.put("/api/account/key", json=body, headers=headers, **kwargs)


def _lookup(client, username, **kwargs):
    headers = {**unique_ip(), **kwargs.pop("headers", {})}
    return client.get(f"/api/users/{username}/share-key", headers=headers, **kwargs)


def test_lookup_serves_key_and_previous_after_a_rotation(client, seed):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner)
    first = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=first)).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]
    second = b64url(os.urandom(32))
    swapped = _put_key(client, {**key_body(), "public_key": second, "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text

    requester = seed.user()
    act_as(requester)
    got = _lookup(client, name)
    assert got.status_code == 200, got.text
    payload = got.json()
    assert payload["v"] == 1
    assert payload["username"] == name.lower()
    assert payload["public_key"] == second
    assert payload["previous_public_key"] == first
    assert "user_id" not in payload
    assert got.headers["cache-control"] == "no-store"


def test_lookup_is_case_insensitive(client, seed):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner, f"u{uuid.uuid4().hex[:10]}")  # stored lowercase, as the app claims them
    key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=key)).status_code == 201

    requester = seed.user()
    act_as(requester)
    got = _lookup(client, name.upper())
    assert got.status_code == 200, got.text
    assert got.json()["public_key"] == key
    assert got.json()["username"] == name


def test_every_miss_answers_the_same_404(client, seed):
    requester = seed.user()
    nameless = seed.user()
    name = seed.username(nameless)  # a profile, but no share key on the account

    act_as(requester)
    unknown = _lookup(client, f"n0suchuser{uuid.uuid4().hex[:8]}")
    without_key = _lookup(client, name)
    malformed = _lookup(client, "!!not-a-username!!")

    for got in (unknown, without_key, malformed):
        assert got.status_code == 404, got.text
        assert got.json()["detail"] == {"code": "share_key_unavailable"}
        assert got.headers["cache-control"] == "no-store"


def test_a_null_public_key_is_a_miss(client, seed):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner)
    assert _put_key(client, key_body()).status_code == 201
    act_as(seed.user())

    got = _lookup(client, name)
    assert got.status_code == 404
    assert got.json()["detail"] == {"code": "share_key_unavailable"}


@pytest.mark.parametrize("raw", [bytes(32), b"\x01" + bytes(31)])
def test_a_low_order_stored_key_is_a_miss_but_the_owner_keeps_theirs(client, seed, raw):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner)
    stored = b64url(raw)
    assert _put_key(client, key_body(public_key=stored)).status_code == 201

    requester = seed.user()
    act_as(requester)
    got = _lookup(client, name)
    assert got.status_code == 404
    assert got.json()["detail"] == {"code": "share_key_unavailable"}

    # The owner still sees their own record; only the lookup refuses it.
    act_as(owner)
    mine = client.get("/api/account/key")
    assert mine.status_code == 200
    assert mine.json()["public_key"] == stored


def test_a_random_key_is_served(client, seed):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner)
    key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=key)).status_code == 201
    act_as(seed.user())

    got = _lookup(client, name)
    assert got.status_code == 200, got.text
    assert got.json()["public_key"] == key


def test_lookup_requires_credentials(client, seed):
    act_as(None)
    assert _lookup(client, "someuser").status_code == 401


def test_a_team_key_is_refused(client, seed):
    requester = seed.user()
    act_as(requester)
    slug = f"acl-team-{uuid.uuid4().hex[:10]}"
    team = seed.db.table("teams").insert(
        {"name": "ACL team", "slug": slug, "owner_id": requester.id}
    ).execute().data[0]
    seed.teams.append(team["id"])
    seed.db.table("team_members").insert(
        {"team_id": team["id"], "user_id": requester.id, "role": "owner"}
    ).execute()
    raw = seed.api_key(requester, "team", team_id=team["id"])
    act_as(None)

    got = _lookup(client, "someuser", headers={"Authorization": f"Bearer {raw}"})
    assert got.status_code == 403
    assert got.json()["detail"]["code"] == "team_key_not_allowed"


def test_a_read_scope_key_can_lookup(client, seed):
    owner = seed.user()
    act_as(owner)
    name = seed.username(owner)
    key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=key)).status_code == 201

    requester = seed.user()
    reader_raw = seed.api_key(requester, "reader", scopes=["read"])

    got = _lookup(client, name, headers={"Authorization": f"Bearer {reader_raw}"})
    assert got.status_code == 200, got.text
    assert got.json()["public_key"] == key


def test_lookups_are_rate_limited(client, seed):
    requester = seed.user()
    act_as(requester)
    ip = unique_ip()
    codes = [
        client.get(
            f"/api/users/n0suchuser{uuid.uuid4().hex[:8]}/share-key", headers=ip
        ).status_code
        for _ in range(31)
    ]
    assert codes[:30] == [404] * 30
    assert codes[30] == 429
