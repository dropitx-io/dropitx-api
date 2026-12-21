"""PR 3c — the leftovers of Stage 1, each with its real scenario.

A   the plain → encrypted transition keeps no page image: the first collect
    is retired right after the plain objects go (whatever step 2's outcome),
    a second collect runs before the row write, a failed page read fails the
    request before anything is removed, the other-shares scan is paged and
    bounded instead of capped at 100;
B   a page that goes away (burn, one-time download, delete, expiry, the
    expiry loop) takes its images with it;
C   writers that cannot serve a share refuse it before storing anything:
    the four new multipart refusals, the publish update of an API document,
    and the legacy encrypt/reencrypt re-read plus conditional write;
D   the lifespan: logging starts and the cleanup loop runs (D2, the real
    uvicorn run, lives in the PR report);
E   storage answers are read, the DEBUG lines print counts only, a failed
    row write is logged without its row, and the discard windows re-read;
G   a replace of the account key never becomes a create.

Hooks follow tests/test_e2ee_one_key.py and tests/test_retired_row_race.py.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import uuid

import pytest

from app.services.cleanup import cleanup_expired_shares
from core.db import QueryBuilder, StorageBucket, StorageRemoveError
from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url, make_container, object_bytes, row_of, _encrypt_slug
from tests.test_page_images import IMG_BYTES, upload_image, publish_page, img_reference, html_files
from tests.test_storage_accounting import used_of

CANARY = f"LEFT-{uuid.uuid4().hex}"
PAGE_CANARY = f"LEFTPAGE-{uuid.uuid4().hex}"


def _v1_personal_key(seed, owner) -> None:
    from app.dependencies import get_api_key
    from app.main import app

    app.dependency_overrides[get_api_key] = lambda key=seed.key_auth(owner): key


def create_api_document(client, seed, owner, content: str) -> dict:
    """A v1 document: source `api`, its object in the shares bucket."""
    _v1_personal_key(seed, owner)
    resp = client.post(
        "/api/v1/documents",
        json={"content": content, "filename": "doc.html"},
        headers=unique_ip(),
    )
    assert resp.status_code == 201, resp.text
    slug = resp.json()["slug"]
    row = seed.adopt(slug)
    return row


# ---------------------------------------------------------------------------
# A1: a failed step 3 leaves no image behind; the retry completes the work
# ---------------------------------------------------------------------------

def test_a1_failed_step3_leaves_no_image_and_the_retry_completes(client, seed, monkeypatch):
    """Mutations: the retire after step 2 dropped from the transition → fails
    (the image stays after the failed attempt); the same retire on the
    failed-step-2 path is A2's."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)

    original_delete = QueryBuilder.delete

    def delete_boom_for_versions(self):
        if self._table == "share_versions":
            raise RuntimeError("version-row delete failed")
        return original_delete(self)

    monkeypatch.setattr(QueryBuilder, "delete", delete_boom_for_versions)
    container, dek = make_container(canary=f"{PAGE_CANARY}-a1")
    first = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert first.status_code == 500, first.text
    assert first.json()["detail"] == "Failed to switch the share to encrypted; retry the request"

    # the image is already gone, object and row
    assert object_bytes(html_files(seed), img["key"]) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert rows == []
    # the row is still plain and counted alone: the hand sum is the page only
    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert used_of(seed.db, owner.id) == len(content.encode("utf-8")), used_of(seed.db, owner.id)

    retry = _encrypt_slug(client, slug, container, dek)
    assert retry.status_code == 200, retry.text
    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert object_bytes(html_files(seed), img["key"]) is None
    assert used_of(seed.db, owner.id) == len(container)


# ---------------------------------------------------------------------------
# A2: a failed step 2 in its second bucket retires the image too
# ---------------------------------------------------------------------------

def test_a2_failed_step2_second_bucket_still_retires_the_image(client, seed, monkeypatch):
    """Mutation: the retire on the failed-step-2 path dropped → fails (the
    image stays after the 500)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    row = create_api_document(client, seed, owner, content)
    slug = row["slug"]

    original_remove = StorageBucket.remove

    def remove_boom_for_html_sweep(self, paths):
        # The sweep of the shares bucket succeeds; the html-files sweep (the
        # second bucket) raises. Plain keys and thumbnails only: the container
        # drop (.dxe) and the image retire (public/uploads) pass through, so
        # both run for real on this path.
        if (
            self._bucket == "html-files"
            and not any(p.startswith("public/uploads/") for p in paths)
            and not any(p.endswith(".dxe") for p in paths)
        ):
            raise RuntimeError("sweep failed in the second bucket")
        return original_remove(self, paths)

    monkeypatch.setattr(StorageBucket, "remove", remove_boom_for_html_sweep)
    container, dek = make_container(canary=f"{PAGE_CANARY}-a2")
    first = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()

    assert first.status_code == 500, first.text
    assert first.json()["detail"] == "Failed to retire plain content"
    # the image is gone although step 2 failed
    assert object_bytes(html_files(seed), img["key"]) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert rows == []
    share = row_of(seed, slug)
    assert share["enc_version"] is None  # the row is untouched
    # the container this attempt uploaded was dropped
    assert html_files(seed).list(prefix=f"shares/{slug}/") == []

    retry = _encrypt_slug(client, slug, container, dek)
    assert retry.status_code == 200, retry.text
    assert row_of(seed, slug)["enc_version"] == 1


# ---------------------------------------------------------------------------
# A3: a failed page read (not NoSuchKey) fails the request, removes nothing
# ---------------------------------------------------------------------------

def test_a3_strict_read_failure_removes_nothing_and_the_retry_completes(
    client, seed, monkeypatch
):
    """Mutation: the transition made lenient → fails (the answer is 200 with
    the image retired although the page read failed)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)
    row = row_of(seed, slug)

    original_iter_chunks = StorageBucket.iter_chunks

    def iter_chunks_boom_for_page(self, path, chunk_size):
        if path == row["storage_path"]:
            raise RuntimeError("storage exploded")
        return original_iter_chunks(self, path, chunk_size)

    monkeypatch.setattr(
        StorageBucket, "iter_chunks", iter_chunks_boom_for_page, raising=False
    )
    container, dek = make_container(canary=f"{PAGE_CANARY}-a3")
    first = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()

    assert first.status_code == 500, first.text
    assert first.json()["detail"] == (
        "Failed to read the page before encrypting it; retry the request"
    )
    # nothing was removed: row untouched, plain object and image still there
    share = row_of(seed, slug)
    assert share["enc_version"] is None
    assert share["content_text"]
    assert object_bytes(html_files(seed), row["storage_path"]) is not None
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert html_files(seed).list(prefix=f"shares/{slug}/") == []  # container dropped

    retry = _encrypt_slug(client, slug, container, dek)
    assert retry.status_code == 200, retry.text
    assert object_bytes(html_files(seed), img["key"]) is None


# ---------------------------------------------------------------------------
# A4: a missing page object is a warning, the transition goes on
# ---------------------------------------------------------------------------

