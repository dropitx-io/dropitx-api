"""Live-DB regression tests: encrypted items are ciphertext-only (E2EE Stage 1).

The server stores the DXE1 container as an opaque object and serves bytes back.
Every test here builds a spec-conformant container (dxe1-spec.md §5) whose
plaintext carries a per-run canary, then checks the canary is nowhere on the
server and the public surface never lists the item.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import uuid

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.exceptions import HTTPException

from tests.conftest import act_as, unique_ip

CANARY = f"DXE1QA-{uuid.uuid4().hex}"


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def seal_container(plaintext: bytes, meta: dict, *, dek: bytes, chunk_size: int = 1024) -> bytes:
    """A DXE1 container per dxe1-spec.md §5 (the server never decrypts it)."""
    meta_json = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    sealed = len(meta_json).to_bytes(4, "big") + meta_json + plaintext
    header = b"DXE1" + chunk_size.to_bytes(4, "big") + len(sealed).to_bytes(8, "big")
    out = bytearray(header)
    count = max(1, math.ceil(len(sealed) / chunk_size))
    for i in range(count):
        chunk = sealed[i * chunk_size:(i + 1) * chunk_size]
        last = b"\x01" if i == count - 1 else b"\x00"
        aad = header + i.to_bytes(4, "big") + last
        iv = os.urandom(12)
        ct = AESGCM(dek).encrypt(iv, chunk, aad)
        out += (12 + len(chunk) + 16).to_bytes(4, "big") + iv + ct
    return bytes(out)


def make_container(canary: str = CANARY) -> tuple[bytes, str]:
    """(container, dek_wrapped_owner) whose plaintext holds the canary."""
    dek = os.urandom(32)
    container = seal_container(
        f"# qa page\n\nsecret {canary} body\n".encode("utf-8"),
        {"v": 1, "name": "qa page", "mime": "text/markdown", "kind": "text"},
        dek=dek,
    )
    return container, b64url(os.urandom(60))


def post_encrypted(client, container=None, dek=None, **data) -> dict:
    data.setdefault("dek_wrapped_owner", dek or b64url(os.urandom(60)))
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container or make_container()[0], "application/octet-stream")},
        data=data,
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def row_of(seed, slug: str) -> dict:
    return seed.db.table("shares").select("*").eq("slug", slug).execute().data[0]


def row_json(seed, slug: str) -> str:
    return json.dumps(row_of(seed, slug), default=str)


def object_bytes(bucket, path: str) -> bytes | None:
    try:
        return bucket.download(path)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Publish encrypted: the container is stored exactly, nothing else is known
# ---------------------------------------------------------------------------

def test_encrypted_publish_stores_the_container_only(client, seed):
    owner = seed.user()
    act_as(owner)
    container, dek = make_container()

    created = post_encrypted(client, container, dek, is_private=False)
    slug = created["slug"]
    row = seed.adopt(slug)

    assert created["encrypted"] is True
    assert created["enc_version"] == 1
    assert created["url"].endswith(f"/s/{slug}")

    assert row["enc_version"] == 1
    assert row["encrypted"] is True
    assert row["dek_wrapped_owner"] == dek
    assert row["content_text"] is None
    assert row["title"] is None
    assert row["language"] is None
    assert row["filename"] == f"{slug}.dxe"
    assert row["mime_type"] == "application/octet-stream"
    assert row["file_size"] == len(container)
    assert re.fullmatch(rf"shares/{slug}/[0-9a-f]{{32}}\.dxe", row["storage_path"])

    bucket = seed.db.storage.from_("html-files")
    stored = object_bytes(bucket, row["storage_path"])
    assert stored == container
    assert stored.startswith(b"DXE1")
    assert CANARY.encode() not in stored

    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert versions == []
    assert CANARY not in row_json(seed, slug)


def test_container_at_the_cap_is_accepted_and_one_byte_more_is_413(client, seed):
    act_as(seed.user())
    cap = 54_067_216

    at_cap = b"DXE1" + bytes(cap - 4)
    created = post_encrypted(client, at_cap, b64url(os.urandom(60)))
    seed.adopt(created["slug"])
    assert row_of(seed, created["slug"])["file_size"] == cap

    over_cap = b"DXE1" + bytes(cap + 1 - 4)
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", over_cap, "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert resp.status_code == 413
    assert resp.json()["detail"]["code"] == "container_too_large"


def test_wrong_magic_is_rejected(client, seed):
    act_as(seed.user())

    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", b"NOPE" + bytes(64), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "bad_container"


def test_invalid_dek_wrapped_owner_is_rejected(client, seed):
    act_as(seed.user())
    container, _ = make_container()

    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": "not-base64url!!"},
        headers=unique_ip(),
    )

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_base64url"


def test_api_key_with_write_scope_can_publish_encrypted(client, seed):
    owner = seed.user()
    act_as(None)
    raw = seed.api_key(owner, "writer", scopes=["write"])
    container, dek = make_container()

    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers={"Authorization": f"Bearer {raw}", **unique_ip()},
    )

    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])


def test_update_requires_the_owner(client, seed):
    act_as(seed.user())
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    act_as(seed.user())

    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", make_container()[0], "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )

    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Reads: meta and content carry the encrypted fields; gating is unchanged
# ---------------------------------------------------------------------------

def test_meta_and_content_carry_encrypted_fields(client, seed):
    act_as(seed.user())
    container, dek = make_container()
    slug = post_encrypted(client, container, dek, is_private=False)["slug"]
    seed.adopt(slug)

    meta = client.get(f"/api/shares/{slug}", headers=unique_ip()).json()
    assert meta["enc_version"] == 1
    assert meta["dek_wrapped_owner"] == dek
    assert meta["encrypted"] is True
    assert meta["title"] is None

    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert content["encoding"] == "base64"
    assert base64.b64decode(content["content"]) == container
    assert content["encrypted"] is True
    assert content["enc_version"] == 1
    assert content["dek_wrapped_owner"] == dek


def test_password_gating_of_an_encrypted_share(client, seed):
    act_as(seed.user())
    container, dek = make_container()
    slug = post_encrypted(client, container, dek, password="pw123456")["slug"]
    seed.adopt(slug)

    act_as(None)  # the reads below are a visitor, not the owner
    anon = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert anon["password_protected"] is True
    assert anon["content"] == ""
    assert anon["enc_version"] == 1
    assert anon["dek_wrapped_owner"] == dek

    wrong = client.post(f"/api/shares/{slug}/unlock", json={"password": "nope"}, headers=unique_ip())
    assert wrong.status_code == 401

    owner_uid = seed.users[0]
    from app.dependencies import User
    act_as(User(id=owner_uid, email=f"{owner_uid}@example.com"))
    unlocked = client.post(
        f"/api/shares/{slug}/unlock", json={"password": "pw123456"}, headers=unique_ip()
    ).json()
    assert base64.b64decode(unlocked["content"]) == container
    assert unlocked["dek_wrapped_owner"] == dek


def test_burn_after_reading_still_consumes_an_encrypted_share(client, seed):
    act_as(seed.user())
    container, _ = make_container()
    slug = post_encrypted(client, container, burn_after_reading=True)["slug"]
    seed.adopt(slug)

    first = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert first.status_code == 200

    second = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert second.status_code == 410


# ---------------------------------------------------------------------------
# Ciphertext-only public surface
# ---------------------------------------------------------------------------

def test_encrypted_item_is_left_out_of_the_public_surface(client, seed):
    owner = seed.user()
    act_as(owner)
    handle = seed.username(owner)
    container, _ = make_container()
    slug = post_encrypted(client, container, is_private=False)["slug"]
    seed.adopt(slug)

    search = client.get("/api/search", params={"q": slug}, headers=unique_ip()).json()
    assert slug not in json.dumps(search)

    explore = client.get("/api/explore", params={"sort": "recent", "limit": 100}, headers=unique_ip())
    assert slug not in explore.text

    trending = client.get("/api/explore/trending", headers=unique_ip())
    assert slug not in trending.text

    profile = client.get(f"/api/u/{handle}", headers=unique_ip())
    assert slug not in profile.text

    assert client.get(f"/api/shares/{slug}/preview", headers=unique_ip()).status_code == 404

    oembed = client.get(
        "/api/oembed", params={"url": f"http://localhost:3000/s/{slug}"}, headers=unique_ip()
    )
    assert oembed.status_code == 404

    # The owner's meta still answers, with the encrypted fields (not a listing).
    assert client.get(f"/api/shares/{slug}", headers=unique_ip()).status_code == 200


# ---------------------------------------------------------------------------
# Plain → encrypted (S2): the plain past is gone from rows and bucket
# ---------------------------------------------------------------------------

def _seed_plain_history(seed, slug: str, share_id: str, storage_path: str) -> list[str]:
    """A plain version snapshot and a revision, both holding the canary."""
    bucket = seed.db.storage.from_("html-files")
    version_path = f"versions/{slug}/1.html"
    bucket.upload(version_path, CANARY.encode(), file_options={"content-type": "text/html"})
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "content_text": f"old text {CANARY}",
        "storage_path": version_path,
        "version_num": 1,
    }).execute()
    seed.db.table("share_revisions").insert({
        "share_id": share_id,
        "revision": 1,
        "content": f"old revision {CANARY}",
        "filename": f"{slug}.html",
        "title": f"old title {CANARY}",
    }).execute()
    thumbnail = f"public/thumbnails/{storage_path.rsplit('.', 1)[0]}_thumb.jpg"
    bucket.upload(thumbnail, CANARY.encode(), file_options={"content-type": "image/jpeg"})
    return [version_path, thumbnail]


def test_encrypting_a_plain_share_retires_every_plain_copy(client, seed):
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish",
        json={"content": f"<h1>plain {CANARY}</h1>", "title": f"plain title {CANARY}"},
        headers=unique_ip(),
    )
    assert published.status_code == 200, published.text
    slug = published.json()["slug"]
    share = seed.adopt(slug)
    storage_path = share["storage_path"]
    history_paths = _seed_plain_history(seed, slug, share["id"], storage_path)

    container, dek = make_container()
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text

    bucket = seed.db.storage.from_("html-files")

    # Rows: no canary anywhere, and the row is a proper encrypted row.
    assert CANARY not in row_json(seed, slug)
    row = row_of(seed, slug)
    assert row["enc_version"] == 1 and row["dek_wrapped_owner"] == dek
    assert row["filename"] == f"{slug}.dxe"
    assert row["file_size"] == len(container)

    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert versions == []
    assert CANARY not in json.dumps(versions)

    revisions = seed.db.table("share_revisions").select("*").eq("share_id", share["id"]).execute().data
    assert revisions == []

    # Bucket: the old plain objects are gone, only the container remains.
    assert object_bytes(bucket, storage_path) is None
    for path in history_paths:
        assert object_bytes(bucket, path) is None, path
    stored = object_bytes(bucket, row["storage_path"])
    assert stored == container and stored.startswith(b"DXE1")

    # The share still serves its container.
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container


# ---------------------------------------------------------------------------
# Encrypted → encrypted: versions carry their own wrapped DEK and container
# ---------------------------------------------------------------------------

def test_update_snapshots_the_previous_container_as_a_version(client, seed):
    act_as(seed.user())
    first, dek1 = make_container()
    slug = post_encrypted(client, first, dek1)["slug"]
    seed.adopt(slug)

    second, dek2 = make_container()
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", second, "application/octet-stream")},
        data={"dek_wrapped_owner": dek2},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text

    listed = client.get(f"/api/shares/{slug}/versions", headers=unique_ip()).json()
    assert listed["total"] == 1
    version = listed["versions"][0]
    assert version["enc_version"] == 1
    assert version["dek_wrapped_owner"] == dek1
    assert version["file_size"] == len(first)
    assert version["content_text"] is None
    assert version["storage_path"].endswith(".dxe")

    version_content = client.get(
        f"/api/shares/{slug}/versions/{version['version_num']}/content", headers=unique_ip()
    ).json()
    assert base64.b64decode(version_content["content"]) == first
    assert version_content["dek_wrapped_owner"] == dek1
    assert version_content["encoding"] == "base64"

    live = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(live["content"]) == second

    bucket = seed.db.storage.from_("html-files")
    stored_version = object_bytes(bucket, version["storage_path"])
    assert stored_version is not None and stored_version.startswith(b"DXE1")

    # Restoring the encrypted version keeps the share encrypted.
    restored = client.post(
        f"/api/shares/{slug}/versions/{version['version_num']}/restore", headers=unique_ip()
    )
    assert restored.status_code == 200, restored.text
    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["dek_wrapped_owner"] == dek1
    assert row["content_text"] is None
    again = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(again["content"]) == first


def test_plain_version_content_read_is_not_available(client, seed):
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>x</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    client.put(
        f"/api/publish/{slug}", json={"content": "<p>y</p>"}, headers=unique_ip()
    )

    resp = client.get(f"/api/shares/{slug}/versions/1/content", headers=unique_ip())
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Plain updates and the legacy endpoints keep their distance from DXE1 rows
# ---------------------------------------------------------------------------

def test_plain_update_of_an_encrypted_row_is_refused(client, seed):
    act_as(seed.user())
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)

    resp = client.put(f"/api/publish/{slug}", json={"content": "<p>plain again</p>"},
                      headers=unique_ip())
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_conflict"

    explicit = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain again</p>", "encrypted": False},
        headers=unique_ip(),
    )
    assert explicit.status_code == 200, explicit.text
    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["dek_wrapped_owner"] is None
    assert row["mime_type"] == "text/html"
    assert "plain again" in row["content_text"]

    # The encrypted state was saved as a version before the plain update.
    versions = client.get(f"/api/shares/{slug}/versions", headers=unique_ip()).json()
    assert versions["total"] == 1
    assert versions["versions"][0]["enc_version"] == 1


def test_legacy_password_endpoints_refuse_an_encrypted_row(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)

    encrypt = client.post(f"/api/shares/{slug}/encrypt", json={"password": "pw123456"},
                          headers=unique_ip())
    assert encrypt.status_code == 409

    reencrypt = client.post(
        f"/api/shares/{slug}/reencrypt",
        json={"old_password": "a", "new_password": "b12345678"},
        headers=unique_ip(),
    )
    assert reencrypt.status_code == 409

    info = client.get(f"/api/shares/{slug}/encryption-info", headers=unique_ip())
    assert info.status_code == 409


# ---------------------------------------------------------------------------
# tags are user text: encryption empties them, and the schema refuses them
# ---------------------------------------------------------------------------

def test_encrypting_a_plain_share_empties_its_tags(client, seed):
    act_as(seed.user())
    published = client.post(
        "/api/publish",
        json={"content": f"<p>plain {CANARY}</p>", "title": f"plain title {CANARY}"},
        headers=unique_ip(),
    )
    assert published.status_code == 200, published.text
    slug = published.json()["slug"]
    seed.adopt(slug)
    seed.db.table("shares").update({"tags": ["qa", "leak"]}).eq("slug", slug).execute()
    assert row_of(seed, slug)["tags"] == ["qa", "leak"]

    container, dek = make_container()
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["tags"] == []
    assert "leak" not in row_json(seed, slug)


# ---------------------------------------------------------------------------
# Multi-file shares: Stage 1 encrypts single-container shares only
# ---------------------------------------------------------------------------

def test_a_multi_file_share_cannot_be_encrypted_and_nothing_is_touched(client, seed):
    owner = seed.user()
    act_as(owner)
    uploaded = client.post(
        "/api/upload/multi",
        files=[
            ("files", ("one.md", b"# one", "text/markdown")),
            ("files", ("two.html", f"<p>two {CANARY}</p>".encode(), "text/html")),
        ],
        headers=unique_ip(),
    )
    assert uploaded.status_code == 200, uploaded.text
    slug = uploaded.json()["slug"]
    share = seed.adopt(slug)
    member_paths = [f["storage_path"] for f in uploaded.json()["files"]]
    seed.objects.extend(member_paths)

    bucket = seed.db.storage.from_("html-files")

    def share_state():
        return (
            json.dumps(row_of(seed, slug), default=str, sort_keys=True),
            json.dumps(
                seed.db.table("share_files").select("*").eq("share_id", share["id"]).execute().data,
                default=str, sort_keys=True,
            ),
            {p: object_bytes(bucket, p) for p in member_paths},
        )

    before = share_state()

    container, dek = make_container()
    refused = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "multipart_share_unsupported"

    # Nothing moved: the rows and every member object are byte-identical, and
    # the refused container never landed in the bucket.
    assert share_state() == before
    assert row_of(seed, slug)["enc_version"] is None
    assert [k for k in bucket.list(prefix=f"shares/{slug}") if k.endswith(".dxe")] == []


def test_member_file_listing_of_an_encrypted_share_is_refused(client, seed):
    act_as(seed.user())
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)

    resp = client.get(f"/api/shares/{slug}/files", headers=unique_ip())
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_share_conflict"


# ---------------------------------------------------------------------------
# The v1 documents API: an encrypted row is metadata-only, never writable
# ---------------------------------------------------------------------------

def _v1_personal_key(seed, owner) -> None:
    from app.dependencies import get_api_key
    from app.main import app
    app.dependency_overrides[get_api_key] = lambda key=seed.key_auth(owner): key


def test_v1_document_update_of_an_encrypted_share_is_refused_before_any_write(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)

    resp = client.patch(
        f"/api/v1/documents/{slug}",
        json={"content": f"<p>plain again {CANARY}</p>"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_conflict"

    # Refused before any write: no snapshot, no revision bump, row identical.
    assert row_of(seed, slug) == before
    assert CANARY not in row_json(seed, slug)


def test_v1_revision_restore_of_an_encrypted_share_is_refused(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)

    resp = client.post(f"/api/v1/documents/{slug}/revisions/1/restore", json={})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_conflict"
    assert row_of(seed, slug) == before


def test_v1_document_read_of_an_encrypted_share_reports_encrypted_with_no_content(client, seed):
    owner = seed.user()
    act_as(owner)
    container, dek = make_container()
    slug = post_encrypted(client, container, dek)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    single = client.get(f"/api/v1/documents/{slug}")
    assert single.status_code == 200
    body = single.json()
    assert body["encrypted"] is True
    assert body["enc_version"] == 1
    assert body["content"] == ""
    assert CANARY not in json.dumps(body)

    listed = client.get("/api/v1/documents")
    assert listed.status_code == 200
    by_slug = {d["slug"]: d for d in listed.json()}
    assert by_slug[slug]["encrypted"] is True
    assert by_slug[slug]["enc_version"] == 1
    assert by_slug[slug]["content"] == ""


def test_v1_privacy_only_patch_of_an_encrypted_share_changes_is_private_alone(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client, is_private=False)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)
    assert before["is_private"] is False

    resp = client.patch(f"/api/v1/documents/{slug}", json={"is_private": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["is_private"] is True
    assert body["encrypted"] is True
    assert body["enc_version"] == 1
    assert body["content"] == ""  # no content in the answer either

    # Whole-row compare: is_private is the one column that moved — no revision
    # claim, no authorship columns, no content column. (updated_at rides along:
    # trigger_shares_updated_at stamps it on every UPDATE of the row, including
    # a plain share's privacy toggle.)
    after = row_of(seed, slug)
    assert after["is_private"] is True
    changed = {k for k in after if after[k] != before[k]}
    assert changed - {"updated_at"} == {"is_private"}


def test_v1_patch_with_title_on_an_encrypted_share_is_refused(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)

    resp = client.patch(f"/api/v1/documents/{slug}", json={"title": f"leaky title {CANARY}"})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_conflict"
    assert row_of(seed, slug) == before


def test_v1_patch_with_content_and_privacy_on_an_encrypted_share_is_refused(client, seed):
    """A privacy toggle mixed with a content field is still a content write."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)

    resp = client.patch(
        f"/api/v1/documents/{slug}",
        json={"content": f"<p>plain {CANARY}</p>", "is_private": True},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "encrypted_conflict"
    assert row_of(seed, slug) == before


def test_v1_privacy_patch_on_an_encrypted_share_requires_the_owner(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, seed.user())  # someone else's personal key

    resp = client.patch(f"/api/v1/documents/{slug}", json={"is_private": True})
    assert resp.status_code == 403


def test_v1_access_grant_works_on_an_encrypted_private_share(client, seed):
    owner = seed.user()
    grantee = seed.user()
    handle = seed.username(grantee, f"enc-viewer-{uuid.uuid4().hex[:8]}")
    act_as(owner)
    slug = post_encrypted(client, is_private=True)["slug"]
    seed.adopt(slug)
    _v1_personal_key(seed, owner)

    before = row_of(seed, slug)

    resp = client.put(
        f"/api/v1/documents/{slug}/access",
        json={"username": handle, "role": "viewer"},
    )
    assert resp.status_code == 200, resp.text
    grant = resp.json()
    assert "content" not in grant  # the grant carries no content
    assert grant["role"] == "viewer"
    assert grant["user_id"] == grantee.id

    grants = seed.db.table("share_access").select("*").eq("share_id", before["id"]).execute().data
    assert [g["user_id"] for g in grants] == [grantee.id]

    # The grant writes share_access only: the encrypted row is untouched.
    assert row_of(seed, slug) == before


# ---------------------------------------------------------------------------
# Security review of 526260f: B1, S1, S2, S3 and the notes
# ---------------------------------------------------------------------------

def _post_encrypted(client, data=None):
    return client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", make_container()[0], "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60)), **(data or {})},
        headers=unique_ip(),
    )


