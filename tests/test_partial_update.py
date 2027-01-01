"""Live-DB tests: a rewrite of a share's content that fails partway, is cancelled
or loses an answer leaves the share whole (NEX-65).

"Whole": the row's storage_path holds an object, and the row describes it. A
share is the old one or the new one, never a mix.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from app.internal.plain_leftovers import cleanup_plain_leftovers
from core.db import StorageBucket
from core.encryption import decrypt_with_password
from core.thumbnail import thumbnail_key
from tests.conftest import PRIVATE_BODY, act_as, unique_ip
from tests.partial_update_support import (
    Faults,
    cancel_during_content_write,
    keys_of,
    overtaken,
    stored,
    sweep,
)
from tests.test_e2ee import make_container, post_encrypted

OLD = PRIVATE_BODY.encode()
NEW = "<h1>new body</h1>"
PASSWORD, NEW_PASSWORD = "pw-old-123456", "pw-new-123456"


def row_of(seed, share: dict) -> dict:
    return seed.db.table("shares").select("*").eq("id", share["id"]).execute().data[0]


def opened(seed, row: dict, password: str) -> bytes:
    data = stored(seed, "html-files", row["storage_path"])
    assert data is not None, f"the row names no object: {row['storage_path']}"
    return decrypt_with_password(data, password, row["encryption_iv"], row["encryption_salt"])


# ---------------------------------------------------------------------------
# Rows 11 and 12: encrypt and re-encrypt
# ---------------------------------------------------------------------------

@pytest.fixture(params=["encrypt", "reencrypt"])
def locking(request, client, seed):
    """A share and the request that puts it under a (new) password."""
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, content_text="private body")
    if request.param == "encrypt":
        url, body = f"/api/shares/{share['slug']}/encrypt", {"password": PASSWORD}
    else:
        first = client.post(
            f"/api/shares/{share['slug']}/encrypt", json={"password": PASSWORD}, headers=unique_ip()
        )
        assert first.status_code == 200, first.text
        url = f"/api/shares/{share['slug']}/reencrypt"
        body = {"old_password": PASSWORD, "new_password": NEW_PASSWORD}
    yield Locking(request.param, client, seed, share, url, body)
    sweep(seed, share["slug"])


class Locking:
    def __init__(self, kind, client, seed, share, url, body):
        self.kind, self.client, self.seed, self.share = kind, client, seed, share
        self.url, self.body = url, body
        self.before = row_of(seed, share)

    def send(self):
        return self.client.post(self.url, json=self.body, headers=unique_ip())

    def assert_unchanged(self):
        row = row_of(self.seed, self.share)
        for field in ("storage_path", "encrypted", "encryption_iv", "password_hash", "file_size"):
            assert row[field] == self.before[field], field
        if self.kind == "encrypt":
            assert stored(self.seed, "html-files", row["storage_path"]) == OLD
        else:
            assert opened(self.seed, row, PASSWORD) == OLD
        # Nothing but the content the share had is stored.
        assert keys_of(self.seed, self.share["slug"]) == [("html-files", row["storage_path"])]

    def assert_done(self):
        row = row_of(self.seed, self.share)
        assert row["encrypted"] is True and row["content_text"] is None
        password = PASSWORD if self.kind == "encrypt" else NEW_PASSWORD
        assert opened(self.seed, row, password) == OLD
        assert row["file_size"] == len(stored(self.seed, "html-files", row["storage_path"]))
        assert row["storage_path"] != self.before["storage_path"]
        # No readable or older copy is left behind.
        assert keys_of(self.seed, self.share["slug"]) == [("html-files", row["storage_path"])]


def test_a_good_password_change_moves_the_content_to_a_new_key(locking):
    resp = locking.send()
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is False
    locking.assert_done()


@pytest.mark.parametrize(
    "call,mode",
    [("upload", "fail"), ("upload", "lost"), ("switch", "fail")],
    ids=["storage_failed", "storage_lost_reply", "row_update_failed"],
)
def test_a_failed_password_change_leaves_the_share_as_it_was(locking, monkeypatch, call, mode):
    faults = Faults(monkeypatch)
    setattr(faults, call, mode)
    resp = locking.send()
    assert resp.status_code == 500, resp.text
    assert faults.fired == [call]
    locking.assert_unchanged()


def test_a_password_change_whose_row_update_lost_its_reply_succeeds(locking, monkeypatch):
    faults = Faults(monkeypatch)
    faults.switch = "lost"
    resp = locking.send()
    assert resp.status_code == 200, resp.text
    assert faults.fired == ["switch"]
    locking.assert_done()


async def test_a_cancelled_password_change_leaves_a_whole_share(locking, monkeypatch):
    faults = Faults(monkeypatch)
    await cancel_during_content_write(
        faults, "POST", locking.url, json=locking.body, headers=unique_ip()
    )
    locking.assert_done()


# ---------------------------------------------------------------------------
# Rows 13 to 18: the other routes that replace a share's content
# ---------------------------------------------------------------------------

ROUTES = ["publish", "patch", "revision_restore", "version_restore", "encrypted", "to_encrypted"]


class Rewriting:
    """One content-replacing route: the share as it is, the request, the result."""

    def __init__(self, route: str, client, seed):
        self.route, self.client, self.seed = route, client, seed
        owner = seed.user()
        act_as(owner)
        self.auth = {}
        if route == "encrypted":
            first, dek = make_container()
            self.slug = post_encrypted(client, first, dek)["slug"]
            seed.adopt(self.slug)
        else:
            self.slug = seed.share(owner, content_text="private body")["slug"]
        if route in ("patch", "revision_restore"):
            self.auth = {"Authorization": f"Bearer {seed.api_key(owner)}"}

    def setup(self) -> None:
        """Give a restore route something to restore, then note the state."""
        slug = self.slug
        if self.route == "revision_restore":
            self.revision = self.row()["revision"]
            resp = self.client.patch(
                f"/api/v1/documents/{slug}", json={"content": NEW}, headers=self.headers()
            )
            assert resp.status_code == 200, resp.text
        if self.route == "version_restore":
            resp = self.client.put(
                f"/api/publish/{slug}", json={"content": NEW}, headers=self.headers()
            )
            assert resp.status_code == 200, resp.text
        self.before = self.row()
        self.before_bytes = self.content()
        self.before_keys = sorted(keys_of(self.seed, slug))
        self.method, self.url, self.expected, self.extra = self._request()

    def headers(self) -> dict:
        return {**unique_ip(), **self.auth}

    def _request(self) -> tuple:
        slug = self.slug
        if self.route == "publish":
            return "PUT", f"/api/publish/{slug}", NEW.encode(), {"json": {"content": NEW}}
        if self.route == "patch":
            body = {"content": NEW, "expected_revision": self.before["revision"]}
            return "PATCH", f"/api/v1/documents/{slug}", NEW.encode(), {"json": body}
        if self.route == "revision_restore":
            url = f"/api/v1/documents/{slug}/revisions/{self.revision}/restore"
            return "POST", url, OLD, {"json": {"expected_revision": self.before["revision"]}}
        if self.route == "version_restore":
            return "POST", f"/api/shares/{slug}/versions/1/restore", OLD, {}
        container, dek = make_container()
        files = {"file": ("item.dxe", container, "application/octet-stream")}
        kwargs = {"files": files, "data": {"dek_wrapped_owner": dek}}
        return "PUT", f"/api/encrypted/{slug}", container, kwargs

    def request(self) -> tuple:
        return self.method, self.url, {**self.extra, "headers": self.headers()}

    def send(self):
        method, url, kwargs = self.request()
        return self.client.request(method, url, **kwargs)

    def row(self) -> dict:
        return self.seed.db.table("shares").select("*").eq("slug", self.slug).execute().data[0]

    def content(self) -> bytes | None:
        row = self.row()
        return stored(self.seed, "html-files", row["storage_path"])

    def versions(self) -> list[dict]:
        return (
            self.seed.db.table("share_versions").select("*")
            .eq("share_slug", self.slug).execute().data
        )

    def assert_no_stray(self) -> None:
        """Every stored object is the live one or a version's snapshot."""
        named = {self.row()["storage_path"]} | {v["storage_path"] for v in self.versions()}
        assert {key for _, key in keys_of(self.seed, self.slug)} == named - {None}

    def assert_unchanged(self) -> None:
        row = self.row()
        for field in ("storage_path", "enc_version", "file_size", "content_text",
                      "revision", "dek_wrapped_owner", "filename"):
            assert row[field] == self.before[field], field
        assert self.content() == self.before_bytes
        assert sorted(keys_of(self.seed, self.slug)) == self.before_keys

    def assert_done(self) -> None:
        row = self.row()
        assert row["storage_path"] != self.before["storage_path"]
        assert self.content() == self.expected
        assert row["file_size"] == len(self.expected)
        if self.route == "to_encrypted":
            assert row["enc_version"] == 1 and row["content_text"] is None
            assert keys_of(self.seed, self.slug) == [("html-files", row["storage_path"])]
        self.assert_no_stray()


