"""PR 3b — the page's uploaded images are retired when its plain row becomes
encrypted, and PUT /api/publish/{slug} refuses a multi-file share (M1).

I1  a plain page's own image (object + image_uploads row made through
    POST /api/images/upload) is removed — object first, then row — by the
    plain → encrypted transition, and usage equals the hand-computed value;
I2  another owner's image and an unrecorded key are never retired;
I3  an image a second live plain page still references stays; it goes when
    the second page is encrypted too;
I4  a burned second page is not a live plain share: the image goes with the
    first page;
I5  the reference forms: absolute URL, root-relative path, bare key, srcset;
I6  the restore path: an encrypted version restored onto a plain row retires
    the image (and the plain → plain update before it touches nothing);
I7  no-ops: plain → plain, encrypted → encrypted, POST /api/encrypted;
I8  a failing removal is a warning: the request still answers 200 and the
    image row stays (a byte still stored is still counted);
I9  the logs of I1 and I8 carry no page content and no image bytes.
M1  PUT /api/publish/{slug} on a share with member rows answers 409
    multipart_share_unsupported before anything is stored; stranger 403,
    unknown slug 404, burned row 410.

Mutations named per test.
"""

from __future__ import annotations

import logging
import os
import uuid

import pytest

from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url, make_container, object_bytes, _encrypt_slug
from tests.test_storage_accounting import used_of