def test_encrypting_a_v1_document_leaves_no_plain_object_in_any_bucket(client, seed):
    """B1: an api document's plaintext lives in the shares bucket; the
    transition must remove it there and leave a readable encrypted row."""
    owner = seed.user()
    act_as(owner)
    _v1_personal_key(seed, owner)
    created = client.post(
        "/api/v1/documents",
        json={"content": f"# api doc {CANARY}\nbody\n", "filename": "doc.md", "is_private": False},
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    share = seed.adopt(slug)
    plain_path = share["storage_path"]
    assert plain_path.startswith(f"{owner.id}/")

    shares_bucket = seed.db.storage.from_("shares")
    html_bucket = seed.db.storage.from_("html-files")
    assert plain_path in shares_bucket.list(prefix=f"{owner.id}/")

    container, dek = make_container()
    act_as(owner)
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text

    row = row_of(seed, slug)
    assert row["source"] == "editor"
    assert row["enc_version"] == 1

    # The listing of the shares bucket for this owner: the plain key is gone.
    remaining = shares_bucket.list(prefix=f"{owner.id}/")
    assert plain_path not in remaining, remaining
    for key in remaining:
        assert CANARY.encode() not in shares_bucket.download(key)
    # No version snapshot either, in either bucket.
    assert shares_bucket.list(prefix=f"versions/{slug}/") == []
    assert html_bucket.list(prefix=f"versions/{slug}/") == []
    assert html_bucket.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert CANARY not in row_json(seed, slug)

    # The content route serves the container from html-files.
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert content["encoding"] == "base64"
    assert base64.b64decode(content["content"]) == container

    # A later v1 DELETE leaves nothing in either bucket (act_as cleared the
    # API-key override above, so it is applied again here).
    _v1_personal_key(seed, owner)
    assert client.delete(f"/api/v1/documents/{slug}").status_code == 204
    assert shares_bucket.list(prefix=f"{owner.id}/") == []
    assert html_bucket.list(prefix=f"shares/{slug}") == []
    assert seed.db.table("shares").select("id").eq("slug", slug).execute().data == []


def test_turning_encryption_off_and_reencrypting_keeps_the_page_readable(client, seed):
    """S1: the turn-off update repoints storage_path at the plain object."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish", json={"content": f"<p>plain {CANARY}</p>"}, headers=unique_ip()
    )
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    ).status_code == 200

    off = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain again</p>", "encrypted": False},
        headers=unique_ip(),
    )
    assert off.status_code == 200, off.text
    row = row_of(seed, slug)
    assert row["enc_version"] is None
    # the plain page sits at a fresh key of its own (NEX-65)
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    assert row["mime_type"] == "text/html"

    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text
    body = read.json()
    plain_back = (
        base64.b64decode(body["content"]).decode()
        if body.get("encoding") == "base64"
        else body["content"]
    )
    assert "plain again" in plain_back

    # A re-encrypt must not remove the container it just uploaded.
    again, dek2 = make_container()
    reenc = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", again, "application/octet-stream")},
        data={"dek_wrapped_owner": dek2},
        headers=unique_ip(),
    )
    assert reenc.status_code == 200, reenc.text
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == again
    assert CANARY not in row_json(seed, slug)


def test_restoring_a_plain_version_onto_an_encrypted_row_gives_the_plain_identity_back(client, seed):
    """S1: mime_type, filename and storage_path reset from the plain version."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    ).status_code == 200

    # A plain version snapshot on the encrypted row (the API cannot create one:
    # the transition deletes versions, so it is seeded directly).
    version_path = f"versions/{slug}/1.html"
    html_bucket = seed.db.storage.from_("html-files")
    html_bucket.upload(
        version_path, b"<p>restored plain</p>", file_options={"content-type": "text/html"}
    )
    seed.objects.append(version_path)
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "content_text": "restored plain",
        "storage_path": version_path,
        "version_num": 1,
    }).execute()

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    assert row["mime_type"] == "text/html"
    assert row["filename"] == f"{slug}.html"
    assert row["content_text"] == "restored plain"
    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text


