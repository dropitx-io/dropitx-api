"""The retired-row race (PR 2c round 2): a content write that races a burn or
a one-time consume must not leave content on the tombstone.

T1–T7 let the retire run to completion between a writer's 410 check and its
last row write: the not-gone guard then matches nothing and the request
answers 410 with nothing stored — no object of the slug in either bucket, no
version, revision or member row from the request, and the storage usage is
what it was right after the retire. T8–T9 let the two claim-then-write v1
writers claim before the mark and store their object after the retire's
removals: the object is taken back down and the response stays 200. T10 lets
an encrypted update win its row write just before the mark: the retire's
re-read removes the new container key. T11 checks the sequential answers are
unchanged.
"""

from __future__ import annotations

import asyncio
import os
import uuid

from app.public.shares import _retire_share_content
from core.db import StorageBucket
from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url
from tests.test_storage_accounting import container, enc_share_row, used_of

NEW = "<html>ZZZZ</html>"


def slug_objects(db, slug: str) -> list[str]:
    """Every object key of `slug` in either bucket."""
    keys: list[str] = []
    for bucket in ("html-files", "shares"):
        keys += [k for k in db.storage.from_(bucket).list() or [] if slug in k]
    return keys


def _hook_save_version(monkeypatch, row: dict, *, burned: bool) -> dict:
    """Run the retire to completion right after save_version, so the writer's
    410 check has passed and its last row write is still ahead."""
    from app.public import versions as versions_module

    real = versions_module.save_version
    seen: dict = {}

    async def hooked(**kwargs):
        saved = await real(**kwargs)
        await _retire_share_content(row, burned=burned)
        seen["retired"] = True
        return saved

    monkeypatch.setattr(versions_module, "save_version", hooked)
    return seen


def _hook_container_upload(monkeypatch, row: dict, *, burned: bool) -> dict:
    """The plain → encrypted branch uploads its container, then makes its one
    guarded row write: the retire completes in between."""
    from app.internal import e2ee as e2ee_module

    real = e2ee_module._upload_container
    seen: dict = {}

    async def hooked(path, data):
        await real(path, data)
        await _retire_share_content(row, burned=burned)
        seen["retired"] = True

    monkeypatch.setattr(e2ee_module, "_upload_container", hooked)
    return seen


def _hook_save_revision(monkeypatch, row: dict, *, burned: bool) -> dict:
    """The claim-then-write v1 writers: the retire completes before the claim."""
    from app.v1 import revisions as revisions_module

    real = revisions_module.save_revision
    seen: dict = {}

    async def hooked(*args, **kwargs):
        await real(*args, **kwargs)
        await _retire_share_content(row, burned=burned)
        seen["retired"] = True

    monkeypatch.setattr(revisions_module, "save_revision", hooked)
    return seen


