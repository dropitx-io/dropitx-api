"""NEX-65 third part (3A) — the leftover-cleanup fixes, each red on main 06a4957.

L1  the page's thumbnails are no longer removed before the switch: a failed
    encrypt keeps them (T1), and a record left between the switch and the
    removal has the cleanup loop remove what it lists (T2);
L2  images the second collect finds late are written into the record — the
    loop retries them (T3a) — and a failed record update is never answered
    as a clean success (T3b);
L3  the cleanup loop pages past the first page of keys (T4);
L4  the delete sweep removes the thumbnail of every object it removes (T5);
I3  a failed cleanup-record listing answers 503, not 500 (T6).

Hooks follow tests/test_stage1_leftovers.py and tests/test_e2ee_one_key.py.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

from core.db import QueryBuilder, StorageBucket
from core.thumbnail import thumbnail_key
from tests.conftest import unique_ip
from tests.test_e2ee import _encrypt_slug, make_container, object_bytes, row_of
from tests.test_e2ee_one_key import _do_update
from tests.test_page_images import (
    html_files,
    img_reference,
    publish_page,
    upload_image,
)


def _page_share(client, seed, owner):
    """A plain page share with one uploaded image, so prepare has work."""
    img = upload_image(client, seed, owner)
    slug = publish_page(client, seed, owner, img_reference(img["url"]))
    return img, slug, row_of(seed, slug)


def _plant_record(html, row, **extra) -> str:
    body = {
        "share": {
            "id": row["id"],
            "slug": row["slug"],
            "user_id": row["user_id"],
            "source": row.get("source"),
        },
        "paths": [],
        "version_ids": [],
        "revision_ids": [],
        "image_keys": [],
        "written": time.time(),
    }
    body.update(extra)
    key = f"cleanup/plain/{row['id']}/{uuid4().hex}.json"
    html.upload(key, json.dumps(body).encode(), file_options={"content-type": "application/json"})
    return key


def _plant_late_image(seed, tag: str, owner_id: str) -> str:
    """An object and its image_uploads row, as a page image the first collect
    did not see."""
    key = f"shares/{tag}/{uuid4().hex}.png"
    seed.db.storage.from_("html-files").upload(
        key, b"late-image-bytes", file_options={"content-type": "image/png"}
    )
    seed.db.table("image_uploads").insert(
        {"user_id": owner_id, "storage_path": key, "file_size": 16}
    ).execute()
    return key


# ---------------------------------------------------------------------------
# L1: the switch decides; before it nothing public is removed
# ---------------------------------------------------------------------------

def test_l1_a_failed_switch_keeps_the_image_thumbnail(client, seed, monkeypatch):
    """An image share: its thumbnail exists (the upload made it), the record
    is written listing it, and then the row switch fails. The share stays
    plain and keeps its public thumbnail — prepare no longer removes it
    before the switch (Kensa's F-1: the old version faulted the container
    upload, which happens before the record, and passed on main)."""
    from tests.test_page_images import IMG_BYTES
    owner = seed.user()
    from tests.conftest import act_as
    act_as(owner)
    made = client.post(
        "/api/upload",
        files={"file": ("pic.png", IMG_BYTES, "image/png")},
        headers=unique_ip(),
    )
    assert made.status_code in (200, 201), made.text
    slug = made.json()["slug"]
    row = row_of(seed, slug)
    thumb = thumbnail_key(row["storage_path"])
    # the upload generates the thumbnail in a fire-and-forget task; plant it
    # explicitly — this test's subject is prepare's removal, not generation
    html0 = html_files(seed)
    html0.upload(thumb, b"thumb-bytes", file_options={"content-type": "image/jpeg"})
    assert object_bytes(html0, thumb) is not None

    real_execute = QueryBuilder.execute

    def switch_boom(qb):
        # only the row switch fails: the record is written first, listing
        # the thumbnail, and the switch answers nothing
        if qb._table == "shares" and qb._op == "update" and "enc_version" in qb._payload:
            raise ConnectionError("the row switch failed")
        return real_execute(qb)

    monkeypatch.setattr(QueryBuilder, "execute", switch_boom)
    container, dek = make_container(canary=f"3A-L1-{slug}")
    resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert resp.status_code == 500, resp.text

    after = row_of(seed, slug)
    assert not after.get("encrypted") and after.get("enc_version") is None
    # the image share's thumbnail is still public: the share is still plain
    assert object_bytes(html_files(seed), thumb) is not None, thumb


def test_l1_the_loop_removes_a_recorded_thumbnail(client, seed):
    owner = seed.user()
    img, slug, row = _page_share(client, seed, owner)
    container, dek = make_container(canary=f"3A-L1b-{slug}")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    row = row_of(seed, slug)

    html = html_files(seed)
    thumb = thumbnail_key(row["storage_path"])
    # a cancel between the switch and the removal leaves the thumbnail stored
    html.upload(thumb, b"thumb-bytes", file_options={"content-type": "image/jpeg"})
    _plant_record(html, row, thumbnails=[thumb])

    from app.internal.plain_leftovers import cleanup_plain_leftovers

    cleared = asyncio.run(cleanup_plain_leftovers())
    assert cleared >= 1
    assert object_bytes(html, thumb) is None
    assert html.list(prefix=f"cleanup/plain/{row['id']}/") == []


# ---------------------------------------------------------------------------
# L2: late images are recorded, and a failed record write is not a lie
# ---------------------------------------------------------------------------

def test_l2_late_images_reach_the_record_and_the_loop(client, seed):
    owner = seed.user()
    img, slug, row = _page_share(client, seed, owner)
    container, dek = make_container(canary=f"3A-L2a-{slug}")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    row = row_of(seed, slug)

    late = _plant_late_image(seed, f"late-{slug}", row["user_id"])
    html = html_files(seed)
    from app.internal.plain_leftovers import cleanup_plain_leftovers, record_plain_past, record_late_images

    record_key = asyncio.run(record_plain_past(seed.db, row, []))
    assert asyncio.run(record_late_images(seed.db, record_key, [late])) is True

    assert asyncio.run(cleanup_plain_leftovers()) >= 1
    assert object_bytes(html, late) is None
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", late).execute().data
    assert rows == []
    assert html.list(prefix=f"cleanup/plain/{row['id']}/") == []


def test_l2_a_failed_record_update_is_not_a_clean_success(client, seed, monkeypatch):
    """The plain-to-encrypted transition: the second collect finds a late
    image, and writing it into the record fails — the answer must not say
    the cleanup is complete."""
    from app.internal import page_images as page_images_module

    owner = seed.user()
    img, slug, row = _page_share(client, seed, owner)
    late = _plant_late_image(seed, f"late2-{slug}", row["user_id"])

    calls = {"n": 0}

    async def fake_collect(client_, row_, extra_paths=None, strict=False):
        calls["n"] += 1
        return [img["key"]] if calls["n"] == 1 else [late]

    # the routes import collect_page_images locally, so patch the source module
    monkeypatch.setattr(page_images_module, "collect_page_images", fake_collect)

    original_upload = StorageBucket.upload
    uploads = {"n": 0}

    def upload_boom(self, path, file, file_options=None):
        if path.startswith("cleanup/plain/"):
            uploads["n"] += 1
            if uploads["n"] >= 2:  # prepare's record lands, the late update fails
                raise RuntimeError("record update failed")
        return original_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", upload_boom)
    container2, dek2 = make_container(canary=f"3A-L2b2-{slug}")
    resp = _do_update(client, slug, container2, dek2)
    monkeypatch.undo()
    # the transition ran: the row is encrypted
    assert row_of(seed, slug).get("enc_version") == 1
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True


# ---------------------------------------------------------------------------
# L3: the loop sees every page of records
# ---------------------------------------------------------------------------

def test_l3_the_loop_pages_past_the_first_page(client, seed, monkeypatch):
    """The loop's listing follows S3 continuation tokens: more than one page
    of records is read, and a record beyond the first page is cleared. On
    main the loop used `list` (MaxKeys=1000, no continuation), so the record
    past the first 1000 stayed behind (Kensa's F-2: the old version patched
    `list`, which the loop no longer calls, and proved nothing)."""
    owner = seed.user()
    img, slug, row = _page_share(client, seed, owner)
    container, dek = make_container(canary=f"3A-L3-{slug}")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    row = row_of(seed, slug)

    html = html_files(seed)
    for _ in range(1005):
        _plant_record(html, row)

    # the first listing call answers only 5 keys, forcing a real S3
    # truncation and a continuation token for the rest
    real_client = html._client()
    real_list = real_client.list_objects_v2
    calls = {"first": 0}

    def paged(**kwargs):
        if calls["first"] == 0 and "ContinuationToken" not in kwargs:
            calls["first"] += 1
            kwargs = dict(kwargs, MaxKeys=5)
        return real_list(**kwargs)

    class Shim:
        def __getattr__(self, name):
            return getattr(real_client, name)

        def list_objects_v2(self, **kwargs):
            return paged(**kwargs)

    monkeypatch.setattr(StorageBucket, "_client", lambda self: Shim())
    from app.internal.plain_leftovers import cleanup_plain_leftovers

    cleared = asyncio.run(cleanup_plain_leftovers())
    monkeypatch.undo()
    assert cleared >= 1005
    assert html.list(prefix=f"cleanup/plain/{row['id']}/") == []


# ---------------------------------------------------------------------------
# L4: the sweep takes the thumbnails of the objects it removes
# ---------------------------------------------------------------------------

def test_l4_the_sweep_removes_the_orphan_thumbnail(client, seed):
    from tests.test_stage1_leftovers import create_api_document

    owner = seed.user()
    row = create_api_document(client, seed, owner, "<p>orphan thumb</p>")
    slug = row["slug"]

    orphan = f"shares/{slug}.png"
    seed.db.storage.from_("shares").upload(
        orphan, b"png-bytes", file_options={"content-type": "image/png"}
    )
    thumb = thumbnail_key(orphan)
    html_files(seed).upload(thumb, b"thumb-bytes", file_options={"content-type": "image/jpeg"})

    resp = client.delete(f"/api/v1/documents/{slug}", headers=unique_ip())
    assert resp.status_code in (200, 204), resp.text

    assert object_bytes(seed.db.storage.from_("shares"), orphan) is None
    assert object_bytes(html_files(seed), thumb) is None


# ---------------------------------------------------------------------------
# I3: a failed record listing answers 503, fail closed
# ---------------------------------------------------------------------------

def test_i3_a_failed_record_listing_answers_503(client, seed, monkeypatch):
    owner = seed.user()
    img, slug, row = _page_share(client, seed, owner)
    container, dek = make_container(canary=f"3A-I3-{slug}")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    original_list = StorageBucket.list

    def list_boom(self, prefix="", limit=1000):
        if prefix.startswith("cleanup/plain/"):
            raise RuntimeError("cleanup-record listing failed")
        return original_list(self, prefix, limit)

    monkeypatch.setattr(StorageBucket, "list", list_boom)
    resp = client.get(f"/api/shares/{slug}/versions", headers=unique_ip())
    monkeypatch.undo()
    assert resp.status_code == 503, resp.text
