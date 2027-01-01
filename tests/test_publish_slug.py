"""Regression tests: a chosen slug on POST /api/publish must never overwrite or delete an existing share.

Before the fix, the web publish uploaded the object (upsert) BEFORE inserting
the shares row. For a chosen slug that already belongs to a share, the insert
failed on shares.slug UNIQUE and the failure branch removed the object at that
path — the existing share's page. That destroyed the page both when the
slug-uniqueness check failed (its "proceed optimistically" branch ran the
publish onto a taken slug) and when two publishes raced for the same slug: the
loser's cleanup removed the object the winner's row points at.

Now the shares row is inserted first: its unique slug is the atomic claim (the
same mechanism as the CLI upload, `app/internal/cli_upload.py`). A taken slug
answers 409 "Slug already taken — pick another; slugs free up when shares expire." before a byte is stored — also when the check
itself fails. If the upload fails afterwards, the row this request inserted is
removed again and the slug is free. And for a chosen slug that passes the
shape check (no path separator, no control character), the upload path can
hold only an object that no row owns: a slug with no separator cannot name a
member key of another share's multi-file upload.

Runs against the real Postgres + MinIO from CI; only what a case needs is ever
patched (the slug-check SELECT in T1, the shares insert in T5, the storage
upload in T4), and bytes are read back through the storage client. The unique
claim is never patched: the real UNIQUE constraint decides.

Every slug carries a run-unique prefix so concurrent runs against the shared
html-files bucket can never touch each other's objects.
"""

from __future__ import annotations

import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.main import app
from core.db import StorageBucket
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip

# One namespace per pytest process (e.g. tka1b2c3-taken).
RUN = uuid.uuid4().hex[:6]

RESPONSE_KEYS = {
    "slug",
    "url",
    "filename",
    "title",
    "custom_slug",
    "encrypted",
    "encryption_iv",
    "encryption_salt",
    "burn_after_reading",
    "one_time_download",
    "expires_at",
    "password_protected",
    "language",
}


def _slug(name: str) -> str:
    return f"tk{RUN}-{name}"


def _publish(client, slug, content="<h1>first</h1>", **extra):
    body = {"content": content}
    if slug is not None:
        body["custom_slug"] = slug
    body.update(extra)
    return client.post("/api/publish", json=body, headers=unique_ip())


def _read_back(path: str):
    """The share's bytes, as any reader downloads them; an error marker if the object is gone."""
    try:
        return get_admin_client().storage.from_("html-files").download(path)
    except Exception as exc:
        return f"<read-back failed: {type(exc).__name__}: {exc}>"


