"""Live-DB tests: "what is new since I last looked" (G8).

An agent used to learn about new comments or revisions only by re-reading everything.
`?since=<ISO 8601>` on the comment list and the revision list returns only what is newer,
and the single-document GET carries `comment_count` and `last_comment_at`, so one call
tells an agent whether anything changed. Rows, keys and storage objects are real.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.dependencies import get_optional_user
from app.main import app
from tests.conftest import unique_ip

T0 = datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def at(hours: int) -> str:
    return (T0 + timedelta(hours=hours)).isoformat()


@pytest.fixture(autouse=True)
def _anonymous_web_session():
    app.dependency_overrides[get_optional_user] = lambda: None
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def agent(seed):
    owner = seed.user()
    raw = seed.api_key(owner, "codex")
    return {"owner": owner, "headers": {"Authorization": f"Bearer {raw}"}}


def _document(client, seed, agent) -> str:
    resp = client.post(
        "/api/v1/documents", json={"content": "first text", "filename": "page.md"}, headers=agent["headers"],
    )
    assert resp.status_code == 201, resp.text
    seed.adopt(resp.json()["slug"])
    return resp.json()["slug"]


def _comment_at(seed, slug: str, hours: int, content: str) -> None:
    seed.db.table("share_comments").insert(
        {"share_slug": slug, "author_name": "Reviewer", "content": content, "created_at": at(hours)}
    ).execute()


def _snapshot_at(seed, slug: str, revision: int, hours: int) -> None:
    share = seed.db.table("shares").select("id").eq("slug", slug).execute().data[0]
    seed.db.table("share_revisions").insert(
        {"share_id": share["id"], "revision": revision, "content": f"text {revision}", "created_at": at(hours)}
    ).execute()


def _comments(client, slug: str, **params):
    return client.get(f"/api/shares/{slug}/comments", params=params, headers=unique_ip())


@pytest.fixture
def three_comments(client, seed, agent):
    slug = _document(client, seed, agent)
    _comment_at(seed, slug, 1, "one")
    _comment_at(seed, slug, 2, "two")
    _comment_at(seed, slug, 3, "three")
    return slug


class TestCommentsSince:
    def test_since_returns_only_newer_comments_oldest_first(self, client, three_comments):
        resp = _comments(client, three_comments, since=at(1))

        assert resp.status_code == 200, resp.text
        assert [c["content"] for c in resp.json()["comments"]] == ["two", "three"]
        assert resp.json()["total"] == 2

    def test_a_comment_exactly_at_since_is_not_new(self, client, three_comments):
        resp = _comments(client, three_comments, since=at(3))

        assert resp.status_code == 200
        assert resp.json()["comments"] == []
        assert resp.json()["total"] == 0

    def test_since_before_everything_lists_all_oldest_first(self, client, three_comments):
        resp = _comments(client, three_comments, since=at(0))

        assert [c["content"] for c in resp.json()["comments"]] == ["one", "two", "three"]

    def test_without_since_the_order_stays_newest_first(self, client, three_comments):
        resp = _comments(client, three_comments)

        assert [c["content"] for c in resp.json()["comments"]] == ["three", "two", "one"]

    def test_any_spelling_of_the_same_instant_filters_the_same(self, client, three_comments):
        z_suffix = _comments(client, three_comments, since="2030-01-01T01:00:00Z")
        offset = _comments(client, three_comments, since="2030-01-01T08:00:00+07:00")
        naive_is_utc = _comments(client, three_comments, since="2030-01-01T01:00:00")

        for resp in (z_suffix, offset, naive_is_utc):
            assert resp.status_code == 200, resp.text
            assert [c["content"] for c in resp.json()["comments"]] == ["two", "three"]

    def test_paging_walks_the_new_comments_oldest_first(self, client, three_comments):
        first = _comments(client, three_comments, since=at(0), per_page=2, page=1)
        second = _comments(client, three_comments, since=at(0), per_page=2, page=2)

        assert [c["content"] for c in first.json()["comments"]] == ["one", "two"]
        assert [c["content"] for c in second.json()["comments"]] == ["three"]
        assert first.json()["total"] == 3

    @pytest.mark.parametrize("bad", ["yesterday", "2030-13-45", "", "12345"])
    def test_a_bad_timestamp_is_a_422(self, client, three_comments, bad):
        resp = _comments(client, three_comments, since=bad)

        assert resp.status_code == 422, resp.text

    def test_since_does_not_open_a_private_share(self, client, seed, agent):
        slug = _document(client, seed, agent)
        seed.db.table("shares").update({"is_private": True}).eq("slug", slug).execute()
        _comment_at(seed, slug, 1, "secret")

        resp = _comments(client, slug, since=at(0))

        assert resp.status_code in (401, 403, 404)
        assert "secret" not in resp.text


class TestRevisionsSince:
    def _revisions(self, client, agent, slug, **params):
        return client.get(f"/api/v1/documents/{slug}/revisions", params=params, headers=agent["headers"])

    @pytest.fixture
    def three_snapshots(self, client, seed, agent):
        slug = _document(client, seed, agent)
        # The document created its own history only on edit, so these are the only snapshots.
        _snapshot_at(seed, slug, 1, 1)
        _snapshot_at(seed, slug, 2, 2)
        _snapshot_at(seed, slug, 3, 3)
        return slug

    def test_since_returns_only_newer_snapshots(self, client, agent, three_snapshots):
        resp = self._revisions(client, agent, three_snapshots, since=at(1))

        assert resp.status_code == 200, resp.text
        assert sorted(r["revision"] for r in resp.json()["revisions"]) == [2, 3]
        assert resp.json()["total"] == 2

    def test_a_snapshot_exactly_at_since_is_not_new(self, client, agent, three_snapshots):
        resp = self._revisions(client, agent, three_snapshots, since=at(3))

        assert resp.json()["revisions"] == []
        assert resp.json()["total"] == 0

    def test_without_since_every_snapshot_is_listed_newest_first(self, client, agent, three_snapshots):
        resp = self._revisions(client, agent, three_snapshots)

        assert [r["revision"] for r in resp.json()["revisions"]] == [3, 2, 1]

    def test_an_offset_spelling_filters_the_same(self, client, agent, three_snapshots):
        resp = self._revisions(client, agent, three_snapshots, since="2030-01-01T08:00:00+07:00")

        assert sorted(r["revision"] for r in resp.json()["revisions"]) == [2, 3]

    @pytest.mark.parametrize("bad", ["yesterday", "2030-13-45", ""])
    def test_a_bad_timestamp_is_a_422(self, client, agent, three_snapshots, bad):
        resp = self._revisions(client, agent, three_snapshots, since=bad)

        assert resp.status_code == 422, resp.text


class TestActivityFields:
    def _get(self, client, agent, slug):
        return client.get(f"/api/v1/documents/{slug}", headers=agent["headers"])

    def test_a_document_without_comments_says_so(self, client, seed, agent):
        slug = _document(client, seed, agent)

        body = self._get(client, agent, slug).json()

        assert body["comment_count"] == 0
        assert body["last_comment_at"] is None

    def test_the_count_and_the_newest_comment_time_are_reported(self, client, seed, agent):
        slug = _document(client, seed, agent)
        _comment_at(seed, slug, 2, "two")
        _comment_at(seed, slug, 1, "one")
        _comment_at(seed, slug, 3, "three")

        body = self._get(client, agent, slug).json()

        assert body["comment_count"] == 3
        assert datetime.fromisoformat(body["last_comment_at"]) == T0 + timedelta(hours=3)

    def test_replies_count_as_comments(self, client, seed, agent):
        slug = _document(client, seed, agent)
        _comment_at(seed, slug, 1, "root")
        root = seed.db.table("share_comments").select("id").eq("share_slug", slug).execute().data[0]["id"]
        seed.db.table("share_comments").insert(
            {"share_slug": slug, "author_name": "R", "content": "reply", "parent_id": root, "created_at": at(2)}
        ).execute()

        body = self._get(client, agent, slug).json()

        assert body["comment_count"] == 2

    def test_a_new_comment_through_the_api_moves_the_fields(self, client, seed, agent):
        slug = _document(client, seed, agent)
        before = self._get(client, agent, slug).json()

        posted = client.post(
            f"/api/shares/{slug}/comments", json={"content": "ping"},
            headers={**unique_ip(), **agent["headers"]},
        )
        after = self._get(client, agent, slug).json()

        assert posted.status_code == 200, posted.text
        assert (before["comment_count"], after["comment_count"]) == (0, 1)
        assert after["last_comment_at"] is not None
