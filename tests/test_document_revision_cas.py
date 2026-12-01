"""Live-DB tests: optimistic concurrency for /api/v1/documents (G5).

Two agents editing one page used to overwrite each other silently. Each document now
carries a `revision` (the number of its current content); a PATCH or restore may state the
revision it read (`expected_revision` body field or `If-Match: "r<n>"`) and gets 409 when
the page has moved on. Snapshot numbers are the revisions they replaced.
Share rows, API keys and storage objects are real; no dependency is overridden.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
import pytest

from app.v1 import documents as documents_module
from tests.conftest import unique_ip

SCHEMA_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "04_document_revision.sql"


@pytest.fixture
def agent(seed):
    """A real personal API key and its owner."""
    owner = seed.user()
    raw = seed.api_key(owner, "codex")
    return {"owner": owner, "headers": {"Authorization": f"Bearer {raw}"}}


def _create(client, seed, agent, content="v1 text", **body) -> str:
    resp = client.post(
        "/api/v1/documents", json={"content": content, "filename": "page.md", **body}, headers=agent["headers"],
    )
    assert resp.status_code == 201, resp.text
    seed.adopt(resp.json()["slug"])
    return resp.json()["slug"]


def _get(client, agent, slug):
    return client.get(f"/api/v1/documents/{slug}", headers=agent["headers"])


def _patch(client, agent, slug, headers=None, **body):
    return client.patch(
        f"/api/v1/documents/{slug}", json=body, headers={**agent["headers"], **(headers or {})},
    )


def _snapshots(seed, slug) -> dict[int, str]:
    share = seed.db.table("shares").select("id").eq("slug", slug).execute().data[0]
    rows = seed.db.table("share_revisions").select("revision, content").eq("share_id", share["id"]).execute().data
    return {r["revision"]: r["content"] for r in rows}


class TestRevisionNumber:
    def test_a_new_document_is_revision_one(self, client, seed, agent):
        resp = client.post(
            "/api/v1/documents", json={"content": "hello", "filename": "a.md"}, headers=agent["headers"],
        )
        seed.adopt(resp.json()["slug"])

        assert resp.status_code == 201, resp.text
        assert resp.json()["revision"] == 1

    def test_get_reports_the_revision_and_an_etag(self, client, seed, agent):
        slug = _create(client, seed, agent)

        resp = _get(client, agent, slug)

        assert resp.json()["revision"] == 1
        assert resp.headers["etag"] == '"r1"'

    def test_each_patch_without_a_precondition_moves_one_revision_on(self, client, seed, agent):
        slug = _create(client, seed, agent)

        first = _patch(client, agent, slug, content="v2 text")
        second = _patch(client, agent, slug, content="v3 text")

        assert (first.status_code, first.json()["revision"]) == (200, 2)
        assert (second.status_code, second.json()["revision"]) == (200, 3)
        assert second.headers["etag"] == '"r3"'
        assert _get(client, agent, slug).json()["revision"] == 3


class TestExpectedRevision:
    def test_a_stale_expected_revision_is_a_409_and_writes_nothing(self, client, seed, agent):
        slug = _create(client, seed, agent)
        _patch(client, agent, slug, content="v2 text")

        resp = _patch(client, agent, slug, content="stale overwrite", expected_revision=1)

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {"code": "revision_conflict", "current_revision": 2}
        current = _get(client, agent, slug).json()
        assert (current["content"], current["revision"]) == ("v2 text", 2)
        assert _snapshots(seed, slug) == {1: "v1 text"}

    def test_the_current_expected_revision_writes(self, client, seed, agent):
        slug = _create(client, seed, agent)

        resp = _patch(client, agent, slug, content="v2 text", expected_revision=1)

        assert (resp.status_code, resp.json()["revision"]) == (200, 2)

    def test_if_match_header_is_the_same_precondition(self, client, seed, agent):
        slug = _create(client, seed, agent)
        _patch(client, agent, slug, content="v2 text")

        stale = _patch(client, agent, slug, headers={"If-Match": '"r1"'}, content="stale overwrite")
        fresh = _patch(client, agent, slug, headers={"If-Match": '"r2"'}, content="v3 text")

        assert stale.status_code == 409
        assert stale.json()["detail"]["current_revision"] == 2
        assert (fresh.status_code, fresh.json()["revision"]) == (200, 3)

    def test_the_body_wins_over_the_header(self, client, seed, agent):
        slug = _create(client, seed, agent)

        resp = _patch(client, agent, slug, headers={"If-Match": '"r9"'}, content="v2 text", expected_revision=1)

        assert resp.status_code == 200, resp.text

    def test_a_malformed_if_match_is_a_400(self, client, seed, agent):
        slug = _create(client, seed, agent)

        resp = _patch(client, agent, slug, headers={"If-Match": "banana"}, content="v2 text")

        assert resp.status_code == 400
        assert _get(client, agent, slug).json()["revision"] == 1

    def test_two_writers_never_lose_an_update(self, client, seed, agent):
        """Both read revision 1; the second to write is told to merge instead of overwriting."""
        slug = _create(client, seed, agent, content="shared start")

        writer_a = _patch(client, agent, slug, content="A's edit", expected_revision=1)
        writer_b = _patch(client, agent, slug, content="B's edit", expected_revision=1)

        assert writer_a.status_code == 200
        assert writer_b.status_code == 409
        assert _get(client, agent, slug).json()["content"] == "A's edit"

    def test_metadata_only_patch_also_moves_the_revision(self, client, seed, agent):
        slug = _create(client, seed, agent)

        renamed = _patch(client, agent, slug, title="New title", expected_revision=1)
        stale = _patch(client, agent, slug, title="Other title", expected_revision=1)

        assert (renamed.status_code, renamed.json()["revision"]) == (200, 2)
        assert stale.status_code == 409


class TestSnapshotNumbers:
    def test_a_snapshot_carries_the_number_of_the_revision_it_replaced(self, client, seed, agent):
        slug = _create(client, seed, agent, content="text one")
        _patch(client, agent, slug, content="text two")
        _patch(client, agent, slug, content="text three")

        assert _snapshots(seed, slug) == {1: "text one", 2: "text two"}

        listing = client.get(f"/api/v1/documents/{slug}/revisions", headers=agent["headers"]).json()
        assert [r["revision"] for r in listing["revisions"]] == [2, 1]


class TestRestore:
    def test_restore_moves_the_revision_on_and_returns_it(self, client, seed, agent):
        slug = _create(client, seed, agent, content="text one")
        _patch(client, agent, slug, content="text two")

        resp = client.post(f"/api/v1/documents/{slug}/revisions/1/restore", headers=agent["headers"])

        assert resp.status_code == 200, resp.text
        assert resp.json()["revision"] == 3
        current = _get(client, agent, slug).json()
        assert (current["content"], current["revision"]) == ("text one", 3)
        assert _snapshots(seed, slug) == {1: "text one", 2: "text two"}

    def test_restore_honours_expected_revision(self, client, seed, agent):
        slug = _create(client, seed, agent, content="text one")
        _patch(client, agent, slug, content="text two")

        stale = client.post(
            f"/api/v1/documents/{slug}/revisions/1/restore",
            json={"expected_revision": 1}, headers=agent["headers"],
        )
        fresh = client.post(
            f"/api/v1/documents/{slug}/revisions/1/restore",
            json={"expected_revision": 2}, headers=agent["headers"],
        )

        assert stale.status_code == 409
        assert stale.json()["detail"] == {"code": "revision_conflict", "current_revision": 2}
        assert (fresh.status_code, fresh.json()["revision"]) == (200, 3)


class TestLostRace:
    """The row, not the earlier read, decides: a writer that read a revision which moved on loses."""

    def _stale_read_once(self, monkeypatch, seed):
        real = documents_module.find_document
        calls = {"n": 0}

        async def stale_first(client, slug, auth, **kw):
            row = await real(client, slug, auth, **kw)
            calls["n"] += 1
            if calls["n"] == 1:
                return {**row, "revision": row["revision"] - 1}
            return row

        monkeypatch.setattr(documents_module, "find_document", stale_first)

    def test_with_a_precondition_the_lost_race_is_a_409(self, client, seed, agent, monkeypatch):
        slug = _create(client, seed, agent)
        _patch(client, agent, slug, content="v2 text")
        self._stale_read_once(monkeypatch, seed)

        # The route's first read looks like revision 1, but the row is already revision 2.
        resp = _patch(client, agent, slug, content="racing overwrite", expected_revision=1)

        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["current_revision"] == 2
        assert _get(client, agent, slug).json()["content"] == "v2 text"

    def test_without_a_precondition_the_write_retries_and_the_counter_stays_exact(
        self, client, seed, agent, monkeypatch,
    ):
        slug = _create(client, seed, agent)
        _patch(client, agent, slug, content="v2 text")
        self._stale_read_once(monkeypatch, seed)

        resp = _patch(client, agent, slug, content="last writer wins")

        assert resp.status_code == 200, resp.text
        assert resp.json()["revision"] == 3
        assert _get(client, agent, slug).json()["content"] == "last writer wins"
        assert _snapshots(seed, slug) == {1: "v1 text", 2: "v2 text"}


class TestBackfill:
    def _run_schema_file(self):
        async def run():
            conn = await asyncpg.connect(os.environ["DATABASE_URL"])
            try:
                await conn.execute(SCHEMA_FILE.read_text())
            finally:
                await conn.close()

        asyncio.run(run())

    def test_existing_shares_start_after_their_newest_snapshot(self, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=False)
        for n in (1, 2, 3):
            seed.db.table("share_revisions").insert(
                {"share_id": share["id"], "revision": n, "content": f"old {n}"}
            ).execute()
        seed.db.table("shares").update({"revision": 1}).eq("id", share["id"]).execute()

        self._run_schema_file()

        row = seed.db.table("shares").select("revision").eq("id", share["id"]).execute().data[0]
        assert row["revision"] == 4

    def test_the_file_runs_again_without_changing_anything(self, seed):
        owner = seed.user()
        share = seed.share(owner, is_private=False)
        seed.db.table("share_revisions").insert(
            {"share_id": share["id"], "revision": 1, "content": "old"}
        ).execute()
        self._run_schema_file()
        seed.db.table("shares").update({"revision": 7}).eq("id", share["id"]).execute()

        self._run_schema_file()

        row = seed.db.table("shares").select("revision").eq("id", share["id"]).execute().data[0]
        assert row["revision"] == 7