@pytest.fixture(params=ROUTES)
def rewriting(request, client, seed):
    case = Rewriting(request.param, client, seed)
    case.setup()
    yield case
    sweep(seed, case.slug)


def test_a_good_rewrite_moves_the_content_to_a_new_key(rewriting):
    resp = rewriting.send()
    assert resp.status_code == 200, resp.text
    rewriting.assert_done()


@pytest.mark.parametrize(
    "call,mode",
    [("upload", "fail"), ("upload", "lost"), ("switch", "fail")],
    ids=["storage_failed", "storage_lost_reply", "row_update_failed"],
)
def test_a_failed_rewrite_leaves_the_share_as_it_was(rewriting, monkeypatch, call, mode):
    faults = Faults(monkeypatch)
    setattr(faults, call, mode)
    resp = rewriting.send()
    assert resp.status_code == 500, resp.text
    assert faults.fired == [call]
    rewriting.assert_unchanged()


def test_a_rewrite_whose_row_update_lost_its_reply_succeeds(rewriting, monkeypatch):
    faults = Faults(monkeypatch)
    faults.switch = "lost"
    resp = rewriting.send()
    assert resp.status_code == 200, resp.text
    assert faults.fired == ["switch"]
    rewriting.assert_done()


async def test_a_cancelled_rewrite_leaves_a_whole_share(rewriting, monkeypatch):
    faults = Faults(monkeypatch)
    method, url, kwargs = rewriting.request()
    await cancel_during_content_write(faults, method, url, **kwargs)
    rewriting.assert_done()


