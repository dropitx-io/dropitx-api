"""Regression tests: the two uploader fields of a file-request upload are
length-limited by the route.

``uploader_name`` and ``uploader_email`` were ``Form(default=None)`` with no
``max_length``, while the model file (``FileRequestUploadSubmit``) says 200
and 300 — the route never used the model, so an over-long field was stored
and shown to the owner. The route now carries ``max_length=200`` and
``max_length=300``; Pydantic answers 422 (``string_too_long``) past them,
counting characters, not bytes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from tests.conftest import act_as, unique_ip

BOUNDARY = "uflBoundary"


def _raw_post(client, url: str, name: str | None, email: str | None):
    parts = [("file", "x.html", b"<p>x</p>", "text/html")]
    if name is not None:
        parts.append(("uploader_name", None, name.encode(), "text/plain"))
    if email is not None:
        parts.append(("uploader_email", None, email.encode(), "text/plain"))
    chunks = []
    for field, fname, body, ctype in parts:
        cd = f'Content-Disposition: form-data; name="{field}"'
        if fname is not None:
            cd += f'; filename="{fname}"'
        chunks.append(
            b"--" + BOUNDARY.encode() + b"\r\n" + cd.encode() + b"\r\n"
            + b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body + b"\r\n"
        )
    chunks.append(b"--" + BOUNDARY.encode() + b"--\r\n")
    return client.post(
        url,
        content=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **unique_ip()},
    )


def _make_request(seed, owner_id: str) -> dict:
    slug = f"acl-len-{uuid.uuid4().hex[:12]}"
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    return seed.db.table("file_requests").insert({
        "slug": slug,
        "user_id": owner_id,
        "expires_at": expires,
    }).execute().data[0]


def test_limits_200_and_201_name(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    ok = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", "n" * 200, None)
    assert ok.status_code == 200, ok.text

    too_long = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", "n" * 201, None)
    assert too_long.status_code == 422, too_long.text
    assert too_long.json()["detail"][0]["type"] == "string_too_long"


def test_limits_300_and_301_email(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    ok = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", None, "e" * 300)
    assert ok.status_code == 200, ok.text

    too_long = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", None, "e" * 301)
    assert too_long.status_code == 422, too_long.text
    assert too_long.json()["detail"][0]["type"] == "string_too_long"


def test_a_201_character_name_is_not_stored(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    too_long = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", "n" * 201, None)
    assert too_long.status_code == 422

    act_as(owner)
    listing = client.get(f"/api/dashboard/requests/{request_row['id']}/uploads").json()
    assert listing["uploads"] == []
    assert listing["request"]["upload_count"] == 0


def test_characters_are_counted_not_bytes(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    ok = _raw_post(client, f"/api/requests/{request_row['slug']}/upload", "形" * 200, None)
    assert ok.status_code == 200, ok.text
