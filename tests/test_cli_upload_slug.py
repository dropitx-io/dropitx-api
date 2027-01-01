"""Regression tests: a chosen slug on the CLI upload must never overwrite or delete an existing share.

Before the fix, both CLI endpoints uploaded the object (upsert) BEFORE inserting
the shares row. For a slug that already belongs to a share, the insert failed on
shares.slug UNIQUE and the failure branch removed the object at that path — the
existing share's file. Anyone who knew a slug and its file type could destroy the
share this way, without an account, and got a 500 for it.

Now the shares row is inserted first: its unique slug is the atomic claim (the
same order as the encrypted share flow, `app/internal/e2ee.py`). A taken slug
answers 409 "Slug already taken — pick another; slugs free up when shares expire." — the web publish path's contract — before any
byte is stored. If the storage upload fails afterwards, the row this request
inserted is removed again and the slug is free.

Runs against the real Postgres + MinIO from CI; only the storage upload and the
shares insert are ever patched, and only in T4/T6/T7.
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.main import app
from core.db import StorageBucket
from core.supabase import get_admin_client
from tests.conftest import unique_ip


def _post_file(client, slug, data, filename="page.txt", content_type="text/plain"):
    return client.post(
        "/api/cli/upload",
        files={"file": (filename, data, content_type)},
        data={"slug": slug},
        headers=unique_ip(),
    )


def _post_text(client, slug, content):
    return client.post(
        "/api/cli/upload/text",
        data={"content": content, "slug": slug},
        headers=unique_ip(),
    )


def _read_back(path: str):
    """The share's bytes, as any reader downloads them; an error marker if the object is gone."""
    try:
        return get_admin_client().storage.from_("html-files").download(path)
    except Exception as exc:
        return f"<read-back failed: {type(exc).__name__}: {exc}>"


@pytest.mark.parametrize("endpoint", ["file", "text"])
def test_t1_second_upload_with_a_taken_slug_answers_409_and_keeps_the_original(
    client, seed, endpoint
):
    """T1, the repro, for both endpoints.

    On main this fails twice over: the second upload answers 500 "Failed to save
    share" (the insert hit shares.slug UNIQUE), and the original object is gone
    (the upsert overwrote it, then _cleanup_storage removed it) — the lost bytes.
    """
    if endpoint == "file":
        post = _post_file
        first_data, second_data = (
            b"first file bytes, please keep me",
            b"second file bytes, overwriting is forbidden",
        )
        expected_first = first_data
    else:
        post = _post_text
        first_data, second_data = (
            "first text content, please keep me",
            "second text content, overwriting is forbidden",
        )
        expected_first = first_data.encode("utf-8")

    first = post(client, "taken-page", first_data)
    assert first.status_code == 200, first.text
    seed.adopt("taken-page")

    second = post(client, "taken-page", second_data)
    back = _read_back("shares/taken-page.txt")

    assert (second.status_code, back) == (409, expected_first), (
        f"second upload answered {second.status_code} {second.text}; "
        f"content read back from shares/taken-page.txt: {back!r}"
    )
    assert second.json()["detail"] == "Slug already taken — pick another; slugs free up when shares expire."
    rows = seed.db.table("shares").select("id").eq("slug", "taken-page").execute().data
    assert len(rows) == 1, rows


def test_t2_taken_slug_with_another_file_type_answers_409_and_leaves_no_second_object(
    client, seed
):
    """T2: a taken slug is refused for another file type too; the first share is
    intact and no second object is left under shares/taken-page.*."""
    first = _post_text(client, "taken-page", "original text content")
    assert first.status_code == 200, first.text
    seed.adopt("taken-page")

    second = _post_file(
        client,
        "taken-page",
        b"\x89PNG\r\n\x1a\nnot really png bytes",
        filename="page.png",
        content_type="image/png",
    )

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "Slug already taken — pick another; slugs free up when shares expire."
    assert _read_back("shares/taken-page.txt") == b"original text content"
    keys = get_admin_client().storage.from_("html-files").list(prefix="shares/taken-page")
    assert keys == ["shares/taken-page.txt"], keys


def test_t3_two_racing_uploads_with_the_same_slug_decide_exactly_one_winner(seed):
    """T3: two uploads with the same chosen slug start together; exactly one
    answers 200 and one 409, and the content read back is the winner's bytes."""
    slug = "race-page"
    payloads = {
        "A": b"racing upload A wants this slug",
        "B": b"racing upload B wants this slug",
    }
    barrier = threading.Barrier(2)

    def post(which: str):
        own_client = TestClient(app)  # each thread drives its own request loop
        barrier.wait(timeout=30)
        return which, _post_file(own_client, slug, payloads[which])

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post, which) for which in ("A", "B")]
        results = [future.result(timeout=120) for future in futures]

    statuses = sorted(response.status_code for _, response in results)
    assert statuses == [200, 409], [
        (which, response.status_code, response.text) for which, response in results
    ]
    winner = next(which for which, response in results if response.status_code == 200)
    loser = next(response for _, response in results if response.status_code == 409)
    assert loser.json()["detail"] == "Slug already taken — pick another; slugs free up when shares expire."

    seed.adopt(slug)
    assert _read_back(f"shares/{slug}.txt") == payloads[winner]