def test_a4_missing_page_object_is_a_warning_not_a_failure(client, seed):
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)
    row = row_of(seed, slug)
    html_files(seed).remove([row["storage_path"]])  # the page's object is missing

    container, dek = make_container(canary=f"{PAGE_CANARY}-a4")
    resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text
    assert row_of(seed, slug)["enc_version"] == 1


# ---------------------------------------------------------------------------
# A5: the other-shares scan reads past 100 live plain shares
# ---------------------------------------------------------------------------

def _seed_plain_share_rows(seed, owner, count: int, referencing=None, img_url=None) -> list[dict]:
    """`count` live plain rows with text columns only (no objects to read).
    The row at 1-based position `referencing` (from the newest) gets the image
    reference; the newest row is position 1."""
    rows = []
    for i in range(count):
        body = f"<p>filler {i} {CANARY}</p>"
        if referencing is not None and img_url is not None and i == count - referencing:
            body = img_reference(img_url)
        created = seed.db.table("shares").insert({
            "slug": f"left-{uuid.uuid4().hex[:12]}",
            "title": "leftover filler",
            "filename": f"f{i}.html",
            "storage_path": None,
            "mime_type": "text/html",
            "source": "upload",
            "content": body,
            "content_text": body,
            "file_size": len(body.encode("utf-8")),
            "user_id": owner.id,
            "delete_token": f"tok-{uuid.uuid4().hex}",
        }).execute().data[0]
        seed.shares.append(created["id"])
        rows.append(created)
    return rows