PAGE_CANARY = f"PGIMG-{uuid.uuid4().hex}"
IMG_BYTES = b"PNG-" + uuid.uuid4().hex.encode() + b"-END"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def upload_image(client, seed, owner):
    act_as(owner)
    resp = client.post(
        "/api/images/upload",
        files={"file": ("pic.png", IMG_BYTES, "image/png")},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    url = resp.json()["url"]
    key = url.split("/html-files/", 1)[1]
    rows = seed.db.table("image_uploads").select("*").eq("storage_path", key).execute().data
    assert len(rows) == 1
    return {"key": key, "url": url, "size": len(IMG_BYTES)}


def publish_page(client, seed, owner, content):
    act_as(owner)
    resp = client.post("/api/publish", json={"content": content}, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    seed.adopt(slug)
    return slug


def img_reference(url: str) -> str:
    return f'<p>{PAGE_CANARY} <img src="{url}"></p>'


def image_row_exists(seed, key: str) -> bool:
    rows = seed.db.table("image_uploads").select("id").eq("storage_path", key).execute().data
    return bool(rows)


def html_files(seed):
    return seed.db.storage.from_("html-files")


# ---------------------------------------------------------------------------
# I1: the page's own image goes with the transition
# ---------------------------------------------------------------------------

def test_i1_transition_retires_the_page_image_and_usage_matches_by_hand(
    client, seed, caplog
):
    """Mutation: the retire call dropped from _transition_plain_to_encrypted
    → fails (object and row stay, usage too high)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)

    used_before = used_of(seed.db, owner.id)
    assert used_before == len(content.encode("utf-8")) + img["size"], used_before

    container, dek = make_container(canary=f"{PAGE_CANARY}-c")
    with caplog.at_level(logging.INFO):
        resp = _encrypt_slug(client, slug, container, dek)
    assert resp.status_code == 200, resp.text

    assert object_bytes(html_files(seed), img["key"]) is None  # object gone
    assert not image_row_exists(seed, img["key"])  # row gone
    assert used_of(seed.db, owner.id) == len(container), used_of(seed.db, owner.id)

    # I9 (first half): the INFO logs carry no page content and no image bytes
    log_text = caplog.text
    assert PAGE_CANARY not in log_text
    assert "PNG-" not in log_text
    assert IMG_BYTES.decode() not in log_text


# ---------------------------------------------------------------------------
# I2: another owner's image and an unrecorded key are never touched
# ---------------------------------------------------------------------------

def test_i2_another_owners_image_and_an_unrecorded_key_survive(client, seed):
    """Mutations: the owner check dropped from page_image_keys → fails (the
    other owner's image is retired); the image_uploads filter dropped from
    collect_page_images → fails (the unrecorded key's object is removed)."""
    owner_x = seed.user()
    owner_y = seed.user()
    y_img = upload_image(client, seed, owner_y)
    x_used_before = used_of(seed.db, owner_x.id)

    # a key under X with no image_uploads row: stored, unrecorded
    stray_key = f"public/uploads/{owner_x.id}/{uuid.uuid4().hex}.png"
    html_files(seed).upload(stray_key, b"stray-bytes", file_options={"content-type": "image/png"})
    seed.objects.append(stray_key)

    content = (
        f'<p>{PAGE_CANARY} <img src="{y_img["url"]}"> '
        f'<img src="{stray_key}"></p>'
    )
    slug = publish_page(client, seed, owner_x, content)

    y_usage_before = used_of(seed.db, owner_y.id)
    container, dek = make_container(canary=f"{PAGE_CANARY}-c2")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    # Y's image: object, row and usage untouched
    assert object_bytes(html_files(seed), y_img["key"]) is not None
    assert image_row_exists(seed, y_img["key"])
    assert used_of(seed.db, owner_y.id) == y_usage_before
    # the unrecorded object is untouched
    assert object_bytes(html_files(seed), stray_key) is not None
    # X never had a recorded image, so nothing was retired for X
    rows = seed.db.table("image_uploads").select("id").eq("user_id", owner_x.id).execute().data
    assert rows == []
    assert used_of(seed.db, owner_x.id) > x_used_before  # the container is new; stray not counted


# ---------------------------------------------------------------------------
# I3: an image a second live plain page references stays — then goes
# ---------------------------------------------------------------------------

def test_i3_shared_image_stays_until_the_last_referencing_page_is_encrypted(
    client, seed
):
    """Mutation: the still-referenced check dropped from retire_page_images
    → fails (the first transition already removes the shared image)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    slug1 = publish_page(client, seed, owner, img_reference(img["url"]))
    slug2 = publish_page(client, seed, owner, img_reference(img["url"]))

    container1, dek1 = make_container(canary=f"{PAGE_CANARY}-c3a")
    assert _encrypt_slug(client, slug1, container1, dek1).status_code == 200
    # page 2 still lives and references it: the image stays
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert image_row_exists(seed, img["key"])
    expected = len(container1) + len(img_reference(img["url"]).encode("utf-8")) + img["size"]
    assert used_of(seed.db, owner.id) == expected

    container2, dek2 = make_container(canary=f"{PAGE_CANARY}-c3b")
    assert _encrypt_slug(client, slug2, container2, dek2).status_code == 200
    assert object_bytes(html_files(seed), img["key"]) is None
    assert not image_row_exists(seed, img["key"])
    expected = len(container1) + len(container2)
    assert used_of(seed.db, owner.id) == expected


# ---------------------------------------------------------------------------
# I4: a burned second page does not keep the image alive
# ---------------------------------------------------------------------------

def test_i4_a_burned_page_does_not_keep_the_image_alive(client, seed):
    """Mutation (same as I3's): the burned row must not count as a live plain
    share — with the still-referenced check dropped this fails too."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug1 = publish_page(client, seed, owner, content)
    page2 = seed.share(owner, body=content, content=content, content_text=PAGE_CANARY)

    burn = client.post(
        f"/api/shares/{page2['slug']}/burn",
        json={"delete_token": page2["delete_token"]},
        headers=unique_ip(),
    )
    assert burn.status_code == 200, burn.text

    container, dek = make_container(canary=f"{PAGE_CANARY}-c4")
    assert _encrypt_slug(client, slug1, container, dek).status_code == 200
    assert object_bytes(html_files(seed), img["key"]) is None
    assert not image_row_exists(seed, img["key"])


# ---------------------------------------------------------------------------
# I5: the reference forms
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("form", ["absolute", "root-relative", "bare", "srcset"])
def test_i5_reference_forms_are_all_collected(client, seed, form):
    """Mutation: the regex narrowed to absolute URLs only → the root-relative,
    bare and srcset cases fail (the image survives its page's transition)."""
    from core.db import public_object_url

    owner = seed.user()
    img = upload_image(client, seed, owner)
    if form == "absolute":
        content = img_reference(img["url"])
    elif form == "root-relative":
        content = img_reference("/html-files/" + img["key"])
    elif form == "bare":
        content = img_reference(img["key"])
    else:
        content = (
            f'<p>{PAGE_CANARY}</p>'
            f'<img srcset="{img["url"]} 1x, {img["url"]} 2x" src="{img["url"]}">'
        )
    slug = publish_page(client, seed, owner, content)

    container, dek = make_container(canary=f"{PAGE_CANARY}-c5-{form}")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    assert object_bytes(html_files(seed), img["key"]) is None, form
    assert not image_row_exists(seed, img["key"]), form


# ---------------------------------------------------------------------------
# I6: the restore path retires the image too
# ---------------------------------------------------------------------------

def test_i6_restoring_an_encrypted_version_onto_a_plain_row_retires_the_image(
    client, seed
):
    """Mutations: the collect dropped from restore_version → fails; the retire
    dropped from restore_version → fails."""
    owner = seed.user()
    slug = publish_page(client, seed, owner, "<p>plain v1</p>")

    container, dek = make_container(canary=f"{PAGE_CANARY}-c6")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>turned off</p>", "encrypted": False},
        headers=unique_ip(),
    ).status_code == 200

    # plain again: give the page an image (a plain → plain update touches none)
    img = upload_image(client, seed, owner)
    updated = client.put(
        f"/api/publish/{slug}",
        json={"content": img_reference(img["url"])},
        headers=unique_ip(),
    )
    assert updated.status_code == 200, updated.text
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert image_row_exists(seed, img["key"])

    # the turn-off's container snapshot is the one encrypted version
    enc_rows = (
        seed.db.table("share_versions")
        .select("version_num")
        .eq("share_slug", slug)
        .not_.is_("enc_version", "null")
        .execute()
        .data
    )
    assert len(enc_rows) == 1, enc_rows
    restored = client.post(
        f"/api/shares/{slug}/versions/{enc_rows[0]['version_num']}/restore",
        headers=unique_ip(),
    )
    assert restored.status_code == 200, restored.text

    assert object_bytes(html_files(seed), img["key"]) is None
    assert not image_row_exists(seed, img["key"])
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert row["enc_version"] == 1


# ---------------------------------------------------------------------------
# I7: the no-op writers touch no image
# ---------------------------------------------------------------------------

def test_i7_no_op_writers_touch_no_image(client, seed):
    """Mutations: a collect/retire added to any no-op writer → fails (the
    image would move)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)

    # plain → plain
    slug = publish_page(client, seed, owner, img_reference(img["url"]))
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain v2</p>"},
        headers=unique_ip(),
    ).status_code == 200
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert image_row_exists(seed, img["key"])

    # POST /api/encrypted: a new encrypted share touches nothing
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", make_container(canary=f"{PAGE_CANARY}-c7")[0], "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert created.status_code == 200, created.text
    seed.adopt(created.json()["slug"])
    assert object_bytes(html_files(seed), img["key"]) is not None
    assert image_row_exists(seed, img["key"])

    # encrypted → encrypted
    container, dek = make_container(canary=f"{PAGE_CANARY}-c7e")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200  # retires: setup, not a no-op
    img2 = upload_image(client, seed, owner)  # recorded, referenced by nothing
    container2, dek2 = make_container(canary=f"{PAGE_CANARY}-c7e2")
    assert _encrypt_slug(client, slug, container2, dek2).status_code == 200
    assert object_bytes(html_files(seed), img2["key"]) is not None
    assert image_row_exists(seed, img2["key"])


# ---------------------------------------------------------------------------
# I8 + I9: a failing removal warns, answers 200 and keeps the row
# ---------------------------------------------------------------------------

def test_i8_a_failing_removal_warns_and_keeps_the_image_counted(
    client, seed, caplog
):
    """Mutation: the order in retire_page_images swapped (row deleted before
    the object removal) → fails (the image row is gone after the failing
    removal; here the row must stay)."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)

    from core.db import StorageBucket

    original_remove = StorageBucket.remove

    def remove_boom_for_images(self, paths):
        if any(p.startswith("public/uploads/") for p in paths):
            raise RuntimeError("image removal failed")
        return original_remove(self, paths)

    act_as(owner)
    with caplog.at_level(logging.INFO):
        StorageBucket.remove = remove_boom_for_images
        try:
            container, dek = make_container(canary=f"{PAGE_CANARY}-c8")
            resp = _encrypt_slug(client, slug, container, dek)
        finally:
            StorageBucket.remove = original_remove

    assert resp.status_code == 200, resp.text
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert row["enc_version"] == 1
    assert image_row_exists(seed, img["key"])  # the byte is still stored, so still counted
    warnings = [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and "page image retire" in r.getMessage()
    ]
    assert warnings, [r.getMessage() for r in caplog.records]

    # I9 (second half): no page content, no image bytes in the logs
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert PAGE_CANARY not in log_text
    assert IMG_BYTES.decode() not in log_text


# ---------------------------------------------------------------------------
# I9: the logs of the retire flows carry no page content and no image bytes
# ---------------------------------------------------------------------------

def test_i9_the_transition_logs_carry_no_page_content_and_no_image_bytes(
    client, seed, caplog
):
    """The INFO logs of a full retire flow (the I1 shape and the I8 shape with
    a failing removal) hold no page content and no image bytes."""
    owner = seed.user()
    img = upload_image(client, seed, owner)
    content = img_reference(img["url"])
    slug = publish_page(client, seed, owner, content)

    from core.db import StorageBucket

    original_remove = StorageBucket.remove

    def remove_boom_for_images(self, paths):
        if any(p.startswith("public/uploads/") for p in paths):
            raise RuntimeError("image removal failed")
        return original_remove(self, paths)

    act_as(owner)
    with caplog.at_level(logging.INFO):
        container, dek = make_container(canary=f"{PAGE_CANARY}-c9")
        assert _encrypt_slug(client, slug, container, dek).status_code == 200

        StorageBucket.remove = remove_boom_for_images
        try:
            img2 = upload_image(client, seed, owner)
            slug2 = publish_page(client, seed, owner, img_reference(img2["url"]))
            container2, dek2 = make_container(canary=f"{PAGE_CANARY}-c9b")
            resp2 = _encrypt_slug(client, slug2, container2, dek2)
        finally:
            StorageBucket.remove = original_remove
        assert resp2.status_code == 200, resp2.text

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert PAGE_CANARY not in log_text
    assert IMG_BYTES.decode() not in log_text
    assert "PNG-" not in log_text


# ---------------------------------------------------------------------------
# F1: a recorded row of another user with this owner's key shape is never retired
# ---------------------------------------------------------------------------

def test_f1_another_users_row_with_this_owners_key_shape_is_never_retired(
    client, seed
):
    """Mutation: the user_id filter dropped from the image_uploads lookup →
    fails (the other user's row is retired through this owner's page)."""
    owner_x = seed.user()
    owner_y = seed.user()
    # Y owns a recorded image whose storage_path has the shape of X's key.
    y_key = f"public/uploads/{owner_x.id}/{uuid.uuid4().hex}.png"
    html_files(seed).upload(y_key, IMG_BYTES, file_options={"content-type": "image/png"})
    seed.db.table("image_uploads").insert({
        "user_id": owner_y.id,
        "storage_path": y_key,
        "file_size": len(IMG_BYTES),
    }).execute()

    # X's page names that key.
    content = img_reference("/html-files/" + y_key)
    slug = publish_page(client, seed, owner_x, content)
    x_used_before = used_of(seed.db, owner_x.id)

    container, dek = make_container(canary=f"{PAGE_CANARY}-f1")
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    # Y's row and the object are untouched; X's usage moved by the container only
    assert object_bytes(html_files(seed), y_key) is not None
    rows = seed.db.table("image_uploads").select("id").eq(
        "user_id", owner_y.id
    ).eq("storage_path", y_key).execute().data
    assert len(rows) == 1
    expected = x_used_before - len(content.encode("utf-8")) + len(container)
    assert used_of(seed.db, owner_x.id) == expected, used_of(seed.db, owner_x.id)


# ---------------------------------------------------------------------------
# M1: PUT /api/publish/{slug} refuses a multi-file share
# ---------------------------------------------------------------------------

def test_m1_publish_update_refuses_a_multi_file_share(client, seed):
    """Mutations: the refusal dropped from update_publish → fails (the owner
    answers 200 and stores a version row and a new object)."""
    owner = seed.user()
    stranger = seed.user()
    share = seed.share(owner)
    seed.file_row(share, "a.html")
    seed.file_row(share, "b.html")
    slug = share["slug"]

    used_before = used_of(seed.db, owner.id)
    versions_before = (
        seed.db.table("share_versions").select("id").eq("share_slug", slug).execute().data
    )
    assert versions_before == []

    act_as(owner)
    refused = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>new content</p>"},
        headers=unique_ip(),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "multipart_share_unsupported"

    # nothing was stored
    assert html_files(seed).list(prefix=f"shares/{slug}") == [share["storage_path"]]
    assert (
        seed.db.table("share_versions").select("id").eq("share_slug", slug).execute().data
        == []
    )
    row_now = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert row_now["file_size"] == share["file_size"]
    assert row_now["content_text"] == share["content_text"]
    assert used_of(seed.db, owner.id) == used_before

    # stranger: 403 before any state question
    act_as(stranger)
    forbidden = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>nope</p>"},
        headers=unique_ip(),
    )
    assert forbidden.status_code == 403

    # unknown slug: 404
    act_as(owner)
    missing = client.put(
        "/api/publish/qa-m1-missing-slug",
        json={"content": "<p>x</p>"},
        headers=unique_ip(),
    )
    assert missing.status_code == 404

    # burned multi-file row: 410 (the gone check precedes the member check)
    burn = client.post(
        f"/api/shares/{slug}/burn",
        json={"delete_token": share["delete_token"]},
        headers=unique_ip(),
    )
    assert burn.status_code == 200, burn.text
    act_as(owner)
    gone = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>x</p>"},
        headers=unique_ip(),
    )
    assert gone.status_code == 410