# ---------------------------------------------------------------------------
# Two writers at once: one wins, the loser removes only its own object
# ---------------------------------------------------------------------------

async def test_of_two_rewrites_one_wins_and_the_loser_removes_only_its_own(rewriting, monkeypatch):
    faults = Faults(monkeypatch)
    loser, winner = await overtaken(faults, rewriting.request(), rewriting.request())
    assert winner.status_code == 200, winner.text
    assert loser.status_code == 409, loser.text
    rewriting.assert_done()


async def test_of_two_password_changes_one_wins(locking, monkeypatch):
    faults = Faults(monkeypatch)
    send = ("POST", locking.url, {"json": locking.body, "headers": unique_ip()})
    loser, winner = await overtaken(faults, send, send)
    assert winner.status_code == 200, winner.text
    assert loser.status_code == 409, loser.text
    locking.assert_done()


# ---------------------------------------------------------------------------
# Encrypting leaves nothing readable behind, or says so
# ---------------------------------------------------------------------------

def test_a_password_change_that_cannot_remove_the_old_object_says_so(locking, monkeypatch, caplog):
    faults = Faults(monkeypatch)
    faults.remove_fails = True
    resp = locking.send()
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True
    assert "could not be removed" in caplog.text
    row = row_of(locking.seed, locking.share)
    password = PASSWORD if locking.kind == "encrypt" else NEW_PASSWORD
    assert opened(locking.seed, row, password) == OLD

    # Deleting the share takes what was left with it.
    faults.remove_fails = False
    slug = locking.share["slug"]
    locking.seed.db.storage.from_("html-files").upload(
        f"versions/{slug}/v9.html", OLD, file_options={"content-type": "text/html"}
    )
    resp = locking.client.request("DELETE", f"/api/shares/{slug}", headers=unique_ip())
    assert resp.status_code == 200, resp.text
    assert keys_of(locking.seed, slug) == []