def test_team_keys_are_refused_on_the_account_key_and_encrypted_endpoints(client, seed):
    """S2: a team key acts as its creator; the endpoints refuse it with 403."""
    creator = seed.user()
    act_as(creator)
    slug = post_encrypted(client)["slug"]
    seed.adopt(slug)
    before = row_of(seed, slug)

    from app.dependencies import get_api_key
    from app.main import app
    # A real team key: `_identity_dependency` calls `get_api_key` directly, so a
    # dependency override would be bypassed. `teams` is seeded by hand (this
    # Seed helper has no team-without-share path) and removed with the key in
    # FK order at the end.
    team = seed.db.table("teams").insert({
        "name": "Team S2",
        "slug": f"t-{uuid.uuid4().hex[:10]}",
        "owner_id": creator.id,
    }).execute().data[0]
    seed.db.table("team_members").insert({
        "team_id": team["id"], "user_id": creator.id, "role": "owner",
    }).execute()
    team_raw = seed.api_key(creator, "team", team_id=team["id"])
    act_as(None)
    auth = {"Authorization": f"Bearer {team_raw}"}

    got = client.get("/api/account/key", headers={**auth, **unique_ip()})
    assert got.status_code == 403
    assert got.json()["detail"]["code"] == "team_key_not_allowed"

    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    put = client.put("/api/account/key", json=body, headers={**auth, **unique_ip()})
    assert put.status_code == 403
    assert put.json()["detail"]["code"] == "team_key_not_allowed"
    assert seed.db.table("account_keys").select("*").eq("user_id", creator.id).execute().data == []

    enc = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", make_container()[0], "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers={**auth, **unique_ip()},
    )
    assert enc.status_code == 403
    assert enc.json()["detail"]["code"] == "team_key_not_allowed"
    assert row_of(seed, slug) == before

    # Teardown in FK order: the team key, its membership, then the team
    # (Seed.cleanup deletes teams before the user cascade removes api_keys).
    seed.db.table("api_keys").delete().eq("team_id", team["id"]).execute()
    seed.db.table("team_members").delete().eq("team_id", team["id"]).execute()
    seed.db.table("teams").delete().eq("id", team["id"]).execute()


