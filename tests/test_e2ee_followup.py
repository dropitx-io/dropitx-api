"""Security-review follow-ups to the encrypted-items PR (PR 2b):

R1  restoring an encrypted version onto a plain share removes that share's
    plain history (the plain-past purge helper);
R2  the transition uses the same helper in three independent blocks — a
    failure in one block never skips the next;
R3  the reverse restore (a plain version onto an encrypted row) keeps the
    .dxe snapshots;
V1  the v1 revision reads refuse a DXE1-encrypted share;
U1/U2  the encrypted update's row write is conditional on the state it read,
    so a turn-off that lands in between is not undone.

Every test names the mutation that must kill it.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import uuid

from tests.conftest import act_as, unique_ip
from tests.test_e2ee import (
    b64url,
    make_container,
    object_bytes,
    post_encrypted,
    row_json,
    row_of,
    _encrypt_slug,
    _v1_personal_key,
)
from core.thumbnail import thumbnail_key

CANARY = f"E2EE2B-{uuid.uuid4().hex}"


# ---------------------------------------------------------------------------
# R1: the restore purge
# ---------------------------------------------------------------------------

def test_restoring_an_encrypted_version_onto_a_plain_share_removes_the_plain_history(client, seed):
    """R1: after the restore leaves the row encrypted, no plain version row,
    no revision row, no plain object and no thumbnail of the plain period
    survives — including the snapshot the restore itself just saved.
    Mutations: the helper call removed → fails; the revision delete removed →
    fails."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish", json={"content": f"<p>plain {CANARY}</p>"}, headers=unique_ip()
    )
    slug = published.json()["slug"]
    seed.adopt(slug)
    # a plain version snapshot: the second publish saves the first state
    assert client.put(
        f"/api/publish/{slug}", json={"content": "<p>plain v2</p>"}, headers=unique_ip()
    ).status_code == 200
    container, dek = make_container(canary=CANARY)
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": f"<p>turned off {CANARY}</p>", "encrypted": False},
        headers=unique_ip(),
    ).status_code == 200
    # the turned-off period left plain history beside the encrypted snapshot:
    # a v1 revision row (exactly what the known PATCH race leaves) and a
    # public thumbnail of the plain live key
    share = row_of(seed, slug)
    planted = seed.db.table("share_revisions").insert({
        "share_id": share["id"],
        "revision": 1,
        "content": f"raced revision {CANARY}",
    }).execute().data
    assert len(planted) == 1
    thumb = thumbnail_key(f"shares/{slug}.html")
    seed.db.storage.from_("html-files").upload(
        thumb, b"thumb", file_options={"content-type": "image/jpeg"}
    )
    seed.objects.append(thumb)

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["dek_wrapped_owner"] == dek
    assert row["content_text"] is None
    assert row["title"] is None
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container

    # no plain version row survives — the restore's own snapshot included
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert len(versions) == 1
    assert versions[0]["enc_version"] == 1
    html = seed.db.storage.from_("html-files")
    keys = html.list(prefix=f"versions/{slug}/")
    assert keys and all(k.endswith(".dxe") for k in keys)
    # no revision row of the share
    assert seed.db.table("share_revisions").select("*").eq("share_id", share["id"]).execute().data == []
    # the canary is in no row and no object of either bucket
    assert CANARY not in row_json(seed, slug)
    for bucket_name in ("html-files", "shares"):
        bucket = seed.db.storage.from_(bucket_name)
        for key in bucket.list(prefix=f"shares/{slug}"):
            assert CANARY.encode() not in bucket.download(key)
    # the plain live key and its thumbnail are gone
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    assert object_bytes(html, thumb) is None


# ---------------------------------------------------------------------------
# R2: the transition's purge in three blocks
# ---------------------------------------------------------------------------

def _plant_inside_transition(seed, slug, share_id):
    """The hook that plants a plain version row with its snapshot, an
    orphan snapshot object and a plain revision row while the transition is
    right after its own revision-row delete, before the purge. Runs on its own thread; the caller's hook yields until it is
    done — a sync shim call from the loop's own thread would deadlock."""
    import threading

    import asyncio

    from core.db import QueryBuilder

    original_do_delete = QueryBuilder._do_delete
    revision_deletes = {"n": 0}

    async def do_delete_with_plant(self, conn):
        result = await original_do_delete(self, conn)
        if self._table == "share_revisions":
            revision_deletes["n"] += 1
            if revision_deletes["n"] == 1:
                done = threading.Event()

                def plant():
                    html = seed.db.storage.from_("html-files")
                    html.upload(
                        f"versions/{slug}/99.html",
                        f"raced snapshot {CANARY}".encode(),
                        file_options={"content-type": "text/html"},
                    )
                    seed.db.table("share_versions").insert({
                        "share_slug": slug,
                        "content_text": f"raced snapshot {CANARY}",
                        "storage_path": f"versions/{slug}/99.html",
                        "version_num": 99,
                    }).execute()
                    html.upload(
                        f"versions/{slug}/98.html",
                        b"orphan snapshot",
                        file_options={"content-type": "text/html"},
                    )
                    seed.db.table("share_revisions").insert({
                        "share_id": share_id,
                        "revision": 1,
                        "content": f"raced revision {CANARY}",
                    }).execute()
                    done.set()

                threading.Thread(target=plant).start()
                while not done.is_set():
                    await asyncio.sleep(0.02)
        return result

    return do_delete_with_plant, revision_deletes


