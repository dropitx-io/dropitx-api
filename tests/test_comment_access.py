"""Live-DB tests: who may read and write the comments of a share, and who a comment says wrote it.

Regression tests for G1 (comments ignored private/password shares) and G2 (the
author name was whatever the request body said, even for an authenticated caller).
Share rows, API keys and profiles are real; only the Firebase user is overridden.
"""

from __future__ import annotations

import pytest

from app.dependencies import User, get_optional_user
from app.main import app
from core.security import hash_password
from tests.conftest import act_as, unique_ip

MISSING = {"detail": "Share not found"}


def _comments(slug: str) -> str:
    return f"/api/shares/{slug}/comments"


def _post(client, slug, *, headers=None, **body):
    payload = {"content": "hello", **body}
    return client.post(_comments(slug), json=payload, headers={**unique_ip(), **(headers or {})})


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


def _seed_comment(seed, share, content="seeded secret comment"):
    return seed.db.table("share_comments").insert(
        {"share_slug": share["slug"], "author_name": "Owner", "content": content}
    ).execute().data[0]


@pytest.fixture(autouse=True)
def _anonymous_by_default():
    """No Firebase identity unless a test calls act_as(user)."""
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


class TestPrivateShare:
    def test_anonymous_list_is_the_missing_slug_404(self, client, seed):
        share = seed.share(seed.user(), is_private=True)
        _seed_comment(seed, share)

        resp = client.get(_comments(share["slug"]))

        assert resp.status_code == 404
        assert resp.json() == MISSING
        assert "seeded secret comment" not in resp.text

    def test_anonymous_post_is_404_and_writes_nothing(self, client, seed):
        share = seed.share(seed.user(), is_private=True)

        resp = _post(client, share["slug"])

        assert resp.status_code == 404
        assert resp.json() == MISSING
        rows = seed.db.table("share_comments").select("id").eq("share_slug", share["slug"]).execute().data
        assert rows == []

    def test_other_user_list_and_post_are_404(self, client, seed):
        share = seed.share(seed.user(), is_private=True)
        act_as(seed.user())

        assert client.get(_comments(share["slug"])).status_code == 404
        assert _post(client, share["slug"]).status_code == 404

    def test_other_users_api_key_is_404(self, client, seed):
        share = seed.share(seed.user(), is_private=True)
        key = seed.api_key(seed.user(), "intruder")

        assert client.get(_comments(share["slug"]), headers=_bearer(key)).status_code == 404
        assert _post(client, share["slug"], headers=_bearer(key)).status_code == 404

    def test_team_key_is_404_even_when_the_share_is_in_its_team(self, client, seed):
        owner, member = seed.user(), seed.user()
        share = seed.share(owner, is_private=True)
        seed.team_with_share(member, share)
        key = seed.api_key(member, "team-agent", team_id=seed.teams[-1])

        assert client.get(_comments(share["slug"]), headers=_bearer(key)).status_code == 404
        assert _post(client, share["slug"], headers=_bearer(key)).status_code == 404

    def test_owner_reads_and_posts_with_a_session(self, client, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=True)
        _seed_comment(seed, share)
        act_as(owner)

        listed = client.get(_comments(share["slug"]))
        posted = _post(client, share["slug"])

        assert listed.status_code == 200
        assert [c["content"] for c in listed.json()["comments"]] == ["seeded secret comment"]
        assert posted.status_code == 200

    def test_owner_reads_and_posts_with_an_api_key(self, client, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=True)
        key = seed.api_key(owner, "claude-code")

        assert client.get(_comments(share["slug"]), headers=_bearer(key)).status_code == 200
        assert _post(client, share["slug"], headers=_bearer(key)).status_code == 200


class TestPasswordShare:
    @pytest.fixture
    def share(self, seed):
        share = seed.share(seed.user(), is_private=False, password_hash=hash_password("hunter2"))
        _seed_comment(seed, share)
        return share

    def test_list_without_password_is_401(self, client, share):
        resp = client.get(_comments(share["slug"]), headers=unique_ip())

        assert resp.status_code == 401
        assert resp.json() == {"detail": "Password required"}
        assert "seeded secret comment" not in resp.text

    def test_post_without_password_is_401(self, client, seed, share):
        resp = _post(client, share["slug"])

        assert resp.status_code == 401
        rows = seed.db.table("share_comments").select("id").eq("share_slug", share["slug"]).execute().data
        assert len(rows) == 1

    def test_wrong_password_is_401(self, client, share):
        resp = client.get(_comments(share["slug"]), headers={**unique_ip(), "X-Share-Password": "nope"})

        assert resp.status_code == 401
        assert resp.json() == {"detail": "Incorrect password"}

    def test_wrong_passwords_hit_the_password_rate_limit(self, client, share):
        headers = {**unique_ip(), "X-Share-Password": "nope"}

        codes = [client.get(_comments(share["slug"]), headers=headers).status_code for _ in range(6)]

        assert codes == [401] * 5 + [429]

    def test_right_password_reads_and_posts(self, client, share):
        headers = {**unique_ip(), "X-Share-Password": "hunter2"}

        listed = client.get(_comments(share["slug"]), headers=headers)
        posted = _post(client, share["slug"], headers={"X-Share-Password": "hunter2"})

        assert listed.status_code == 200
        assert [c["content"] for c in listed.json()["comments"]] == ["seeded secret comment"]
        assert posted.status_code == 200

    def test_right_password_is_never_rate_limited(self, client, share):
        headers = {**unique_ip(), "X-Share-Password": "hunter2"}

        codes = {client.get(_comments(share["slug"]), headers=headers).status_code for _ in range(7)}

        assert codes == {200}

    def test_owner_needs_no_password(self, client, seed, share):
        act_as(User(id=share["user_id"]))

        assert client.get(_comments(share["slug"]), headers=unique_ip()).status_code == 200


