"""Regression: every answer of /api/account/key and /api/account carries
`Cache-Control: no-store`, errors included (Stage 1 fix round, PR 2d).

On bc514cb the header rode the success answers only: the handlers returned
`JSONResponse(..., headers=_NO_STORE_HEADERS)` while the error paths raised
`HTTPException`, which FastAPI renders without the header — QA measured 40
answers on bc514cb, 34 with the header (every 200 and 201) and 6 without
(four GET 404 `account_key_missing`, two PUT 409 `account_key_conflict`); the
same gap on GET /api/account. The middleware in app/main.py sets the header on
every answer of exactly those two paths (trailing slash tolerated); a 404 on
another route keeps carrying none — the control test below proves it, and it
was confirmed bare on bc514cb before the middleware existed.
"""

from __future__ import annotations

import base64
import os
import uuid

from tests.conftest import act_as, unique_ip

OTHER_SLUG = "qa-no-store-other-route"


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


def _put(client, body, headers=None):
    return client.put("/api/account/key", json=body, headers={**unique_ip(), **(headers or {})})


def _team_key(seed, creator):
    """A real team key (`sht_`), seeded the way the 403 test in test_e2ee.py
    seeds it: `_identity_dependency` calls `get_api_key` directly, so a
    dependency override would be bypassed."""
    team = seed.db.table("teams").insert({
        "name": "Team no-store",
        "slug": f"t-{uuid.uuid4().hex[:10]}",
        "owner_id": creator.id,
    }).execute().data[0]
    seed.db.table("team_members").insert({
        "team_id": team["id"], "user_id": creator.id, "role": "owner",
    }).execute()
    raw = seed.api_key(creator, "team", team_id=team["id"])
    return raw, team["id"]


def _drop_team(seed, team_id: str) -> None:
    seed.db.table("api_keys").delete().eq("team_id", team_id).execute()
    seed.db.table("team_members").delete().eq("team_id", team_id).execute()
    seed.db.table("teams").delete().eq("id", team_id).execute()


# ---------------------------------------------------------------------------
# 1. GET /api/account/key: 401, 403 (team key), 404, 200
# ---------------------------------------------------------------------------

def test_get_account_key_carries_no_store_on_401_403_404_and_200(client, seed):
    act_as(None)
    unauthorized = client.get("/api/account/key")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["cache-control"] == "no-store"

    creator = seed.user()
    team_raw, team_id = _team_key(seed, creator)
    try:
        act_as(None)
        forbidden = client.get(
            "/api/account/key", headers={"Authorization": f"Bearer {team_raw}", **unique_ip()}
        )
        assert forbidden.status_code == 403
        assert forbidden.headers["cache-control"] == "no-store"
    finally:
        _drop_team(seed, team_id)

    act_as(seed.user())
    missing = client.get("/api/account/key", headers=unique_ip())
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"

    assert _put(client, key_body()).status_code == 201
    record = client.get("/api/account/key", headers=unique_ip())
    assert record.status_code == 200
    assert record.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# 2. PUT /api/account/key: 400, 409, 422, 429, 201, 200
# ---------------------------------------------------------------------------

