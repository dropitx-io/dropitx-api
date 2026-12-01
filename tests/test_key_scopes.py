"""Live-DB tests: API key scopes (G7).

`api_keys.scopes` existed but nothing read it. A key with scopes may only do what they
name; an empty list keeps every existing key at full access. Keys are real rows and every
request carries the real `Authorization: Bearer` header, so the whole auth path is covered.
"""

from __future__ import annotations

import pytest

from app.dependencies import get_optional_user
from app.main import app
from tests.conftest import act_as, unique_ip


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


def _denied(resp, scope: str) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "insufficient_scope", "required": scope}


@pytest.fixture
def owner(seed):
    return seed.user()


@pytest.fixture
def doc(client, seed, owner):
    """A document of `owner` made with an unrestricted key."""
    full = _bearer(seed.api_key(owner, "full"))
    resp = client.post("/api/v1/documents", json={"content": "# page", "filename": "p.md"}, headers=full)
    assert resp.status_code == 201, resp.text
    seed.adopt(resp.json()["slug"])
    return resp.json()["slug"]


@pytest.fixture(autouse=True)
def _anonymous_web_session():
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


class TestReadOnlyKey:
    @pytest.fixture
    def key(self, seed, owner):
        return _bearer(seed.api_key(owner, "reader", scopes=["read"]))

    def test_can_read(self, client, doc, key):
        assert client.get(f"/api/v1/documents/{doc}", headers=key).status_code == 200
        assert client.get("/api/v1/documents", headers=key).status_code == 200
        assert client.get(f"/api/v1/documents/{doc}/revisions", headers=key).status_code == 200
        assert client.get(f"/api/shares/{doc}/comments", headers={**key, **unique_ip()}).status_code == 200

    def test_cannot_create(self, client, key):
        _denied(client.post("/api/v1/documents", json={"content": "x"}, headers=key), "write")

    def test_cannot_patch(self, client, doc, key):
        _denied(client.patch(f"/api/v1/documents/{doc}", json={"content": "changed"}, headers=key), "write")
        assert client.get(f"/api/v1/documents/{doc}", headers=key).json()["content"] == "# page"

    def test_cannot_restore(self, client, doc, seed, owner, key):
        full = _bearer(seed.api_key(owner, "writer"))
        client.patch(f"/api/v1/documents/{doc}", json={"content": "v2"}, headers=full)

        _denied(client.post(f"/api/v1/documents/{doc}/revisions/1/restore", headers=key), "write")

    def test_cannot_delete(self, client, doc, key):
        _denied(client.delete(f"/api/v1/documents/{doc}", headers=key), "delete")
        assert client.get(f"/api/v1/documents/{doc}", headers=key).status_code == 200

    def test_cannot_comment(self, client, doc, seed, key):
        resp = client.post(f"/api/shares/{doc}/comments", json={"content": "hi"}, headers={**key, **unique_ip()})

        _denied(resp, "comment")
        assert seed.db.table("share_comments").select("id").eq("share_slug", doc).execute().data == []