# ---------------------------------------------------------------------------
# Fix round 2: restore targets the container key in every row state, removes
# the superseded object after the row update, and owner writes lose races
# against the encryption transition instead of clobbering it
# ---------------------------------------------------------------------------

def _encrypt_slug(client, slug, container, dek):
    return client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )


def test_restoring_an_encrypted_version_after_a_turn_off_serves_the_container(client, seed):
    """T1: the container comes back under a fresh key even though the row
    points at the plain .html key after the turn-off, and the superseded
    object is removed after the row update."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>plain v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert _encrypt_slug(client, slug, container, dek).status_code == 200
    assert client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain again</p>", "encrypted": False},
        headers=unique_ip(),
    ).status_code == 200
    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    # the turn-off saved the encrypted state as version 1
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert [v["version_num"] for v in versions] == [1]
    assert versions[0]["enc_version"] == 1

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["dek_wrapped_owner"] == dek
    assert re.fullmatch(rf"shares/{slug}/[0-9a-f]{{32}}\.dxe", row["storage_path"])
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container

    # the plain key the row pointed at is in neither bucket; html-files holds
    # the container and the encrypted snapshot only — the plain past is gone,
    # including the snapshot this restore itself saved of the plain state
    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    assert html.list(prefix=f"versions/{slug}/") == [f"versions/{slug}/1.dxe"]


def test_restoring_an_encrypted_version_on_an_encrypted_row_keeps_the_container_readable(client, seed):
    """T2: same key, nothing removed, the earlier container comes back."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    first, dek1 = make_container()
    assert _encrypt_slug(client, slug, first, dek1).status_code == 200
    second, dek2 = make_container()
    assert _encrypt_slug(client, slug, second, dek2).status_code == 200

    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert [v["version_num"] for v in versions] == [1]

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] == 1 and row["dek_wrapped_owner"] == dek1
    assert re.fullmatch(rf"shares/{slug}/[0-9a-f]{{32}}\.dxe", row["storage_path"])
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == first

    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert html.list(prefix=f"versions/{slug}/") == [
        f"versions/{slug}/1.dxe",
        f"versions/{slug}/2.dxe",
    ]