def test_a5_the_image_a_far_live_share_references_stays_until_that_share_goes(
    client, seed
):
    """Mutation: the 100-share cap put back → fails (the second page's
    transition keeps the image although its only referencing share is gone)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)

    # 150 live plain shares; the image is referenced only by share 140
    # (position 140 from the newest, i.e. page two of the scan).
    _seed_plain_share_rows(seed, owner, 150, referencing=140, img_url=img["url"])
    slug_a = publish_page(client, seed, owner, img_reference(img["url"]))
    content = img_reference(img["url"])

    container_a, dek_a = make_container(canary=f"{PAGE_CANARY}-a5a")
    assert _encrypt_slug(client, slug_a, container_a, dek_a).status_code == 200
    # share 140 (page two of the scan) still lives: the image stays
    assert object_bytes(html_files(seed), img["key"]) is not None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert len(rows) == 1

    # share 140 is burned; a second page with the same image goes next
    fillers = seed.db.table("shares").select("slug, content, delete_token").eq(
        "user_id", owner.id
    ).execute().data
    far = next(f for f in fillers if img["url"] in (f.get("content") or ""))
    burn = client.post(
        f"/api/shares/{far['slug']}/burn",
        json={"delete_token": far["delete_token"]},
        headers=unique_ip(),
    )
    assert burn.status_code == 200, burn.text

    slug_b = publish_page(client, seed, owner, content)
    container_b, dek_b = make_container(canary=f"{PAGE_CANARY}-a5b")
    assert _encrypt_slug(client, slug_b, container_b, dek_b).status_code == 200
    assert object_bytes(html_files(seed), img["key"]) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert rows == []


# ---------------------------------------------------------------------------
# A6: a plain publish racing inside the transition is collected too
# ---------------------------------------------------------------------------

def test_a6_a_plain_publish_landing_in_the_gap_is_collected_by_the_second_collect(
    client, seed, monkeypatch
):
    """Mutation: the second collect dropped → fails (the racing image stays)."""
    owner = seed.user()
    img1 = upload_image(client, seed, owner)
    img2 = upload_image(client, seed, owner)
    content = img_reference(img1["url"])
    slug = publish_page(client, seed, owner, content)
    row = row_of(seed, slug)
    plain_key = row["storage_path"]

    original_remove = StorageBucket.remove
    raced = {"done": False}

    def remove_then_publish_plain(self, paths):
        result = original_remove(self, paths)
        if not raced["done"] and any(p == plain_key for p in paths):
            raced["done"] = True
            # a plain publish lands in the gap: the object re-created at the
            # row's own key with a new image, the row's columns updated with it
            new_content = f"<p>{PAGE_CANARY} raced</p>{img_reference(img2['url'])}"
            seed.db.storage.from_("html-files").upload(
                plain_key, new_content.encode("utf-8"),
                file_options={"content-type": "text/html"},
            )
            seed.db.table("shares").update({
                "content": new_content,
                "content_text": new_content,
                "file_size": len(new_content.encode("utf-8")),
            }).eq("id", row["id"]).execute()
        return result

    monkeypatch.setattr(StorageBucket, "remove", remove_then_publish_plain)
    container, dek = make_container(canary=f"{PAGE_CANARY}-a6")
    resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()

    assert resp.status_code == 200, resp.text
    # both images are gone
    assert object_bytes(html_files(seed), img1["key"]) is None
    assert object_bytes(html_files(seed), img2["key"]) is None
    rows = seed.db.table("image_uploads").select("id").in_(
        "storage_path", [img1["key"], img2["key"]]
    ).execute().data
    assert rows == []
    assert used_of(seed.db, owner.id) == len(container)


# ---------------------------------------------------------------------------
# A7: the bounds — an oversize object and the 50-object budget keep keys
# ---------------------------------------------------------------------------

def test_a7_an_oversize_object_of_another_share_keeps_the_key(client, seed, caplog):
    owner = seed.user()
    img = upload_image(client, seed, owner)
    slug = publish_page(client, seed, owner, img_reference(img["url"]))

    big = b"x" * (4 * 1024 * 1024 + 1)
    other_key = f"shares/left-big-{uuid.uuid4().hex[:8]}.html"
    html_files(seed).upload(other_key, big, file_options={"content-type": "text/html"})
    big_row = seed.db.table("shares").insert({
        "slug": f"left-{uuid.uuid4().hex[:12]}",
        "filename": "big.html",
        "storage_path": other_key,
        "mime_type": "text/html",
        "source": "upload",
        "content_text": f"<p>big {CANARY}</p>",
        "user_id": owner.id,
        "delete_token": f"tok-{uuid.uuid4().hex}",
    }).execute().data[0]
    seed.shares.append(big_row["id"])

    with caplog.at_level(logging.INFO):
        container, dek = make_container(canary=f"{PAGE_CANARY}-a7")
        resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text
    # the oversize object counts as referencing: the key is kept, with its line
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert "larger than 4194304 bytes" in caplog.text
    assert "every undecided key" in caplog.text


def test_a7_past_fifty_objects_the_remaining_keys_are_kept(client, seed, caplog):
    owner = seed.user()
    img = upload_image(client, seed, owner)
    slug = publish_page(client, seed, owner, img_reference(img["url"]))

    # 51 live plain shares, each with its own small readable object that does
    # not reference the image: reading them all would exceed the budget.
    for i in range(51):
        key = f"shares/left-{uuid.uuid4().hex[:8]}.html"
        html_files(seed).upload(key, f"<p>obj {i}</p>".encode(), file_options={"content-type": "text/html"})
        obj_row = seed.db.table("shares").insert({
            "slug": f"left-{uuid.uuid4().hex[:12]}",
            "filename": f"o{i}.html",
            "storage_path": key,
            "mime_type": "text/html",
            "source": "upload",
            "content_text": f"<p>obj {i} {CANARY}</p>",
            "user_id": owner.id,
            "delete_token": f"tok-{uuid.uuid4().hex}",
        }).execute().data[0]
        seed.shares.append(obj_row["id"])

    with caplog.at_level(logging.INFO):
        container, dek = make_container(canary=f"{PAGE_CANARY}-a7b")
        resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert f"more than 50 objects to read" in caplog.text
    assert "the remaining keys are kept" in caplog.text


# ---------------------------------------------------------------------------
# B1: a page that goes away takes its images, in all five forms
# ---------------------------------------------------------------------------

def _burn(client, seed, share):
    resp = client.post(
        f"/api/shares/{share['slug']}/burn",
        json={"delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text


def _one_time_share(client, seed, owner, content):
    share = seed.share(
        owner, body=content, content=content, content_text=PAGE_CANARY,
        one_time_download=True, is_private=False,
    )
    return share


def _delete_share(client, seed, owner, share):
    act_as(owner)
    resp = client.request(
        "DELETE",
        f"/api/shares/{share['slug']}",
        json={"delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert resp.status_code in (200, 204), resp.text


def _expired_read(client, seed, owner, content):
    share = seed.share(
        owner, body=content, content=content, content_text=PAGE_CANARY,
        expires_at="2000-01-01T00:00:00+00:00", is_private=False,
    )
    resp = client.get(f"/api/shares/{share['slug']}/content", headers=unique_ip())
    assert resp.status_code == 410, resp.text
    return share


def _expiry_loop(client, seed, owner, content):
    share = seed.share(
        owner, body=content, content=content, content_text=PAGE_CANARY,
        expires_at="2000-01-01T00:00:00+00:00",
    )
    deleted = asyncio.run(cleanup_expired_shares())
    assert deleted >= 1
    return share


@pytest.mark.parametrize("manner", ["burn", "one_time", "delete", "expired_read", "expiry_loop"])
def test_b1_a_page_that_goes_away_takes_its_image(client, seed, manner):
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    if manner == "burn":
        share = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)
        _burn(client, seed, share)
    elif manner == "one_time":
        share = _one_time_share(client, seed, owner, content)
        act_as(None)
        resp = client.get(f"/api/shares/{share['slug']}/content", headers=unique_ip())
        assert resp.status_code == 200, resp.text
    elif manner == "delete":
        share = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)
        _delete_share(client, seed, owner, share)
    elif manner == "expired_read":
        share = _expired_read(client, seed, owner, content)
    else:
        share = _expiry_loop(client, seed, owner, content)

    # the share's own content and its image are both gone
    assert object_bytes(html_files(seed), share["storage_path"]) is None
    assert object_bytes(html_files(seed), img["key"]) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert rows == []
    if manner in ("delete", "expired_read", "expiry_loop"):
        assert seed.db.table("shares").select("id").eq("id", share["id"]).execute().data == []


def test_b2_a_shared_image_stays_until_the_last_page_goes(client, seed):
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    page1 = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)
    page2 = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)

    _burn(client, seed, page1)
    assert object_bytes(html_files(seed), img["key"]) is not None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert len(rows) == 1

    _delete_share(client, seed, owner, page2)
    assert object_bytes(html_files(seed), img["key"]) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", img["key"]).execute().data
    assert rows == []


def test_b3_a_failing_retire_never_fails_the_delete(client, seed, caplog, monkeypatch):
    """Mutation: the retire call dropped from delete_share_row → fails (no
    warning is logged and the image stays)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    share = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)

    from app.internal import page_images as page_images_module

    async def retire_boom(client_, row_, keys_):
        raise RuntimeError("retire exploded")

    monkeypatch.setattr(page_images_module, "retire_page_images", retire_boom)
    with caplog.at_level(logging.WARNING):
        _delete_share(client, seed, owner, share)

    assert seed.db.table("shares").select("id").eq("id", share["id"]).execute().data == []
    assert any(
        "Failed to retire the page images" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


# ---------------------------------------------------------------------------
# C1: the four writers refuse a multipart share before anything is stored
# ---------------------------------------------------------------------------

def test_c1_the_four_writers_refuse_a_multipart_share(client, seed, monkeypatch):
    owner = seed.user()
    share = seed.share(owner)
    seed.file_row(share, "a.html")
    seed.file_row(share, "b.html")
    slug = share["slug"]

    members_before = seed.db.table("share_files").select("*").eq("share_id", share["id"]).execute().data
    used_before = used_of(seed.db, owner.id)
    objects_before = {
        bucket: seed.db.storage.from_(bucket).list(prefix=f"shares/{slug}")
        for bucket in ("html-files",)
    }
    member_bytes_before = {
        f["storage_path"]: object_bytes(html_files(seed), f["storage_path"])
        for f in members_before
    }

    _v1_personal_key(seed, owner)
    patch = client.patch(
        f"/api/v1/documents/{slug}",
        json={"content": "<p>rewritten</p>"},
    )
    assert patch.status_code == 409, patch.text
    assert patch.json()["detail"]["code"] == "multipart_share_unsupported"

    restore = client.post(f"/api/v1/documents/{slug}/revisions/1/restore", json={})
    assert restore.status_code == 409, restore.text
    assert restore.json()["detail"]["code"] == "multipart_share_unsupported"

    act_as(None)
    encrypt = client.post(
        f"/api/shares/{slug}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert encrypt.status_code == 409, encrypt.text
    assert encrypt.json()["detail"]["code"] == "multipart_share_unsupported"

    reencrypt = client.post(
        f"/api/shares/{slug}/reencrypt",
        json={
            "old_password": "pw-" + CANARY,
            "new_password": "pw2-" + CANARY,
            "delete_token": share["delete_token"],
        },
        headers=unique_ip(),
    )
    assert reencrypt.status_code == 409, reencrypt.text
    assert reencrypt.json()["detail"]["code"] == "multipart_share_unsupported"

    # nothing changed: members, their bytes, the usage
    members_now = seed.db.table("share_files").select("*").eq("share_id", share["id"]).execute().data
    assert members_now == members_before
    assert used_of(seed.db, owner.id) == used_before
    for path, body in member_bytes_before.items():
        assert object_bytes(html_files(seed), path) == body
    assert html_files(seed).list(prefix=f"shares/{slug}") == objects_before["html-files"]
    share_now = row_of(seed, slug)
    assert share_now["encrypted"] is False
    assert share_now["content_text"] == share["content_text"]

    # a single-file share answers as before
    single = create_api_document(client, seed, owner, "<p>solo page</p>")
    patched = client.patch(
        f"/api/v1/documents/{single['slug']}",
        json={"content": "<p>solo page 2</p>"},
    )
    assert patched.status_code == 200, patched.text
    solo = seed.share(owner, body="<p>solo</p>", content="<p>solo</p>", content_text="solo")
    act_as(None)
    solo_encrypt = client.post(
        f"/api/shares/{solo['slug']}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": solo["delete_token"]},
        headers=unique_ip(),
    )
    assert solo_encrypt.status_code == 200, solo_encrypt.text


# ---------------------------------------------------------------------------
# C2: PUT /api/publish/{slug} refuses an API document
# ---------------------------------------------------------------------------

def test_c2_publish_update_refuses_an_api_document(client, seed):
    owner = seed.user()
    doc = create_api_document(client, seed, owner, f"<p>{CANARY} v1 body</p>")
    slug = doc["slug"]

    used_before = used_of(seed.db, owner.id)
    objects_shares_before = seed.db.storage.from_("shares").list(prefix=f"{owner.id}/")
    assert objects_shares_before == [doc["storage_path"]]

    act_as(owner)
    refused = client.put(
        f"/api/publish/{slug}",
        json={"content": f"<p>{CANARY} editor rewrite</p>"},
        headers=unique_ip(),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "api_document_unsupported"
    assert refused.json()["detail"]["message"] == "Edit this document through the v1 API"

    # nothing stored in either bucket, the row and the usage unchanged
    assert seed.db.storage.from_("shares").list(prefix=f"{owner.id}/") == objects_shares_before
    assert html_files(seed).list(prefix=f"shares/{slug}") == []
    now = row_of(seed, slug)
    assert now["file_size"] == doc["file_size"]
    assert now["content_text"] == doc["content_text"]
    assert used_of(seed.db, owner.id) == used_before

    # an editor page and an upload still answer 200
    editor_slug = publish_page(client, seed, owner, "<p>editor page</p>")
    ok_editor = client.put(
        f"/api/publish/{editor_slug}",
        json={"content": "<p>editor page 2</p>"},
        headers=unique_ip(),
    )
    assert ok_editor.status_code == 200, ok_editor.text
    upload = seed.share(owner, body="<p>upload</p>", content="<p>upload</p>", content_text="up")
    ok_upload = client.put(
        f"/api/publish/{upload['slug']}",
        json={"content": "<p>upload 2</p>"},
        headers=unique_ip(),
    )
    assert ok_upload.status_code == 200, ok_upload.text


# ---------------------------------------------------------------------------
# C3: the legacy writers re-read and write conditionally
# ---------------------------------------------------------------------------

def _plain_password_share(client, seed, owner):
    """A really encrypted legacy share (the encrypt endpoint made it) and its row."""
    share = seed.share(owner, body="<p>legacy page</p>", content="<p>legacy page</p>", content_text="legacy page")
    resp = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    return share


def _touch_row(seed, share):
    """An owner write outside this request: the trigger stamps updated_at."""
    seed.db.table("shares").update({
        "content_text": "edited behind the request's back",
    }).eq("id", share["id"]).execute()


def test_c3_encrypt_row_changed_before_the_reread_refuses_with_nothing_stored(
    client, seed, monkeypatch
):
    """Mutations: the re-read dropped from encrypt_share → fails (the request
    answers 200 and stores); the conditional write dropped → killed by the
    during-the-upload case below."""
    owner = seed.user()
    share = seed.share(owner, body="<p>page</p>", content="<p>page</p>", content_text="page")
    row = row_of(seed, share["slug"])
    original_download = StorageBucket.download

    def download_and_touch(self, path):
        result = original_download(self, path)
        _touch_row(seed, share)
        return result

    monkeypatch.setattr(StorageBucket, "download", download_and_touch)
    before_bytes = object_bytes(html_files(seed), row["storage_path"])
    resp = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    monkeypatch.undo()

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "share_state_conflict"
    # nothing stored: the object is the plaintext it was
    assert object_bytes(html_files(seed), row["storage_path"]) == before_bytes
    now = row_of(seed, share["slug"])
    assert now["encrypted"] is False


def test_c3_encrypt_row_changed_during_the_upload_answers_409(client, seed, monkeypatch):
    owner = seed.user()
    share = seed.share(owner, body="<p>page</p>", content="<p>page</p>", content_text="page")
    row = row_of(seed, share["slug"])
    original_update = StorageBucket.update

    def update_and_touch(self, path, file, file_options=None):
        result = original_update(self, path, file, file_options)
        _touch_row(seed, share)
        return result

    monkeypatch.setattr(StorageBucket, "update", update_and_touch)
    resp = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    monkeypatch.undo()

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "share_state_conflict"
    now = row_of(seed, share["slug"])
    assert now["encrypted"] is False  # the row write matched nothing


def test_c3_encrypt_without_a_race_answers_200(client, seed):
    owner = seed.user()
    share = seed.share(owner, body="<p>page</p>", content="<p>page</p>", content_text="page")
    resp = client.post(
        f"/api/shares/{share['slug']}/encrypt",
        json={"password": "pw-" + CANARY, "delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    assert row_of(seed, share["slug"])["encrypted"] is True


def test_c3_reencrypt_row_changed_before_the_reread_refuses(client, seed, monkeypatch):
    """Mutations: the re-read or the conditional write dropped from
    reencrypt_share → fails (200 where a 409 is due)."""
    owner = seed.user()
    share = _plain_password_share(client, seed, owner)
    row = row_of(seed, share["slug"])
    original_download = StorageBucket.download

    def download_and_touch(self, path):
        result = original_download(self, path)
        _touch_row(seed, share)
        return result

    monkeypatch.setattr(StorageBucket, "download", download_and_touch)
    before_bytes = object_bytes(html_files(seed), row["storage_path"])
    resp = client.post(
        f"/api/shares/{share['slug']}/reencrypt",
        json={
            "old_password": "pw-" + CANARY,
            "new_password": "pw2-" + CANARY,
            "delete_token": share["delete_token"],
        },
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "share_state_conflict"
    assert object_bytes(html_files(seed), row["storage_path"]) == before_bytes


def test_c3_reencrypt_row_changed_during_the_upload_answers_409(client, seed, monkeypatch):
    owner = seed.user()
    share = _plain_password_share(client, seed, owner)
    original_update = StorageBucket.update

    def update_and_touch(self, path, file, file_options=None):
        result = original_update(self, path, file, file_options)
        _touch_row(seed, share)
        return result

    monkeypatch.setattr(StorageBucket, "update", update_and_touch)
    resp = client.post(
        f"/api/shares/{share['slug']}/reencrypt",
        json={
            "old_password": "pw-" + CANARY,
            "new_password": "pw2-" + CANARY,
            "delete_token": share["delete_token"],
        },
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "share_state_conflict"


def test_c3_reencrypt_without_a_race_answers_200(client, seed):
    owner = seed.user()
    share = _plain_password_share(client, seed, owner)
    resp = client.post(
        f"/api/shares/{share['slug']}/reencrypt",
        json={
            "old_password": "pw-" + CANARY,
            "new_password": "pw2-" + CANARY,
            "delete_token": share["delete_token"],
        },
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# D1: the lifespan, driven directly
# ---------------------------------------------------------------------------

async def test_d1_startup_runs_logging_and_the_cleanup_loop(monkeypatch):
    import asyncio
    from app.main import lifespan

    calls = {"setup": 0, "loops": 0, "disk": 0}

    def fake_setup(*args, **kwargs):
        calls["setup"] += 1

    async def fake_cleanup_loop():
        calls["loops"] += 1
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            calls["cancelled"] = True
            raise

    async def fake_disk_loop():
        calls["disk"] += 1
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            calls["disk_cancelled"] = True
            raise

    monkeypatch.setattr("core.logging_config.setup_logging", fake_setup)
    monkeypatch.setattr("app.services.cleanup.run_cleanup_loop", fake_cleanup_loop)
    monkeypatch.setattr("app.services.disk_watch.run_disk_watch_loop", fake_disk_loop)

    saved = os.environ.pop("PYTEST_CURRENT_URL", None)
    try:
        before = set(asyncio.all_tasks())
        async with lifespan(None):
            now = set(asyncio.all_tasks()) - before - {asyncio.current_task()}
            assert calls["setup"] == 1
            assert len(now) == 2, now
            await asyncio.sleep(0)
            assert calls["loops"] == 1
            assert calls["disk"] == 1
        assert calls.get("cancelled") is True
        assert calls.get("disk_cancelled") is True
    finally:
        if saved is not None:
            os.environ["PYTEST_CURRENT_URL"] = saved


async def test_d1_under_pytest_neither_runs(monkeypatch):
    import asyncio
    from app.main import lifespan

    calls = {"setup": 0, "loops": 0}

    def fake_setup(*args, **kwargs):
        calls["setup"] += 1

    async def fake_cleanup_loop():
        calls["loops"] += 1
        await asyncio.sleep(3600)

    monkeypatch.setattr("core.logging_config.setup_logging", fake_setup)
    monkeypatch.setattr("app.services.cleanup.run_cleanup_loop", fake_cleanup_loop)

    os.environ["PYTEST_CURRENT_URL"] = "tests/test_stage1_leftovers.py"
    try:
        before = set(asyncio.all_tasks())
        async with lifespan(None):
            now = set(asyncio.all_tasks()) - before - {asyncio.current_task()}
            assert calls["setup"] == 0
            assert calls["loops"] == 0
            assert now == set()
    finally:
        os.environ.pop("PYTEST_CURRENT_URL", None)


# ---------------------------------------------------------------------------
# E1: the delete_objects answer is read
# ---------------------------------------------------------------------------

def test_e1_a_delete_objects_answer_with_errors_raises_with_the_keys():
    class FakeS3:
        def __init__(self, answer):
            self.answer = answer
            self.calls = []

        def delete_objects(self, **kwargs):
            self.calls.append(kwargs)
            return self.answer

    bucket = StorageBucket("html-files")
    ok = FakeS3({"Errors": []})
    bucket._client = lambda: ok
    assert bucket.remove(["a", "b"]) == {"paths": ["a", "b"]}
    assert ok.calls[0]["Bucket"] == "html-files"

    bad_answer = {
        "Errors": [
            {"Key": "gone-a", "Code": "AccessDenied", "Message": "Access Denied"},
            {"Key": "gone-b", "Code": "AccessDenied", "Message": "Access Denied"},
        ]
    }
    bad = FakeS3(bad_answer)
    bucket._client = lambda: bad
    with pytest.raises(StorageRemoveError) as ei:
        bucket.remove(["gone-a", "gone-b"])
    assert ei.value.bucket == "html-files"
    assert ei.value.failed_keys == ["gone-a", "gone-b"]


# ---------------------------------------------------------------------------
# E2: the DEBUG lines print the SQL text and the parameter count only
# ---------------------------------------------------------------------------

def test_e2_debug_lines_hold_the_sql_and_the_count_never_a_value(client, seed, caplog):
    owner = seed.user()
    canary = f"E2-{uuid.uuid4().hex}"

    with caplog.at_level(logging.DEBUG):
        # insert: the canary rides in every value of the row
        created = seed.db.table("shares").insert({
            "slug": f"left-{uuid.uuid4().hex[:12]}",
            "title": canary,
            "content_text": canary,
            "storage_path": f"shares/{canary}.html",
            "mime_type": "text/html",
            "source": "upload",
            "user_id": owner.id,
            "delete_token": canary,
        }).execute().data[0]
        seed.shares.append(created["id"])
        # select: the canary rides in the filter value
        seed.db.table("shares").select("*").eq("delete_token", canary).execute()
        # update: the canary rides in the set value and the filter value
        seed.db.table("shares").update({"title": canary}).eq("user_id", owner.id).execute()

    sql_records = [
        r for r in caplog.records
        if r.name == "core.db" and "SQL:" in r.getMessage()
    ]
    by_kind = {}
    for r in sql_records:
        msg = r.getMessage()
        kind = msg.split("SQL: ", 1)[1].split(" ", 1)[0]
        by_kind[kind] = msg
    assert {"SELECT", "INSERT", "UPDATE"} <= set(by_kind), sorted(by_kind)
    for kind, msg in by_kind.items():
        assert re.search(r"PARAMS: \d+$", msg), (kind, msg[-120:])
    assert canary not in caplog.text
    for r in sql_records:
        assert canary not in r.getMessage()


# ---------------------------------------------------------------------------
# E3: a failed row write is logged without its row
# ---------------------------------------------------------------------------

def test_e3_a_check_violation_is_logged_as_class_and_sqlstate(client, seed, caplog, monkeypatch):
    """Mutation: a value put back into the DEBUG line, or the message printed
    again in the formatters → fails (the canary appears)."""
    owner = seed.user()
    _v1_personal_key(seed, owner)

    # A CHECK violation on a share row write, forced on the insert a v1
    # create makes: asyncpg's error carries the whole failing row in its
    # message, like the database's DETAIL for a real CHECK violation.
    import asyncpg
    from core.db import QueryBuilder

    original_insert = QueryBuilder._do_insert

    async def insert_check_boom(self, conn):
        exc = asyncpg.CheckViolationError(
            "new row for relation \"shares\" violates check constraint "
            "\"shares_e2ee_ciphertext_only\"",
        )
        # the attributes exactly as asyncpg sets them on a real error
        exc.sqlstate = "23514"
        exc.constraint_name = "shares_e2ee_ciphertext_only"
        exc.detail = f"Failing row contains ({CANARY}, {CANARY}, secret)."
        raise exc

    monkeypatch.setattr(QueryBuilder, "_do_insert", insert_check_boom)
    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            "/api/v1/documents",
            json={"content": f"<p>{CANARY} secret body</p>"},
            headers=unique_ip(),
        )
    monkeypatch.undo()
    assert resp.status_code == 500, resp.text

    failures = [
        r for r in caplog.records
        if r.levelno >= logging.ERROR and "Share insert failed" in r.getMessage()
    ]
    assert failures, [r.getMessage() for r in caplog.records]
    line = failures[0].getMessage()
    assert "CheckViolationError" in line
    assert "SQLSTATE 23514" in line
    assert CANARY not in line
    assert "Failing row" not in line
    assert "violates check constraint" not in line
    # the sanitizer prints the constraint name from the real attribute
    from core.logging_config import JSONFormatter as _JSONF
    forced = asyncpg.CheckViolationError("check constraint violated")
    forced.sqlstate = "23514"
    forced.constraint_name = "shares_e2ee_ciphertext_only"
    assert "constraint shares_e2ee_ciphertext_only" in _JSONF().formatException(
        (type(forced), forced, forced.__traceback__)
    )

    # the formatters print the same shape for a database error and, for any
    # other exception, what they printed before
    import sys
    from core.logging_config import JSONFormatter, ReadableFormatter

    try:
        raise RuntimeError("plain failure " + CANARY)
    except RuntimeError as plain:
        ei = sys.exc_info()
        assert CANARY in JSONFormatter().formatException(ei)
        assert CANARY in ReadableFormatter().formatException(ei)

    async def raise_check():
        # a real CHECK violation, straight at the schema: enc_version set
        # beside content_text is refused by shares_e2ee_ciphertext_only
        from core.supabase import get_admin_client
        real = get_admin_client()
        uid = f"e3-{uuid.uuid4().hex[:10]}"
        real.table("auth.users").insert({"id": uid, "email": uid + "@example.com"}).execute()
        try:
            real.table("shares").insert({
                "slug": f"left-{uuid.uuid4().hex[:12]}",
                "user_id": uid,
                "encrypted": True,
                "enc_version": 1,
                "content_text": f"{CANARY} ciphertext row",
            }).execute()
        finally:
            real.table("auth.users").delete().eq("id", uid).execute()

    try:
        asyncio.run(raise_check())
        raise AssertionError("the CHECK did not fire")
    except Exception as db_exc:
        ei = sys.exc_info()
        assert getattr(db_exc, "sqlstate", None) == "23514"
        assert CANARY not in JSONFormatter().formatException(ei)
        assert CANARY not in ReadableFormatter().formatException(ei)
        formatted = JSONFormatter().formatException(ei)
        assert "CheckViolationError" in formatted
        assert "SQLSTATE 23514" in formatted
        # the name comes from the attribute asyncpg really sets
        assert getattr(db_exc, "constraint_name", "") in formatted


# ---------------------------------------------------------------------------
# E4: the discard windows re-read
# ---------------------------------------------------------------------------

class _FailOnceSelectClient:
    """Wraps the real client; the first share_versions SELECT fails once.

    The check runs when execute() is called (not when table() returns), so a
    delete builder — whose _op is still the select default at table() time —
    is never intercepted."""

    def __init__(self, real, table_name):
        self._real = real
        self._table_name = table_name
        self.failed = False

    def table(self, name):
        builder = self._real.table(name)
        if name == self._table_name and not self.failed:
            original_execute = builder.execute

            def execute(*args, **kwargs):
                if getattr(builder, "_op", None) == "select" and not self.failed:
                    self.failed = True
                    raise RuntimeError("transient read failure")
                return original_execute(*args, **kwargs)

            builder.execute = execute
        return builder

    def __getattr__(self, item):
        return getattr(self._real, item)


def test_e4_a_failing_reread_runs_again_and_the_object_is_removed(client, seed):
    owner = seed.user()
    slug = f"left-{uuid.uuid4().hex[:10]}"
    path = f"versions/{slug}/1.html"
    html_files(seed).upload(path, b"<p>snapshot</p>", file_options={"content-type": "text/html"})

    real = seed.db
    flaky = _FailOnceSelectClient(real, "share_versions")
    from app.public.versions import _discard_saved_version
    asyncio.run(_discard_saved_version(
        flaky, {"id": str(uuid.uuid4()), "storage_path": path},
    ))
    assert flaky.failed is True
    assert object_bytes(html_files(seed), path) is None  # removed after read 2


def test_e4_a_row_landing_on_a_removed_key_reads_null(client, seed, monkeypatch):
    owner = seed.user()
    share = seed.share(owner, body="<p>live page</p>", content="<p>live page</p>", content_text="live")
    slug = share["slug"]
    path = f"versions/{slug}/2.html"
    html_files(seed).upload(path, b"<p>snapshot</p>", file_options={"content-type": "text/html"})

    original_remove = StorageBucket.remove

    def remove_and_land_a_row(self, paths):
        if path in paths:
            # a writer lands a version row naming this key while the removal
            # is in flight
            seed.db.table("share_versions").insert({
                "share_slug": slug,
                "version_num": 99,
                "storage_path": path,
                "file_size": 14,
            }).execute()
        return original_remove(self, paths)

    monkeypatch.setattr(StorageBucket, "remove", remove_and_land_a_row)
    from app.public.versions import _discard_saved_version
    asyncio.run(_discard_saved_version(
        seed.db, {"id": str(uuid.uuid4()), "storage_path": path},
    ))
    monkeypatch.undo()

    landed = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert len(landed) == 1
    assert landed[0]["storage_path"] is None


# ---------------------------------------------------------------------------
# G1: a replace of the account key never becomes a create
# ---------------------------------------------------------------------------

def test_g1_a_replace_with_no_row_answers_409_and_stores_nothing(client, seed):
    """Mutation: the refusal in the create branch dropped → fails (201 and a
    row created from the replace's body)."""
    owner = seed.user()
    act_as(owner)
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    refused = client.put(
        "/api/account/key",
        json={**body, "prev_updated_at": "2026-12-16T00:00:00+00:00"},
        headers=unique_ip(),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {"code": "account_key_conflict"}
    rows = seed.db.table("account_keys").select("*").eq("user_id", owner.id).execute().data
    assert rows == []  # nothing was stored

    # the same body without prev_updated_at is a setup: 201, the row equals it
    created = client.put("/api/account/key", json=body, headers=unique_ip())
    assert created.status_code == 201, created.text
    stored = seed.db.table("account_keys").select("*").eq("user_id", owner.id).execute().data
    assert len(stored) == 1
    assert stored[0]["salt"] == body["salt"]
    assert stored[0]["mk_wrapped_pass"] == body["mk_wrapped_pass"]
    assert stored[0]["mk_wrapped_recovery"] == body["mk_wrapped_recovery"]


# ---------------------------------------------------------------------------
# Round 2 (review of PR #38): the log rule on the server's own path, and the
# smaller truths the review measured
# ---------------------------------------------------------------------------

R2CANARY = f"ROWVAL-{uuid.uuid4().hex}"

_SHARED_TS = "2026-12-16T00:00:00+00:00"


def _db_error_with_row():
    """An asyncpg-shaped error whose message carries the failing row, the way
    the database's DETAIL does for a CHECK violation."""
    import asyncpg

    exc = asyncpg.CheckViolationError(
        f'new row for relation "shares" violates check constraint "shares_e2ee_ciphertext_only"'
    )
    exc.sqlstate = "23514"
    exc.constraint_name = "shares_e2ee_ciphertext_only"
    exc.detail = f"Failing row contains ({R2CANARY}, {R2CANARY}, secret)."
    return exc


def _snapshot_logging_state():
    snap = {
        "root_level": logging.getLogger().level,
        "root_handlers": list(logging.getLogger().handlers),
    }
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        snap[name] = (list(lg.handlers), lg.level, lg.propagate)
    return snap


def _restore_logging_state(snap):
    root = logging.getLogger()
    root.setLevel(snap["root_level"])
    root.handlers[:] = snap["root_handlers"]
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        handlers, level, propagate = snap[name]
        lg = logging.getLogger(name)
        lg.handlers[:] = handlers
        lg.setLevel(level)
        lg.propagate = propagate


def test_r1_the_servers_error_logger_prints_no_row_after_the_lifespan_setup():
    """Control: with uvicorn's own logging config alone, a database error
    logged on uvicorn.error prints its failing row on stderr. After the same
    setup the lifespan runs (setup_logging + the uvicorn handler sanitizer),
    neither stream holds the row; the class name and the SQLSTATE are there.
    The logging state is snapshotted and restored, so the suite's own log
    capture survives this test (run the log-rule files after it: item 1.2).
    """
    import io
    import logging.config
    from uvicorn.config import LOGGING_CONFIG
    from core.logging_config import sanitize_uvicorn_error_handler, setup_logging

    snapshot = _snapshot_logging_state()
    saved_out, saved_err = sys.stdout, sys.stderr
    try:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        sys.stdout, sys.stderr = out_buf, err_buf
        logging.config.dictConfig(LOGGING_CONFIG)
        logger = logging.getLogger("uvicorn.error")

        # control: without the lifespan's setup, the row reaches stderr
        try:
            raise _db_error_with_row()
        except Exception:
            logger.error("Exception in ASGI application", exc_info=True)
        assert R2CANARY in err_buf.getvalue()

        # the lifespan's setup
        setup_logging(level="INFO")
        sanitize_uvicorn_error_handler()
        err_buf.seek(0)
        err_buf.truncate(0)
        out_buf.seek(0)
        out_buf.truncate(0)

        # (a) a database error, (b) an ordinary exception raised from one
        try:
            raise _db_error_with_row()
        except Exception:
            logger.error("Exception in ASGI application", exc_info=True)
        try:
            raise _db_error_with_row()
        except Exception as cause:
            try:
                raise RuntimeError("wrapped the database error")
            except RuntimeError:
                logger.error("Exception in ASGI application", exc_info=True)

        text_err, text_out = err_buf.getvalue(), out_buf.getvalue()
        assert R2CANARY not in text_err
        assert R2CANARY not in text_out
        assert "CheckViolationError" in text_err
        assert "SQLSTATE 23514" in text_err
    finally:
        sys.stdout, sys.stderr = saved_out, saved_err
        _restore_logging_state(snapshot)


def test_r2_a_database_error_lower_in_the_chain_prints_no_row():
    """Both chain kinds: a database error that is the cause (raised `from`) or
    the context (raised inside the except) of the logged exception prints as
    its one safe line, never its row. An ordinary chain prints both
    tracebacks, as before."""
    import sys

    from core.logging_config import JSONFormatter

    # (a) the database error is the cause
    try:
        try:
            raise _db_error_with_row()
        except Exception as cause:
            raise RuntimeError("outer failed") from cause
    except RuntimeError:
        text = JSONFormatter().formatException(sys.exc_info())
    assert R2CANARY not in text
    assert "CheckViolationError" in text
    assert "SQLSTATE 23514" in text
    # when a database error is in the chain, only its one safe line prints —
    # the outer traceback, whose shape is ordinary, is suppressed

    # (b) the database error is the context
    try:
        try:
            raise _db_error_with_row()
        except Exception:
            raise RuntimeError("outer failed")
    except RuntimeError:
        text = JSONFormatter().formatException(sys.exc_info())
    assert R2CANARY not in text
    assert "CheckViolationError" in text
    assert "SQLSTATE 23514" in text

    # an ordinary chain prints both tracebacks, as before
    marker_a, marker_b = f"FIRST-{uuid.uuid4().hex}", f"SECOND-{uuid.uuid4().hex}"
    try:
        try:
            raise RuntimeError(f"the first failure {marker_a}")
        except RuntimeError:
            raise RuntimeError(f"the second failure {marker_b}")
    except RuntimeError:
        text = JSONFormatter().formatException(sys.exc_info())
    assert marker_a in text
    assert marker_b in text


def test_r4_a_failed_account_key_replace_answers_json_and_logs_no_row(
    client, seed, caplog, monkeypatch
):
    """Mutation: the handler removed at the account-key write → fails (the
    answer is not the JSON 500)."""
    owner = seed.user()
    act_as(owner)
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    created = client.put("/api/account/key", json=body, headers=unique_ip())
    assert created.status_code == 201, created.text

    from core.db import QueryBuilder

    original_update = QueryBuilder._do_update

    async def update_boom_for_account_keys(self, conn):
        if self._table == "account_keys":
            raise _db_error_with_row()
        return await original_update(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_update", update_boom_for_account_keys)
    with caplog.at_level(logging.DEBUG):
        replaced = client.put(
            "/api/account/key",
            json={**body, "salt": b64url(os.urandom(16)),
                  "prev_updated_at": created.json()["updated_at"]},
            headers=unique_ip(),
        )
    monkeypatch.undo()

    assert replaced.status_code == 500, replaced.text
    assert replaced.json()["detail"] == "Failed to update account key"
    assert R2CANARY not in caplog.text
    # nothing was stored: the row still holds the created values
    stored = seed.db.table("account_keys").select("*").eq("user_id", owner.id).execute().data
    assert len(stored) == 1
    assert stored[0]["salt"] == body["salt"]


def test_r4_a_failed_password_write_answers_json_and_logs_no_row(
    client, seed, caplog, monkeypatch
):
    """Mutation: the handler removed at the set_password write → fails (the
    answer is not the JSON 500)."""
    owner = seed.user()
    share = seed.share(owner)
    act_as(owner)

    from core.db import QueryBuilder

    original_update = QueryBuilder._do_update

    async def update_boom_for_shares(self, conn):
        if self._table == "shares":
            raise _db_error_with_row()
        return await original_update(self, conn)

    monkeypatch.setattr(QueryBuilder, "_do_update", update_boom_for_shares)
    with caplog.at_level(logging.DEBUG):
        resp = client.post(
            f"/api/shares/{share['slug']}/set-password",
            json={"password": "pw-" + R2CANARY, "delete_token": share["delete_token"]},
            headers=unique_ip(),
        )
    monkeypatch.undo()

    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Failed to update share"
    assert R2CANARY not in caplog.text
    # nothing was stored
    row = row_of(seed, share["slug"])
    assert row["password_hash"] is None


def test_r5_a_missing_object_is_one_warning_without_a_traceback(
    client, seed, caplog
):
    """Mutation: a traceback put back on the missing-key warning, or the
    per-key warnings restored → fails (a record carries a traceback, or more
    than one warning fires)."""
    owner = seed.user()
    slug = publish_page(client, seed, owner, "<p>plain v1</p>")
    # a second plain publish: the page's object and one snapshot exist, and
    # step 2 of the transition removes both
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain v2</p>"},
        headers=unique_ip(),
    ).status_code == 200

    with caplog.at_level(logging.INFO):
        container, dek = make_container(canary=f"{PAGE_CANARY}-r5")
        resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text

    missing = [
        r for r in caplog.records
        if "page images" in r.getMessage() and "are missing" in r.getMessage()
    ]
    assert len(missing) == 1, [r.getMessage() for r in caplog.records]
    assert missing[0].exc_info is None
    assert missing[0].exc_text is None
    # the warning names the slug and the missing keys
    assert f"slug={slug}" in missing[0].getMessage()
    # the page's own object was removed, so it is one of the named keys
    assert "shares/" in missing[0].getMessage()


def test_r6_an_encrypted_rows_removals_download_nothing(client, seed, monkeypatch):
    """Mutation: the encrypted-row skip removed from collect_page_images →
    fails (the delete, the burn or the expired read downloads the
    container)."""
    owner = seed.user()
    act_as(owner)

    downloads: list[str] = []
    streamed: list[str] = []
    from core.db import StorageBucket

    original_download = StorageBucket.download
    original_iter_chunks = getattr(StorageBucket, "iter_chunks", None)

    def download_counting(self, path):
        downloads.append(path)
        return original_download(self, path)

    def iter_chunks_counting(self, path, chunk_size):
        streamed.append(path)
        return original_iter_chunks(self, path, chunk_size)

    monkeypatch.setattr(StorageBucket, "download", download_counting)
    monkeypatch.setattr(
        StorageBucket, "iter_chunks", iter_chunks_counting, raising=False
    )

    # delete of an encrypted share
    container, dek = make_container(canary=f"{PAGE_CANARY}-r6a")
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek, "delete_token": f"tok-{uuid.uuid4().hex}"},
        headers=unique_ip(),
    )
    assert created.status_code == 200, created.text
    enc1 = seed.adopt(created.json()["slug"])
    deleted = client.request(
        "DELETE",
        f"/api/shares/{enc1['slug']}",
        json={"delete_token": enc1["delete_token"]},
        headers=unique_ip(),
    )
    assert deleted.status_code in (200, 204), deleted.text
    assert seed.db.table("shares").select("id").eq("id", enc1["id"]).execute().data == []
    assert downloads == [] and streamed == [], (downloads, streamed)

    # burn of an encrypted share
    container, dek = make_container(canary=f"{PAGE_CANARY}-r6b")
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek, "delete_token": f"tok-{uuid.uuid4().hex}"},
        headers=unique_ip(),
    )
    enc2 = seed.adopt(created.json()["slug"])
    burned = client.post(
        f"/api/shares/{enc2['slug']}/burn",
        json={"delete_token": enc2["delete_token"]},
        headers=unique_ip(),
    )
    assert burned.status_code == 200, burned.text
    assert row_of(seed, enc2["slug"])["burned"] is True
    assert downloads == [] and streamed == [], (downloads, streamed)

    # expired read of an encrypted share
    container, dek = make_container(canary=f"{PAGE_CANARY}-r6c")
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek, "expires_in": "1h"},
        headers=unique_ip(),
    )
    enc3 = seed.adopt(created.json()["slug"])
    seed.db.table("shares").update(
        {"expires_at": "2000-01-01T00:00:00+00:00"}
    ).eq("id", enc3["id"]).execute()
    act_as(None)
    read = client.get(f"/api/shares/{enc3['slug']}/content", headers=unique_ip())
    assert read.status_code == 410, read.text
    assert seed.db.table("shares").select("id").eq("id", enc3["id"]).execute().data == []
    assert downloads == [] and streamed == [], (downloads, streamed)


def test_r8_shares_sharing_one_timestamp_keep_the_image(client, seed, caplog):
    """Mutation: the strict timestamp cut put back → fails (the image that
    only share 120 names is retired)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)

    # 120 live plain shares that share one updated_at; the row with the
    # smallest id (position 120 of the page order) is the only one naming the
    # image — explicit ids make that order deterministic.
    import uuid as uuidlib

    rows = []
    for i in range(120):
        body = "<p>filler</p>"
        rows.append({
            "id": str(uuidlib.UUID(int=uuidlib.uuid4().int)),
            "slug": f"left-{uuid.uuid4().hex[:12]}",
            "title": "leftover ts filler",
            "filename": f"t{i}.html",
            "storage_path": None,
            "mime_type": "text/html",
            "source": "upload",
            "content": body,
            "content_text": body,
            "user_id": owner.id,
            "delete_token": f"tok-{uuid.uuid4().hex}",
            "updated_at": _SHARED_TS,
        })
    ref_row = min(rows, key=lambda r: uuidlib.UUID(r["id"]).int)
    ref_body = img_reference(img["url"])
    ref_row["content"] = ref_body
    ref_row["content_text"] = ref_body
    created = seed.db.table("shares").insert(rows).execute().data
    for r in created:
        seed.shares.append(r["id"])

    # the transitioning page names the image too: its key is what the retire
    # decides, and share 120 (past the first page, sharing the timestamp) is
    # the only other live plain share naming it
    slug = publish_page(client, seed, owner, img_reference(img["url"]))
    with caplog.at_level(logging.INFO):
        container, dek = make_container(canary=f"{PAGE_CANARY}-r8")
        resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text

    # the image only share 120 names stays, and the line says why
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert "share one" in caplog.text
    assert "every undecided key is kept" in caplog.text


def test_r9_the_restores_strict_read_failure_answers_the_retryable_detail(
    client, seed, monkeypatch
):
    """Mutation: the handler removed from the restore's strict collect →
    fails (the answer is the bare 500, not the retryable JSON detail)."""
    owner = seed.user()
    act_as(owner)
    slug = publish_page(client, seed, owner, "<p>plain v1</p>")
    container, dek = make_container(canary=f"{PAGE_CANARY}-r9")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>turned off</p>", "encrypted": False},
        headers=unique_ip(),
    ).status_code == 200

    versions_before = (
        seed.db.table("share_versions").select("id")
        .eq("share_slug", slug).execute().data
    )
    row_before = row_of(seed, slug)
    page_object = row_before["storage_path"]

    original_iter_chunks = StorageBucket.iter_chunks

    def iter_chunks_boom_for_page(self, path, chunk_size):
        if path == page_object:
            raise RuntimeError("storage exploded")
        return original_iter_chunks(self, path, chunk_size)

    monkeypatch.setattr(
        StorageBucket, "iter_chunks", iter_chunks_boom_for_page, raising=False
    )
    enc_versions = (
        seed.db.table("share_versions").select("version_num")
        .eq("share_slug", slug)
        .not_.is_("enc_version", "null")
        .execute().data
    )
    restored = client.post(
        f"/api/shares/{slug}/versions/{enc_versions[0]['version_num']}/restore",
        headers=unique_ip(),
    )
    monkeypatch.undo()

    assert restored.status_code == 500, restored.text
    assert restored.json()["detail"] == (
        "Failed to read the page before encrypting it; retry the request"
    )
    # nothing saved, nothing removed, the row unchanged
    assert (
        seed.db.table("share_versions").select("id")
        .eq("share_slug", slug).execute().data == versions_before
    )
    assert object_bytes(html_files(seed), page_object) is not None
    row_now = row_of(seed, slug)
    assert row_now["enc_version"] is None
    assert row_now["storage_path"] == row_before["storage_path"]