def test_a_failure_in_the_purges_revision_block_still_lets_the_other_blocks_run(
    client, seed, monkeypatch, caplog
):
    """R2: block A (the revision delete) failing must not skip B and C — the
    request still succeeds, the raced plain version row and both snapshot
    objects are gone, only .dxe keys remain.
    Mutation: the three blocks merged into one try → fails."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish", json={"content": f"<p>plain {CANARY}</p>"}, headers=unique_ip()
    )
    slug = published.json()["slug"]
    share = seed.adopt(slug)
    container, dek = make_container(canary=CANARY)

    from core.db import QueryBuilder

    do_delete_with_plant, revision_deletes = _plant_inside_transition(seed, slug, share["id"])

    async def do_delete_plant_then_boom(self, conn):
        if self._table == "share_revisions" and revision_deletes["n"] == 1:
            # The block A delete (the second share_revisions delete) fails;
            # B and C must still run.
            raise RuntimeError("purge revision delete failed")
        return await do_delete_with_plant(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_delete", do_delete_plant_then_boom)
    with caplog.at_level(logging.WARNING, logger="app.internal.e2ee"):
        resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    # only step 4's revision delete counted: block A's raised instead
    assert revision_deletes["n"] == 1
    assert any(
        "revision rows of slug" in rec.getMessage() for rec in caplog.records
    ), [rec.getMessage() for rec in caplog.records]

    # B ran: the raced plain version row is gone
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert all(v["enc_version"] is not None for v in versions)
    # C ran: only .dxe keys remain under versions/{slug}/ (the planted
    # snapshots were plain, so the listing may be empty)
    html = seed.db.storage.from_("html-files")
    keys = html.list(prefix=f"versions/{slug}/")
    assert all(k.endswith(".dxe") for k in keys)
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container


def test_a_failure_in_the_purges_object_removal_still_leaves_no_plain_version_row(
    client, seed, monkeypatch, caplog
):
    """R2: block B's object removal failing must not skip the row delete that
    already ran, nor block C — no plain version row remains and C removes the
    snapshot objects.
    Mutation: the three blocks merged into one try → fails."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish", json={"content": f"<p>plain {CANARY}</p>"}, headers=unique_ip()
    )
    slug = published.json()["slug"]
    share = seed.adopt(slug)
    container, dek = make_container(canary=CANARY)

    from core.db import QueryBuilder, StorageBucket

    do_delete_with_plant, revision_deletes = _plant_inside_transition(seed, slug, share["id"])
    original_remove = StorageBucket.remove
    failed_removes = {"n": 0}

    def remove_boom_once(self, paths):
        # Only after the plant (so the transition's step-4 removal
        # passes): the first object removal touching versions/{slug}/ is
        # block B's — it fails once, C's removal afterwards goes through.
        if revision_deletes["n"] >= 1 and any(
            p.startswith(f"versions/{slug}/") for p in paths
        ):
            failed_removes["n"] += 1
            if failed_removes["n"] == 1:
                raise RuntimeError("purge object removal failed")
        return original_remove(self, paths)

    monkeypatch.setattr(QueryBuilder, "_do_delete", do_delete_with_plant)
    monkeypatch.setattr(StorageBucket, "remove", remove_boom_once)
    with caplog.at_level(logging.WARNING, logger="app.internal.e2ee"):
        resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    assert failed_removes["n"] >= 1
    assert any(
        "objects of slug" in rec.getMessage() for rec in caplog.records
    ), [rec.getMessage() for rec in caplog.records]

    # B's row delete ran before its failed object removal
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert all(v["enc_version"] is not None for v in versions)
    # A ran before B: no revision row of the share
    assert seed.db.table("share_revisions").select("*").eq("share_id", share["id"]).execute().data == []
    # C ran: the raced snapshot objects are gone (both planted snapshots were
    # plain, so nothing remains under versions/{slug}/)
    html = seed.db.storage.from_("html-files")
    keys = html.list(prefix=f"versions/{slug}/")
    assert all(k.endswith(".dxe") for k in keys)
    assert CANARY not in row_json(seed, slug)


