"""One object key per encrypted write (Stage 1 follow-up 2c) — regression tests.

Every writer of an encrypted container uploads to its own fresh key
shares/<slug>/<token>.dxe and the row names exactly that key, so the wrapped
key in the row and the object behind it always come from the same write:

K1  two encrypted updates with the upload order and the write order inverted:
    the loser answers 409 share_state_conflict, the winner's container sits at
    the row's key and round-trips, exactly one key remains under
    shares/<slug>/, and the loser's snapshot row is gone;
K2  every pairing of two owner writes, both orders: the write landing second
    loses with 409, exactly the object the row names is left under
    shares/<slug>/ (nothing else outside versions/), and the page reads;
K3  a database error on the guarded execute: JSON 500, the row keeps its old
    key (the page still reads), the new key is gone, the snapshot row stays;
K4  no mismatched snapshot: the raced turn-off leaves no snapshot row, and
    every version row that exists after the K1/K3/K8 scenarios pairs with its
    own container (each restores: 200 and a byte round-trip);
K5  create: the row's key matches shares/<slug>/[0-9a-f]{32}.dxe and the
    content round-trips; a failed upload leaves no row and no object;
K6  restore and transition leave one live key; the superseded key is gone;
K7  a failed purge block B on the restore path cannot leave the plain
    thumbnail of the turned-off period readable;
K8  one history: an encrypted update and a turn-off that both take their
    version snapshot before either writes its row leave exactly one version
    row with no repeated version_num; the loser answers 409 and its snapshot
    row and key are gone.

Pairings that cannot race on one read state are not in K2's matrix: the
encrypted update and the turn-off need an encrypted row and the transition a
plain one, so an update-vs-transition or turn-off-vs-transition pair always
takes the same branch (both readers see the same row). A turn-off on a plain
row is a plain content update, not a turn-off.

Every test names the mutation that must kill it.
"""

from __future__ import annotations

import base64
import os
import re
import uuid

import pytest

from tests.conftest import act_as, unique_ip
from tests.test_e2ee import (
    b64url,
    make_container,
    object_bytes,
    post_encrypted,
    row_of,
    _encrypt_slug,
)

CANARY = f"ONEKEY-{uuid.uuid4().hex}"

_KEY_RE = r"shares/{slug}/[0-9a-f]{{32}}\.dxe"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _do_update(client, slug, container, dek):
    """PUT /api/encrypted/{slug} — the encrypted update (or, on a plain row,
    the plain-to-encrypted transition)."""
    return client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )


def _do_turnoff(client, slug):
    return client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>turned off</p>", "encrypted": False},
        headers=unique_ip(),
    )


def _do_restore(client, slug, num=1):
    return client.post(
        f"/api/shares/{slug}/versions/{num}/restore", headers=unique_ip()
    )


def _assert_one_live_key(seed, slug) -> dict:
    """Exactly the object the row names is left under shares/<slug>/, nothing
    else in either bucket (version snapshots live outside this prefix)."""
    row = row_of(seed, slug)
    html_keys = seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}")
    assert html_keys == [row["storage_path"]], html_keys
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    return row


def _assert_page(client, slug, *, container=None, plain_text=None):
    got = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert got.status_code == 200, got.text
    body = got.json()
    if container is not None:
        assert base64.b64decode(body["content"]) == container
    else:
        assert plain_text in body["content"]


def _enc_share_with_history(client, seed, tag):
    """An encrypted share whose row is the second write's: one encrypted
    version (v1, the create's container) exists behind it."""
    container0, dek0 = make_container(canary=f"{CANARY}-{tag}-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    container1, dek1 = make_container(canary=f"{CANARY}-{tag}-1")
    assert _do_update(client, slug, container1, dek1).status_code == 200
    v1 = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .eq("version_num", 1)
        .execute()
        .data[0]
    )
    v1_bytes = seed.db.storage.from_("html-files").download(v1["storage_path"])
    return slug, v1_bytes