def test_t1_taken_slug_while_the_slug_check_fails_answers_409_and_keeps_the_original(
    client, seed, monkeypatch
):
    """T1, the repro: the SELECT inside _resolve_custom_slug raises, so the
    publish proceeds optimistically onto a slug an existing share owns.

    On main this fails twice over: the second publish answers 500 "Failed to
    save share" (the insert hit shares.slug UNIQUE) and the original page is
    gone — the upsert overwrote it, then _cleanup_storage removed it: the lost
    bytes. The claim insert is never patched; the real UNIQUE constraint must
    decide, and the insert and the storage path run for real.

    The stub records every select it replaces and every raise it made, and
    this test asserts both happened — a refactor that stops the stub from
    matching fails loudly here instead of silently turning T1 into a
    duplicate of T2 (a healthy check answers 409 by itself).
    """
    act_as(seed.user())
    slug = _slug("taken")
    first_content = "<h1>first page, please keep me</h1>"
    first = _publish(client, slug, first_content)
    assert first.status_code == 200, first.text
    seed.adopt(slug)
    path = f"shares/{slug}.html"

    admin = get_admin_client()
    real_table = admin.table
    # What the stub replaced, and what actually raised.
    replaced: list[str] = []
    raised: list[str] = []

    def table_with_failing_slug_check(name):
        builder = real_table(name)
        if name != "shares":
            return builder
        real_select = builder.select

        def select(*args, **kwargs):
            b = real_select(*args, **kwargs)
            # The slug check is this flow's only select("slug") on the
            # shares table (seed.adopt selects "*", the assertions select
            # "id"). Key on the public call's arguments — not on a private
            # attribute of the query builder — so a rename inside core/db.py
            # cannot silence the stub.
            if args == ("slug",) and not kwargs:
                replaced.append("select('slug') on shares")

                def boom():
                    raised.append("slug-check execute")
                    raise RuntimeError("simulated slug-check failure")

                b.execute = boom
            return b

        builder.select = select
        return builder

    monkeypatch.setattr(admin, "table", table_with_failing_slug_check)

    second_content = "<h1>second page, overwriting is forbidden</h1>"
    second = _publish(client, slug, second_content)
    back = _read_back(path)

    # The stub must have fired: one replaced check, one raise. Without this,
    # a silently inert stub leaves the healthy check to produce the 409 and
    # the test guards nothing (QA finding, PR #55).
    assert replaced == ["select('slug') on shares"], (
        f"the slug-check stub never fired (replaced={replaced!r}); the 409 "
        "may have come from the healthy check instead of the failing one"
    )
    assert raised == ["slug-check execute"], raised
    assert (second.status_code, back) == (409, first_content.encode("utf-8")), (
        f"second publish answered {second.status_code} {second.text}; "
        f"content read back from {path}: {back!r}"
    )
    assert second.json()["detail"] == "Slug already taken — pick another; slugs free up when shares expire."
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert len(rows) == 1, rows


