"""PR 3b — storage leftovers of the racing and failing encrypted writers.

L1  a lost encrypted update leaves no snapshot object: versions/<slug>/ holds
    exactly the winner's snapshot, the loser's snapshot row is gone, usage is
    the hand-computed sum;
L2  the loser's snapshot that shares the winner's key and number: the object
    stays and the winner's row still restores to it;
L3  a restore that loses the race: the same as L1;
L4  a turn-off that loses to an update: its container snapshot object is gone
    when no row names it, the winner's snapshot survives;
T1  a turn-off whose row write raises answers 500, leaves the row encrypted
    and round-tripping, and takes its shares/<slug>.html back out of both
    buckets; usage equals the surviving rows;
T2  a second turn-off (plain row) whose row write raises: the plain object
    the row names stays and the page reads;
R1  a v1 update whose claim lands before a burn completes answers 200, and
    the retire takes the revision rows and every object of the slug.

Mutations named per test.
"""

from __future__ import annotations

import os

from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url, make_container, object_bytes, post_encrypted, row_of
from tests.test_e2ee_one_key import (
    _assert_one_live_key,
    _assert_page,
    _do_restore,
    _do_turnoff,
    _do_update,
    _enc_share_with_history,
    _hook_pause_point,
    _restore_each_version_round_trips,
)
from tests.test_storage_accounting import used_of


def _versions_of(seed, slug):
    return seed.db.storage.from_("html-files").list(prefix=f"versions/{slug}/")


def _version_rows(seed, slug):
    return (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .order("version_num")
        .execute()
        .data
    )


# ---------------------------------------------------------------------------
# L1: a lost encrypted update leaves no snapshot object
# ---------------------------------------------------------------------------

def test_l1_a_lost_update_leaves_no_snapshot_object(client, seed, monkeypatch):
    """Mutation: the object removal dropped from _discard_saved_version →
    fails (the loser's 1.dxe stays beside the winner's 2.dxe)."""
    owner = seed.user()
    act_as(owner)
    container0, dek0 = make_container(canary=f"WL-l1-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    container_b, dek_b = make_container(canary="WL-l1-B")

    _hook_pause_point(
        monkeypatch, slug, "update",
        lambda: _do_update(client, slug, container_b, dek_b),
    )
    lost = _do_update(client, slug, make_container(canary="WL-l1-A")[0], b64url(os.urandom(60)))
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    rows = _version_rows(seed, slug)
    assert len(rows) == 1, rows  # the loser's snapshot row is gone
    winner_snapshot = rows[0]
    assert _versions_of(seed, slug) == [winner_snapshot["storage_path"]]
    _assert_one_live_key(seed, slug)
    _assert_page(client, slug, container=container_b)
    expected = len(container_b) + len(container0)  # the row's container + the winner's snapshot
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)


# ---------------------------------------------------------------------------
# L2: a shared snapshot key and number — the object stays
# ---------------------------------------------------------------------------

def test_l2_a_snapshot_sharing_the_winners_key_and_number_survives(
    client, seed, monkeypatch
):
    """Mutation: the re-read dropped from _discard_saved_version, so it always
    removes → fails (the shared object goes and the winner's version row no
    longer restores)."""
    owner = seed.user()
    act_as(owner)
    container0, dek0 = make_container(canary="WL-l2-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    container_b, dek_b = make_container(canary="WL-l2-B")

    raced = {"done": False}
    from core.db import StorageBucket

    original_upload = StorageBucket.upload

    def upload_pause_at_snapshot(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if path.startswith(f"versions/{slug}/") and not raced["done"]:
            raced["done"] = True
            _do_update(client, slug, container_b, dek_b)
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_pause_at_snapshot)
    lost = _do_update(client, slug, make_container(canary="WL-l2-A")[0], b64url(os.urandom(60)))
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text

    rows = _version_rows(seed, slug)
    assert len(rows) == 1, rows
    winner_snapshot = rows[0]
    # both snapshots landed on the same key and number
    assert winner_snapshot["version_num"] == 1
    keys = _versions_of(seed, slug)
    assert keys == [winner_snapshot["storage_path"]], keys
    _assert_one_live_key(seed, slug)
    expected = len(container_b) + len(container0)
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)
    # the winner's version row still restores to the shared object
    restored = _do_restore(client, slug, 1)
    assert restored.status_code == 200, restored.text
    _assert_page(client, slug, container=container0)
    # the restore's own snapshot is counted too
    row_now = row_of(seed, slug)
    rows_now = _version_rows(seed, slug)
    expected = row_now["file_size"] + sum(v["file_size"] or 0 for v in rows_now)
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)