def _restore_each_version_round_trips(client, seed, slug):
    """K4: every version row present now pairs with its own container —
    restoring it answers 200 and the content comes back byte for byte; each
    restore leaves exactly one live key."""
    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .order("version_num")
        .execute()
        .data
    )
    for v in versions:
        assert v.get("storage_path"), v
        raw = seed.db.storage.from_("html-files").download(v["storage_path"])
        restored = _do_restore(client, slug, v["version_num"])
        assert restored.status_code == 200, restored.text
        got = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
        assert got.status_code == 200, got.text
        body = got.json()
        served = (
            base64.b64decode(body["content"])
            if body.get("encoding") == "base64"
            else body["content"].encode()
        )
        assert served == raw, f"version {v['version_num']} does not round-trip"
        _assert_one_live_key(seed, slug)


def _hook_pause_point(monkeypatch, slug, first_kind, second_call):
    """Pause `first` between its read and its row write: run `second_call` (a
    full competing request) inside the gap. The raced flag keeps the hooked
    upload from re-triggering on the second writer's own uploads."""
    raced = {"done": False}

    if first_kind in ("update", "transition"):
        from app.internal import e2ee as e2ee_module

        original = e2ee_module._upload_container

        async def paused_upload(path_, container_):
            await original(path_, container_)
            if not raced["done"]:
                raced["done"] = True
                second_call()

        monkeypatch.setattr(e2ee_module, "_upload_container", paused_upload)
        return

    from core.db import StorageBucket

    original = StorageBucket.upload

    if first_kind == "turnoff":
        def paused_upload(self, path, file, file_options=None):
            result = original(self, path, file, file_options)
            if path == f"shares/{slug}.html" and not raced["done"]:
                raced["done"] = True
                second_call()
            return result
    else:  # restore: its fresh target key upload
        def paused_upload(self, path, file, file_options=None):
            result = original(self, path, file, file_options)
            if (
                path.startswith(f"shares/{slug}/")
                and path.endswith(".dxe")
                and not raced["done"]
            ):
                raced["done"] = True
                second_call()
            return result

    monkeypatch.setattr(StorageBucket, "upload", paused_upload)


# ---------------------------------------------------------------------------
# K1: two updates, upload order and write order inverted
# ---------------------------------------------------------------------------

def test_k1_two_updates_with_inverted_upload_and_write_order(client, seed, monkeypatch):
    """K1 (review note L1's order): request A starts, its container lands at
    its own fresh key, then request B runs to completion and wins; A's row
    write lands last. A must lose with 409 share_state_conflict, B's container
    must sit at the row's key and round-trip, exactly one key must remain
    under shares/<slug>/, and A's snapshot row must be gone.
    Mutations: the update's storage_path guard clause removed → fails; the
    loser's _remove_upload_if_unreferenced call removed → fails; the snapshot
    discard removed → fails; the superseded-key removal after the won write
    removed → fails."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container_b, dek_b = make_container(canary=f"{CANARY}-B")

    _hook_pause_point(
        monkeypatch, slug, "update",
        lambda: _do_update(client, slug, container_b, dek_b),
    )
    lost = _do_update(client, slug, make_container()[0], b64url(os.urandom(60)))
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["dek_wrapped_owner"] == dek_b
    assert re.fullmatch(_KEY_RE.format(slug=slug), row["storage_path"])
    _assert_page(client, slug, container=container_b)
    _assert_one_live_key(seed, slug)

    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .execute()
        .data
    )
    assert len(versions) == 1, versions  # the loser's snapshot row is gone

    _restore_each_version_round_trips(client, seed, slug)


# ---------------------------------------------------------------------------
# K2: every pairing of two owner writes, both orders
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("first_kind,second_kind,start", [
    ("update", "turnoff", "enc"),
    ("turnoff", "update", "enc"),
    ("update", "restore", "enc"),
    ("restore", "update", "enc"),
    ("turnoff", "restore", "enc"),
    ("restore", "turnoff", "enc"),
    ("restore", "transition", "plain"),
    ("transition", "restore", "plain"),
])
def test_k2_pairing_leaves_exactly_one_live_key(
    client, seed, monkeypatch, first_kind, second_kind, start
):
    """K2: for every pairing of two owner writes in both orders, the write
    landing second loses with 409, exactly the object the row names is left
    under shares/<slug>/ (nothing else outside versions/), and the page
    reads the winner's content."""
    owner = seed.user()
    act_as(owner)
    tag = f"{first_kind}-{second_kind}-{start}"
    slug, v1_bytes = _enc_share_with_history(client, seed, tag)
    if start == "plain":
        assert _do_turnoff(client, slug).status_code == 200

    winner_container, winner_dek = make_container(canary=f"{CANARY}-{tag}-w")
    loser_container, loser_dek = make_container(canary=f"{CANARY}-{tag}-l")

    def _first_call():
        if first_kind in ("update", "transition"):
            return _do_update(client, slug, loser_container, loser_dek)
        if first_kind == "turnoff":
            return _do_turnoff(client, slug)
        return _do_restore(client, slug)

    def _second_call():
        if second_kind in ("update", "transition"):
            return _do_update(client, slug, winner_container, winner_dek)
        if second_kind == "turnoff":
            return _do_turnoff(client, slug)
        return _do_restore(client, slug)

    _hook_pause_point(monkeypatch, slug, first_kind, _second_call)
    first_resp = _first_call()
    monkeypatch.undo()

    # the write landing second always loses
    assert first_resp.status_code == 409, first_resp.text
    assert first_resp.json()["detail"]["code"] == "share_state_conflict"

    row = _assert_one_live_key(seed, slug)
    if second_kind in ("update", "transition"):
        assert row["dek_wrapped_owner"] == winner_dek
        _assert_page(client, slug, container=winner_container)
    elif second_kind == "restore":
        _assert_page(client, slug, container=v1_bytes)
    else:
        _assert_page(client, slug, plain_text="turned off")


