"""Live-DB tests: account key endpoints (E2EE Stage 1, design §4 + S5).

GET /api/account/key → 404 or the stored record. PUT /api/account/key →
strict validation (400 with a stable code, never a coercion 422), 201 on
create, and replace only as a compare-and-swap on updated_at: without
prev_updated_at, or with any other value, 409 account_key_conflict.
"""

from __future__ import annotations

import asyncio
import base64
import os

import asyncpg
import pytest

from app.dependencies import get_optional_user
from app.main import app
from core.config import settings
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


# ---------------------------------------------------------------------------
# Stage 3 share key: optional public_key / share_privkey_wrapped on the same
# record; a changed public key is a rotation that keeps the old value one
# version in previous_public_key; absent or null keeps the stored value.
# ---------------------------------------------------------------------------


def test_create_with_share_keys_read_back(client, seed):
    act_as(seed.user())
    body = key_body(
        public_key=b64url(os.urandom(32)),
        share_privkey_wrapped=b64url(os.urandom(60)),
    )

    created = _put(client, body)
    assert created.status_code == 201, created.text
    assert created.json()["public_key"] == body["public_key"]
    assert created.json()["previous_public_key"] is None
    assert created.json()["share_privkey_wrapped"] == body["share_privkey_wrapped"]

    read = client.get("/api/account/key")
    assert read.status_code == 200
    assert read.json()["public_key"] == body["public_key"]
    assert read.json()["share_privkey_wrapped"] == body["share_privkey_wrapped"]


def test_create_without_share_keys_leaves_them_null(client, seed):
    act_as(seed.user())

    created = _put(client, key_body())
    assert created.status_code == 201
    payload = created.json()
    assert payload["public_key"] is None
    assert payload["previous_public_key"] is None
    assert payload["share_privkey_wrapped"] is None


