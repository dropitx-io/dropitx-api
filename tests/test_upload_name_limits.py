"""Regression tests: a name the storage cannot carry is refused with a 400
and a message, not a 500.

A raw NUL in a file name fails the row insert with SQLSTATE 22021, and one
path segment of the storage holds at most 255 bytes in UTF-8 — on main both
ended as 500 (the multi-file route: a 251-byte name stored and 252 answered
500 from the key's ``NNN-`` prefix; the file-request route: 244 stored, 245
answered 500 from its 11-byte prefix). ``core.object_keys.object_name_problem``
answers the message and the routes refuse before anything is stored.

The test client's multipart encoder cannot carry a raw NUL, so the bodies
are hand-built, the same helper shape ``tests/test_safe_object_keys.py``
uses. Red on the parent commit: the too-long and NUL uploads answered 500
(the route's own failure text), the 400 assertions failed.
"""

from __future__ import annotations

from core.object_keys import MAX_NAME_SEGMENT_BYTES, object_name_problem, safe_object_name
from tests.conftest import act_as, unique_ip
import uuid
from datetime import datetime, timedelta, timezone

BOUNDARY = "nmBoundary"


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
# S1 — the pure function
# ---------------------------------------------------------------------------

def test_s1_object_name_problem_prefixes_and_nul():
    assert object_name_problem("x" * 251, "004-") is None
    assert object_name_problem("x" * 252, "004-") == "too long"
    assert object_name_problem("x" * 244, "ab12cd34ef-") is None
    assert object_name_problem("x" * 245, "ab12cd34ef-") == "too long"
    assert object_name_problem("a\x00b.html", "004-") == "a NUL character"
    assert object_name_problem("\x00", "004-") == "a NUL character"
    # 100 four-byte characters whose cleaned form is 100 underscores: accepted.
    assert object_name_problem("\U0001f408" * 100, "004-") is None
    # 100 three-byte kept characters: the cleaned form is 300 bytes, too long.
    assert object_name_problem("报" * 100, "004-") == "too long"
    ascii_long = "x" * 100
    assert object_name_problem(ascii_long, "004-") is None


# ---------------------------------------------------------------------------
# S2 — the multi-file route, red then green
# ---------------------------------------------------------------------------

def test_s2_multi_route_too_long_name_is_refused_with_400(client, seed):
    owner = seed.user()
    act_as(owner)
    before_count = seed.db.table("shares").select("slug").execute().count
    bad_name = "x" * 248 + ".html"  # 252 bytes cleaned; the key prefix adds 4
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [("files", bad_name, b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "File 1 has a name that is too long (at most 251 bytes)."
    # Nothing was stored: the number of share rows is unchanged (the suite
    # runs against a shared database, so the table is not empty here).
    after = seed.db.table("shares").select("slug").execute()
    assert after.count == before_count


def test_s2_multi_route_nul_name_is_refused_with_400(client, seed):
    owner = seed.user()
    act_as(owner)
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [("files", "a\x00.html", b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "File 1 has a name with a NUL character."


def test_s2_multi_route_251_byte_name_is_accepted(client, seed):
    owner = seed.user()
    act_as(owner)
    ok_name = "x" * 246 + ".html"  # 251 bytes cleaned; 4-byte prefix makes 255
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [("files", ok_name, b"<p>ok</p>", "text/html")],
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])


def test_s2_multi_route_one_bad_name_among_three_stores_nothing(client, seed):
    owner = seed.user()
    act_as(owner)
    before_count = seed.db.table("shares").select("slug").execute().count
    resp = _raw_post(
        client,
        "/api/upload/multi",
        [
            ("files", "good-1.html", b"<p>1</p>", "text/html"),
            ("files", "x" * 248 + ".html", b"<p>bad</p>", "text/html"),
            ("files", "good-3.html", b"<p>3</p>", "text/html"),
        ],
        headers=unique_ip(),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "File 2 has a name that is too long (at most 251 bytes)."
    after = seed.db.table("shares").select("slug").execute()
    assert after.count == before_count


# ---------------------------------------------------------------------------
# S3 — the file-request route, red then green
# ---------------------------------------------------------------------------

def _make_request(seed, owner_id: str) -> dict:
    slug = f"acl-nm-{uuid.uuid4().hex[:12]}"
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    return seed.db.table("file_requests").insert({
        "slug": slug,
        "user_id": owner_id,
        "expires_at": expires,
    }).execute().data[0]


def test_s3_file_request_route_limits(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id)
    act_as(None)

    too_long = _raw_post(
        client,
        f"/api/requests/{request_row['slug']}/upload",
        [("file", "x" * 241 + ".html", b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert too_long.status_code == 400, too_long.text
    assert too_long.json()["detail"] == "File name is too long (at most 244 bytes)."

    nul = _raw_post(
        client,
        f"/api/requests/{request_row['slug']}/upload",
        [("file", "a\x00.html", b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert nul.status_code == 400, nul.text
    assert nul.json()["detail"] == "File name contains a NUL character."

    ok = _raw_post(
        client,
        f"/api/requests/{request_row['slug']}/upload",
        [("file", "x" * 239 + ".html", b"<p>ok</p>", "text/html")],
        headers=unique_ip(),
    )
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------------------
# S4 — the single-file route: a NUL name answers 400 before anything is stored
# ---------------------------------------------------------------------------

def test_s4_single_route_nul_name_is_refused_with_400(client, seed):
    """The single upload route runs the same check the multi and
    file-request routes run: a NUL in the name is refused before it reaches
    the row insert a raw NUL fails with SQLSTATE 22021 (a 500 today)."""
    act_as(None)
    before_count = seed.db.table("shares").select("slug").execute().count
    resp = _raw_post(
        client,
        "/api/upload",
        [("file", "a\x00b.html", b"<p>x</p>", "text/html")],
        headers=unique_ip(),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "The file has a name with a NUL character."
    after = seed.db.table("shares").select("slug").execute()
    assert after.count == before_count