def test_t2_taken_slug_with_a_working_check_answers_409_and_stores_nothing(
    client, seed, monkeypatch
):
    """T2: the working check refuses a taken slug (today's behaviour kept), and
    the refused request never stores a byte."""
    act_as(seed.user())
    slug = _slug("taken2")
    first = _publish(client, slug, "<h1>original page</h1>")
    assert first.status_code == 200, first.text
    seed.adopt(slug)
    path = f"shares/{slug}.html"

    uploads = []
    real_upload = StorageBucket.upload

    def counting_upload(self, p, file, file_options=None):
        uploads.append(p)
        return real_upload(self, p, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", counting_upload)

    second = _publish(client, slug, "<h1>must never be stored</h1>")

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "Slug already taken — pick another; slugs free up when shares expire."
    assert uploads == [], uploads
    assert _read_back(path) == b"<h1>original page</h1>"
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert len(rows) == 1, rows


@pytest.mark.parametrize("pair", range(20))
def test_t3_race_two_publishes_with_the_same_slug_have_exactly_one_winner(
    client, seed, pair
):
    """T3: two publishes with the same chosen slug start together with
    different content; exactly one answers 200 and one 409, the bytes in
    storage are the winner's, and one row exists.

    On main the loser upserted over the winner's object and its cleanup removed
    it: statuses came back 200/500 and the winner's page was gone.
    """
    act_as(seed.user())
    slug = _slug(f"race{pair:02d}")
    payloads = {
        "A": f"<h1>racer A wants {slug}</h1>".encode("utf-8"),
        "B": f"<h1>racer B wants {slug}</h1>".encode("utf-8"),
    }
    barrier = threading.Barrier(2)

    def post(which: str):
        own_client = TestClient(app)  # each thread drives its own request loop
        barrier.wait(timeout=30)
        return which, _publish(own_client, slug, payloads[which].decode("utf-8"))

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
    assert _read_back(f"shares/{slug}.html") == payloads[winner]
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert len(rows) == 1, rows


def test_t4_upload_failure_after_the_claim_rolls_the_row_back(client, seed, monkeypatch):
    """T4: an upload failure after the insert answers 500, leaves no row (the
    slug is free again) and no object; the slug can be published again."""
    act_as(seed.user())
    slug = _slug("boom")

    def failing_upload(self, path, file, file_options=None):
        raise RuntimeError("simulated storage failure")

    monkeypatch.setattr(StorageBucket, "upload", failing_upload)

    response = _publish(client, slug, "<h1>never reaches storage</h1>")

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "Failed to upload content"
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert rows == [], rows
    assert get_admin_client().storage.from_("html-files").list(prefix=f"shares/{slug}.") == []

    monkeypatch.undo()
    again = _publish(client, slug, "<h1>second try succeeds</h1>")
    assert again.status_code == 200, again.text
    seed.adopt(slug)
    assert _read_back(f"shares/{slug}.html") == b"<h1>second try succeeds</h1>"


class _ForeignKeyError(Exception):
    """A database error from the same SQLSTATE family, but not 23505."""

    sqlstate = "23503"


def test_t5_another_database_error_on_the_insert_is_a_500_and_makes_no_storage_call(
    client, seed, monkeypatch
):
    """T5: an insert that fails for a reason other than the unique slug keeps
    today's 500 "Failed to save share", makes no storage request and leaves no
    row."""
    act_as(seed.user())
    slug = _slug("dberror")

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

    response = _publish(client, slug, "<h1>the failing insert</h1>")

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "Failed to save share"
    assert uploads == [], uploads
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert rows == [], rows


def test_t6_response_with_a_chosen_slug_matches_the_contract(client, seed):
    """T6: with a chosen slug, the status, the JSON keys and their values stay
    exactly what main answered (PublishResponse)."""
    act_as(seed.user())
    slug = _slug("shape")

    response = _publish(
        client,
        slug,
        "<h1>shape</h1>",
        title="Shape",
        password="pw-12345678",
        expires_in="1h",
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == RESPONSE_KEYS, sorted(body)
    assert body["slug"] == slug
    assert body["custom_slug"] == slug
    assert body["filename"] == f"{slug}.html"
    assert body["title"] == "Shape"
    assert body["url"].endswith(f"/s/{slug}")
    assert body["encrypted"] is False
    assert body["encryption_iv"] is None
    assert body["encryption_salt"] is None
    assert body["burn_after_reading"] is False
    assert body["one_time_download"] is False
    datetime.fromisoformat(body["expires_at"])
    assert body["password_protected"] is True
    assert body["language"] == "html"
    seed.adopt(slug)


def test_t6_response_without_a_chosen_slug_matches_the_contract(client, seed):
    """T6: without a chosen slug, a generated slug and the same contract."""
    act_as(seed.user())

    response = _publish(client, None, "<h1>shape</h1>")

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == RESPONSE_KEYS, sorted(body)
    slug = body["slug"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{3,32}", slug), slug
    assert body["custom_slug"] is None
    assert body["filename"] == f"{slug}.html"
    assert body["title"] is None
    assert body["url"].endswith(f"/s/{slug}")
    assert body["encrypted"] is False
    assert body["burn_after_reading"] is False
    assert body["one_time_download"] is False
    datetime.fromisoformat(body["expires_at"])
    assert body["password_protected"] is False
    assert body["language"] == "html"
    seed.adopt(slug)


def test_t7_an_orphan_object_at_the_path_is_replaced_by_the_publish(client, seed):
    """T7: an object at shares/<slug>.html that no row owns does not block a
    publish: the publish succeeds and replaces it — the claim is the row, not
    the object."""
    act_as(seed.user())
    slug = _slug("orphan")
    path = f"shares/{slug}.html"
    admin = get_admin_client()
    admin.storage.from_("html-files").upload(
        path,
        b"orphan bytes, no row owns me",
        file_options={"content-type": "text/html"},
    )
    seed.objects.append(path)

    response = _publish(client, slug, "<h1>the real page</h1>")

    assert response.status_code == 200, response.text
    seed.adopt(slug)
    assert _read_back(path) == b"<h1>the real page</h1>"
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert len(rows) == 1, rows
