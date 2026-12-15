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
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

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
    assert row["storage_path"] == f"shares/{slug}.dxe"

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
    stored = object_bytes(bucket, f"shares/{slug}.dxe")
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
    assert object_bytes(bucket, f"shares/{slug}.dxe") is None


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