class TestExpiredShare:
    def test_expired_share_is_404_and_not_deleted(self, client, seed):
        share = seed.share(seed.user(), is_private=False, expires_at="2000-01-01T00:00:00+00:00")

        resp = client.get(_comments(share["slug"]))

        assert resp.status_code == 404
        assert resp.json() == MISSING
        assert seed.db.table("shares").select("id").eq("id", share["id"]).execute().data


class TestAuthorIdentity:
    def test_api_key_comment_is_signed_by_the_key_not_the_body(self, client, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=False)
        key = seed.api_key(owner, "claude-code")

        resp = _post(client, share["slug"], headers=_bearer(key), author_name="Phuong (spoofed)")

        assert resp.status_code == 200
        body = resp.json()
        assert (body["author_name"], body["user_id"], body["verified"]) == ("claude-code", owner.id, True)
        row = seed.db.table("share_comments").select("*").eq("id", body["id"]).execute().data[0]
        assert (row["author_name"], row["user_id"]) == ("claude-code", owner.id)

    def test_key_of_another_user_on_a_public_share_is_signed_by_that_key(self, client, seed):
        share = seed.share(seed.user(), is_private=False)
        other = seed.user()
        key = seed.api_key(other, "codex")

        body = _post(client, share["slug"], headers=_bearer(key), author_name="Owner").json()

        assert (body["author_name"], body["user_id"], body["verified"]) == ("codex", other.id, True)

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_unknown_api_key_is_401_not_anonymous(self, client, seed, method):
        share = seed.share(seed.user(), is_private=False)
        headers = {**unique_ip(), **_bearer("shk_" + "0" * 48)}

        if method == "get":
            resp = client.get(_comments(share["slug"]), headers=headers)
        else:
            resp = client.post(_comments(share["slug"]), json={"content": "x"}, headers=headers)

        assert resp.status_code == 401
        rows = seed.db.table("share_comments").select("id").eq("share_slug", share["slug"]).execute().data
        assert rows == []

    def test_revoked_api_key_is_401(self, client, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=False)
        key = seed.api_key(owner, "old")
        seed.db.table("api_keys").update({"revoked_at": "now()"}).eq("user_id", owner.id).execute()

        assert _post(client, share["slug"], headers=_bearer(key)).status_code == 401

    def test_session_user_comment_uses_the_profile_display_name(self, client, seed):
        user = seed.user()
        seed.db.table("user_profiles").insert(
            {"user_id": user.id, "username": f"u{user.id[-10:]}", "display_name": "Phuong D."}
        ).execute()
        share = seed.share(seed.user(), is_private=False)
        act_as(user)

        body = _post(client, share["slug"], author_name="Someone else").json()

        assert (body["author_name"], body["user_id"], body["verified"]) == ("Phuong D.", user.id, True)

    def test_session_user_without_profile_is_user(self, client, seed):
        user = seed.user()
        share = seed.share(seed.user(), is_private=False)
        act_as(user)

        body = _post(client, share["slug"], author_name="Someone else").json()

        assert (body["author_name"], body["verified"]) == ("User", True)

    def test_anonymous_comment_keeps_its_name_and_is_unverified(self, client, seed):
        share = seed.share(seed.user(), is_private=False)

        resp = _post(client, share["slug"], author_name="Guest")

        assert resp.status_code == 200
        body = resp.json()
        assert (body["author_name"], body["user_id"], body["verified"]) == ("Guest", None, False)

    def test_listed_comments_carry_verified(self, client, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=False)
        key = seed.api_key(owner, "claude-code")
        _post(client, share["slug"], headers=_bearer(key))
        _post(client, share["slug"], author_name="Guest")

        listed = client.get(_comments(share["slug"])).json()["comments"]

        assert sorted((c["author_name"], c["verified"]) for c in listed) == [
            ("Guest", False), ("claude-code", True)
        ]


class TestParentId:
    def test_parent_from_another_share_is_400(self, client, seed):
        owner = seed.user()
        here = seed.share(owner, is_private=False)
        elsewhere = seed.share(owner, is_private=False)
        foreign = _seed_comment(seed, elsewhere)

        resp = _post(client, here["slug"], parent_id=foreign["id"])

        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid parent_id"}

    def test_parent_from_the_same_share_is_accepted(self, client, seed):
        share = seed.share(seed.user(), is_private=False)
        parent = _seed_comment(seed, share)

        resp = _post(client, share["slug"], parent_id=parent["id"])

        assert resp.status_code == 200
        assert resp.json()["parent_id"] == parent["id"]
