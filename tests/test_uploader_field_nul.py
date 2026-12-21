"""Regression tests (Low-2, the PR #62 security review): a NUL in an
uploader field answers 400 beside the file-name check, not a 500.

``uploader_name`` and ``uploader_email`` went into the file_request_uploads
row as given; a raw NUL fails the row insert with SQLSTATE 22021, so the
upload answered 500 — after its object was stored and removed again. The
route now refuses a NUL in either field with a 400, right beside the
file-name check, before anything is stored.

The test client's multipart encoder cannot carry a raw NUL, so the bodies
are hand-built, the same helper shape ``tests/test_uploader_field_limits.py``
uses. Red on the parent commit: the NUL uploads answered 500 (the route's
own failure text) and the 400 assertions failed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from tests.conftest import act_as, unique_ip

BOUNDARY = "nulBoundary"


def _raw_post(client, url: str, *, name: bytes | None, email: bytes | None):
    parts = [(b"file", b"x.html", b"<p>x</p>", b"text/html")]
    if name is not None:
        parts.append((b"uploader_name", None, name, b"text/plain"))
    if email is not None:
        parts.append((b"uploader_email", None, email, b"text/plain"))
    chunks = []
    for field, fname, body, ctype in parts:
        cd = b'Content-Disposition: form-data; name="' + field + b'"'
        if fname is not None:
            cd += b'; filename="' + fname + b'"'
        chunks.append(
            b"--" + BOUNDARY.encode() + b"\r\n" + cd + b"\r\n"
            + b"Content-Type: " + ctype + b"\r\n\r\n" + body + b"\r\n"
        )
    chunks.append(b"--" + BOUNDARY.encode() + b"--\r\n")
    return client.post(
        url,
        content=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **unique_ip()},
    )


def _make_request(seed, owner_id: str) -> dict:
    slug = f"acl-nul-{uuid.uuid4().hex[:12]}"
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    return seed.db.table("file_requests").insert({
        "slug": slug,
        "user_id": owner_id,
        "expires_at": expires,
    }).execute().data[0]


def _stored_uploads(seed, request_id: str) -> list:
    return seed.db.table("file_request_uploads").select("id").eq(
        "file_request_id", request_id
    ).execute().data or []


def test_a_nul_in_the_uploader_name_answers_400(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    resp = _raw_post(
        client, f"/api/requests/{request_row['slug']}/upload",
        name=b"ab\x00cd", email=None,
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Uploader name contains a NUL character."
    assert _stored_uploads(seed, request_row["id"]) == []


def test_a_nul_in_the_uploader_email_answers_400(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    resp = _raw_post(
        client, f"/api/requests/{request_row['slug']}/upload",
        name=None, email=b"uploader\x00@example.com",
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Uploader email contains a NUL character."
    assert _stored_uploads(seed, request_row["id"]) == []


def test_clean_uploader_fields_still_pass(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    resp = _raw_post(
        client, f"/api/requests/{request_row['slug']}/upload",
        name=b"Phuong", email=b"uploader@example.com",
    )
    assert resp.status_code == 200, resp.text
