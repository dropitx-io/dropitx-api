"""NEX-157: a public preview cannot outlive its share's privacy.

Making a share private removes its stored public thumbnail, a thumbnail
still being made while the share goes private is removed by the late check,
and a preview that stores while the route runs is removed too: the row
flips first and the removal follows it.
"""

from __future__ import annotations

import uuid

import httpx

from core.db import StorageBucket, public_object_url
from core.thumbnail import thumbnail_key
from tests.conftest import unique_ip
from tests.test_create_route_undo import _thumb_with_row_change
from tests.test_e2ee import object_bytes
from tests.test_page_images import IMG_BYTES


def _image_share_with_preview(seed, preview: bool = True):
    """An owned uploaded-image share (source upload), with a stored preview
    unless `preview` is False. Seeded directly: the upload route makes its
    preview fire-and-forget, so a request cannot promise one exists."""
    owner = seed.user()
    slug = f"acl-{uuid.uuid4().hex[:12]}"
    path = f"shares/{slug}.png"
    thumb = thumbnail_key(path)
    bucket = seed.db.storage.from_("html-files")
    bucket.upload(path, IMG_BYTES, file_options={"content-type": "image/png"})
    seed.objects.append(path)
    if preview:
        bucket.upload(thumb, b"preview", file_options={"content-type": "image/jpeg"})
        seed.objects.append(thumb)
    row = seed.db.table("shares").insert({
        "slug": slug,
        "user_id": owner.id,
        "title": "NEX-157 preview",
        "filename": f"{slug}.png",
        "storage_path": path,
        "mime_type": "image/png",
        "source": "upload",
        "is_private": False,
        "delete_token": f"tok-{uuid.uuid4().hex}",
    }).execute().data[0]
    seed.shares.append(row["id"])
    return owner, row, thumb


def test_making_a_share_private_removes_its_public_preview(client, seed):
    """PATCH /api/v1/documents/{slug} is_private=true removes the stored
    preview: the row flips first, the removal follows it."""
    owner, row, thumb = _image_share_with_preview(seed)
    slug = row["slug"]
    url = public_object_url("html-files", thumb)
    opened = httpx.get(url)
    assert opened.status_code == 200, "the preview must be publicly readable before the flip"

    key = seed.api_key(owner)
    resp = client.patch(
        f"/api/v1/documents/{slug}",
        json={"is_private": True},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_private"] is True

    assert object_bytes(
        seed.db.storage.from_("html-files"), thumb
    ) is None, "the preview stayed stored on a private share"
    after = httpx.get(url)
    assert after.status_code != 200, "the preview stayed publicly readable on a private share"


async def test_a_thumbnail_uploaded_while_the_share_goes_private_is_removed(client, seed, monkeypatch):
    """The row flips private while the preview is being made: the late check
    answers no URL and the stored preview is removed."""
    def make_private(db, slug):
        db.table("shares").update({"is_private": True}).eq("slug", slug).execute()

    slug, path, url = await _thumb_with_row_change(seed, monkeypatch, make_private)
    assert url is None, "the late thumbnail was answered for a private share"
    assert object_bytes(
        seed.db.storage.from_("html-files"), thumbnail_key(path)
    ) is None, "the late thumbnail stayed public"


def _hook_late_maker(seed, monkeypatch, slug: str, thumb: str) -> None:
    """A faithful stand-in for the fire-and-forget maker, hooked on the
    removals the route makes: it stores the preview, re-reads the row, and
    removes its own preview when the share is already private — the decision
    _share_still_plain makes. With the removal before the write, the hook
    fires while the row is still public and the preview stays; with the
    removal after the write, it fires against a private row and is removed.
    """
    bucket = seed.db.storage.from_("html-files")
    table = seed.db.table("shares")
    real_remove = StorageBucket.remove
    state = {"fired": False}

    def remove_and_maybe_store(bucket_self, keys):
        out = real_remove(bucket_self, keys)
        if not state["fired"] and thumb in keys:
            state["fired"] = True
            bucket.upload(thumb, b"late preview", file_options={"content-type": "image/jpeg"})
            # the fields of _share_still_plain this hook's roads touch
            row = table.select("is_private, password_hash").eq("slug", slug).limit(1).execute().data[0]
            if row.get("is_private") or row.get("password_hash"):
                real_remove(bucket, [thumb])
        return out

    monkeypatch.setattr(StorageBucket, "remove", remove_and_maybe_store)


def _private_road_assert(seed, thumb: str) -> None:
    assert object_bytes(
        seed.db.storage.from_("html-files"), thumb
    ) is None, "a preview that stored while the route ran stayed on a private share"


def test_a_preview_that_stores_while_the_patch_runs_is_removed(client, seed, monkeypatch):
    """PATCH road, removal against the write race: the maker stores its
    preview between the route's steps, so only a removal that comes after
    the flip (or the maker's own re-read of the private row) removes it."""
    owner, row, thumb = _image_share_with_preview(seed, preview=False)
    seed.objects.append(thumb)
    _hook_late_maker(seed, monkeypatch, row["slug"], thumb)

    key = seed.api_key(owner)
    resp = client.patch(
        f"/api/v1/documents/{row['slug']}",
        json={"is_private": True},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    _private_road_assert(seed, thumb)


def test_the_same_for_a_privacy_flip_on_an_encrypted_row(client, seed, monkeypatch):
    """The encrypted-row branch flips is_private in its own write; the same
    race applies, so its removal follows the write too."""
    owner = seed.user()
    slug = f"acl-{uuid.uuid4().hex[:12]}"
    path = f"shares/{slug}/enc.dxe"
    thumb = thumbnail_key(path)
    seed.objects.append(thumb)
    bucket = seed.db.storage.from_("html-files")
    bucket.upload(path, b"container", file_options={"content-type": "application/octet-stream"})
    seed.objects.append(path)
    row = seed.db.table("shares").insert({
        "slug": slug,
        "user_id": owner.id,
        "title": None,
        "filename": f"{slug}.dxe",
        "storage_path": path,
        "mime_type": "application/octet-stream",
        "source": "upload",
        "is_private": False,
        "encrypted": True,
        "enc_version": 1,
        "dek_wrapped_owner": "wrapped-test",
        "delete_token": f"tok-{uuid.uuid4().hex}",
    }).execute().data[0]
    seed.shares.append(row["id"])
    _hook_late_maker(seed, monkeypatch, slug, thumb)

    key = seed.api_key(owner)
    resp = client.patch(
        f"/api/v1/documents/{slug}",
        json={"is_private": True},
        headers={**unique_ip(), "Authorization": f"Bearer {key}"},
    )
    assert resp.status_code == 200, resp.text
    _private_road_assert(seed, thumb)


def test_a_preview_that_stores_while_a_password_lands_is_removed(client, seed, monkeypatch):
    """set_password removes its preview with the same order as the old PATCH
    road, so it had the same gap: the maker stores between its steps."""
    owner, row, thumb = _image_share_with_preview(seed, preview=False)
    seed.objects.append(thumb)
    _hook_late_maker(seed, monkeypatch, row["slug"], thumb)

    resp = client.post(
        f"/api/shares/{row['slug']}/set-password",
        json={"password": "pw-123456", "delete_token": row["delete_token"]},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    _private_road_assert(seed, thumb)
