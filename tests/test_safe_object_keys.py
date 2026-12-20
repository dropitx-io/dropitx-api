"""A caller's file name must not put an unsafe character into a storage key.

Four runs, per the brief:
- U: the pure function over every code point.
- M1: the multi-file upload route, red on main, green on the branch.
- M2: the anonymous upload to a file request, red on main, green on the branch.
- M3: ordinary names keep exactly the keys main builds.

The test client's own multipart encoder percent-encodes control characters
(that is the client's behaviour, not a protection), so every upload here
sends a hand-built body: the raw bytes a real client would send.

This is a new file rather than a growth of the two existing ones:
``tests/test_file_requests.py`` mocks ``core.config.settings`` for its whole
module and mocks the storage client, so a live-storage test cannot live
there, and ``tests/test_multi_file_share_storage.py`` covers deletion
behaviour with encoder-built bodies. Keeping U, M1, M2 and M3 together makes
each red and green run one pytest command.
"""

from __future__ import annotations

import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.object_keys import safe_object_name
from tests.conftest import act_as, unique_ip

BOUNDARY = "XtEsTbOuNdArYx"


def _kept(ch: str) -> bool:
    """The rule a key's name part must obey, re-derived here for assertions."""
    return ch in ".-_" or unicodedata.category(ch)[0] in ("L", "N")


def _raw_multipart(parts: list[tuple[str, str, bytes, str]]) -> bytes:
    """One multipart/form-data body whose filenames travel verbatim (UTF-8)."""
    chunks = []
    for field, name, body, content_type in parts:
        chunks.append(
            b"--" + BOUNDARY.encode() + b"\r\n"
            b'Content-Disposition: form-data; name="' + field.encode() + b'"; filename="'
            + name.encode("utf-8") + b'"\r\n'
            + b"Content-Type: " + content_type.encode() + b"\r\n\r\n"
            + body + b"\r\n"
        )
    chunks.append(b"--" + BOUNDARY.encode() + b"--\r\n")
    return b"".join(chunks)


def _raw_post(client, url: str, parts, headers=None):
    return client.post(
        url,
        content=_raw_multipart(parts),
        headers={
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
            **(headers or {}),
        },
    )


def _object_exists(seed, path: str) -> bool:
    try:
        seed.db.storage.from_("html-files").download(path)
    except Exception:
        return False
    return True


# ---------------------------------------------------------------------------
# U — the pure function
# ---------------------------------------------------------------------------

def test_u_safe_object_name_over_every_code_point():
    """Every code point maps to one kept character, surrogates excluded."""
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue  # surrogates
        out = safe_object_name(chr(cp))
        assert len(out) == 1, f"U+{cp:04X}: length changed"
        assert _kept(out), f"U+{cp:04X}: {out!r} is not a kept character"

    kept_name = "aA9.-_Àé中अالعربية_0.html"
    assert safe_object_name(kept_name) == kept_name
    mixed = "café <report> v2/3\\final\ufffe.md"
    assert len(safe_object_name(mixed)) == len(mixed)


# ---------------------------------------------------------------------------
# M1 — the multi-file upload route
# ---------------------------------------------------------------------------

def test_m1_multi_upload_control_name_key_and_removal(client, seed):
    """A member named with U+0001: safe key, and the share delete removes it."""
    owner = seed.user()
    act_as(owner)
    bad_name = "a\x01.html"
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [
            ("files", "index.html", b"<p>one</p>", "text/html"),
            ("files", bad_name, b"<p>two</p>", "text/html"),
        ],
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    slug = data["slug"]
    print("SHARE-SLUG", slug)
    seed.adopt(slug)
    keys = [f["storage_path"] for f in data["files"]]
    for key in keys:
        print("OBJ-KEY", ascii(key))
    seed.objects.extend(keys)
    bad_key = keys[1]

    # The display name stays as sent, in the answer and in the listing.
    assert data["files"][1]["filename"] == bad_name
    listing = client.get(f"/api/shares/{slug}/files").json()
    assert [f["filename"] for f in listing["files"]] == ["index.html", bad_name]

    # The app's own delete path runs before the assertions, so a red run
    # still measures what it leaves stored.
    del_status = client.delete(f"/api/shares/{slug}").status_code
    leftovers = [ascii(k) for k in keys if _object_exists(seed, k)]
    print("DELETE-STATUS", del_status)
    print("LEFT-AFTER-DELETE", leftovers)

    tail = bad_key[-len(bad_name):]
    assert all(_kept(ch) for ch in tail), f"member key name part unsafe: {ascii(bad_key)}"
    assert del_status == 200
    assert leftovers == [], f"objects survived the share delete: {leftovers}"