def _hook_storage_update(monkeypatch, row: dict, *, burned: bool) -> dict:
    """Run the retire to completion just before the route's fresh-key content
    write lands (the retire runs inside the worker thread, so it owns its own
    loop). A rewrite stores new content at shares/<slug>/<token>, so the hook
    fires on that upload, before the row write."""
    real = StorageBucket.upload
    seen: dict = {}

    def hooked(self, path, file, file_options=None):
        if path.startswith(f"shares/{row['slug']}/"):
            asyncio.run(_retire_share_content(row, burned=burned))
            seen["retired"] = True
        return real(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", hooked)
    return seen


def _assert_tombstone(db, seed, share: dict, owner_id: str, usage_after_retire: int) -> None:
    """The shared T1–T7 assertions: 410 came after the check, nothing stored."""
    row = db.table("shares").select("burned,one_time_download,download_count").eq(
        "id", share["id"]
    ).execute().data[0]
    assert row["burned"] is True, row
    assert used_of(db, owner_id) == usage_after_retire
    assert slug_objects(db, share["slug"]) == []
    assert db.table("share_versions").select("id").eq(
        "share_slug", share["slug"]
    ).execute().data == []
    assert db.table("share_revisions").select("id").eq(
        "share_id", share["id"]
    ).execute().data == []
    assert db.table("share_files").select("id").eq(
        "share_id", share["id"]
    ).execute().data == []


# ---------------------------------------------------------------------------
# T1–T3: upload-then-claim writers (the retire completes before the row write)
# ---------------------------------------------------------------------------

def test_t1_publish_update_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, body="<h1>doomed</h1>")
    db.table("shares").update({"file_size": len("<h1>doomed</h1>")}).eq("id", share["id"]).execute()

    seen = _hook_save_version(monkeypatch, share, burned=True)

    resp = client.put(
        f"/api/publish/{share['slug']}", json={"content": NEW}, headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


def test_t2_encrypted_update_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    slug = f"race{uuid.uuid4().hex[:12]}"
    old_container = container(400)
    path = f"shares/{slug}/old{uuid.uuid4().hex[:6]}.dxe"
    db.storage.from_("html-files").upload(
        path, old_container, file_options={"content-type": "application/octet-stream"},
    )
    seed.objects.append(path)
    created = db.table("shares").insert(
        {**enc_share_row(slug, owner.id, len(old_container)), "storage_path": path}
    ).execute().data[0]
    seed.shares.append(created["id"])

    seen = _hook_save_version(monkeypatch, created, burned=True)

    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container(100), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, created, owner.id, 0)