def test_restoring_a_plain_version_onto_an_encrypted_row_removes_the_container(client, seed):
    """T3: the superseded .dxe object goes away with the row update."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    # a plain version snapshot on the encrypted row (the API cannot create one)
    version_path = f"versions/{slug}/1.html"
    html = seed.db.storage.from_("html-files")
    html.upload(version_path, b"<p>restored plain</p>", file_options={"content-type": "text/html"})
    seed.objects.append(version_path)
    seed.db.table("share_versions").insert({
        "share_slug": slug,
        "content_text": "restored plain",
        "storage_path": version_path,
        "version_num": 1,
    }).execute()

    restored = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    assert restored.status_code == 200, restored.text

    row = row_of(seed, slug)
    assert row["enc_version"] is None
    assert row["storage_path"].startswith(f"shares/{slug}/")
    assert row["storage_path"].endswith(".html")
    assert row["mime_type"] == "text/html"
    assert row["filename"] == f"{slug}.html"
    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text
    # the container is gone from every bucket
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []


def test_an_update_losing_the_encryption_race_answers_409_and_leaves_nothing(client, seed, monkeypatch):
    """T4: a plain update whose upload lands after the transition's last sweep
    loses the conditional row update and cleans up after itself."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_with_race(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if path.startswith(f"shares/{slug}/") and path.endswith(".html") and not raced["done"]:
            raced["done"] = True
            # The encryption transition runs to completion right now; only
            # after its last sweep does this request's plain upload land.
            r = _encrypt_slug(client, slug, container, dek)
            assert r.status_code == 200, r.text
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_with_race)
    lost = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain again</p>"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert lost.status_code == 409
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["content_text"] is None
    assert row["title"] is None
    assert row["filename"] == f"{slug}.dxe"
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container
    # no plain object of the slug in either bucket
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    # no plain version row left
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert all(v["enc_version"] is not None for v in versions)