@pytest.mark.parametrize("endpoint", ["file", "text"])
def test_t4_storage_upload_failure_after_the_insert_rolls_the_row_back(
    client, seed, monkeypatch, endpoint
):
    """T4: a storage upload failure after the insert answers 500, leaves no row
    for the slug (the slug is free again) and no object."""
    if endpoint == "file":
        post, data, detail = (
            _post_file,
            b"bytes that never reach storage",
            "Failed to upload file",
        )
    else:
        post, data, detail = (
            _post_text,
            "text that never reaches storage",
            "Failed to upload content",
        )
    slug = "boom-page"

    def failing_upload(self, path, file, file_options=None):
        raise RuntimeError("simulated storage failure")

    monkeypatch.setattr(StorageBucket, "upload", failing_upload)

    response = post(client, slug, data)

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == detail
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert rows == [], rows
    assert get_admin_client().storage.from_("html-files").list(prefix=f"shares/{slug}.") == []


@pytest.mark.parametrize("endpoint", ["file", "text"])
def test_t5_without_a_slug_the_upload_answers_200_with_a_generated_slug(
    client, seed, endpoint
):
    """T5: no slug given — 200 with a generated slug, response shape unchanged."""
    post = _post_file if endpoint == "file" else _post_text
    data = (
        b"anonymous upload without a slug"
        if endpoint == "file"
        else "anonymous text without a slug"
    )

    response = post(client, None, data)

    assert response.status_code == 200, response.text
    body = response.json()
    slug = body["slug"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{3,32}", slug), slug
    assert response.headers["X-DropItX-Slug"] == slug
    assert body["url"].endswith(f"/s/{slug}")
    assert body["deleteToken"]
    row = seed.adopt(slug)
    assert row["storage_path"] == f"shares/{slug}.txt"


@pytest.mark.parametrize("endpoint", ["file", "text"])
def test_t6_a_taken_slug_makes_no_storage_call_at_all(client, seed, monkeypatch, endpoint):
    """T6: for a taken slug, the refused request never calls the storage upload."""
    post = _post_file if endpoint == "file" else _post_text
    if endpoint == "file":
        first_data, second_data = (
            b"first bytes count the calls",
            b"second bytes must not be stored",
        )
    else:
        first_data, second_data = (
            "first content counts the calls",
            "second content must not be stored",
        )
    slug = "count-page"

    first = post(client, slug, first_data)
    assert first.status_code == 200, first.text
    seed.adopt(slug)

    uploads = []
    real_upload = StorageBucket.upload

    def counting_upload(self, path, file, file_options=None):
        uploads.append(path)
        return real_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", counting_upload)

    second = post(client, slug, second_data)

    assert second.status_code == 409, second.text
    assert uploads == [], uploads


class _ForeignKeyError(Exception):
    """A database error from the same SQLSTATE family, but not 23505."""

    sqlstate = "23503"


@pytest.mark.parametrize("endpoint", ["file", "text"])
def test_t7_a_database_error_that_is_not_the_unique_constraint_is_a_500(
    client, seed, monkeypatch, endpoint
):
    """T7: another database error keeps today's 500, and no storage write happens."""
    post = _post_file if endpoint == "file" else _post_text
    data = (
        b"bytes for the failing insert" if endpoint == "file" else "text for the failing insert"
    )
    slug = "dberror-page"

    admin = get_admin_client()
    real_table = admin.table

    def table_with_failing_shares_insert(name):
        builder = real_table(name)
        if name != "shares":
            return builder
        real_insert = builder.insert

        class Boom:
            def execute(self):
                raise _ForeignKeyError("simulated non-unique database failure")

        def insert(row_data):
            real_insert(row_data)
            return Boom()

        builder.insert = insert
        return builder

    monkeypatch.setattr(admin, "table", table_with_failing_shares_insert)

    uploads = []
    real_upload = StorageBucket.upload

    def counting_upload(self, path, file, file_options=None):
        uploads.append(path)
        return real_upload(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", counting_upload)

    response = post(client, slug, data)

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "Failed to save share"
    assert uploads == [], uploads
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert rows == [], rows
