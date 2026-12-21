"""Regression tests: displayed names carry no invisible direction controls.

Two anonymous routes store the caller's file name as the displayed name:
``POST /api/upload/multi`` and ``POST /api/requests/{slug}/upload``. A
direction control (U+202A-U+202E, U+2066-U+2069) or a C1 control
(U+007F-U+009F) in it is carried raw in the JSON, so a stranger can upload
``invoice\\u202Efdp.exe`` to an owner's request and a listing that does not
isolate the direction shows ``invoiceexe.pdf``.

The decision (default; Kaito left replace or refuse open) is replace, never
refuse: ``core.object_keys.safe_display_name`` turns exactly the 42 code
points into ``_``, everything else stays as sent, the length is unchanged.
The storage key keeps using the raw name through ``safe_object_name`` (PR
#58), so keys are exactly main's.

The test client's own multipart encoder percent-encodes control characters,
so every upload here sends a hand-built body (the raw bytes a real client
would send), the same helper shape ``tests/test_safe_object_keys.py`` uses.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from core.object_keys import safe_display_name, safe_object_name
from tests.conftest import act_as, unique_ip

BOUNDARY = "XtEsTbOuNdArYx"

# The 42 code points of the decision: DEL + C1, the bidi embedding controls,
# the bidi isolates.
REPLACED = (
    [chr(cp) for cp in range(0x007F, 0x00A0)]
    + [chr(cp) for cp in range(0x202A, 0x202F)]
    + [chr(cp) for cp in range(0x2066, 0x206A)]
)


def _raw_multipart(parts: list[tuple[str, str, bytes, str]]) -> bytes:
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


# ---------------------------------------------------------------------------
# N1 — the pure function
# ---------------------------------------------------------------------------

def test_n1_safe_display_name_over_every_code_point():
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue  # surrogates are not str characters
        ch = chr(cp)
        out = safe_display_name(ch)
        if ch in REPLACED:
            assert out == "_", f"U+{cp:04X} must become _, got {out!r}"
        else:
            assert out == ch, f"U+{cp:04X} must stay as sent, got {out!r}"
    mixed = "a\u202Eb\u0085c\u2067d.exe"
    assert safe_display_name(mixed) == "a_b_c_d.exe"
    assert len(safe_display_name(mixed)) == len(mixed)
    assert safe_display_name("báo-cáo.html") == "báo-cáo.html"


# ---------------------------------------------------------------------------
# N2 — the multi-file route, red then green
# ---------------------------------------------------------------------------

def test_n2_multi_upload_display_names_are_cleaned(client, seed):
    owner = seed.user()
    act_as(owner)
    members = [
        ("a\u202Eb.html", b"<p>1</p>", "text/html"),
        ("a\u2066b.html", b"<p>2</p>", "text/html"),
        ("a\u007Fb.html", b"<p>3</p>", "text/html"),
        ("a\u0085b.html", b"<p>4</p>", "text/html"),
        ("a\u009Fb.md", b"<p>5</p>", "text/markdown"),
    ]
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [("files", name, body, ctype) for name, body, ctype in members],
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    slug = data["slug"]
    seed.adopt(slug)

    got = [f["filename"] for f in data["files"]]
    assert got == ["a_b.html", "a_b.html", "a_b.html", "a_b.html", "a_b.md"], ascii(got)
    listing = client.get(f"/api/shares/{slug}/files").json()
    assert [f["filename"] for f in listing["files"]] == got
    # The member bytes are unchanged, and the keys still keep the raw name's
    # safe form (safe_object_name is not touched by this change).
    for i, (name, body, _ctype) in enumerate(members):
        f = data["files"][i]
        stored = seed.db.storage.from_("html-files").download(f["storage_path"])
        assert stored == body
        tail = f["storage_path"].split("/")[-1]
        assert tail.endswith(safe_object_name(name)), ascii(tail)


# ---------------------------------------------------------------------------
# N3 — the file-request route, red then green
# ---------------------------------------------------------------------------

def test_n3_file_request_upload_display_name_is_cleaned(client, seed):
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
    try:
        act_as(None)  # a stranger uploads to the owner's request
        resp = _raw_post(
            client,
            f"/api/requests/{req_slug}/upload",
            [("file", "invoice\u202Efdp.exe", b"<p>x</p>", "text/html")],
            headers=unique_ip(),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["filename"] == "invoice_fdp.exe"

        act_as(owner)  # the owner reads the listing
        listing = client.get(f"/api/dashboard/requests/{request_id}/uploads").json()
        uploads = listing["uploads"] if isinstance(listing, dict) else listing
        names = [u["filename"] for u in uploads]
        assert names == ["invoice_fdp.exe"], ascii(names)
    finally:
        seed.db.table("file_requests").delete().eq("id", request_id).execute()