def test_a_restore_losing_the_encryption_race_answers_409_and_leaves_nothing(client, seed, monkeypatch):
    """T5: a plain restore whose upload lands after the transition's last sweep
    loses the conditional row update and cleans up after itself."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    assert client.put(
        f"/api/publish/{slug}", json={"content": "<p>v2</p>"}, headers=unique_ip()
    ).status_code == 200  # saves version 1 (plain)
    container, dek = make_container()

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_with_race(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if path.startswith(f"shares/{slug}/") and path.endswith(".html") and not raced["done"]:
            raced["done"] = True
            r = _encrypt_slug(client, slug, container, dek)
            assert r.status_code == 200, r.text
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_with_race)
    lost = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    monkeypatch.undo()
    assert lost.status_code == 409
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["content_text"] is None
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container
    assert seed.db.storage.from_("html-files").list(prefix=f"shares/{slug}") == [row["storage_path"]]
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert versions == []


def test_a_turn_off_losing_a_turn_off_race_answers_409_and_keeps_the_first_snapshot(client, seed, monkeypatch):
    """T6: the second turn-off loses, the first one's encrypted snapshot
    survives with its row and object and still restores."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()
    assert _encrypt_slug(client, slug, container, dek).status_code == 200

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_with_race(self, path, file, file_options=None):
        result = original_upload(self, path, file, file_options)
        if path.startswith(f"shares/{slug}/") and path.endswith(".html") and not raced["done"]:
            raced["done"] = True
            # The first turn-off completes while the second request sits
            # between its own snapshot and its upload.
            r = client.put(
                f"/api/publish/{slug}",
                json={"content": "<p>off once</p>", "encrypted": False},
                headers=unique_ip(),
            )
            assert r.status_code == 200, r.text
        return result

    monkeypatch.setattr(StorageBucket, "upload", upload_with_race)
    second = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>off twice</p>", "encrypted": False},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "share_state_conflict"

    read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
    assert read.status_code == 200, read.text

    # the first turn-off's encrypted snapshot: its row and its object survive
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert len(versions) == 1
    assert versions[0]["enc_version"] == 1
    snap_path = versions[0]["storage_path"]
    assert snap_path == f"versions/{slug}/{versions[0]['version_num']}.dxe"
    assert seed.db.storage.from_("html-files").download(snap_path).startswith(b"DXE1")

    restored = client.post(
        f"/api/shares/{slug}/versions/{versions[0]['version_num']}/restore",
        headers=unique_ip(),
    )
    assert restored.status_code == 200, restored.text
    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["dek_wrapped_owner"] == dek
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container


def test_a_custom_slug_needs_at_least_one_letter_or_digit(client, seed):
    """T7: '-' and '---' are refused; hyphenated names with a letter or digit
    stay accepted."""
    owner = seed.user()
    act_as(owner)
    for bad in ("-", "---"):
        resp = _post_encrypted(client, {"custom_slug": bad})
        assert resp.status_code == 400, (bad, resp.text)
        assert resp.json()["detail"]["code"] == "invalid_slug"
        assert seed.db.table("shares").select("id").eq("slug", bad).execute().data == []

    for good in ("a-", "-a", "a-b"):
        resp = _post_encrypted(client, {"custom_slug": good})
        assert resp.status_code == 200, (good, resp.text)
        seed.adopt(resp.json()["slug"])


