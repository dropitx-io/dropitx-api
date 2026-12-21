"""Live tests: a file request's upload limit is counted atomically.

Twelve uploads hit a ``max_files = 3`` request at the same time. On main the
count was read-then-written (``upload_count + 1``) inside a ``try`` whose
``except`` only logged, so concurrent uploads read the same count and the
limit was passed (PR #58 review: 20 at once, count 13). On the branch the
slot is claimed with a compare-and-set (``WHERE upload_count = <read>``), so
exactly three uploads win and the others are undone with a 400 that names
the limit.

Runs against the real Postgres + MinIO from CI. The route is async and its
storage calls run in threads, so the twelve uploads fire through
``httpx.AsyncClient`` on one ASGI app with ``asyncio.gather`` — real overlap
in one process.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.main import app
from tests.conftest import act_as


def _make_request(seed, owner_id: str, max_files: int) -> dict:
    slug = f"acl-cnt-{uuid.uuid4().hex[:12]}"
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    row = seed.db.table("file_requests").insert({
        "slug": slug,
        "user_id": owner_id,
        "expires_at": expires,
        "max_files": max_files,
    }).execute().data[0]
    return row


def _multipart(i: int) -> tuple[bytes, str]:
    boundary = f"cntBoundary{i}"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="f{i}.html"\r\n'
        "Content-Type: text/html\r\n\r\n"
        f"<p>upload {i}</p>\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    return body, f"multipart/form-data; boundary={boundary}"


async def _fire_all(slug: str, count: int) -> list[httpx.Response]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:

        async def one(i: int) -> httpx.Response:
            body, ctype = _multipart(i)
            return await ac.post(
                f"/api/requests/{slug}/upload",
                content=body,
                headers={
                    "Content-Type": ctype,
                    # Own rate-limit bucket per call (CF-Connecting-IP is trusted).
                    "cf-connecting-ip": f"10.77.{i // 250}.{i % 250}",
                },
            )

        return list(await asyncio.gather(*[one(i) for i in range(count)]))


def test_c1_twelve_at_once_only_three_win(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id, max_files=3)

    results = asyncio.run(_fire_all(request_row["slug"], 12))

    statuses = sorted(r.status_code for r in results)
    ok = [r for r in results if r.status_code == 200]
    limited = [r for r in results if r.status_code == 400]
    assert len(ok) == 3, f"statuses: {statuses}"
    assert len(limited) == 9
    for r in limited:
        assert r.json()["detail"] == "Maximum 3 files allowed for this request"

    rows = seed.db.table("file_request_uploads").select("*").eq(
        "file_request_id", request_row["id"]
    ).execute().data
    assert len(rows) == 3
    for row in rows:
        # The object of every kept upload is really there.
        seed.db.storage.from_("html-files").download(row["storage_path"])

    act_as(owner)
    listing = client.get(f"/api/dashboard/requests/{request_row['id']}/uploads").json()
    assert listing["request"]["upload_count"] == 3
    assert len(listing["uploads"]) == 3


def test_c2_the_early_check_refuses_before_anything_is_stored(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id, max_files=3)
    request_id = request_row["id"]
    act_as(None)

    for i in range(3):
        body, ctype = _multipart(i)
        resp = client.post(
            f"/api/requests/{request_row['slug']}/upload",
            content=body,
            headers={"Content-Type": ctype, **({"cf-connecting-ip": f"10.9.{i}.1"})},
        )
        assert resp.status_code == 200, resp.text
    before = seed.db.table("file_request_uploads").select("*").eq(
        "file_request_id", request_id
    ).execute().data
    fourth = client.post(
        f"/api/requests/{request_row['slug']}/upload",
        content=_multipart(99)[0],
        headers={"Content-Type": _multipart(99)[1], "cf-connecting-ip": "10.9.99.1"},
    )
    assert fourth.status_code == 400
    assert fourth.json()["detail"] == "Maximum 3 files allowed for this request"
    after = seed.db.table("file_request_uploads").select("*").eq(
        "file_request_id", request_id
    ).execute().data
    assert len(before) == 3 and len(after) == 3


def test_c3_total_size_bytes_equals_the_sum_of_the_kept_uploads(client, seed):
    owner = seed.user()
    request_row = _make_request(seed, owner.id, max_files=3)

    results = asyncio.run(_fire_all(request_row["slug"], 12))
    assert sum(1 for r in results if r.status_code == 200) == 3

    row = seed.db.table("file_requests").select("total_size_bytes").eq(
        "id", request_row["id"]
    ).execute().data[0]
    uploads = seed.db.table("file_request_uploads").select("file_size").eq(
        "file_request_id", request_row["id"]
    ).execute().data
    assert row["total_size_bytes"] == sum(u["file_size"] for u in uploads)
