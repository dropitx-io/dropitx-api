"""NEX-157: a public preview cannot outlive its share's privacy.

Making a share private removes its stored public thumbnail, and a thumbnail
still being made while the share goes private is removed by the late check.
"""

from __future__ import annotations

import uuid

import httpx

from core.db import public_object_url
from core.thumbnail import thumbnail_key
from tests.conftest import unique_ip
from tests.test_create_route_undo import _thumb_with_row_change
from tests.test_e2ee import object_bytes
from tests.test_page_images import IMG_BYTES


def _image_share_with_preview(seed):
    """An owned uploaded-image share (source upload) with a stored preview,
    seeded directly: the upload route makes its preview fire-and-forget, so a
    request cannot promise one exists."""
    owner = seed.user()
    slug = f"acl-{uuid.uuid4().hex[:12]}"
    path = f"shares/{slug}.png"
    thumb = thumbnail_key(path)
    bucket = seed.db.storage.from_("html-files")
    bucket.upload(path, IMG_BYTES, file_options={"content-type": "image/png"})
    seed.objects.append(path)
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
    preview: object first, row last — the order set_password uses."""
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