@pytest.mark.parametrize("route", ["password", "container"])
def test_encrypting_removes_the_plain_history_and_thumbnail(route, client, seed):
    owner = seed.user()
    act_as(owner)
    slug = seed.share(owner, content_text="private body")["slug"]
    resp = client.put(f"/api/publish/{slug}", json={"content": NEW}, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    live = seed.db.table("shares").select("storage_path").eq("slug", slug).execute().data[0]
    thumb = thumbnail_key(live["storage_path"])
    seed.db.storage.from_("html-files").upload(thumb, b"jpg", file_options={"content-type": "image/jpeg"})

    if route == "password":
        resp = client.post(
            f"/api/shares/{slug}/encrypt", json={"password": PASSWORD}, headers=unique_ip()
        )
    else:
        container, dek = make_container()
        resp = client.put(
            f"/api/encrypted/{slug}",
            files={"file": ("item.dxe", container, "application/octet-stream")},
            data={"dek_wrapped_owner": dek},
            headers=unique_ip(),
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is False
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert keys_of(seed, slug) == [("html-files", row["storage_path"])]
    assert stored(seed, "html-files", thumb) is None
    assert not seed.db.table("share_versions").select("id").eq("share_slug", slug).execute().data
    sweep(seed, slug)


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["clean", "pending"])
def test_restoring_an_encrypted_version_reports_a_copy_it_could_not_remove(
    client, seed, monkeypatch, cleanup_fails
):
    owner = seed.user()
    act_as(owner)
    first, dek = make_container()
    slug = post_encrypted(client, first, dek)["slug"]
    seed.adopt(slug)
    resp = client.put(
        f"/api/publish/{slug}", json={"content": NEW, "encrypted": False}, headers=unique_ip()
    )
    assert resp.status_code == 200, resp.text
    faults = Faults(monkeypatch)
    faults.remove_fails = cleanup_fails

    resp = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is cleanup_fails
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert row["enc_version"] == 1
    assert stored(seed, "html-files", row["storage_path"]) == first
    faults.remove_fails = False
    if not cleanup_fails:
        assert all(key.endswith(".dxe") for _, key in keys_of(seed, slug))
    sweep(seed, slug)


def records_of(seed, share_id: str) -> list[str]:
    return seed.db.storage.from_("html-files").list(prefix=f"cleanup/plain/{share_id}/")


@pytest.mark.parametrize("route", ["password", "container"])
def test_a_plain_copy_that_could_not_be_removed_is_not_served_and_goes_later(
    route, client, seed, monkeypatch
):
    owner = seed.user()
    act_as(owner)
    slug = seed.share(owner, content_text="private body")["slug"]
    resp = client.put(f"/api/publish/{slug}", json={"content": NEW}, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    versions = f"/api/shares/{slug}/versions"
    assert client.get(versions, headers=unique_ip()).json()["total"] == 1
    thumb = thumbnail_key(row["storage_path"])
    seed.db.storage.from_("html-files").upload(thumb, b"jpg", file_options={"content-type": "image/jpeg"})

    faults = Faults(monkeypatch)
    faults.remove_fails = True
    if route == "password":
        resp = client.post(
            f"/api/shares/{slug}/encrypt", json={"password": PASSWORD}, headers=unique_ip()
        )
    else:
        container, dek = make_container()
        resp = client.put(
            f"/api/encrypted/{slug}",
            files={"file": ("item.dxe", container, "application/octet-stream")},
            data={"dek_wrapped_owner": dek},
            headers=unique_ip(),
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True
    assert stored(seed, "html-files", thumb) is None
    assert len(records_of(seed, row["id"])) == 1
    listed = client.get(versions, headers=unique_ip())
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0 and listed.json()["versions"] == []
    assert client.get(f"{versions}/1", headers=unique_ip()).status_code == 404
    assert client.post(f"{versions}/1/restore", headers=unique_ip()).status_code == 404
    for read in ("content", "download", "raw", "preview"):
        answer = client.get(f"/api/shares/{slug}/{read}", headers=unique_ip())
        assert b"new body" not in answer.content and OLD not in answer.content, read

    # The next cleanup run finishes the removal without the user doing anything.
    faults.remove_fails = False
    assert asyncio.run(cleanup_plain_leftovers()) >= 1
    live = seed.db.table("shares").select("storage_path").eq("slug", slug).execute().data[0]
    assert keys_of(seed, slug) == [("html-files", live["storage_path"])]
    assert not seed.db.table("share_versions").select("id").eq("share_slug", slug).execute().data
    assert records_of(seed, row["id"]) == []
    sweep(seed, slug)


def test_plain_revisions_left_by_a_failed_removal_are_not_served(client, seed, monkeypatch):
    owner = seed.user()
    act_as(owner)

    def auth():
        return {**unique_ip(), "Authorization": f"Bearer {seed.api_key(owner)}"}

    created = client.post("/api/v1/documents", json={"content": "private body"}, headers=auth())
    assert created.status_code in (200, 201), created.text
    slug = created.json()["slug"]
    url = f"/api/v1/documents/{slug}"
    patched = client.patch(url, json={"content": NEW, "expected_revision": 1}, headers=auth())
    assert patched.status_code == 200, patched.text
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    assert client.get(f"{url}/revisions", headers=auth()).json()["total"] >= 1

    faults = Faults(monkeypatch)
    faults.remove_fails = True
    resp = client.post(f"/api/shares/{slug}/encrypt", json={"password": PASSWORD}, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True

    listed = client.get(f"{url}/revisions", headers=auth())
    assert b"private body" not in listed.content and b"new body" not in listed.content
    assert client.get(f"{url}/revisions/1", headers=auth()).status_code in (404, 409)
    again = client.post(f"{url}/revisions/1/restore", json={"expected_revision": 2}, headers=auth())
    assert again.status_code in (404, 409), again.text

    faults.remove_fails = False
    assert asyncio.run(cleanup_plain_leftovers()) >= 1
    assert not seed.db.table("share_revisions").select("id").eq("share_id", row["id"]).execute().data
    assert records_of(seed, row["id"]) == []
    sweep(seed, slug)


@pytest.mark.parametrize("route", ["password", "container"])
def test_a_thumbnail_that_cannot_be_removed_is_pending_and_goes_by_the_loop(
    route, client, seed, monkeypatch
):
    """NEX-65 3A (L-1): the switch decides, so a thumbnail removal that fails
    no longer fails the encryption. The answer says the cleanup is pending,
    the record lists the thumbnail, the public thumbnail stays until the
    cleanup loop removes it and then the record."""
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, content_text="private body")
    slug = share["slug"]
    before = row_of(seed, share)
    thumb = thumbnail_key(before["storage_path"])
    seed.db.storage.from_("html-files").upload(
        thumb, b"jpg", file_options={"content-type": "image/jpeg"}
    )
    real_remove = StorageBucket.remove

    def remove(bucket, paths):
        if any("thumbnails/" in p for p in paths):
            raise OSError("simulated: the removal failed")
        return real_remove(bucket, paths)

    monkeypatch.setattr(StorageBucket, "remove", remove)
    if route == "password":
        resp = client.post(
            f"/api/shares/{slug}/encrypt", json={"password": PASSWORD}, headers=unique_ip()
        )
    else:
        container, dek = make_container()
        resp = client.put(
            f"/api/encrypted/{slug}",
            files={"file": ("item.dxe", container, "application/octet-stream")},
            data={"dek_wrapped_owner": dek},
            headers=unique_ip(),
        )
    monkeypatch.undo()

    # encrypted, with the cleanup pending: the old failure is gone
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True
    after = row_of(seed, share)
    assert after.get("encrypted") or after.get("enc_version") is not None

    # the record lists the thumbnail and the public thumbnail is still open
    keys = records_of(seed, share["id"])
    assert len(keys) == 1
    record = json.loads(seed.db.storage.from_("html-files").download(keys[0]))
    assert thumb in record["thumbnails"]
    assert stored(seed, "html-files", thumb) == b"jpg"

    # one loop run removes the thumbnail and then the record
    assert asyncio.run(cleanup_plain_leftovers()) >= 1
    assert stored(seed, "html-files", thumb) is None
    assert records_of(seed, share["id"]) == []


# ---------------------------------------------------------------------------
# The old object stays while a version names it; readers are not broken
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", ["publish", "patch"])
def test_an_old_object_a_version_row_names_stays(route, client, seed):
    """Version rows written before snapshots existed point at the live object."""
    case = Rewriting(route, client, seed)
    case.setup()
    old_key = case.before["storage_path"]
    seed.db.table("share_versions").insert(
        {"share_slug": case.slug, "version_num": 1, "storage_path": old_key}
    ).execute()

    resp = case.send()

    assert resp.status_code == 200, resp.text
    assert stored(seed, "html-files", old_key) == OLD
    assert case.content() == case.expected
    sweep(seed, case.slug)


def _move_content(seed, slug: str, body: bytes) -> None:
    """What a rewrite does: new key, row moved to it, old object removed."""
    row = seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]
    key = f"shares/{slug}/{uuid.uuid4().hex}.html"
    seed.db.storage.from_("html-files").upload(key, body, file_options={"content-type": "text/html"})
    seed.db.table("shares").update({"storage_path": key, "file_size": len(body)}).eq(
        "id", row["id"]
    ).execute()
    seed.db.storage.from_("html-files").remove([row["storage_path"]])


def _overtake_reads(monkeypatch, seed, slug: str, times: int) -> None:
    """Move the content just before each of the first `times` reads of it."""
    left = [times]

    def wrap(name):
        real = getattr(StorageBucket, name)

        def read(bucket, path, *args, **kwargs):
            if left[0] and path.startswith(f"shares/{slug}"):
                left[0] -= 1
                _move_content(seed, slug, NEW.encode())
            return real(bucket, path, *args, **kwargs)

        monkeypatch.setattr(StorageBucket, name, read)

    for name in ("download", "iter_chunks", "stat"):
        wrap(name)


@pytest.mark.parametrize("path", ["content", "download", "preview"])
def test_a_reader_overtaken_by_a_rewrite_reads_the_new_content(path, client, seed, monkeypatch):
    owner = seed.user()
    act_as(owner)
    slug = seed.share(owner, content_text="private body")["slug"]
    _overtake_reads(monkeypatch, seed, slug, times=1)

    resp = client.get(f"/api/shares/{slug}/{path}", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    assert "new body" in resp.text
    assert "private body" not in resp.text
    sweep(seed, slug)


def test_a_reader_overtaken_twice_is_told_to_reload(client, seed, monkeypatch):
    owner = seed.user()
    act_as(owner)
    slug = seed.share(owner, content_text="private body")["slug"]
    _overtake_reads(monkeypatch, seed, slug, times=2)

    resp = client.get(f"/api/shares/{slug}/content", headers=unique_ip())

    assert resp.status_code == 409, resp.text
    sweep(seed, slug)


# ---------------------------------------------------------------------------
# Delete and burn follow the row's key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["delete", "burn", "v1_delete"])
def test_removing_a_rewritten_share_removes_its_new_object(how, client, seed):
    case = Rewriting("patch", client, seed)
    case.setup()
    assert case.send().status_code == 200
    assert case.content() == case.expected

    if how == "delete":
        resp = client.request("DELETE", f"/api/shares/{case.slug}", headers=unique_ip())
    elif how == "burn":
        resp = client.post(f"/api/shares/{case.slug}/burn", headers=unique_ip())
    else:
        resp = client.delete(f"/api/v1/documents/{case.slug}", headers=case.headers())

    assert resp.status_code in (200, 204), resp.text
    assert keys_of(seed, case.slug) == []


# ---------------------------------------------------------------------------
# A share whose key is not the fixed name (what stays after a rollback)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", ROUTES + ["encrypt"])
def test_a_share_with_a_new_style_key_is_read_updated_and_deleted(route, client, seed):
    case = Rewriting("publish" if route == "encrypt" else route, client, seed)
    if route != "encrypted":
        _move_content(seed, case.slug, OLD)
    case.setup()

    read = client.get(f"/api/shares/{case.slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text

    if route == "encrypt":
        resp = client.post(
            f"/api/shares/{case.slug}/encrypt", json={"password": PASSWORD}, headers=unique_ip()
        )
        assert resp.status_code == 200, resp.text
        assert opened(seed, case.row(), PASSWORD) == OLD
    else:
        resp = case.send()
        assert resp.status_code == 200, resp.text
        # What the row names is what the update sent.
        assert case.content() == case.expected

    live = case.row()["storage_path"]
    resp = client.request("DELETE", f"/api/shares/{case.slug}", headers=unique_ip())
    assert resp.status_code == 200, resp.text
    assert stored(seed, "html-files", live) is None
    sweep(seed, case.slug)


# ---------------------------------------------------------------------------
# Security High-1 regression: a dotted neighbour is another share
# ---------------------------------------------------------------------------

def test_deleting_a_share_leaves_a_dotted_neighbour_untouched(client, seed):
    """Security High-1: slug x.v2 is another share. The old sweep listed the
    prefix shares/x., which also matches shares/x.v2.html and shares/x.v2/,
    so deleting x deleted another user's live object. The sweep must touch
    exact keys only."""
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, slug="x", body="delete me")
    # The fixture uploads to its own random key; put the object at the
    # canonical fixed key the bug needs and point the row at it.
    seed.db.storage.from_("html-files").upload(
        "shares/x.html", b"delete me", file_options={"content-type": "text/html"}
    )
    seed.db.table("shares").update({"storage_path": "shares/x.html"}).eq(
        "id", share["id"]
    ).execute()
    own_path = row_of(seed, share)["storage_path"]
    assert own_path == "shares/x.html"

    neighbour_owner = seed.user()
    neighbour = seed.share(neighbour_owner, slug="x.v2", body="stay")
    seed.db.storage.from_("html-files").upload(
        "shares/x.v2.html", b"stay", file_options={"content-type": "text/html"}
    )
    seed.db.table("shares").update({"storage_path": "shares/x.v2.html"}).eq(
        "id", neighbour["id"]
    ).execute()
    n_row = row_of(seed, neighbour)

    act_as(owner)
    deleted = client.request("DELETE", "/api/shares/x", headers=unique_ip())
    assert deleted.status_code == 200, deleted.text

    # The neighbour keeps its row, its object and its public page.
    assert row_of(seed, neighbour)["storage_path"] == n_row["storage_path"]
    assert stored(seed, "html-files", n_row["storage_path"]) is not None
    act_as(neighbour_owner)
    page = client.get("/api/shares/x.v2/content", headers=unique_ip())
    assert page.status_code == 200, page.text

    # The deleted share's own object is gone.
    assert stored(seed, "html-files", own_path) is None
    sweep(seed, "x")
    sweep(seed, "x.v2")


def test_delete_removes_the_audio_and_cli_fixed_keys(client, seed):
    """F-3: audio/webm uploads were stored at shares/<slug>.weba and CLI
    uploads of an unknown type at shares/<slug>.bin; the exact-key sweep
    must name those extensions too, or an orphan stays after a delete."""
    owner = seed.user()
    act_as(owner)
    share = seed.share(owner, slug="y", body="bye")
    seed.db.storage.from_("html-files").upload(
        "shares/y.html", b"bye", file_options={"content-type": "text/html"}
    )
    seed.db.table("shares").update({"storage_path": "shares/y.html"}).eq(
        "id", share["id"]
    ).execute()
    for key in ("shares/y.weba", "shares/y.bin"):
        seed.db.storage.from_("html-files").upload(
            key, b"weba-or-bin", file_options={"content-type": "application/octet-stream"}
        )

    deleted = client.request("DELETE", "/api/shares/y", headers=unique_ip())
    assert deleted.status_code == 200, deleted.text

    for key in ("shares/y.html", "shares/y.weba", "shares/y.bin"):
        assert stored(seed, "html-files", key) is None, key
    sweep(seed, "y")