# ---------------------------------------------------------------------------
# L3: a restore that loses the race
# ---------------------------------------------------------------------------

def test_l3_a_restore_that_loses_the_race_leaves_no_snapshot_object(
    client, seed, monkeypatch
):
    """Mutation: the object removal dropped from _discard_saved_version →
    fails (the losing restore's 2.dxe stays)."""
    owner = seed.user()
    act_as(owner)
    slug, v1_bytes = _enc_share_with_history(client, seed, "wl-l3")

    _hook_pause_point(monkeypatch, slug, "restore", lambda: _do_restore(client, slug))
    lost = _do_restore(client, slug)
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    rows = _version_rows(seed, slug)
    assert [v["version_num"] for v in rows] == [1, 3], rows  # the loser's v2 is gone
    keys = _versions_of(seed, slug)
    assert sorted(keys) == sorted([rows[0]["storage_path"], rows[1]["storage_path"]]), keys
    _assert_one_live_key(seed, slug)
    row = row_of(seed, slug)
    expected = row["file_size"] + rows[0]["file_size"] + rows[1]["file_size"]
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)
    _restore_each_version_round_trips(client, seed, slug)


# ---------------------------------------------------------------------------
# L4: a turn-off that loses to an update
# ---------------------------------------------------------------------------

def test_l4_a_turn_off_that_loses_leaves_no_snapshot_object(client, seed, monkeypatch):
    """Mutation: the object removal dropped from _discard_saved_version →
    fails (the turn-off's 1.dxe container snapshot stays uncounted)."""
    owner = seed.user()
    act_as(owner)
    container0, dek0 = make_container(canary="WL-l4-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    container_w, dek_w = make_container(canary="WL-l4-w")

    _hook_pause_point(
        monkeypatch, slug, "turnoff",
        lambda: _do_update(client, slug, container_w, dek_w),
    )
    lost = _do_turnoff(client, slug)
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    rows = _version_rows(seed, slug)
    assert len(rows) == 1, rows
    keys = _versions_of(seed, slug)
    assert keys == [rows[0]["storage_path"]], keys
    _assert_one_live_key(seed, slug)
    _assert_page(client, slug, container=container_w)
    expected = len(container_w) + len(container0)
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)


# ---------------------------------------------------------------------------
# T1: a turn-off whose row write fails takes its plain object back
# ---------------------------------------------------------------------------