# ---------------------------------------------------------------------------
# K3: a database error on the guarded execute
# ---------------------------------------------------------------------------

def test_k3_a_database_error_on_the_guarded_execute_answers_json_500(
    client, seed, monkeypatch
):
    """K3 (review note L3): the guarded execute of the encrypted update
    raising must answer the JSON 500 the other two writers answer, leave the
    row on its old key (the page still reads), take the request's new key
    down, and keep the snapshot row the owner can restore from.
    Mutation: the try around the guarded execute removed → fails (the error
    escapes and the new container stays in storage)."""
    owner = seed.user()
    act_as(owner)
    container0, dek0 = make_container(canary=f"{CANARY}-k3-0")
    slug = post_encrypted(client, container0, dek0)["slug"]
    seed.adopt(slug)
    old_path = row_of(seed, slug)["storage_path"]
    container1, dek1 = make_container(canary=f"{CANARY}-k3-1")

    from core.db import QueryBuilder

    original_do_update = QueryBuilder._do_update
    boomed = {"done": False}

    async def do_update_boom_once(self, conn):
        if (
            self._table == "shares"
            and (self._payload or {}).get("encrypted") is True
            and not boomed["done"]
        ):
            boomed["done"] = True
            raise RuntimeError("guarded execute failed")
        return await original_do_update(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_update", do_update_boom_once)
    resp = _do_update(client, slug, container1, dek1)
    monkeypatch.undo()

    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Failed to update share"

    # the row still names its old key and the page reads
    row = row_of(seed, slug)
    assert row["storage_path"] == old_path
    assert row["dek_wrapped_owner"] == dek0
    _assert_page(client, slug, container=container0)
    # the new key is gone
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == [old_path]
    # the snapshot row stays
    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .execute()
        .data
    )
    assert len(versions) == 1 and versions[0]["enc_version"] == 1, versions
    _restore_each_version_round_trips(client, seed, slug)


# ---------------------------------------------------------------------------
# K4: no mismatched snapshot
# ---------------------------------------------------------------------------