def test_replace_without_share_keys_keeps_them(client, seed):
    """An old client's rewrap: no share key fields in the body at all."""
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)), share_privkey_wrapped=b64url(os.urandom(60)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    swapped = _put(client, {**key_body(), "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["public_key"] == first["public_key"]
    assert swapped.json()["share_privkey_wrapped"] == first["share_privkey_wrapped"]
    assert swapped.json()["previous_public_key"] is None


def test_replace_with_null_public_key_keeps_the_stored_value(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    swapped = _put(client, {**key_body(), "public_key": None, "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["public_key"] == first["public_key"]
    assert swapped.json()["previous_public_key"] is None


def test_rotation_moves_the_old_public_key_to_previous(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    second = b64url(os.urandom(32))
    # A rotation must carry the matching new wrapped private key (NEX-138 §3).
    swapped = _put(
        client,
        {**key_body(), "public_key": second, "share_privkey_wrapped": b64url(os.urandom(60)),
         "prev_updated_at": current},
    )
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["public_key"] == second
    assert swapped.json()["previous_public_key"] == first["public_key"]

    read = client.get("/api/account/key")
    assert read.json()["public_key"] == second
    assert read.json()["previous_public_key"] == first["public_key"]


def test_same_public_key_again_is_not_a_rotation(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    swapped = _put(client, {**key_body(), "public_key": first["public_key"], "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["public_key"] == first["public_key"]
    assert swapped.json()["previous_public_key"] is None


def test_private_key_wrap_survives_a_rewrap_without_it(client, seed):
    """The wrap is bound to the master key, which never changes, so a replace
    that does not carry it keeps the stored one."""
    act_as(seed.user())
    wrap = b64url(os.urandom(60))
    assert _put(client, key_body(share_privkey_wrapped=wrap)).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    swapped = _put(client, {**key_body(), "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["share_privkey_wrapped"] == wrap


def test_a_new_wrap_replaces_the_stored_one(client, seed):
    act_as(seed.user())
    assert _put(client, key_body(share_privkey_wrapped=b64url(os.urandom(60)))).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    new_wrap = b64url(os.urandom(60))
    swapped = _put(client, {**key_body(), "share_privkey_wrapped": new_wrap, "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["share_privkey_wrapped"] == new_wrap


def test_malformed_share_keys_are_400_and_change_nothing(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    bad_public_keys = [
        b64url(os.urandom(31)),          # too short
        b64url(os.urandom(33)),          # too long
        b64url(os.urandom(32)) + "=",    # padding is not canonical
        "A" * 42 + "_",                  # trailing bits are not canonical
        "!!" + b64url(os.urandom(31))[2:],  # wrong alphabet
        "",                              # empty string
    ]
    for bad in bad_public_keys:
        resp = _put(client, {**key_body(), "public_key": bad, "prev_updated_at": current})
        assert resp.status_code == 400, resp.text
        assert "code" in resp.json()["detail"]

    bad_wraps = [b64url(os.urandom(59)), b64url(os.urandom(61))]
    for bad in bad_wraps:
        resp = _put(client, {**key_body(), "share_privkey_wrapped": bad, "prev_updated_at": current})
        assert resp.status_code == 400, resp.text
        assert "code" in resp.json()["detail"]

    after = client.get("/api/account/key").json()
    assert after["public_key"] == first["public_key"]
    assert after["previous_public_key"] is None
    assert after["share_privkey_wrapped"] is None


def test_client_sent_previous_public_key_is_ignored(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    forged = b64url(os.urandom(32))
    swapped = _put(client, {**key_body(), "public_key": first["public_key"],
                            "previous_public_key": forged, "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["previous_public_key"] is None
    assert client.get("/api/account/key").json()["previous_public_key"] is None


# ---------------------------------------------------------------------------
# Hardening from the PR #65 security review (Lows 1 and 2): previous_public_key
# is never taken from a body — not on create, not on a rotating replace; a
# null wrap on replace keeps the stored wrap; and the database itself refuses
# a share key that is not canonical base64url, so SQL is a second writer that
# cannot weaken the API's rule.
# ---------------------------------------------------------------------------


def test_forged_previous_on_a_rotating_replace_is_ignored(client, seed):
    act_as(seed.user())
    first = key_body(public_key=b64url(os.urandom(32)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    second = b64url(os.urandom(32))
    swapped = _put(client, {**key_body(), "public_key": second,
                            "share_privkey_wrapped": b64url(os.urandom(60)),
                            "previous_public_key": b64url(os.urandom(32)),
                            "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["public_key"] == second
    assert swapped.json()["previous_public_key"] == first["public_key"]
    assert client.get("/api/account/key").json()["previous_public_key"] == first["public_key"]


def test_forged_previous_on_create_is_ignored(client, seed):
    act_as(seed.user())
    body = key_body(public_key=b64url(os.urandom(32)),
                    previous_public_key=b64url(os.urandom(32)))

    created = _put(client, body)
    assert created.status_code == 201, created.text
    assert created.json()["public_key"] == body["public_key"]
    assert created.json()["previous_public_key"] is None
    assert client.get("/api/account/key").json()["previous_public_key"] is None


def test_replace_with_null_wrap_keeps_the_stored_wrap(client, seed):
    act_as(seed.user())
    first = key_body(share_privkey_wrapped=b64url(os.urandom(60)))
    assert _put(client, first).status_code == 201
    current = client.get("/api/account/key").json()["updated_at"]

    swapped = _put(client, {**key_body(), "share_privkey_wrapped": None,
                            "prev_updated_at": current})
    assert swapped.status_code == 200, swapped.text
    assert swapped.json()["share_privkey_wrapped"] == first["share_privkey_wrapped"]


def test_the_database_refuses_a_share_key_that_is_not_canonical_base64url(client, seed):
    """SQL is a second writer the API cannot see. The shape CHECK must refuse
    the non-canonical shapes decode_b64url refuses at the boundary, and take
    the canonical ones (PR #65 review, Low-1)."""
    owner = seed.user()
    act_as(owner)
    good_key = b64url(os.urandom(32))
    bad_public_keys = [
        "A" * 42 + "_",              # 43 chars, trailing bits not canonical
        "+" + "A" * 40 + "=",        # wrong alphabet, padding
        "A" * 21 + "\n" + "A" * 21,  # a newline inside
        "é" * 43,                    # non-ASCII
        "A" * 44,                    # wrong length
    ]

    async def probe():
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(
                "INSERT INTO account_keys "
                "(user_id, kdf_id, kdf_iterations, salt, mk_wrapped_pass, mk_wrapped_recovery) "
                "VALUES ($1, 'PBKDF2-SHA256', 600000, $2, $3, $4)",
                owner.id, b64url(os.urandom(16)), b64url(os.urandom(60)), b64url(os.urandom(60)),
            )
            for value in bad_public_keys:
                with pytest.raises(asyncpg.exceptions.CheckViolationError):
                    await conn.execute(
                        "UPDATE account_keys SET public_key = $1 WHERE user_id = $2",
                        value, owner.id,
                    )
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "UPDATE account_keys SET share_privkey_wrapped = $1 WHERE user_id = $2",
                    "é" * 80, owner.id,
                )
            # A canonical value goes through, and GET serves exactly it.
            await conn.execute(
                "UPDATE account_keys SET public_key = $1 WHERE user_id = $2",
                good_key, owner.id,
            )
        finally:
            await conn.close()

    asyncio.run(probe())

    read = client.get("/api/account/key")
    assert read.status_code == 200
    assert read.json()["public_key"] == good_key
    assert read.json()["previous_public_key"] is None
    assert read.json()["share_privkey_wrapped"] is None


def test_the_sql_block_replaces_the_length_only_constraint(client, seed):
    """A database that saw the first A1 round holds the length-only CHECK; the
    Stage 3 block in migrations/010 must replace it with the canonical one,
    and applying it twice changes nothing further (PR #65 review, round 2)."""
    import asyncio
    from pathlib import Path

    import asyncpg

    migration = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "010_e2ee_account_keys_encrypted_items.sql"
    )
    dsn = settings.database_url

    async def probe():
        conn = await asyncpg.connect(dsn)
        try:
            # Plant the first round's weaker constraint.
            await conn.execute(
                "ALTER TABLE account_keys DROP CONSTRAINT account_keys_share_key_shape"
            )
            await conn.execute(
                "ALTER TABLE account_keys ADD CONSTRAINT account_keys_share_key_shape CHECK ("
                "(public_key IS NULL OR length(public_key) = 43))"
            )
            weak = await conn.fetchval(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'account_keys'::regclass "
                "AND conname = 'account_keys_share_key_shape'"
            )
            assert "~" not in weak

            # The migration replaces it, and a second application is a no-op.
            for _ in range(2):
                await conn.execute(migration.read_text())
                definition = await conn.fetchval(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'account_keys'::regclass "
                    "AND conname = 'account_keys_share_key_shape'"
                )
                assert "~" in definition
                assert "AEIMQUYcgkosw048" in definition
        finally:
            await conn.close()

    asyncio.run(probe())


def test_the_shape_check_covers_previous_and_the_wrap_alphabet(client, seed):
    """previous_public_key pins the same canonical last character as
    public_key, and the wrap's alphabet refuses '+' and '/' (PR #65 review,
    round 2 low)."""
    import asyncio

    import asyncpg

    act_as(seed.user())
    owner = seed.user()
    act_as(owner)
    dsn = settings.database_url
    canonical_previous = b64url(os.urandom(32))
    canonical_wrap = b64url(os.urandom(60))

    async def probe():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "INSERT INTO account_keys "
                "(user_id, kdf_id, kdf_iterations, salt, mk_wrapped_pass, mk_wrapped_recovery) "
                "VALUES ($1, 'PBKDF2-SHA256', 600000, $2, $3, $4)",
                owner.id, b64url(os.urandom(16)), b64url(os.urandom(60)), b64url(os.urandom(60)),
            )
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "UPDATE account_keys SET previous_public_key = $1 WHERE user_id = $2",
                    "A" * 42 + "_", owner.id,
                )
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "UPDATE account_keys SET share_privkey_wrapped = $1 WHERE user_id = $2",
                    "+" + "A" * 78, owner.id,
                )
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "UPDATE account_keys SET share_privkey_wrapped = $1 WHERE user_id = $2",
                    "/" + "A" * 78, owner.id,
                )
            canonical_previous_value = canonical_previous
            canonical_wrap_value = canonical_wrap
            await conn.execute(
                "UPDATE account_keys SET previous_public_key = $1, share_privkey_wrapped = $2 "
                "WHERE user_id = $3",
                canonical_previous_value, canonical_wrap_value, owner.id,
            )
        finally:
            await conn.close()

    asyncio.run(probe())

    read = client.get("/api/account/key")
    assert read.json()["previous_public_key"] == canonical_previous
    assert read.json()["share_privkey_wrapped"] == canonical_wrap
