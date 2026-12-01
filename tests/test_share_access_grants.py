"""Live-DB tests: sharing a private page with another account (G6).

The owner grants `viewer`, `commenter` or `editor` to a user named by public username.
The grantee, through a personal API key or a web session, gets exactly that and nothing
more; revoking puts the page back behind the owner's door. Rows, keys and storage are real.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
import pytest

from app.dependencies import get_optional_user
from app.main import app
from tests.conftest import act_as, unique_ip

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "06_share_access.sql"


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


class World:
    """An owner with a private page (two revisions, one comment), a grantee and a stranger."""

    def __init__(self, client, seed):
        self.client, self.seed = client, seed
        self.owner, self.guest, self.stranger = seed.user(), seed.user(), seed.user()
        self.guest_name = seed.username(self.guest)
        self.stranger_name = seed.username(self.stranger)
        self.owner_key = _bearer(seed.api_key(self.owner, "owner-agent"))
        self.guest_key = _bearer(seed.api_key(self.guest, "guest-agent"))
        self.stranger_key = _bearer(seed.api_key(self.stranger, "stranger-agent"))
        created = client.post(
            "/api/v1/documents",
            json={"content": "# private v1", "filename": "p.md", "is_private": True},
            headers=self.owner_key,
        )
        assert created.status_code == 201, created.text
        self.slug = created.json()["slug"]
        seed.adopt(self.slug)
        client.patch(f"/api/v1/documents/{self.slug}", json={"content": "# private v2"}, headers=self.owner_key)
        client.post(
            f"/api/shares/{self.slug}/comments", json={"content": "owner note"}, headers={**self.owner_key, **unique_ip()},
        )

    def grant(self, role: str, username: str | None = None, headers: dict | None = None):
        return self.client.put(
            f"/api/v1/documents/{self.slug}/access",
            json={"username": username or self.guest_name, "role": role},
            headers=headers or self.owner_key,
        )

    def revoke(self):
        return self.client.delete(
            f"/api/v1/documents/{self.slug}/access/{self.guest.id}", headers=self.owner_key,
        )

    def get(self, headers):
        return self.client.get(f"/api/v1/documents/{self.slug}", headers=headers)

    def patch(self, headers, **body):
        return self.client.patch(f"/api/v1/documents/{self.slug}", json=body, headers=headers)

    def comments(self, headers):
        return self.client.get(f"/api/shares/{self.slug}/comments", headers={**headers, **unique_ip()})

    def comment(self, headers, text="from the guest"):
        return self.client.post(
            f"/api/shares/{self.slug}/comments", json={"content": text}, headers={**headers, **unique_ip()},
        )


@pytest.fixture(autouse=True)
def _anonymous_web_session():
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def w(client, seed):
    return World(client, seed)


class TestNoGrant:
    def test_a_stranger_gets_nothing(self, w):
        assert w.get(w.guest_key).status_code == 403
        assert w.comments(w.guest_key).status_code == 404

    def test_the_public_routes_say_404_to_a_web_session_without_a_grant(self, client, w):
        act_as(w.guest)

        assert client.get(f"/api/shares/{w.slug}/content", headers=unique_ip()).status_code == 404
        assert client.get(f"/api/shares/{w.slug}", headers=unique_ip()).status_code == 404


class TestViewer:
    @pytest.fixture(autouse=True)
    def _granted(self, w):
        assert w.grant("viewer").status_code == 200

    def test_reads_content_revisions_and_comments(self, client, w):
        doc = w.get(w.guest_key)
        revisions = client.get(f"/api/v1/documents/{w.slug}/revisions", headers=w.guest_key)
        comments = w.comments(w.guest_key)

        assert doc.status_code == 200, doc.text
        assert doc.json()["content"] == "# private v2"
        assert revisions.status_code == 200
        assert [r["revision"] for r in revisions.json()["revisions"]] == [1]
        assert comments.status_code == 200
        assert [c["content"] for c in comments.json()["comments"]] == ["owner note"]

    def test_cannot_comment_or_patch(self, w):
        denied_comment = w.comment(w.guest_key)
        denied_patch = w.patch(w.guest_key, content="# hijacked")

        assert denied_comment.status_code == 403
        assert denied_patch.status_code == 403
        assert w.get(w.owner_key).json()["content"] == "# private v2"

    def test_cannot_restore_delete_or_grant(self, client, w):
        assert client.post(f"/api/v1/documents/{w.slug}/revisions/1/restore", headers=w.guest_key).status_code == 403
        assert client.delete(f"/api/v1/documents/{w.slug}", headers=w.guest_key).status_code == 403
        assert w.grant("editor", username=w.stranger_name, headers=w.guest_key).status_code == 404

    def test_a_web_session_reads_the_public_routes(self, client, w):
        act_as(w.guest)

        content = client.get(f"/api/shares/{w.slug}/content", headers=unique_ip())
        meta = client.get(f"/api/shares/{w.slug}", headers=unique_ip())

        assert content.status_code == 200, content.text
        assert content.json()["content"] == "# private v2"
        assert meta.status_code == 200
        assert meta.json()["is_owner"] is False

    def test_a_web_session_cannot_comment(self, client, w):
        act_as(w.guest)

        resp = client.post(f"/api/shares/{w.slug}/comments", json={"content": "hi"}, headers=unique_ip())

        assert resp.status_code == 403

    def test_the_stranger_still_gets_nothing(self, w):
        assert w.get(w.stranger_key).status_code == 403


class TestCommenter:
    def test_posts_comments_but_cannot_patch(self, w):
        w.grant("commenter")

        posted = w.comment(w.guest_key)

        assert posted.status_code == 200, posted.text
        assert posted.json()["author_name"] == "guest-agent"
        assert w.patch(w.guest_key, content="# nope").status_code == 403
        listed = w.comments(w.owner_key).json()["comments"]
        assert sorted(c["content"] for c in listed) == ["from the guest", "owner note"]

    def test_a_web_session_comments_under_its_profile_name(self, client, w):
        w.grant("commenter")
        act_as(w.guest)

        resp = client.post(f"/api/shares/{w.slug}/comments", json={"content": "web hi"}, headers=unique_ip())

        assert resp.status_code == 200, resp.text
        assert resp.json()["verified"] is True


class TestEditor:
    @pytest.fixture(autouse=True)
    def _granted(self, w):
        assert w.grant("editor").status_code == 200

    def test_patches_and_restores_and_is_named_as_the_writer(self, client, w):
        patched = w.patch(w.guest_key, content="# edited by guest", expected_revision=2)

        assert patched.status_code == 200, patched.text
        assert patched.json()["updated_by"]["key_name"] == "guest-agent"
        restored = client.post(f"/api/v1/documents/{w.slug}/revisions/1/restore", headers=w.guest_key)
        assert restored.status_code == 200, restored.text
        assert w.get(w.owner_key).json()["content"] == "# private v1"

    def test_cannot_delete_change_privacy_or_grant(self, client, w):
        assert client.delete(f"/api/v1/documents/{w.slug}", headers=w.guest_key).status_code == 403
        assert w.patch(w.guest_key, is_private=False).status_code == 403
        assert w.grant("editor", username=w.stranger_name, headers=w.guest_key).status_code == 404
        assert w.get(w.owner_key).json()["is_private"] is True
        assert client.delete(f"/api/v1/documents/{w.slug}", headers=w.owner_key).status_code == 204

    def test_can_also_comment(self, w):
        assert w.comment(w.guest_key).status_code == 200


class TestRevoke:
    def test_revoking_closes_every_door_again(self, client, w):
        w.grant("editor")
        assert w.get(w.guest_key).status_code == 200

        gone = w.revoke()

        assert gone.status_code == 204
        assert w.get(w.guest_key).status_code == 403
        assert w.comments(w.guest_key).status_code == 404
        act_as(w.guest)
        assert client.get(f"/api/shares/{w.slug}/content", headers=unique_ip()).status_code == 404

    def test_revoking_a_grant_that_does_not_exist_is_404(self, w):
        assert w.revoke().status_code == 404

    def test_a_changed_role_takes_effect_at_once(self, w):
        w.grant("editor")
        assert w.patch(w.guest_key, title="t").status_code == 200

        w.grant("viewer")

        assert w.patch(w.guest_key, title="again").status_code == 403
        assert w.get(w.guest_key).status_code == 200


class TestAccessRoutes:
    def test_the_owner_lists_grants_with_usernames(self, client, w):
        w.grant("commenter")

        listed = client.get(f"/api/v1/documents/{w.slug}/access", headers=w.owner_key)

        assert listed.status_code == 200, listed.text
        assert [(g["user_id"], g["username"], g["role"]) for g in listed.json()] == [
            (w.guest.id, w.guest_name, "commenter"),
        ]

    def test_granting_twice_updates_the_role(self, client, w):
        w.grant("viewer")
        w.grant("editor")

        listed = client.get(f"/api/v1/documents/{w.slug}/access", headers=w.owner_key).json()

        assert [g["role"] for g in listed] == ["editor"]

    @pytest.mark.parametrize("who", ["guest_key", "stranger_key"])
    def test_a_non_owner_gets_404_on_every_access_route(self, client, w, who):
        w.grant("editor")
        headers = getattr(w, who)

        assert client.get(f"/api/v1/documents/{w.slug}/access", headers=headers).status_code == 404
        assert w.grant("viewer", username=w.guest_name, headers=headers).status_code == 404
        assert client.delete(f"/api/v1/documents/{w.slug}/access/{w.guest.id}", headers=headers).status_code == 404

    def test_an_unknown_username_is_404(self, w):
        resp = w.grant("viewer", username="nobody-by-that-name")

        assert resp.status_code == 404

    def test_a_bad_role_is_422(self, w):
        assert w.grant("admin").status_code == 422

    def test_the_owner_cannot_grant_themselves(self, w):
        owner_name = w.seed.username(w.owner)

        assert w.grant("viewer", username=owner_name).status_code == 400

    def test_a_key_without_the_share_scope_is_refused(self, client, w):
        narrow = _bearer(w.seed.api_key(w.owner, "narrow", scopes=["read", "write"]))

        resp = client.get(f"/api/v1/documents/{w.slug}/access", headers=narrow)

        assert resp.status_code == 403
        assert resp.json()["detail"] == {"code": "insufficient_scope", "required": "share"}

    def test_a_missing_document_is_404(self, client, w):
        resp = client.get("/api/v1/documents/no-such-page/access", headers=w.owner_key)

        assert resp.status_code == 404


class TestPasswordBypass:
    def test_a_grantee_reads_a_password_page_without_the_password(self, client, w):
        from core.security import hash_password

        w.seed.db.table("shares").update({"password_hash": hash_password("s3cret")}).eq("slug", w.slug).execute()
        w.grant("viewer")

        act_as(w.guest)
        content = client.get(f"/api/shares/{w.slug}/content", headers=unique_ip())
        act_as(w.stranger)
        stranger = client.get(f"/api/shares/{w.slug}/content", headers=unique_ip())
        app.dependency_overrides[get_optional_user] = lambda: None
        comments = w.comments(w.guest_key)

        assert content.status_code == 200
        assert content.json()["content"] == "# private v2"
        assert content.json()["password_protected"] is True
        assert stranger.status_code == 404
        assert comments.status_code == 200


class TestScopeShared:
    def test_lists_exactly_the_granted_documents(self, client, w):
        other = client.post(
            "/api/v1/documents", json={"content": "not shared", "filename": "o.md", "is_private": True},
            headers=w.owner_key,
        )
        w.seed.adopt(other.json()["slug"])
        own = client.post(
            "/api/v1/documents", json={"content": "guest's own", "filename": "g.md"}, headers=w.guest_key,
        )
        w.seed.adopt(own.json()["slug"])
        w.grant("viewer")

        shared = client.get("/api/v1/documents?scope=shared", headers=w.guest_key)
        owned = client.get("/api/v1/documents", headers=w.guest_key)

        assert shared.status_code == 200, shared.text
        assert [d["slug"] for d in shared.json()] == [w.slug]
        assert [d["slug"] for d in owned.json()] == [own.json()["slug"]]

    def test_is_empty_after_a_revoke_and_for_a_stranger(self, client, w):
        w.grant("viewer")
        w.revoke()

        assert client.get("/api/v1/documents?scope=shared", headers=w.guest_key).json() == []
        assert client.get("/api/v1/documents?scope=shared", headers=w.stranger_key).json() == []

    def test_an_unknown_scope_is_422(self, client, w):
        assert client.get("/api/v1/documents?scope=everything", headers=w.owner_key).status_code == 422


class TestTeamKeysAreUnchanged:
    def test_a_team_key_of_a_grantee_gets_nothing_from_the_grant(self, client, w):
        w.grant("editor")
        team_share = w.seed.share(w.guest, is_private=False)
        team = w.seed.team_with_share(w.guest, team_share)
        team_id = w.seed.teams[-1]
        team_key = _bearer(w.seed.api_key(w.guest, "team-agent", team_id=team_id))

        resp = client.get(f"/api/v1/documents/{w.slug}", headers=team_key)

        assert resp.status_code == 403, resp.text
        assert team


class TestSchemaFile:
    def _run(self):
        async def run():
            conn = await asyncpg.connect(os.environ["DATABASE_URL"])
            try:
                await conn.execute(SCHEMA_FILE.read_text())
            finally:
                await conn.close()

        asyncio.run(run())

    def test_the_file_runs_again_without_changing_anything(self, w):
        w.grant("editor")

        self._run()
        self._run()

        listed = w.client.get(f"/api/v1/documents/{w.slug}/access", headers=w.owner_key).json()
        assert [g["role"] for g in listed] == ["editor"]