def test_k4_a_turn_off_that_read_the_row_before_an_update_completed_answers_409(
    client, seed, monkeypatch
):
    """K4: a turn-off that read the row before an encrypted update completed
    loses with 409 and leaves no snapshot row of its own; the winner's page
    reads, and every version row pairs with its own container (each one
    restores with a byte round-trip) — no snapshot pairs an old wrap with a
    container it does not open."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container, dek = make_container(canary=f"{CANARY}-k4-winner")

    _hook_pause_point(
        monkeypatch, slug, "turnoff",
        lambda: _do_update(client, slug, container, dek),
    )
    turnoff = _do_turnoff(client, slug)
    monkeypatch.undo()

    assert turnoff.status_code == 409, turnoff.text
    assert turnoff.json()["detail"]["code"] == "share_state_conflict"

    row = _assert_one_live_key(seed, slug)
    assert row["dek_wrapped_owner"] == dek
    _assert_page(client, slug, container=container)

    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .execute()
        .data
    )
    # the turn-off left no snapshot row: exactly the update's snapshot remains
    assert [v["version_num"] for v in versions] == [2], versions
    _restore_each_version_round_trips(client, seed, slug)


# ---------------------------------------------------------------------------
# K5: create
# ---------------------------------------------------------------------------

def test_k5_create_uses_a_fresh_key_and_a_failed_upload_leaves_nothing(
    client, seed, monkeypatch
):
    """K5: the create's row names a fresh key shares/<slug>/[0-9a-f]{32}.dxe
    and the content round-trips; a failed upload leaves no row and no object.
    Mutation (create cleanup): the failed-upload removal removed → still no
    object with a raising upload, so the observable mutation for the create
    path is the key shape itself (a fixed key fails the regex)."""
    owner = seed.user()
    act_as(owner)
    container, dek = make_container(canary=f"{CANARY}-k5")
    created = post_encrypted(client, container, dek)
    slug = created["slug"]
    seed.adopt(slug)

    row = row_of(seed, slug)
    assert re.fullmatch(_KEY_RE.format(slug=slug), row["storage_path"])
    _assert_page(client, slug, container=container)
    _assert_one_live_key(seed, slug)

    # a failed upload: no row, no object
    from core.db import StorageBucket

    original_upload = StorageBucket.upload

    def upload_boom_for_containers(self, path, file, file_options=None):
        if re.fullmatch(r"shares/[^/]+/[0-9a-f]{32}\.dxe", path):
            raise RuntimeError("container upload failed")
        return original_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", upload_boom_for_containers)
    failed = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", make_container()[0], "application/octet-stream")},
        data={
            "dek_wrapped_owner": b64url(os.urandom(60)),
            "custom_slug": "qa-k5-failed-upload",
        },
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert failed.status_code == 500, failed.text
    assert failed.json()["detail"] == "Failed to upload content"

    assert (
        seed.db.table("shares").select("id").eq("slug", "qa-k5-failed-upload").execute().data
        == []
    )
    assert seed.db.storage.from_("html-files").list(prefix="shares/qa-k5-failed-upload") == []
    assert seed.db.storage.from_("shares").list(prefix="shares/qa-k5-failed-upload") == []


# ---------------------------------------------------------------------------
# K6: restore and transition leave one live key
# ---------------------------------------------------------------------------

def test_k6_restore_and_transition_leave_one_live_key(client, seed):
    """K6: a restore of an encrypted version and the plain-to-encrypted
    transition each leave exactly the row's key under shares/<slug>/; the key
    the row pointed at before is gone.
    Mutations: the restore's superseded-object removal removed → fails; the
    transition's step-2 plain-object removal removed → fails."""
    owner = seed.user()
    act_as(owner)

    # restore: row token1 → restored tokenR; token1 gone
    slug, _ = _enc_share_with_history(client, seed, "k6-restore")
    before = row_of(seed, slug)["storage_path"]
    assert _do_restore(client, slug).status_code == 200
    row = _assert_one_live_key(seed, slug)
    assert row["storage_path"] != before
    v1 = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .eq("version_num", 1)
        .execute()
        .data[0]
    )
    _assert_page(
        client, slug,
        container=seed.db.storage.from_("html-files").download(v1["storage_path"]),
    )

    # transition: plain html key → fresh container key; html key gone
    published = client.post(
        "/api/publish",
        json={"content": f"<p>plain {CANARY}-k6</p>"},
        headers=unique_ip(),
    )
    plain_slug = published.json()["slug"]
    seed.adopt(plain_slug)
    container, dek = make_container(canary=f"{CANARY}-k6-t")
    assert _do_update(client, plain_slug, container, dek).status_code == 200
    _assert_one_live_key(seed, plain_slug)
    _assert_page(client, plain_slug, container=container)


# ---------------------------------------------------------------------------
# K7: a failed purge block cannot leave the plain thumbnail readable
# ---------------------------------------------------------------------------

