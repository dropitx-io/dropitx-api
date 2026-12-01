"""Live-DB tests: who wrote a revision, and who wrote a comment (G7).

A document remembers the key (and its owner) behind its current content; each snapshot
keeps the author of the revision it holds; a comment posted with a key says so. The key
name is copied as text so history survives the key being deleted.
"""

from __future__ import annotations

import pytest

from app.dependencies import User, get_optional_user
from app.main import app
from core.security import hash_api_key
from tests.conftest import act_as, unique_ip


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


class Agents:
    """Named keys of one owner and the requests they make."""

    def __init__(self, client, seed, owner: User):
        self.client, self.seed, self.owner = client, seed, owner
        self.raw: dict[str, str] = {}

    def key(self, name: str) -> dict:
        if name not in self.raw:
            self.raw[name] = self.seed.api_key(self.owner, name)
        return _bearer(self.raw[name])

    def key_id(self, name: str) -> str:
        self.key(name)
        row = self.seed.db.table("api_keys").select("id").eq("key_hash", hash_api_key(self.raw[name])).execute()
        return row.data[0]["id"]

    def create(self, name: str, content="rev 1", **body) -> str:
        resp = self.client.post(
            "/api/v1/documents", json={"content": content, "filename": "p.md", **body}, headers=self.key(name),
        )
        assert resp.status_code == 201, resp.text
        self.seed.adopt(resp.json()["slug"])
        return resp.json()["slug"]

    def patch(self, name: str, slug: str, **body):
        return self.client.patch(f"/api/v1/documents/{slug}", json=body, headers=self.key(name))

    def get(self, name: str, slug: str) -> dict:
        return self.client.get(f"/api/v1/documents/{slug}", headers=self.key(name)).json()

    def revisions(self, name: str, slug: str) -> dict[int, dict]:
        resp = self.client.get(f"/api/v1/documents/{slug}/revisions", headers=self.key(name))
        return {r["revision"]: r for r in resp.json()["revisions"]}


@pytest.fixture
def agents(client, seed):
    return Agents(client, seed, seed.user())


@pytest.fixture(autouse=True)
def _anonymous_web_session():
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


class TestDocumentAuthorship:
    def test_a_created_document_names_its_key(self, agents):
        slug = agents.create("codex")

        assert agents.get("codex", slug)["updated_by"] == {
            "user_id": agents.owner.id, "key_id": agents.key_id("codex"), "key_name": "codex",
        }

    def test_the_last_writer_is_named(self, agents):
        slug = agents.create("creator")
        agents.patch("codex", slug, content="rev 2")
        agents.patch("claude", slug, content="rev 3")

        doc = agents.get("claude", slug)

        assert doc["updated_by"]["key_name"] == "claude"
        assert doc["updated_by"]["key_id"] == agents.key_id("claude")
        assert doc["revision"] == 3

    def test_a_patch_response_names_the_writer(self, agents):
        slug = agents.create("creator")

        resp = agents.patch("codex", slug, content="rev 2")

        assert resp.json()["updated_by"]["key_name"] == "codex"

    def test_each_snapshot_keeps_the_author_of_the_revision_it_holds(self, agents):
        slug = agents.create("creator", content="rev 1")
        agents.patch("codex", slug, content="rev 2")
        agents.patch("claude", slug, content="rev 3")

        snapshots = agents.revisions("claude", slug)

        assert snapshots[1]["content"] == "rev 1"
        assert snapshots[1]["author"]["key_name"] == "creator"
        assert snapshots[2]["content"] == "rev 2"
        assert snapshots[2]["author"] == {
            "user_id": agents.owner.id, "key_id": agents.key_id("codex"), "key_name": "codex",
        }

    def test_a_single_revision_has_its_author_too(self, client, agents):
        slug = agents.create("creator")
        agents.patch("codex", slug, content="rev 2")
        agents.patch("claude", slug, content="rev 3")

        resp = client.get(f"/api/v1/documents/{slug}/revisions/2", headers=agents.key("claude"))

        assert resp.json()["author"]["key_name"] == "codex"

    def test_restore_names_the_restoring_key_and_keeps_the_replaced_author(self, client, agents):
        slug = agents.create("creator", content="rev 1")
        agents.patch("codex", slug, content="rev 2")

        resp = client.post(f"/api/v1/documents/{slug}/revisions/1/restore", headers=agents.key("claude"))

        assert resp.status_code == 200, resp.text
        assert agents.get("claude", slug)["updated_by"]["key_name"] == "claude"
        assert agents.revisions("claude", slug)[2]["author"]["key_name"] == "codex"

    def test_the_key_name_survives_the_key(self, seed, agents):
        slug = agents.create("codex", content="rev 1")
        agents.patch("claude", slug, content="rev 2")
        seed.db.table("api_keys").delete().eq("id", agents.key_id("codex")).execute()

        doc = agents.get("claude", slug)
        snapshot = agents.revisions("claude", slug)[1]

        assert snapshot["author"]["key_id"] is None
        assert snapshot["author"]["key_name"] == "codex"
        assert doc["updated_by"]["key_name"] == "claude"

    def test_content_without_a_recorded_author_has_null_fields(self, client, seed, agents):
        share = seed.share(agents.owner, is_private=False)

        doc = agents.get("codex", share["slug"])

        assert doc["updated_by"] == {"user_id": None, "key_id": None, "key_name": None}


class TestCommentAuthorship:
    def _comment(self, client, slug, headers=None, **body):
        return client.post(
            f"/api/shares/{slug}/comments", json={"content": "hello", **body}, headers={**unique_ip(), **(headers or {})},
        )

    def test_a_key_comment_is_typed_api_key_and_stores_the_key(self, client, seed, agents):
        slug = agents.create("codex", is_private=False)

        resp = self._comment(client, slug, agents.key("codex"))

        assert resp.status_code == 200, resp.text
        assert resp.json()["author_type"] == "api_key"
        stored = seed.db.table("share_comments").select("api_key_id").eq("id", resp.json()["id"]).execute().data[0]
        assert stored["api_key_id"] == agents.key_id("codex")

    def test_the_list_says_who_wrote_each_comment(self, client, seed, agents):
        slug = agents.create("codex", is_private=False)
        self._comment(client, slug, agents.key("codex"), content="from a key")
        self._comment(client, slug, content="from nobody")
        act_as(agents.owner)
        self._comment(client, slug, content="from a session")
        app.dependency_overrides[get_optional_user] = lambda: None

        listed = client.get(f"/api/shares/{slug}/comments", headers=unique_ip()).json()["comments"]

        assert {c["content"]: c["author_type"] for c in listed} == {
            "from a key": "api_key", "from nobody": "anonymous", "from a session": "user",
        }

    def test_the_key_name_is_what_the_comment_says(self, client, agents):
        slug = agents.create("codex", is_private=False)

        resp = self._comment(client, slug, agents.key("codex"), author_name="Phuong (spoofed)")

        assert resp.json()["author_name"] == "codex"