class TestOtherScopes:
    def test_an_empty_scope_list_keeps_full_access(self, client, seed, owner):
        key = _bearer(seed.api_key(owner, "legacy", scopes=[]))

        created = client.post("/api/v1/documents", json={"content": "x", "filename": "a.md"}, headers=key)
        slug = created.json()["slug"]
        seed.adopt(slug)
        patched = client.patch(f"/api/v1/documents/{slug}", json={"title": "t", "is_private": True}, headers=key)
        commented = client.post(f"/api/shares/{slug}/comments", json={"content": "c"}, headers={**key, **unique_ip()})
        deleted = client.delete(f"/api/v1/documents/{slug}", headers=key)

        assert (created.status_code, patched.status_code, commented.status_code, deleted.status_code) == (
            201, 200, 200, 204,
        )

    def test_a_write_only_key_cannot_read(self, client, doc, seed, owner):
        key = _bearer(seed.api_key(owner, "writer", scopes=["write"]))

        assert client.patch(f"/api/v1/documents/{doc}", json={"content": "v2"}, headers=key).status_code == 200
        _denied(client.get(f"/api/v1/documents/{doc}", headers=key), "read")
        _denied(client.get("/api/v1/documents", headers=key), "read")
        _denied(client.get(f"/api/v1/documents/{doc}/revisions", headers=key), "read")

    def test_changing_privacy_needs_the_share_scope(self, client, doc, seed, owner):
        writer = _bearer(seed.api_key(owner, "writer", scopes=["write"]))
        sharer = _bearer(seed.api_key(owner, "sharer", scopes=["write", "share"]))

        _denied(client.patch(f"/api/v1/documents/{doc}", json={"is_private": True}, headers=writer), "share")
        ok = client.patch(f"/api/v1/documents/{doc}", json={"is_private": True}, headers=sharer)

        assert ok.status_code == 200, ok.text
        assert ok.json()["is_private"] is True

    def test_a_comment_key_can_only_comment(self, client, doc, seed, owner):
        key = _bearer(seed.api_key(owner, "talker", scopes=["comment"]))

        posted = client.post(f"/api/shares/{doc}/comments", json={"content": "hi"}, headers={**key, **unique_ip()})

        assert posted.status_code == 200, posted.text
        _denied(client.post("/api/v1/documents", json={"content": "x"}, headers=key), "write")

    def test_a_delete_key_can_delete(self, client, doc, seed, owner):
        key = _bearer(seed.api_key(owner, "reaper", scopes=["delete"]))

        assert client.delete(f"/api/v1/documents/{doc}", headers=key).status_code == 204

    def test_scopes_apply_to_team_keys_too(self, client, seed, owner):
        share = seed.share(owner, is_private=False)
        seed.team_with_share(owner, share)
        key = _bearer(seed.api_key(owner, "team-reader", team_id=seed.teams[-1], scopes=["read"]))

        _denied(client.post("/api/v1/documents", json={"content": "x"}, headers=key), "write")
        assert client.get("/api/v1/documents", headers=key).status_code == 200


class TestKeyCreation:
    def _create(self, client, **body):
        return client.post("/api/v1/keys", json={"name": "agent", **body})

    def test_a_key_is_created_with_scopes_and_lists_them(self, client, seed, owner):
        act_as(owner)

        created = self._create(client, scopes=["read", "comment"])
        listed = client.get("/api/v1/keys").json()

        assert created.status_code == 201, created.text
        assert created.json()["scopes"] == ["read", "comment"]
        assert [k["scopes"] for k in listed] == [["read", "comment"]]
        stored = seed.db.table("api_keys").select("scopes").eq("id", created.json()["id"]).execute().data[0]
        assert stored["scopes"] == ["read", "comment"]

    def test_the_new_key_is_limited_to_them(self, client, seed, owner):
        act_as(owner)
        raw = self._create(client, scopes=["read"]).json()["key"]
        app.dependency_overrides.clear()

        resp = client.post("/api/v1/documents", json={"content": "x"}, headers=_bearer(raw))

        _denied(resp, "write")

    def test_no_scopes_means_full_access(self, client, owner):
        act_as(owner)

        created = self._create(client)

        assert created.status_code == 201
        assert created.json()["scopes"] == []

    def test_an_unknown_scope_is_a_422(self, client, owner):
        act_as(owner)

        resp = self._create(client, scopes=["read", "admin"])

        assert resp.status_code == 422
        assert client.get("/api/v1/keys").json() == []

    def test_a_repeated_scope_is_stored_once(self, client, owner):
        act_as(owner)

        resp = self._create(client, scopes=["read", "read"])

        assert resp.json()["scopes"] == ["read"]


class TestCliUploadRoute:
    """`/api/cli/upload/text` looks a key up on its own (`X-API-Key`); it must honour scopes too."""

    def test_a_read_only_key_cannot_upload(self, client, seed, owner):
        key = {"X-API-Key": seed.api_key(owner, "reader", scopes=["read"])}

        resp = client.post("/api/cli/upload/text", data={"content": "sneaky"}, headers={**key, **unique_ip()})

        _denied(resp, "write")

    def test_a_write_key_can_upload(self, client, seed, owner):
        key = {"X-API-Key": seed.api_key(owner, "writer", scopes=["write"])}

        resp = client.post("/api/cli/upload/text", data={"content": "fine"}, headers={**key, **unique_ip()})

        assert resp.status_code == 200, resp.text
        seed.adopt(resp.json()["slug"])
