"""Live-DB tests: a share works whatever object key its row names (NEX-65).

A later change writes every rewrite to a new key. This code must stay a safe
rollback target for it: it reads, updates, restores, encrypts and deletes the
object the row's storage_path names, not a name rebuilt from the slug.
"""

from __future__ import annotations

import uuid

import pytest

from core.db import StorageBucket
from core.encryption import decrypt_with_password
from tests.conftest import PRIVATE_BODY, act_as, unique_ip
from tests.test_e2ee import make_container, post_encrypted

OLD = PRIVATE_BODY.encode()
NEW = "<h1>new body</h1>"
PASSWORD, NEW_PASSWORD = "pw-old-123456", "pw-new-123456"
# 1x1 transparent PNG: /raw serves media types inline, never text/html.
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\xdac`\x00\x02\x00\x00"
    b"\x05\x00\x01\xe9\xfa\xdc\xd8\x00\x00\x00\x00IEND\xaeB`\x82"
)


class Moved:
    """A plain upload share whose content sits at a key the slug does not give."""

    def __init__(
        self, client, seed, ext: str = "html", mime: str = "text/html",
        body: bytes | None = None, at_fixed: bool = False,
    ):
        self.client, self.seed = client, seed
        self.owner = seed.user()
        act_as(self.owner)
        share = seed.share(self.owner, content_text="private body", mime_type=mime)
        self.slug = share["slug"]
        self.fixed = f"shares/{self.slug}.html"
        # at_fixed: the content sits at the fixed key, as an editor share does.
        self.key = self.fixed if at_fixed else f"shares/{self.slug}/{uuid.uuid4().hex}.{ext}"
        bucket = seed.db.storage.from_("html-files")
        bucket.upload(self.key, OLD if body is None else body, file_options={"content-type": mime})
        seed.db.table("shares").update({"storage_path": self.key}).eq("slug", self.slug).execute()
        if not at_fixed:
            # the seeded share had no object at the fixed key
            bucket.remove([self.fixed])
        seed.objects.append(self.key)

    def row(self) -> dict:
        return self.seed.db.table("shares").select("*").eq("slug", self.slug).execute().data[0]

    def stored(self, path: str) -> bytes | None:
        try:
            return self.seed.db.storage.from_("html-files").download(path)
        except Exception:
            return None

    def fetch(self, path: str = "content"):
        resp = self.client.get(f"/api/shares/{self.slug}/{path}", headers=unique_ip())
        assert resp.status_code == 200, resp.text
        return resp

    def read(self, path: str = "content") -> str:
        return self.fetch(path).text

    def versions(self) -> list:
        return self.seed.db.table("share_versions").select("*").eq("share_slug", self.slug).execute().data

    def key_auth(self) -> dict:
        return {**unique_ip(), "Authorization": f"Bearer {self.seed.api_key(self.owner)}"}

    def publish(self, content: str = NEW, **extra):
        return self.client.put(
            f"/api/publish/{self.slug}", json={"content": content, **extra}, headers=unique_ip()
        )

    def post(self, url: str, **kwargs):
        return self.client.post(url, headers=unique_ip(), **kwargs)


@pytest.fixture
def moved(client, seed):
    return Moved(client, seed)


@pytest.fixture
def moved_png(client, seed):
    return Moved(client, seed, ext="png", mime="image/png", body=PNG)


@pytest.mark.parametrize("path", ["content", "download", "preview"])
def test_it_is_read(path, moved):
    assert "private body" in moved.read(path)


def test_raw_still_refuses_an_html_share(moved):
    resp = moved.client.get(f"/api/shares/{moved.slug}/raw", headers=unique_ip())
    assert resp.status_code == 415
    assert resp.json()["detail"] == "This file has no inline view"


def test_raw_serves_a_moved_media_key(moved_png):
    assert moved_png.fetch("raw").content == PNG


@pytest.mark.parametrize("ext,mime", [("html", "text/html"), ("md", "text/markdown"), ("txt", "text/plain")])
def test_an_update_is_what_readers_see(ext, mime, client, seed):
    moved = Moved(client, seed, ext=ext, mime=mime)

    resp = moved.publish()

    assert resp.status_code == 200, resp.text
    assert moved.stored(moved.row()["storage_path"]) == NEW.encode()
    assert moved.stored(moved.fixed) is None
    assert "new body" in moved.read()


@pytest.mark.parametrize("ext,mime", [("png", "image/png"), ("mp4", "video/mp4"), ("pdf", "application/pdf")])
def test_an_update_of_a_non_text_share_refuses(ext, mime, client, seed):
    moved = Moved(client, seed, ext=ext, mime=mime)
    versions_before = moved.versions()

    resp = moved.publish()

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "binary_share_unsupported"
    assert moved.row()["storage_path"] == moved.key
    assert moved.stored(moved.key) == OLD
    assert moved.versions() == versions_before
    # Nothing was stored anywhere either: not at the fixed key, not at a new one.
    assert moved.stored(moved.fixed) is None