# ---------------------------------------------------------------------------
# R3: the reverse direction is unchanged
# ---------------------------------------------------------------------------

def test_restoring_a_plain_version_onto_an_encrypted_row_keeps_the_dxe_snapshots(client, seed):
    """R3: a plain version restored onto an encrypted row keeps the encrypted
    snapshots — their rows and their objects (the purge does not run in this
    direction)."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    html = seed.db.storage.from_("html-files")
    # a plain version snapshot and an encrypted one, planted on the encrypted
    # row (the API cannot create either)
    html.upload(
        f"versions/{slug}/1.html", b"<p>restored plain</p>",
        file_options={"content-type": "text/html"},
    )
    seed.objects.append(f"versions/{slug}/1.html")
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "content_text": "restored plain",
        "storage_path": f"versions/{slug}/1.html",
        "version_num": 1,
    }).execute()
    html.upload(
        f"versions/{slug}/2.dxe", b"DXE1-planted-encrypted-snapshot",
        file_options={"content-type": "application/octet-stream"},
    )
    seed.objects.append(f"versions/{slug}/2.dxe")
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "storage_path": f"versions/{slug}/2.dxe",
        "version_num": 2,
        "enc_version": 1,
        "dek_wrapped_owner": dek,
        "file_size": 32,
    }).execute()

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    # the encrypted snapshot survives with its row and its object (the
    # restore's own snapshot of the encrypted state is a third, encrypted one)
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    encrypted_rows = [v for v in versions if v["enc_version"] is not None]
    assert len(encrypted_rows) == 2
    planted = [v for v in encrypted_rows if v["version_num"] == 2]
    assert planted and planted[0]["storage_path"] == f"versions/{slug}/2.dxe"
    assert html.download(f"versions/{slug}/2.dxe") == b"DXE1-planted-encrypted-snapshot"
    keys = html.list(prefix=f"versions/{slug}/")
    assert keys == [f"versions/{slug}/1.html", f"versions/{slug}/2.dxe", f"versions/{slug}/3.dxe"]


# ---------------------------------------------------------------------------
# V1: the revision reads refuse an encrypted share
# ---------------------------------------------------------------------------

def test_v1_revision_reads_of_an_encrypted_share_answer_409(client, seed):
    """V1: list and get both answer 409 encrypted_conflict before any lookup,
    even for a revision that exists (a plain row the known PATCH race left).
    Mutations: each check removed → fails."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    share = seed.adopt(slug)
    _v1_personal_key(seed, owner)
    seed.db.table("share_revisions").insert({
        "share_id": share["id"],
        "revision": 1,
        "content": f"plain revision {CANARY}",
    }).execute()

    listed = client.get(f"/api/v1/documents/{slug}/revisions")
    assert listed.status_code == 409, listed.text
    assert listed.json()["detail"]["code"] == "encrypted_conflict"

    got = client.get(f"/api/v1/documents/{slug}/revisions/1")
    assert got.status_code == 409, got.text
    assert got.json()["detail"]["code"] == "encrypted_conflict"


def test_v1_revision_reads_of_a_plain_share_still_answer_200(client, seed):
    """V1: a plain share's revision reads are unchanged."""
    owner = seed.user()
    act_as(owner)
    _v1_personal_key(seed, owner)
    created = client.post(
        "/api/v1/documents",
        json={"content": f"# doc\nplain {CANARY}\n", "filename": "doc.md"},
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    seed.adopt(slug)
    patched = client.patch(f"/api/v1/documents/{slug}", json={"content": "v2 body"})
    assert patched.status_code == 200, patched.text

    listed = client.get(f"/api/v1/documents/{slug}/revisions")
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] >= 1
    got = client.get(f"/api/v1/documents/{slug}/revisions/1")
    assert got.status_code == 200, got.text


# ---------------------------------------------------------------------------
# Sweep finding: the version routes never serve a plain row on an encrypted share
# ---------------------------------------------------------------------------