def test_a_failed_history_delete_after_the_switch_is_pending(client, seed, monkeypatch):
    """T8, NEX-65: the version and revision rows go after the switch; when that
    fails the share is encrypted and the answer says the cleanup is pending."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish",
        json={"content": f"<p>plain {CANARY}</p>"},
        headers=unique_ip(),
    )
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()

    from core.db import QueryBuilder

    def delete_boom(self):
        raise RuntimeError("version-row delete failed")

    monkeypatch.setattr(QueryBuilder, "delete", delete_boom)
    resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleanup_pending"] is True
    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container
    assert CANARY not in row_json(seed, slug)


def test_an_update_upload_landing_after_the_transition_is_removed(client, seed, monkeypatch):
    """The other interleaving of T4: the transition finishes first and only
    then does the plain upload land — removing the raced upload is the only
    thing standing between the slug and a plain object on an encrypted share."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    container, dek = make_container()

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_transition_first(self, path, file, file_options=None):
        if path.startswith(f"shares/{slug}/") and path.endswith(".html") and not raced["done"]:
            raced["done"] = True
            # The transition runs to completion BEFORE this request's plain
            # upload: every sweep has already run when the object lands.
            r = _encrypt_slug(client, slug, container, dek)
            assert r.status_code == 200, r.text
        return original_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", upload_transition_first)
    lost = client.put(
        f"/api/publish/{slug}",
        json={"content": "<p>plain again</p>"},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert lost.status_code == 409
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["content_text"] is None
    assert row["title"] is None
    assert row["filename"] == f"{slug}.dxe"
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container

    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    assert html.list(prefix=f"versions/{slug}/") == []
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert versions == []


def test_a_restore_upload_landing_after_the_transition_is_removed(client, seed, monkeypatch):
    """The other interleaving of T5: the transition finishes first and only
    then does the restore's plain upload land."""
    owner = seed.user()
    act_as(owner)
    published = client.post("/api/publish", json={"content": "<p>v1</p>"}, headers=unique_ip())
    slug = published.json()["slug"]
    seed.adopt(slug)
    assert client.put(
        f"/api/publish/{slug}", json={"content": "<p>v2</p>"}, headers=unique_ip()
    ).status_code == 200  # saves version 1 (plain)
    container, dek = make_container()

    from core.db import StorageBucket
    original_upload = StorageBucket.upload
    raced = {"done": False}

    def upload_transition_first(self, path, file, file_options=None):
        if path.startswith(f"shares/{slug}/") and path.endswith(".html") and not raced["done"]:
            raced["done"] = True
            r = _encrypt_slug(client, slug, container, dek)
            assert r.status_code == 200, r.text
        return original_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", upload_transition_first)
    lost = client.post(f"/api/shares/{slug}/versions/1/restore", headers=unique_ip())
    monkeypatch.undo()
    assert lost.status_code == 409
    assert lost.json()["detail"]["code"] == "share_state_conflict"

    row = row_of(seed, slug)
    assert row["enc_version"] == 1
    assert row["content_text"] is None
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container

    html = seed.db.storage.from_("html-files")
    assert html.list(prefix=f"shares/{slug}") == [row["storage_path"]]
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    assert html.list(prefix=f"versions/{slug}/") == []
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert versions == []


def test_a_plain_write_racing_inside_the_transition_is_swept(client, seed, monkeypatch):
    """A plain writer can race inside step 4: its plain version row and
    snapshot object, an orphan snapshot object, and a v1 revision row all
    survive the sweeps — step 5 takes them down."""
    owner = seed.user()
    act_as(owner)
    published = client.post(
        "/api/publish",
        json={"content": f"<p>plain {CANARY}</p>"},
        headers=unique_ip(),
    )
    slug = published.json()["slug"]
    share = seed.adopt(slug)
    container, dek = make_container()

    from core.db import QueryBuilder
    import asyncio
    import threading
    original_do_delete = QueryBuilder._do_delete
    revision_deletes = {"n": 0}

    async def do_delete_with_race(self, conn):
        result = await original_do_delete(self, conn)
        if self._table == "share_revisions":
            revision_deletes["n"] += 1
            if revision_deletes["n"] == 1:
                # A plain writer races right after the transition's
                # revision-row delete and before the share-row update. The
                # plant runs on its own thread and this hook yields the shim's
                # background loop until it is done: a sync shim call from the
                # loop's own thread, or blocking that thread, would deadlock.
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
                        "share_id": share["id"],
                        "revision": 1,
                        "content": f"raced revision {CANARY}",
                    }).execute()
                    done.set()

                threading.Thread(target=plant).start()
                while not done.is_set():
                    await asyncio.sleep(0.02)
        return result

    monkeypatch.setattr(QueryBuilder, "_do_delete", do_delete_with_race)
    resp = _encrypt_slug(client, slug, container, dek)
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text

    # no plain version row for the slug, no revision row for the share
    versions = seed.db.table("share_versions").select("*").eq("share_slug", slug).execute().data
    assert all(v["enc_version"] is not None for v in versions)
    revisions = seed.db.table("share_revisions").select("*").eq("share_id", share["id"]).execute().data
    assert revisions == []
    # the only objects under versions/{slug}/ end in .dxe
    html = seed.db.storage.from_("html-files")
    assert [k for k in html.list(prefix=f"versions/{slug}/") if not k.endswith(".dxe")] == []
    # the canary is in no row and no object of either bucket
    assert CANARY not in row_json(seed, slug)
    for key in html.list(prefix=f"versions/{slug}/"):
        assert CANARY.encode() not in html.download(key)
    stored = html.download(row_of(seed, slug)["storage_path"])
    assert CANARY.encode() not in stored
    assert seed.db.storage.from_("shares").list(prefix=f"shares/{slug}") == []
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container


def test_a_stranger_gets_404_on_the_files_route_of_a_private_encrypted_share(client, seed):
    """S3: visibility first, so a private encrypted share is not distinguishable."""
    owner = seed.user()
    act_as(owner)
    slug = post_encrypted(client, is_private=True)["slug"]
    seed.adopt(slug)
    plain = client.post("/api/publish", json={"content": "<p>x</p>"}, headers=unique_ip()).json()["slug"]
    seed.adopt(plain)
    seed.db.table("shares").update({"is_private": True}).eq("slug", plain).execute()

    act_as(None)
    encrypted_status = client.get(f"/api/shares/{slug}/files", headers=unique_ip()).status_code
    plain_status = client.get(f"/api/shares/{plain}/files", headers=unique_ip()).status_code
    assert encrypted_status == 404 == plain_status

    # The owner still reads the encrypted 409.
    act_as(owner)
    assert client.get(f"/api/shares/{slug}/files", headers=unique_ip()).status_code == 409


