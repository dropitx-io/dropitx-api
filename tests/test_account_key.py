"""Live-DB tests: account key endpoints (E2EE Stage 1, design §4 + S5).

GET /api/account/key → 404 or the stored record. PUT /api/account/key →
strict validation (400 with a stable code, never a coercion 422), 201 on
create, and replace only as a compare-and-swap on updated_at: without
prev_updated_at, or with any other value, 409 account_key_conflict.
"""

from __future__ import annotations

import base64
import os

import pytest

from app.dependencies import get_optional_user
from app.main import app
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


def _put(client, body, **kwargs):
    headers = {**unique_ip(), **kwargs.pop("headers", {})}
    return client.put("/api/account/key", json=body, headers=headers, **kwargs)


def test_get_without_a_record_is_404(client, seed):
    act_as(seed.user())

    resp = client.get("/api/account/key")

    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "account_key_missing"


def test_create_is_201_and_read_back_matches(client, seed):
    act_as(seed.user())
    body = key_body()

    created = _put(client, body)
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["v"] == 1
    assert payload["kdf"] == {"id": "PBKDF2-SHA256", "iterations": 600_000}
    assert payload["salt"] == body["salt"]
    assert payload["mk_wrapped_pass"] == body["mk_wrapped_pass"]
    assert payload["mk_wrapped_recovery"] == body["mk_wrapped_recovery"]
    assert payload["updated_at"]

    read = client.get("/api/account/key")
    assert read.status_code == 200
    assert read.json() == payload


def test_replace_without_prev_updated_at_is_409(client, seed):
    act_as(seed.user())
    assert _put(client, key_body()).status_code == 201

    resp = _put(client, key_body())

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "account_key_conflict"


def test_replace_is_a_compare_and_swap_on_updated_at(client, seed):
    act_as(seed.user())
    first = key_body()
    assert _put(client, first).status_code == 201
    stale = client.get("/api/account/key").json()["updated_at"]

    # The current value swaps; the stale one can never match again.
    second = key_body()
    swapped = _put(client, {**second, "prev_updated_at": stale})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["mk_wrapped_pass"] == second["mk_wrapped_pass"]

    stale_repeat = _put(client, {**key_body(), "prev_updated_at": stale})
    assert stale_repeat.status_code == 409

    current = client.get("/api/account/key").json()["updated_at"]
    third = key_body()
    ok = _put(client, {**third, "prev_updated_at": current})
    assert ok.status_code == 200
    assert client.get("/api/account/key").json()["salt"] == third["salt"]


def test_unparseable_prev_updated_at_is_409(client, seed):
    act_as(seed.user())
    assert _put(client, key_body()).status_code == 201

    resp = _put(client, {**key_body(), "prev_updated_at": "not-a-time"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "account_key_conflict"


def body_without(*keys: str) -> dict:
    body = key_body()
    for key in keys:
        body.pop(key)
    return body


_DELETE = object()


@pytest.mark.parametrize("override", [
    {"v": 2},
    {"v": "1"},
    {"v": True},
    {"v": _DELETE},
    {"kdf": {"id": "PBKDF2-SHA-256", "iterations": 600_000}},
    {"kdf": {"iterations": 600_000}},
    {"kdf": {"id": "PBKDF2-SHA256"}},
    {"kdf": {"id": "PBKDF2-SHA256", "iterations": 599_999}},
    {"kdf": {"id": "PBKDF2-SHA256", "iterations": 10_000_001}},
    {"kdf": {"id": "PBKDF2-SHA256", "iterations": "600000"}},
    {"kdf": {"id": "PBKDF2-SHA256", "iterations": True}},
    {"salt": b64url(os.urandom(15))},
    {"salt": b64url(os.urandom(17))},
    {"salt": b64url(os.urandom(16)) + "="},
    {"salt": "A" * 21 + "_"},  # decodes fine but the trailing bits are not canonical
    {"salt": "!!" + b64url(os.urandom(15))[2:]},
    {"mk_wrapped_pass": b64url(os.urandom(59))},
    {"mk_wrapped_recovery": b64url(os.urandom(61))},
])
def test_invalid_bodies_are_400_with_a_code(client, seed, override):
    act_as(seed.user())

    body = key_body()
    for key, value in override.items():
        if value is _DELETE:
            body.pop(key, None)
        else:
            body[key] = value

    resp = _put(client, body)

    assert resp.status_code == 400, resp.text
    assert "code" in resp.json()["detail"]


def test_body_that_is_not_an_object_is_400(client, seed):
    act_as(seed.user())

    resp = _put(client, ["nope"])

    assert resp.status_code == 400


def test_endpoints_require_a_session_or_key(client, seed):
    act_as(None)

    assert client.get("/api/account/key").status_code == 401
    assert _put(client, key_body()).status_code == 401


@pytest.fixture
def anonymous_web_session():
    """API-key requests carry no web session."""
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


def test_api_key_with_read_scope_can_read_but_not_write(client, seed, anonymous_web_session):
    owner = seed.user()
    raw = seed.api_key(owner, "reader", scopes=["read"])
    headers = {"Authorization": f"Bearer {raw}"}

    assert _put(client, key_body(), headers=headers).status_code == 403
    assert client.get("/api/account/key", headers=headers).status_code == 404


def test_api_key_with_write_scope_can_create(client, seed, anonymous_web_session):
    owner = seed.user()
    writer = seed.api_key(owner, "writer", scopes=["write"])
    reader = seed.api_key(owner, "reader", scopes=["read"])

    created = _put(client, key_body(), headers={"Authorization": f"Bearer {writer}"})
    assert created.status_code == 201
    # A write-scoped key cannot read; a read-scoped key can.
    assert client.get(
        "/api/account/key", headers={"Authorization": f"Bearer {writer}"}
    ).status_code == 403
    assert client.get(
        "/api/account/key", headers={"Authorization": f"Bearer {reader}"}
    ).status_code == 200


def test_put_is_rate_limited_like_other_write_endpoints(client, seed):
    act_as(seed.user())
    ip = unique_ip()
    invalid = key_body(**{"v": 2})  # 400s, but each request still fills the bucket

    codes = [
        client.put("/api/account/key", json=invalid, headers=ip).status_code
        for _ in range(11)
    ]

    assert codes[:10] == [400] * 10
    assert codes[10] == 429