def test_put_account_key_carries_no_store_on_400_409_422_201_and_200(client, seed):
    act_as(seed.user())

    refused = _put(client, key_body(salt=b64url(os.urandom(15))))  # salt must be 16 bytes
    assert refused.status_code == 400
    assert refused.headers["cache-control"] == "no-store"

    not_json = client.put(
        "/api/account/key",
        content=b"this is not json",
        headers={"content-type": "application/json", **unique_ip()},
    )
    assert not_json.status_code == 422
    assert not_json.headers["cache-control"] == "no-store"

    body = key_body()
    created = _put(client, body)
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"

    stale = _put(client, body)  # no prev_updated_at: compare-and-swap refuses
    assert stale.status_code == 409
    assert stale.headers["cache-control"] == "no-store"

    replaced = _put(
        client,
        {**key_body(), "prev_updated_at": created.json()["updated_at"]},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.headers["cache-control"] == "no-store"


def test_put_account_key_carries_no_store_on_429(client, seed):
    """Over the limit from one IP, as test_account_key.py's 429 test does: the
    400 answers fill that one IP's bucket, the 11th request is refused with
    429. `unique_ip()` keeps the bucket fresh across runs (the rate limiter
    state lives in the database)."""
    act_as(seed.user())
    ip = unique_ip()
    invalid = key_body(v=2)

    answers = [client.put("/api/account/key", json=invalid, headers=ip) for _ in range(11)]
    codes = [answer.status_code for answer in answers]

    assert codes[:10] == [400] * 10
    assert codes[10] == 429
    assert answers[10].headers["cache-control"] == "no-store"
    assert "retry-after" in answers[10].headers


# ---------------------------------------------------------------------------
# 3. GET /api/account: 401, 403 (team key), 200
# ---------------------------------------------------------------------------

def test_get_account_carries_no_store_on_401_403_and_200(client, seed):
    act_as(None)
    unauthorized = client.get("/api/account")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["cache-control"] == "no-store"

    creator = seed.user()
    team_raw, team_id = _team_key(seed, creator)
    try:
        act_as(None)
        forbidden = client.get(
            "/api/account", headers={"Authorization": f"Bearer {team_raw}", **unique_ip()}
        )
        assert forbidden.status_code == 403
        assert forbidden.headers["cache-control"] == "no-store"
    finally:
        _drop_team(seed, team_id)

    act_as(seed.user())
    ok = client.get("/api/account", headers=unique_ip())
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# 4. Control: another route's 404 keeps carrying no cache-control
# ---------------------------------------------------------------------------

def test_a_404_on_another_route_keeps_no_cache_control(client):
    """The middleware must leave every other path alone: this control 404 was
    confirmed bare (`cache-control` absent) on bc514cb before the middleware."""
    act_as(None)
    other = client.get(f"/api/shares/{OTHER_SLUG}/meta", headers=unique_ip())
    assert other.status_code == 404
    assert "cache-control" not in other.headers


# ---------------------------------------------------------------------------
# 5. The trailing-slash forms of the two paths are covered too
# ---------------------------------------------------------------------------

def test_trailing_slash_answers_carry_no_store_too(client, seed):
    act_as(seed.user())
    account = client.get("/api/account/", headers=unique_ip())
    assert account.status_code == 200
    assert account.headers["cache-control"] == "no-store"

    redirected = client.get("/api/account/key/", headers=unique_ip(), follow_redirects=False)
    assert redirected.status_code == 307
    assert redirected.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# 6. An unhandled error on the two paths answers 500 with the header; the
#    same error on another route stays bare
# ---------------------------------------------------------------------------

def test_an_unhandled_error_keeps_no_store_and_other_routes_stay_bare():
    """N1: the handler for `Exception` is Starlette's last-resort answer: on
    /api/account and /api/account/key it carries exactly one
    `cache-control: no-store`; on another route the body and status are the
    bare page and no header appears. No database is needed: the auth
    dependency itself raises.
    Mutation: the header line dropped from the new error handler → fails."""
    from fastapi.testclient import TestClient

    from app.dependencies import get_optional_user
    from app.main import app

    def boom():
        raise RuntimeError("unhandled")

    app.dependency_overrides[get_optional_user] = boom
    try:
        with TestClient(app, raise_server_exceptions=False) as bare:
            on_account = bare.get("/api/account/key")
            assert on_account.status_code == 500
            assert on_account.text == "Internal Server Error"
            assert on_account.headers.get_list("cache-control") == ["no-store"]

            on_account_path = bare.get("/api/account")
            assert on_account_path.status_code == 500
            assert on_account_path.text == "Internal Server Error"
            assert on_account_path.headers.get_list("cache-control") == ["no-store"]

            # Control: the same raising override on a route outside the two
            # paths (one whose chain includes get_optional_user) answers the
            # bare 500 with no header.
            elsewhere = bare.get("/api/shares/no-store-control/content")
            assert elsewhere.status_code == 500
            assert elsewhere.text == "Internal Server Error"
            assert "cache-control" not in elsewhere.headers
    finally:
        app.dependency_overrides.clear()