def test_a_raced_plain_version_row_is_not_served_on_an_encrypted_share(client, seed):
    """Sweep finding: on a DXE1 row the version list and the version read
    never return a plain version row (a raced leftover that survived a failed
    best-effort sweep) — its `content_text` stays unlisted.
    Mutations: either filter removed → fails."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "content_text": f"raced plain {CANARY}",
        "storage_path": None,
        "version_num": 1,
    }).execute()
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "storage_path": f"versions/{slug}/2.dxe",
        "version_num": 2,
        "enc_version": 1,
        "dek_wrapped_owner": b64url(os.urandom(60)),
        "file_size": 10,
    }).execute()

    listed = client.get(f"/api/shares/{slug}/versions", headers=unique_ip())
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    assert [v["version_num"] for v in body["versions"]] == [2]
    assert CANARY not in json.dumps(body)

    got = client.get(f"/api/shares/{slug}/versions/1", headers=unique_ip())
    assert got.status_code == 404

    # a plain share lists its plain versions as before
    plain_slug = client.post(
        "/api/publish", json={"content": f"<p>plain {CANARY}</p>"}, headers=unique_ip()
    ).json()["slug"]
    seed.adopt(plain_slug)
    client.put(f"/api/publish/{plain_slug}", json={"content": "<p>v2</p>"}, headers=unique_ip())
    plain_listed = client.get(f"/api/shares/{plain_slug}/versions", headers=unique_ip())
    assert plain_listed.status_code == 200
    assert plain_listed.json()["total"] == 1
    assert CANARY in json.dumps(plain_listed.json())


# ---------------------------------------------------------------------------
# U1/U2: the encrypted update guards its row write
# ---------------------------------------------------------------------------

def test_an_encrypted_update_losing_a_turn_off_race_answers_409_and_leaves_nothing(
    client, seed, monkeypatch
):
    """U1: a turn-off completes, then the encrypted update's row write lands:
    the update loses with 409 share_state_conflict, its snapshot row and
    container are taken down, and the turn-off's plain state stands.
    Mutations: the conditional clause removed → fails; each cleanup call
    removed → fails."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container, dek = make_container(canary=CANARY)

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_container_after_turnoff(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if (
            path.startswith(f"shares/{slug}/")
            and path.endswith(".dxe")
            and not raced["done"]
        ):
            raced["done"] = True
            # The turn-off runs to completion BEFORE this request's container
            # upload lands, so the loser's own cleanup is the only thing that
            # can take its container back down.
            r = client.put(
                f"/api/publish/{slug}",
                json={"content": "<p>turned off</p>", "encrypted": False},
                headers=unique_ip(),
            )
            assert r.status_code == 200, r.text
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_container_after_turnoff)
    lost = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert lost.status_code == 409
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text
    assert "turned off" in read.json()["content"]
    # no .dxe object under the live keys in either bucket
    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    # no version row of the loser; the turn-off's encrypted snapshot survives
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert len(versions) == 1
    assert versions[0]["enc_version"] == 1
    snap = versions[0]["storage_path"]
    assert snap == f"versions/{slug}/{versions[0]['version_num']}.dxe"
    assert html.download(snap).startswith(b"DXE1")


def test_a_turn_off_landing_after_a_completed_encrypted_update_loses(client, seed, monkeypatch):
    """U2, rewritten for one key per write: the encrypted update completes
    first, then the turn-off's row write lands — the turn-off loses with 409,
    because the update moved storage_path to its own fresh key. Its snapshot
    row and its plain upload are taken down; one version row and exactly one
    live key remain, and the update's page still reads. (On the base the
    turn-off's guard checked enc_version only, which an encrypted update
    never changed, so the turn-off won and two snapshots of one history
    stayed; one key per write makes the storage_path guard safe in every
    order, so the turn-off now loses instead — see K8.)
    Mutation: the turn-off's storage_path guard clause removed → fails
    (the turn-off would answer 200 and two version rows would remain)."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    container, dek = make_container(canary=CANARY)

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_with_race(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if (
            path.startswith(f"shares/{slug}/")
            and path.endswith(".html")
            and not raced["done"]
        ):
            raced["done"] = True
            # The encrypted update runs to completion while the turn-off
            # sits between its read and its row write.
            r = client.put(
                f"/api/encrypted/{slug}",
                files={"file": ("item.dxe", container, "application/octet-stream")},
                data={"dek_wrapped_owner": dek},
                headers=unique_ip(),
            )
            assert r.status_code == 200, r.text
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_with_race)
    turnoff = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>turned off</p>", "encrypted": False},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert turnoff.status_code == 409
    assert turnoff.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["dek_wrapped_owner"] == dek
    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text
    assert base64.b64decode(read.json()["content"]) == container
    # exactly the row's key is left under the live keys in either bucket
    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    # one version row remains (the update's snapshot); the turn-off's
    # snapshot row was discarded with its 409
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert len(versions) == 1
    assert all(v["enc_version"] == 1 for v in versions)
    assert versions[0]["storage_path"] == f"versions/{slug}/{versions[0]['version_num']}.dxe"
    assert html.download(versions[0]["storage_path"]).startswith(b"DXE1")