def test_a_failed_upload_after_the_insert_leaves_no_row_and_no_object(client, seed, monkeypatch):
    """N5: the row is the claim; a failed upload removes the row, never an object."""
    owner = seed.user()
    act_as(owner)

    # The upload seam of create_encrypted_share is sync (it runs through
    # upload_with_cancel_rollback's thread): the stub is a plain def.
    def broken_upload(path, container):
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr("app.internal.e2ee._upload_container_sync", broken_upload)
    resp = _post_encrypted(client, {"custom_slug": "qa-n5-failed-upload"})
    assert resp.status_code == 500

    assert seed.db.table("shares").select("id").eq("slug", "qa-n5-failed-upload").execute().data == []
    assert seed.db.storage.from_("html-files").list(prefix="shares/qa-n5-failed-upload") == []
    assert seed.db.storage.from_("shares").list(prefix="shares/qa-n5-failed-upload") == []


def test_a_taken_custom_slug_leaves_the_existing_share_object_untouched(client, seed):
    """N5: a lost slug race must not delete or overwrite the other share's object."""
    owner = seed.user()
    other = seed.user()
    act_as(owner)
    first, dek1 = make_container()
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", first, "application/octet-stream")},
        data={"dek_wrapped_owner": dek1, "custom_slug": "qa-taken-slug"},
        headers=unique_ip(),
    )
    assert created.status_code == 200, created.text
    seed.adopt("qa-taken-slug")
    bucket = seed.db.storage.from_("html-files")
    live = row_of(seed, "qa-taken-slug")["storage_path"]
    before = bucket.download(live)

    act_as(other)
    second = _post_encrypted(client, {"custom_slug": "qa-taken-slug"})
    assert second.status_code == 409

    assert bucket.download(live) == before
    assert row_of(seed, "qa-taken-slug")["dek_wrapped_owner"] == dek1


def test_an_oversized_password_is_refused_before_anything_is_stored(client, seed):
    """N6: bcrypt's 72-byte limit is enforced up front with a stable 400."""
    owner = seed.user()
    act_as(owner)
    resp = _post_encrypted(client, {"password": "x" * 100, "custom_slug": "qa-n6-long-password"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_password"
    assert seed.db.table("shares").select("id").eq("slug", "qa-n6-long-password").execute().data == []
    assert seed.db.storage.from_("html-files").list(prefix="shares/qa-n6-long-password") == []


def test_the_password_validator_rejects_empty_and_oversized_values():
    """N6: the validator itself (an empty multipart field never reaches it —
    the transport drops it — so the boundary lives on the function)."""
    from app.internal.e2ee import _validate_password

    assert _validate_password(None) is None
    assert _validate_password("pw123456") == "pw123456"
    with pytest.raises(HTTPException) as exc:
        _validate_password("")
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "invalid_password"
    with pytest.raises(HTTPException) as exc:
        _validate_password("x" * 73)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "invalid_password"


def test_a_custom_slug_outside_the_charset_is_refused(client, seed):
    """N4, this endpoint: a slug is a URL path segment (a-z, 0-9, '-')."""
    owner = seed.user()
    act_as(owner)
    for bad in ("bad slug", "has/slash", "UPPER", "dot.name", "../evil", "a b?c#d"):
        resp = _post_encrypted(client, {"custom_slug": bad})
        assert resp.status_code == 400, (bad, resp.text)
        assert resp.json()["detail"]["code"] == "invalid_slug"
        assert seed.db.table("shares").select("id").eq("slug", bad).execute().data == []


def test_a_plain_row_with_no_object_can_still_be_encrypted(client, seed):
    """N7: remove([]) raises, so an empty removal list must be skipped."""
    owner = seed.user()
    act_as(owner)
    slug = f"qa-n7-{uuid.uuid4().hex[:10]}"
    seed.db.table("shares").insert({
        "slug": slug,
        "user_id": owner.id,
        "filename": f"{slug}.html",
        "source": "upload",
        "storage_path": None,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "is_private": False,
    }).execute()
    seed.adopt(slug)

    container, dek = make_container()
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    assert row_of(seed, slug)["enc_version"] == 1
    content = client.get(f"/api/shares/{slug}/content", headers=unique_ip()).json()
    assert base64.b64decode(content["content"]) == container


def test_account_key_responses_carry_no_store(client, seed):
    """N8: the key material is never cacheable."""
    act_as(seed.user())
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    created = client.put("/api/account/key", json=body, headers=unique_ip())
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"

    read = client.get("/api/account/key", headers=unique_ip())
    assert read.status_code == 200
    assert read.headers["cache-control"] == "no-store"

    replaced = client.put(
        "/api/account/key",
        json={**body, "salt": b64url(os.urandom(16)), "prev_updated_at": created.json()["updated_at"]},
        headers=unique_ip(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.headers["cache-control"] == "no-store"


def test_a_plain_object_recreated_mid_transition_is_swept_again(client, seed, monkeypatch):
    """N9b: a plain publish racing the transition is removed a second time."""
    owner = seed.user()
    act_as(owner)
    canary_body = f"<p>plain {CANARY}</p>".encode()
    published = client.post(
        "/api/publish", json={"content": canary_body.decode()}, headers=unique_ip()
    )
    slug = published.json()["slug"]
    share = seed.adopt(slug)
    plain_path = share["storage_path"]
    bucket = seed.db.storage.from_("html-files")
    assert object_bytes(bucket, plain_path) is not None

    from core.db import StorageBucket
    original_remove = StorageBucket.remove
    state = {"removals_of_plain": 0}

    def remove_with_race(self, paths):
        result = original_remove(self, paths)
        if plain_path in paths:
            state["removals_of_plain"] += 1
            if state["removals_of_plain"] == 1:
                # The strict removal just ran; a racing plain publish re-creates
                # the object here, before the post-row-update sweep runs.
                bucket.upload(plain_path, canary_body, file_options={"content-type": "text/html"})
        return result

    monkeypatch.setattr(StorageBucket, "remove", remove_with_race)
    container, dek = make_container()
    resp = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": dek},
        headers=unique_ip(),
    )
    monkeypatch.undo()
    assert resp.status_code == 200, resp.text
    assert state["removals_of_plain"] >= 2
    assert object_bytes(bucket, plain_path) is None
    assert CANARY not in row_json(seed, slug)