def test_k7_a_failed_purge_block_cannot_leave_the_plain_thumbnail_readable(
    client, seed, monkeypatch
):
    """K7 (review note L4): on the restore path, purge block B's object
    removal raising must not leave the plain thumbnail of the turned-off
    period readable — the superseded-object removal, in its own try, takes
    the thumbnail down with the superseded key.
    Mutation: thumbnail_key(expected_path) removed from the superseded
    removal → fails (the thumbnail survives block B's failure)."""
    owner = seed.user()
    act_as(owner)
    slug, v1_bytes = _enc_share_with_history(client, seed, "k7")
    assert _do_turnoff(client, slug).status_code == 200

    from core.thumbnail import thumbnail_key

    thumb = thumbnail_key("shares/{0}.html".format(slug))
    seed.db.storage.from_("html-files").upload(
        thumb, b"thumb", file_options={"content-type": "image/jpeg"}
    )
    seed.objects.append(thumb)

    from core.db import StorageBucket

    original_remove = StorageBucket.remove
    failed = {"n": 0}

    def remove_boom_once_for_versions(self, paths):
        if failed["n"] == 0 and any(p.startswith(f"versions/{slug}/") for p in paths):
            failed["n"] += 1
            raise RuntimeError("purge block B object removal failed")
        return original_remove(self, paths)

    monkeypatch.setattr(StorageBucket, "remove", remove_boom_once_for_versions)
    restored = _do_restore(client, slug)
    monkeypatch.undo()

    assert restored.status_code == 200, restored.text
    assert failed["n"] >= 1  # block B's removal did raise
    html = seed.db.storage.from_("html-files")
    assert object_bytes(html, thumb) is None  # the superseded step removed it
    row = _assert_one_live_key(seed, slug)
    assert row["enc_version"] == 1
    _assert_page(client, slug, container=v1_bytes)


# ---------------------------------------------------------------------------
# K8: one history
# ---------------------------------------------------------------------------

def test_k8_update_and_turn_off_snapshot_first_leave_one_history_turnoff_second(
    client, seed, monkeypatch
):
    """K8, order A: the turn-off and the update both take their version
    snapshot before either writes its row (the turn-off starts; the update
    runs to completion inside the turn-off's gap). Exactly one version row
    remains with no repeated version_num; the turn-off (whose write lands
    second) answers 409 and its snapshot row and key are gone.
    Mutation: the turn-off's new storage_path guard clause removed → fails
    (the turn-off would win and two version rows would remain)."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container, dek = make_container(canary=f"{CANARY}-k8a-winner")

    _hook_pause_point(
        monkeypatch, slug, "turnoff",
        lambda: _do_update(client, slug, container, dek),
    )
    turnoff = _do_turnoff(client, slug)
    monkeypatch.undo()

    assert turnoff.status_code == 409, turnoff.text
    assert turnoff.json()["detail"]["code"] == "share_state_conflict"

    row = _assert_one_live_key(seed, slug)
    assert row["dek_wrapped_owner"] == dek
    _assert_page(client, slug, container=container)

    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .order("version_num")
        .execute()
        .data
    )
    # one history: exactly the update's snapshot remains (the turn-off's was
    # discarded with its 409), no repeated version_num
    assert [v["version_num"] for v in versions] == [2], versions
    _restore_each_version_round_trips(client, seed, slug)


def test_k8_update_and_turn_off_snapshot_first_leave_one_history_update_second(
    client, seed, monkeypatch
):
    """K8, order B: the update starts; the turn-off runs to completion inside
    the update's gap and its write lands first, so the update loses with 409.
    Exactly one version row remains with no repeated version_num; the
    update's snapshot row and container are gone; the plain page reads."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container, dek = make_container(canary=f"{CANARY}-k8b-loser")

    _hook_pause_point(
        monkeypatch, slug, "update",
        lambda: _do_turnoff(client, slug),
    )
    lost = _do_update(client, slug, container, dek)
    monkeypatch.undo()

    assert lost.status_code == 409, lost.text
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = _assert_one_live_key(seed, slug)
    assert row["enc_version"] is None
    _assert_page(client, slug, plain_text="turned off")

    versions = (
        seed.db.table("share_versions")
        .select("*")
        .eq("share_slug", slug)
        .order("version_num")
        .execute()
        .data
    )
    # one history: exactly the turn-off's snapshot remains (the update's was
    # discarded with its 409), no repeated version_num
    assert [v["version_num"] for v in versions] == [2], versions
    _restore_each_version_round_trips(client, seed, slug)