def test_t2b_plain_to_encrypted_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    """The plain → encrypted branch of the same endpoint has its own guarded
    last write; the retire completes before it too."""
    db = seed.db
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, body="<h1>plain</h1>")
    db.table("shares").update({"file_size": len("<h1>plain</h1>")}).eq("id", share["id"]).execute()

    seen = _hook_container_upload(monkeypatch, share, burned=True)

    resp = client.put(
        f"/api/encrypted/{share['slug']}",
        files={"file": ("item.dxe", container(100), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


def test_t3_version_restore_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, body="<h1>doomed</h1>")
    db.table("shares").update({"file_size": len("<h1>doomed</h1>")}).eq("id", share["id"]).execute()
    snapshot = f"versions/{share['slug']}/1.html"
    db.storage.from_("html-files").upload(
        snapshot, b"<h1>doomed</h1>", file_options={"content-type": "text/html"},
    )
    seed.objects.append(snapshot)
    db.table("share_versions").insert({
        "share_slug": share["slug"], "storage_path": snapshot, "version_num": 1,
        "content_text": "<h1>doomed</h1>", "file_size": len("<h1>doomed</h1>"),
    }).execute()

    seen = _hook_save_version(monkeypatch, share, burned=True)

    resp = client.post(
        f"/api/shares/{share['slug']}/versions/1/restore", headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


# ---------------------------------------------------------------------------
# T4–T5: claim-then-write v1 writers (the retire completes before the claim)
# ---------------------------------------------------------------------------

def _v1_document(client, seed, *, body_text: str):
    """An owner with a personal key and a v1 document holding `body_text`."""
    db = seed.db
    owner = seed.user()
    key = seed.api_key(owner, scopes=["write", "read"])
    share = seed.share(owner, body=body_text)
    db.table("shares").update({"file_size": len(body_text)}).eq("id", share["id"]).execute()
    return owner, key, share


def test_t4_v1_update_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner, key, share = _v1_document(client, seed, body_text="<h1>doomed</h1>")
    act_as(owner)

    seen = _hook_save_revision(monkeypatch, share, burned=True)

    resp = client.patch(
        f"/api/v1/documents/{share['slug']}",
        json={"content": NEW},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


def test_t5_v1_revision_restore_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner, key, share = _v1_document(client, seed, body_text="<h1>doomed</h1>")
    act_as(owner)
    # A first content write puts the original body into revision 1.
    first = client.patch(
        f"/api/v1/documents/{share['slug']}",
        json={"content": NEW},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert first.status_code == 200, first.text

    seen = _hook_save_revision(monkeypatch, share, burned=True)

    resp = client.post(
        f"/api/v1/documents/{share['slug']}/revisions/1/restore",
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


# ---------------------------------------------------------------------------
# T6–T7: write-then-update writers (the retire completes before the row write)
# ---------------------------------------------------------------------------

def test_t6_encrypt_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, body="<h1>doomed</h1>")
    db.table("shares").update({"file_size": len("<h1>doomed</h1>")}).eq("id", share["id"]).execute()

    seen = _hook_storage_update(monkeypatch, share, burned=True)

    resp = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "pw"},
        headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


def test_t7_reencrypt_racing_the_retire_stores_nothing(client, seed, monkeypatch):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, body="<h1>doomed</h1>")
    db.table("shares").update({"file_size": len("<h1>doomed</h1>")}).eq("id", share["id"]).execute()
    sealed = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "old"},
        headers=unique_ip(),
    )
    assert sealed.status_code == 200, sealed.text

    seen = _hook_storage_update(monkeypatch, share, burned=True)

    resp = client.post(
        f"/api/shares/{share['slug']}/reencrypt",
        json={"old_password": "old", "new_password": "new"},
        headers=unique_ip(),
    )
    assert seen.get("retired") is True
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "This share's content is gone"
    _assert_tombstone(db, seed, share, owner.id, 0)


# ---------------------------------------------------------------------------
# T8–T9: the claim lands before the mark, the object write after the removals
# ---------------------------------------------------------------------------

def test_t8_v1_update_claimed_then_the_object_write_raced(client, seed, monkeypatch):
    db = seed.db
    owner, key, share = _v1_document(client, seed, body_text="<h1>doomed</h1>")
    act_as(owner)

    seen = _hook_storage_update(monkeypatch, share, burned=True)

    resp = client.patch(
        f"/api/v1/documents/{share['slug']}",
        json={"content": NEW},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert seen.get("retired") is True
    # The claim succeeded, so the response is the success it was — but the
    # object it wrote after the retire's removals is taken back down.
    assert resp.status_code == 200, resp.text
    assert slug_objects(db, share["slug"]) == []
    row = db.table("shares").select("burned").eq("id", share["id"]).execute().data[0]
    assert row["burned"] is True
    assert db.table("share_revisions").select("id").eq(
        "share_id", share["id"]
    ).execute().data == []
    assert used_of(db, owner.id) == 0


def test_t9_v1_restore_claimed_then_the_object_write_raced(client, seed, monkeypatch):
    db = seed.db
    owner, key, share = _v1_document(client, seed, body_text="<h1>doomed</h1>")
    act_as(owner)
    first = client.patch(
        f"/api/v1/documents/{share['slug']}",
        json={"content": NEW},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert first.status_code == 200, first.text

    seen = _hook_storage_update(monkeypatch, share, burned=True)

    resp = client.post(
        f"/api/v1/documents/{share['slug']}/revisions/1/restore",
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert seen.get("retired") is True
    assert resp.status_code == 200, resp.text
    assert slug_objects(db, share["slug"]) == []
    row = db.table("shares").select("burned").eq("id", share["id"]).execute().data[0]
    assert row["burned"] is True
    assert db.table("share_revisions").select("id").eq(
        "share_id", share["id"]
    ).execute().data == []
    assert used_of(db, owner.id) == 0


# ---------------------------------------------------------------------------
# T10: a won row write just before the mark — the re-read removes the new key
# ---------------------------------------------------------------------------

def test_t10_retire_removes_the_container_key_a_won_write_installed(client, seed):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    slug = f"race{uuid.uuid4().hex[:12]}"
    old_container = container(400)
    old_path = f"shares/{slug}/old{uuid.uuid4().hex[:6]}.dxe"
    db.storage.from_("html-files").upload(
        old_path, old_container, file_options={"content-type": "application/octet-stream"},
    )
    seed.objects.append(old_path)
    created = db.table("shares").insert(
        {**enc_share_row(slug, owner.id, len(old_container)), "storage_path": old_path}
    ).execute().data[0]
    seed.shares.append(created["id"])

    # The encrypted update completes: its row write installs a new container
    # key and the old key goes (the burn route read the row before all this).
    won = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container(100), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert won.status_code == 200, won.text
    row_now = db.table("shares").select("storage_path").eq("id", created["id"]).execute().data[0]
    assert row_now["storage_path"] != old_path
    assert db.table("share_versions").select("id").eq(
        "share_slug", slug
    ).execute().data != []

    # The retire runs with the stale row: the re-read must catch the new
    # container key and the sweep must take every snapshot under versions/.
    asyncio.run(_retire_share_content(created, burned=True))

    assert slug_objects(db, slug) == []
    assert db.table("share_versions").select("id").eq(
        "share_slug", slug
    ).execute().data == []
    row = db.table("shares").select("burned").eq("id", created["id"]).execute().data[0]
    assert row["burned"] is True
    assert used_of(db, owner.id) == 0


# ---------------------------------------------------------------------------
# T11: in sequence nothing changes
# ---------------------------------------------------------------------------

def test_t11_sequence_answers_unchanged(client, seed):
    db = seed.db
    owner = seed.user()
    stranger = seed.user()
    burned = seed.share(owner, body="<h1>doomed</h1>")
    db.table("shares").update({"file_size": 1000}).eq("id", burned["id"]).execute()
    db.table("share_versions").delete().eq("share_slug", burned["slug"]).execute()
    db.table("share_revisions").delete().eq("share_id", burned["id"]).execute()
    db.table("shares").update({"burned": True, "content_text": None}).eq(
        "id", burned["id"]
    ).execute()

    enc_files = {"file": ("item.dxe", container(100), "application/octet-stream")}
    enc_data = {"dek_wrapped_owner": b64url(os.urandom(60))}

    act_as(stranger)
    assert client.put(
        f"/api/publish/{burned['slug']}", json={"content": NEW}, headers=unique_ip(),
    ).status_code == 403
    assert client.put(
        f"/api/encrypted/{burned['slug']}", files=enc_files, data=enc_data, headers=unique_ip(),
    ).status_code == 403
    assert client.post(
        f"/api/shares/{burned['slug']}/versions/1/restore", headers=unique_ip(),
    ).status_code == 403

    act_as(owner)
    assert client.put(
        f"/api/publish/{burned['slug']}", json={"content": NEW}, headers=unique_ip(),
    ).status_code == 410
    assert client.put(
        f"/api/encrypted/{burned['slug']}", files=enc_files, data=enc_data, headers=unique_ip(),
    ).status_code == 410
    assert client.post(
        f"/api/shares/{burned['slug']}/versions/1/restore", headers=unique_ip(),
    ).status_code == 410
    assert used_of(db, owner.id) == 0

    # A live share still updates with 200 and counts.
    live = seed.share(owner, body="<h1>live</h1>")
    db.table("shares").update({"file_size": len("<h1>live</h1>")}).eq("id", live["id"]).execute()
    resp = client.put(
        f"/api/publish/{live['slug']}", json={"content": NEW}, headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])
    # the old content lives on as the snapshot, the new content in the row
    assert used_of(db, owner.id) == len("<h1>live</h1>") + len(NEW)

    # A live one-time share (not consumed yet) still updates too.
    once = seed.share(owner, body="<h1>once</h1>")
    db.table("shares").update({
        "file_size": len("<h1>once</h1>"), "one_time_download": True, "download_count": 0,
    }).eq("id", once["id"]).execute()
    resp = client.put(
        f"/api/publish/{once['slug']}", json={"content": NEW}, headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])