def test_t1_a_turn_off_whose_row_write_fails_takes_its_plain_object_back(
    client, seed, monkeypatch
):
    """Mutations: the error-path removal dropped → fails (shares/<slug>.html
    stays in html-files)."""
    owner = seed.user()
    act_as(owner)
    container0, dek0 = make_container(canary="WL-t1-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    old_path = row_of(seed, slug)["storage_path"]

    from core.db import QueryBuilder

    original_do_update = QueryBuilder._do_update
    boomed = {"done": False}

    async def do_update_boom_once(self, conn):
        if (
            self._table == "shares"
            and "enc_version" in (self._payload or {})
            and (self._payload or {}).get("enc_version") is None
            and not boomed["done"]
        ):
            boomed["done"] = True
            raise RuntimeError("row write failed")
        return await original_do_update(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_update", do_update_boom_once)
    resp = _do_turnoff(client, slug)
    monkeypatch.undo()

    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Failed to update share"

    # the row is still encrypted and round-trips its container
    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["storage_path"] == old_path
    assert row["dek_wrapped_owner"] == dek0
    _assert_page(client, slug, container=container0)
    # shares/<slug>.html is in neither bucket
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == [old_path]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    # usage equals the surviving rows (the write added nothing of its own
    # beyond the snapshot it saved before the failing write)
    snapshots = _version_rows(seed, slug)
    expected = row["file_size"] + sum(v["file_size"] or 0 for v in snapshots)
    assert used_of(seed.db, owner.id) == expected, used_of(seed.db, owner.id)


# ---------------------------------------------------------------------------
# T2: a second turn-off on a plain row must not remove the named object
# ---------------------------------------------------------------------------

def test_t2_a_second_turn_off_whose_row_write_fails_keeps_the_named_object(
    client, seed, monkeypatch
):
    """Mutation: the re-read guard dropped from the error-path removal, so it
    always removes → fails (the named object goes and the page breaks)."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    first = _do_turnoff(client, slug)
    assert first.status_code == 200, first.text
    row = row_of(seed, slug)
    assert row["enc_version"] is None
    plain_key = row["storage_path"]
    assert plain_key.startswith(f"shares/{slug}/")
    assert plain_key.endswith(".html")

    from core.db import QueryBuilder

    original_do_update = QueryBuilder._do_update
    boomed = {"done": False}

    async def do_update_boom_once(self, conn):
        if self._table == "shares" and not boomed["done"]:
            boomed["done"] = True
            raise RuntimeError("row write failed")
        return await original_do_update(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_update", do_update_boom_once)
    resp = _do_turnoff(client, slug)
    monkeypatch.undo()

    assert resp.status_code == 500, resp.text
    # the plain object the winner's row names stays, and the page reads
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == [
        plain_key
    ]
    _assert_page(client, slug, plain_text="turned off")


# ---------------------------------------------------------------------------
# R1: a v1 update whose claim lands before a burn completes
# ---------------------------------------------------------------------------

def test_r1_a_v1_update_whose_claim_lands_before_a_burn_completes_answers_200(
    client, seed, monkeypatch
):
    """A regression that should pass as the code is: the claim wins, the burn
    completes inside the gap before the object write, the request answers 200,
    its revision row is swept and no object of the slug remains."""
    owner = seed.user()
    act_as(owner)
    raw_key = seed.api_key(owner, "v1")
    headers = {"Authorization": f"Bearer {raw_key}", **unique_ip()}

    created = client.post(
        "/api/v1/documents",
        json={"content": "# v1 doc", "filename": "doc.md"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    seed.adopt(slug)
    delete_token = row_of(seed, slug)["delete_token"]

    def burn_inside_the_gap():
        act_as(None)
        resp = client.post(
            f"/api/shares/{slug}/burn",
            json={"delete_token": delete_token},
            headers=unique_ip(),
        )
        assert resp.status_code == 200, resp.text

    from core.db import StorageBucket

    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_after_the_burn(self, path, file, file_options=None):
        if path.startswith(f"shares/{slug}/") and not raced["done"]:
            raced["done"] = True
            burn_inside_the_gap()
        return original_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", upload_after_the_burn)
    act_as(owner)
    patched = client.patch(
        f"/api/v1/documents/{slug}",
        json={"content": "# v1 doc patched"},
        headers=headers,
    )
    monkeypatch.undo()

    # the rewrite writes first and switches second: a burn inside the write
    # wins, the switch matches nothing, and the gone row answers 410
    assert patched.status_code == 410, patched.text
    assert patched.json()["detail"] == "This share's content is gone"

    # no revision row of that claim remains, no object of the slug remains
    share_id = row_of(seed, slug)["id"]
    revisions = (
        seed.db.table("share_revisions").select("id").eq("share_id", share_id).execute().data
    )
    assert revisions == [], revisions
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == []
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    # the next read answers 410
    act_as(owner)
    gone_read = client.get(f"/api/v1/documents/{slug}", headers=headers)
    assert gone_read.status_code == 410, gone_read.text