def test_an_update_without_a_history_copy_changes_nothing(moved, monkeypatch):
    real = StorageBucket.upload

    def upload(self, path, *args, **kwargs):
        if path.startswith("versions/"):
            raise RuntimeError("storage is down")
        return real(self, path, *args, **kwargs)

    monkeypatch.setattr(StorageBucket, "upload", upload)

    resp = moved.publish()

    assert resp.status_code >= 500, resp.text
    assert moved.stored(moved.key) == OLD
    rows = moved.seed.db.table("share_versions").select("id").eq("share_slug", moved.slug).execute()
    assert rows.data == []


def test_a_fixed_key_update_without_a_history_copy_changes_nothing(client, seed, monkeypatch):
    share = Moved(client, seed, at_fixed=True)
    real = StorageBucket.upload

    def upload(self, path, *args, **kwargs):
        if path.startswith("versions/"):
            raise RuntimeError("storage is down")
        return real(self, path, *args, **kwargs)

    monkeypatch.setattr(StorageBucket, "upload", upload)

    resp = share.publish()

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"]["code"] == "history_not_saved"
    assert share.row()["storage_path"] == share.fixed
    assert share.stored(share.fixed) == OLD
    rows = share.seed.db.table("share_versions").select("id").eq("share_slug", share.slug).execute()
    assert rows.data == []


def test_the_v1_api_updates_and_restores_it(moved):
    url = f"/api/v1/documents/{moved.slug}"
    auth = moved.key_auth()
    first = moved.row()["revision"]

    patched = moved.client.patch(
        url, json={"content": NEW, "expected_revision": first}, headers=auth
    )
    assert patched.status_code == 200, patched.text
    assert "new body" in moved.read()

    restored = moved.client.post(
        f"{url}/revisions/{first}/restore",
        json={"expected_revision": moved.row()["revision"]},
        headers=auth,
    )
    assert restored.status_code == 200, restored.text
    assert "private body" in moved.read()


def test_a_saved_version_is_restored_onto_it(moved):
    assert moved.publish().status_code == 200

    resp = moved.post(f"/api/shares/{moved.slug}/versions/1/restore")

    assert resp.status_code == 200, resp.text
    assert moved.stored(moved.row()["storage_path"]) == OLD
    assert "private body" in moved.read()


def test_it_is_encrypted_and_re_encrypted(moved):
    url = f"/api/shares/{moved.slug}"
    locked = moved.post(f"{url}/encrypt", json={"password": PASSWORD})
    assert locked.status_code == 200, locked.text
    changed = moved.post(
        f"{url}/reencrypt", json={"old_password": PASSWORD, "new_password": NEW_PASSWORD}
    )
    assert changed.status_code == 200, changed.text

    row = moved.row()
    plain = decrypt_with_password(
        moved.stored(row["storage_path"]), NEW_PASSWORD, row["encryption_iv"], row["encryption_salt"]
    )
    assert plain == OLD


def test_it_becomes_end_to_end_encrypted_and_leaves_no_plain_object(moved):
    container, dek = make_container()

    resp = moved.client.put(
        f"/api/encrypted/{moved.slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )

    assert resp.status_code == 200, resp.text
    assert moved.stored(moved.row()["storage_path"]) == container
    assert moved.stored(moved.key) is None


def test_an_encrypted_share_with_such_a_key_is_updated_and_turned_off(client, seed):
    owner = seed.user()
    act_as(owner)
    first, dek = make_container()
    slug = post_encrypted(client, first, dek)["slug"]
    seed.adopt(slug)
    bucket = seed.db.storage.from_("html-files")
    second, dek = make_container()

    updated = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", second, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert updated.status_code == 200, updated.text
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert bucket.download(row["storage_path"]) == second

    off = client.put(
        f"/api/publish/{slug}", json={"content": NEW, "encrypted": False}, headers=unique_ip()
    )
    assert off.status_code == 200, off.text
    resp = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert "new body" in resp.text


@pytest.mark.parametrize("how", ["delete", "burn", "v1_delete"])
def test_removing_it_removes_the_object_the_row_names(how, moved):
    if how == "delete":
        resp = moved.client.request("DELETE", f"/api/shares/{moved.slug}", headers=unique_ip())
    elif how == "burn":
        resp = moved.post(f"/api/shares/{moved.slug}/burn")
    else:
        resp = moved.client.delete(f"/api/v1/documents/{moved.slug}", headers=moved.key_auth())

    assert resp.status_code in (200, 204), resp.text
    assert moved.stored(moved.key) is None