@pytest.mark.parametrize(
    "bad_name",
    ["a\ufffe.html", "a\uffff.html", "a/b.html", "a\\b.html", "../../x.html"],
)
def test_m1_multi_upload_other_unsafe_names(client, seed, bad_name):
    """The other unsafe names: no character of the kind survives into a key."""
    owner = seed.user()
    act_as(owner)
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [("files", bad_name, b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    slug = data["slug"]
    print("SHARE-SLUG", slug)
    seed.adopt(slug)
    key = data["files"][0]["storage_path"]
    print("OBJ-KEY", ascii(key))
    seed.objects.append(key)
    assert data["files"][0]["filename"] == bad_name

    del_status = client.delete(f"/api/shares/{slug}").status_code
    leftover = _object_exists(seed, key)
    print("DELETE-STATUS", del_status, "LEFT-AFTER-DELETE:", leftover)

    tail = key[-len(bad_name):]
    assert all(_kept(ch) for ch in tail), f"key name part unsafe: {ascii(key)}"
    assert del_status == 200
    assert not leftover, f"object survived the share delete: {ascii(key)}"


# ---------------------------------------------------------------------------
# M2 — the anonymous upload to a file request
# ---------------------------------------------------------------------------

def test_m2_file_request_upload_control_name(client, seed):
    """A stranger uploads a\\x01.html to an owner's request: safe key, removable."""
    owner = seed.user()
    act_as(owner)
    req_slug = f"acl-req-{uuid.uuid4().hex[:12]}"
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    created = seed.db.table("file_requests").insert({
        "slug": req_slug,
        "user_id": owner.id,
        "expires_at": expires,
    }).execute().data[0]
    request_id = created["id"]
    print("REQ-ID", request_id)
    try:
        act_as(None)  # a stranger: no user at all
        bad_name = "a\x01.html"
        resp = _raw_post(
            client,
            f"/api/requests/{req_slug}/upload",
            [("file", bad_name, b"<p>x</p>", "text/html")],
            headers=unique_ip(),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["filename"] == bad_name
        row = seed.db.table("file_request_uploads").select(
            "storage_path, filename"
        ).eq("file_request_id", request_id).execute().data[0]
        key = row["storage_path"]
        print("OBJ-KEY", ascii(key))
        seed.objects.append(key)

        # The owner's delete path runs before the assertions, so a red run
        # still measures what it leaves stored.
        act_as(owner)
        del_status = client.delete(f"/api/dashboard/requests/{request_id}").status_code
        leftover = _object_exists(seed, key)
        print("DELETE-STATUS", del_status, "LEFT-AFTER-DELETE:", leftover)

        tail = key[-len(bad_name):]
        assert all(_kept(ch) for ch in tail), f"key name part unsafe: {ascii(key)}"
        assert del_status == 200
        assert not leftover, f"object survived the request delete: {ascii(key)}"
    finally:
        # seed does not know this table; the app delete removes it on both
        # runs, this only covers a failure before that delete.
        seed.db.table("file_requests").delete().eq("id", request_id).execute()


# ---------------------------------------------------------------------------
# M3 — ordinary names keep main's exact keys
# ---------------------------------------------------------------------------

def test_m3_ordinary_names_keep_main_keys(client, seed):
    """a.html, My_Page-2.md, café.html and báo-cáo.html key exactly as on main."""
    owner = seed.user()
    act_as(owner)
    names = ["a.html", "My_Page-2.md", "café.html", "báo-cáo.html"]
    parts = [
        (
            "files",
            name,
            f"<p>{i}</p>".encode(),
            "text/html" if name.endswith(".html") else "text/markdown",
        )
        for i, name in enumerate(names)
    ]
    resp = _raw_post(client, "/api/upload/multi", parts, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    data = resp.json()
    slug = data["slug"]
    print("SHARE-SLUG", slug)
    seed.adopt(slug)
    keys = [f["storage_path"] for f in data["files"]]
    for i, (name, key) in enumerate(zip(names, keys)):
        print("OBJ-KEY", ascii(key))
        # main's exact formula, character for character.
        assert key == f"shares/{slug}/{i:03d}-{name}", (name, key)
    assert [f["filename"] for f in data["files"]] == names
    seed.objects.extend(keys)
    listing = client.get(f"/api/shares/{slug}/files").json()
    assert [f["filename"] for f in listing["files"]] == names

    assert client.delete(f"/api/shares/{slug}").status_code == 200
    assert all(not _object_exists(seed, k) for k in keys)
