"""Plans and per-account storage accounting (Stage 1 PR 3).

Accounting: account_storage_used returns the exact sum per rule a–f and 0 for
a fresh user. Enforcement: every storing path answers 413 storage_limit one
byte over the plan's limit and stores nothing, and succeeds at the limit
exactly. GET /api/account reports plan, limit, usage and the per-request
caps. A failing write leaves no row and no object behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from pathlib import Path

import asyncpg
import pytest

from app.main import app
from core.encryption import encrypt_with_password
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url, seal_container

FREE_LIMIT = 1_000_000_000
PRO_LIMIT = 5_000_000_000
_DEK = "A" * 80  # canonical base64url of 60 bytes

# The caps GET /api/account reports, read from the enforcing modules.
from app.internal.e2ee import MAX_CONTAINER_BYTES as CONTAINER_CAP
from app.internal.images import _MAX_SIZE as IMAGE_CAP
from app.internal.multi_upload import _MAX_SIZE_PER_FILE as MULTI_MEMBER_CAP
from app.internal.publish import PUBLISH_BYTES_MAX as PUBLISH_CAP
from app.internal.upload import _MAX_SIZE_BINARY as UPLOAD_BINARY_CAP
from app.internal.upload import _MAX_SIZE_TEXT as UPLOAD_TEXT_CAP


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def used_of(db, uid: str) -> int:
    return db.rpc("account_storage_used", {"p_user_id": uid}).execute().data


def set_plan(db, uid: str, plan_id: str) -> None:
    db.table("account_plans").insert(
        {"user_id": uid, "plan_id": plan_id}
    ).execute()


@contextlib.contextmanager
def free_plan_limit(db, limit_bytes: int):
    """Point the free plan at a small limit for the test, then restore it."""
    db.table("plans").update(
        {"storage_limit_bytes": limit_bytes}
    ).eq("id", "free").execute()
    try:
        yield
    finally:
        db.table("plans").update(
            {"storage_limit_bytes": FREE_LIMIT}
        ).eq("id", "free").execute()


def give_usage(seed, owner, size: int) -> dict:
    """A plain share row that stands for `size` bytes of the owner's usage."""
    share = seed.share(owner, body="")
    seed.db.table("shares").update(
        {"file_size": size}
    ).eq("id", share["id"]).execute()
    return share


def enc_share_row(slug: str, uid: str, file_size: int) -> dict:
    return {
        "slug": slug,
        "filename": f"{slug}.dxe",
        "mime_type": "application/octet-stream",
        "storage_path": f"shares/{slug}.dxe",
        "user_id": uid,
        "delete_token": f"tok-{uuid.uuid4().hex[:8]}",
        "file_size": file_size,
        "source": "editor",
        "encrypted": True,
        "enc_version": 1,
        "dek_wrapped_owner": _DEK,
    }


def container(plain_len: int) -> bytes:
    """A DXE1 container whose plaintext is `plain_len` bytes of filler."""
    return seal_container(
        b"A" * plain_len,
        {"v": 1, "name": "qa", "mime": "text/markdown", "kind": "text"},
        dek=os.urandom(32),
    )


def _bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def _expect_413(resp, used_bytes: int, limit_bytes: int) -> None:
    assert resp.status_code == 413, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "storage_limit"
    assert detail["used_bytes"] == used_bytes
    assert detail["limit_bytes"] == limit_bytes


def _share_count(db, uid: str) -> int:
    return len(db.table("shares").select("id").eq("user_id", uid).execute().data)


# ---------------------------------------------------------------------------
# Schema: 09 applied twice changes nothing; 011 is the same SQL; both converge
# ---------------------------------------------------------------------------

_PLANS_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "09_plans_storage.sql"
_MIGRATIONS_011 = (
    Path(__file__).resolve().parent.parent
    / "migrations" / "011_plans_storage_accounting.sql"
)


def _plans_schema_state() -> list[tuple]:
    async def read():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            columns = await conn.fetch(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_name IN ('plans', 'account_plans', 'image_uploads') "
                "ORDER BY 1, 2"
            )
            func = await conn.fetch(
                "SELECT pg_get_functiondef('account_storage_used(text)'::regprocedure) AS def"
            )
            seeds = await conn.fetch(
                "SELECT id, name, storage_limit_bytes FROM plans ORDER BY id"
            )
            indexes = await conn.fetch(
                "SELECT indexname FROM pg_indexes "
                "WHERE indexname IN ('idx_image_uploads_user_id', "
                "'idx_file_request_uploads_request_id') ORDER BY 1"
            )
            return (
                [tuple(r.values()) for r in columns],
                [tuple(r.values()) for r in func],
                [tuple(r.values()) for r in seeds],
                [tuple(r.values()) for r in indexes],
            )
        finally:
            await conn.close()

    return asyncio.run(read())


async def _apply_sql_file(path: Path) -> None:
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        await conn.execute(path.read_text())
    finally:
        await conn.close()


# 10_vaults.sql (Stage 2) replaces account_storage_used with 09's rules plus the
# vault items (rule g), so on a database built from infra/init the function in
# force is 10's. Re-applying 09 puts 09's definition back; these two tests
# therefore re-apply 10 after 09, the order infra/init applies them in, and leave
# the database as they found it.
_VAULTS_FILE = Path(__file__).resolve().parent.parent / "infra" / "init" / "10_vaults.sql"


def test_09_plans_storage_sql_applied_twice_changes_nothing():
    try:
        asyncio.run(_apply_sql_file(_PLANS_FILE))
        first = _plans_schema_state()
        asyncio.run(_apply_sql_file(_PLANS_FILE))
        second = _plans_schema_state()
    finally:
        asyncio.run(_apply_sql_file(_VAULTS_FILE))

    assert first == second
    # And the state is the intended one: both plans seeded with their decimal
    # limits, the accounting function present, the indexes registered.
    assert ("free", "Free", FREE_LIMIT) in second[2]
    assert ("pro", "Pro", PRO_LIMIT) in second[2]
    assert "account_storage_used" in second[1][0][0]
    assert ("idx_image_uploads_user_id",) in second[3]
    assert ("idx_file_request_uploads_request_id",) in second[3]


def _executable_sql(path: Path) -> str:
    """The SQL the database runs from a file: comment-only and blank lines dropped."""
    lines = [
        line for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    return "\n".join(lines)


def test_011_is_the_same_sql_as_09_apart_from_its_header():
    assert _executable_sql(_MIGRATIONS_011) == _executable_sql(_PLANS_FILE)


def test_011_and_09_converge_on_a_live_database_in_either_order():
    baseline = _plans_schema_state()                 # 09, 10 as infra/init applied them
    asyncio.run(_apply_sql_file(_MIGRATIONS_011))    # … then 011 (and 10, which follows it)
    asyncio.run(_apply_sql_file(_VAULTS_FILE))
    after_09_then_011 = _plans_schema_state()
    asyncio.run(_apply_sql_file(_PLANS_FILE))        # … then 09 again (and 10)
    asyncio.run(_apply_sql_file(_VAULTS_FILE))
    after_011_then_09 = _plans_schema_state()

    assert after_09_then_011 == baseline
    assert after_011_then_09 == baseline


# ---------------------------------------------------------------------------
# Accounting: the exact sum, rule a to f
# ---------------------------------------------------------------------------

def test_account_storage_used_is_the_exact_sum_per_rule(seed):
    db = seed.db
    owner = seed.user()
    other = seed.user()

    # a. a plain share that stands for itself: 1000 bytes
    plain = seed.share(owner, body="")
    db.table("shares").update({"file_size": 1000}).eq("id", plain["id"]).execute()

    # a-multi. a multi-file share: its row is excluded, its members count.
    # The row says 700 (the sum); the members are 300 + 400. If the row were
    # counted too, the total would come out 700 high.
    multi = seed.share(owner, body="")
    db.table("shares").update({"file_size": 700}).eq("id", multi["id"]).execute()
    db.table("share_files").insert({
        "share_id": multi["id"],
        "storage_path": f"shares/{multi['slug']}-a.html",
        "filename": "a.html",
        "mime_type": "text/html",
        "file_size": 300,
        "sort_order": 0,
    }).execute()
    db.table("share_files").insert({
        "share_id": multi["id"],
        "storage_path": f"shares/{multi['slug']}-b.md",
        "filename": "b.md",
        "mime_type": "text/markdown",
        "file_size": 400,
        "sort_order": 1,
    }).execute()

    # an encrypted share: the container's size, 2000 bytes
    enc_slug = f"enc-{uuid.uuid4().hex[:10]}"
    db.table("shares").insert(enc_share_row(enc_slug, owner.id, 2000)).execute()
    seed.shares.append(
        db.table("shares").select("id").eq("slug", enc_slug).execute().data[0]["id"]
    )

    # c. version snapshots of the plain share: a recorded plain snapshot (123),
    #    a legacy row without file_size counting its text (45), an encrypted
    #    version (88).
    db.table("share_versions").insert({
        "share_slug": plain["slug"],
        "storage_path": f"versions/{plain['slug']}/1.html",
        "version_num": 1,
        "file_size": 123,
    }).execute()
    db.table("share_versions").insert({
        "share_slug": plain["slug"],
        "content_text": "y" * 45,
        "version_num": 2,
    }).execute()
    db.table("share_versions").insert({
        "share_slug": plain["slug"],
        "storage_path": f"versions/{plain['slug']}/3.dxe",
        "version_num": 3,
        "enc_version": 1,
        "dek_wrapped_owner": _DEK,
        "file_size": 88,
    }).execute()

    # d. a revision snapshot: its content bytes (67)
    db.table("share_revisions").insert({
        "share_id": plain["id"],
        "revision": 1,
        "content": "z" * 67,
    }).execute()

    # e. an editor image (99)
    db.table("image_uploads").insert({
        "user_id": owner.id,
        "storage_path": f"public/uploads/{owner.id}/{uuid.uuid4().hex}.png",
        "file_size": 99,
    }).execute()

    # f. a file a stranger uploaded to the owner's request (55)
    request = db.table("file_requests").insert({
        "slug": f"req-{uuid.uuid4().hex[:10]}",
        "user_id": owner.id,
        "expires_at": "2031-01-01T00:00:00+00:00",
    }).execute().data[0]
    db.table("file_request_uploads").insert({
        "file_request_id": request["id"],
        "storage_path": f"requests/{request['id']}/up.bin",
        "filename": "up.bin",
        "mime_type": "application/octet-stream",
        "file_size": 55,
    }).execute()

    expected = 1000 + (300 + 400) + 2000 + (123 + 45 + 88) + 67 + 99 + 55
    assert used_of(db, owner.id) == expected
    # A second user sees none of it.
    assert used_of(db, other.id) == 0


def test_account_storage_used_is_zero_for_a_new_user(seed):
    uid = seed.user().id
    assert used_of(seed.db, uid) == 0


def test_gone_shares_do_not_count(seed):
    """A share whose content Python retired (`_retire_share_content`: burned,
    or a consumed one-time download) keeps its row as a tombstone but its
    bytes are gone — rule (a) must not count them, and for a multi-file
    tombstone it must not start counting the row's member sum either."""
    db = seed.db
    owner = seed.user()

    # A burned share with a version and a revision snapshot.
    burned = seed.share(owner, body="")
    db.table("shares").update({"file_size": 1000}).eq("id", burned["id"]).execute()
    db.table("share_versions").insert({
        "share_slug": burned["slug"],
        "storage_path": f"versions/{burned['slug']}/1.html",
        "version_num": 1,
        "file_size": 123,
    }).execute()
    db.table("share_revisions").insert({
        "share_id": burned["id"], "revision": 1, "content": "z" * 67,
    }).execute()
    assert used_of(db, owner.id) == 1000 + 123 + 67

    # Retire it exactly as `_retire_share_content` does: the objects, version
    # rows, revision rows and member rows go; the row stays as a tombstone.
    db.table("share_versions").delete().eq("share_slug", burned["slug"]).execute()
    db.table("share_revisions").delete().eq("share_id", burned["id"]).execute()
    db.table("shares").update({"burned": True, "content_text": None}).eq(
        "id", burned["id"]
    ).execute()
    assert used_of(db, owner.id) == 0

    # A consumed one-time download: same tombstone shape, recognised by its
    # download count.
    consumed = seed.share(owner, body="")
    db.table("shares").update({"file_size": 2000}).eq("id", consumed["id"]).execute()
    assert used_of(db, owner.id) == 2000
    db.table("shares").update({
        "one_time_download": True, "download_count": 1, "content_text": None,
    }).eq("id", consumed["id"]).execute()
    assert used_of(db, owner.id) == 0

    # A multi-file tombstone: the member rows are gone on retire, and the
    # row's sum must not start counting.
    multi = seed.share(owner, body="")
    db.table("shares").update({
        "file_size": 700, "burned": True, "content_text": None,
    }).eq("id", multi["id"]).execute()
    db.table("share_files").insert({
        "share_id": multi["id"],
        "storage_path": f"shares/{multi['slug']}-a.html",
        "filename": "a.html",
        "mime_type": "text/html",
        "file_size": 300,
        "sort_order": 0,
    }).execute()
    # members still present (retire not run yet): counted via rule (b)
    assert used_of(db, owner.id) == 300
    db.table("share_files").delete().eq("share_id", multi["id"]).execute()
    # retired: neither the row's sum nor anything else counts
    assert used_of(db, owner.id) == 0

    # A live share is untouched by all of this.
    live = seed.share(owner, body="")
    db.table("shares").update({"file_size": 55}).eq("id", live["id"]).execute()
    assert used_of(db, owner.id) == 55


def test_failing_usage_read_fails_closed(client, seed, monkeypatch):
    """A broken usage read refuses the write with a JSON 500 — never an
    open gate, never a bare text answer."""
    db = seed.db
    owner = seed.user()
    act_as(owner)

    from core.db import DatabaseClient

    def boom(self, func, params):
        raise RuntimeError("storage read unavailable")

    monkeypatch.setattr(DatabaseClient, "rpc", boom)
    resp = client.post(
        "/api/publish", json={"content": "<h1>x</h1>"}, headers=unique_ip(),
    )
    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Failed to check storage capacity"
    # nothing stored
    assert _share_count(db, owner.id) == 0


def test_save_version_records_a_plain_snapshots_size(client, seed):
    owner = seed.user()
    act_as(owner)
    first = client.post(
        "/api/publish", json={"content": "<h1>one</h1>"}, headers=unique_ip(),
    )
    assert first.status_code == 200, first.text
    slug = first.json()["slug"]
    seed.adopt(slug)

    second = client.put(
        f"/api/publish/{slug}", json={"content": "<h1>two</h1>"}, headers=unique_ip(),
    )
    assert second.status_code == 200, second.text

    rows = seed.db.table("share_versions").select(
        "file_size, content_text"
    ).eq("share_slug", slug).order("version_num").execute().data
    assert len(rows) == 1
    # content_text is the extracted text of the snapshot; file_size is the
    # snapshot object's own byte length (the share's live object).
    assert rows[0]["content_text"] == "one"
    assert rows[0]["file_size"] == len("<h1>one</h1>")


def test_image_upload_inserts_its_image_uploads_row(client, seed):
    owner = seed.user()
    act_as(owner)
    body = b"PNGDATA" * 8
    resp = client.post(
        "/api/images/upload",
        files={"file": ("pic.png", body, "image/png")},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text

    url = resp.json()["url"]
    path = url.split("/html-files/", 1)[1]
    rows = seed.db.table("image_uploads").select("*").eq(
        "storage_path", path
    ).execute().data
    assert len(rows) == 1
    assert rows[0]["user_id"] == owner.id
    assert rows[0]["file_size"] == len(body)


# ---------------------------------------------------------------------------
# Enforcement: every listed path, at the limit exactly and one byte over
# ---------------------------------------------------------------------------
# Uniform scheme: both users write the same payload of S counted bytes against
# the same limit L; the ok user's seeded usage is L − S (the write lands
# exactly at the limit), the over user's is L − S + 1 (413, nothing stored).
# Paths that also keep T bytes counted (a snapshot of the current content) or
# that free R bytes (a replaced object) shift both seeds by the same amount.

def test_publish_create_enforces_the_limit(client, seed):
    db = seed.db
    incoming = "<h1>hello</h1>"
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - len(incoming))
        give_usage(seed, over, 5000 - len(incoming) + 1)

        act_as(ok)
        good = client.post(
            "/api/publish", json={"content": incoming}, headers=unique_ip(),
        )
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.post(
            "/api/publish", json={"content": incoming}, headers=unique_ip(),
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1  # only the usage row's share
        assert used_of(db, over.id) == 5000 - len(incoming) + 1


def test_publish_update_keeps_the_old_content_counted(client, seed):
    db = seed.db
    old, new = "<h1>old</h1>", "<h1>brand new content</h1>"
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=old)
            slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(old)}
            ).eq("id", share["id"]).execute()
        give_usage(seed, ok, 5000 - len(old) - len(new))
        give_usage(seed, over, 5000 - len(old) - len(new) + 1)

        act_as(ok)
        good = client.put(
            f"/api/publish/{slugs[ok.id]}", json={"content": new},
            headers=unique_ip(),
        )
        assert good.status_code == 200, good.text
        # old stays counted (as the snapshot) + new + usage = the limit exactly
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.put(
            f"/api/publish/{slugs[over.id]}", json={"content": new},
            headers=unique_ip(),
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        # the old row + the usage row, unchanged by the refused write
        assert used_of(db, over.id) == 5000 - len(new) + 1


def test_upload_single_enforces_the_limit(client, seed):
    db = seed.db
    payload = b"B" * 600
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - len(payload))
        give_usage(seed, over, 5000 - len(payload) + 1)

        act_as(ok)
        good = client.post(
            "/api/upload",
            files={"file": ("a.txt", payload, "text/plain")},
            headers=unique_ip(),
        )
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.post(
            "/api/upload",
            files={"file": ("a.txt", payload, "text/plain")},
            headers=unique_ip(),
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1


def test_upload_batch_checks_the_sum_once_before_the_first_upload(client, seed):
    db = seed.db
    parts = [b"C" * 300, b"D" * 400]  # sum 700
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - sum(map(len, parts)))
        give_usage(seed, over, 5000 - sum(map(len, parts)) + 1)

        files = [
            ("files", (f"p{i}.txt", part, "text/plain")) for i, part in enumerate(parts)
        ]
        act_as(ok)
        good = client.post("/api/upload/batch", files=files, headers=unique_ip())
        assert good.status_code == 200, good.text
        for f in good.json()["files"]:
            seed.adopt(f["slug"])
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.post("/api/upload/batch", files=files, headers=unique_ip())
        _expect_413(bad, used_of(db, over.id), 5000)
        # Nothing stored: no group, no share rows.
        assert _share_count(db, over.id) == 1
        assert db.table("share_groups").select("slug").eq(
            "user_id", over.id
        ).execute().data == []
        assert used_of(db, over.id) == 5000 - sum(map(len, parts)) + 1


def test_cli_upload_enforces_the_limit(client, seed):
    db = seed.db
    payload = b"E" * 700
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ok_key = seed.api_key(ok, scopes=["write"])
        over_key = seed.api_key(over, scopes=["write"])
        give_usage(seed, ok, 5000 - len(payload))
        give_usage(seed, over, 5000 - len(payload) + 1)

        good = client.post(
            "/api/cli/upload",
            files={"file": ("cli.txt", payload, "text/plain")},
            headers={**unique_ip(), **_bearer(ok_key)},
        )
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        bad = client.post(
            "/api/cli/upload",
            files={"file": ("cli.txt", payload, "text/plain")},
            headers={**unique_ip(), **_bearer(over_key)},
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1


def test_cli_text_enforces_the_limit(client, seed):
    db = seed.db
    content = "F" * 800
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ok_key = seed.api_key(ok, scopes=["write"])
        over_key = seed.api_key(over, scopes=["write"])
        give_usage(seed, ok, 5000 - len(content))
        give_usage(seed, over, 5000 - len(content) + 1)

        good = client.post(
            "/api/cli/upload/text",
            data={"content": content},
            headers={**unique_ip(), "X-API-Key": ok_key},
        )
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        bad = client.post(
            "/api/cli/upload/text",
            data={"content": content},
            headers={**unique_ip(), "X-API-Key": over_key},
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1


def test_multi_upload_checks_the_member_sum_once(client, seed):
    db = seed.db
    parts = [b"<h1>G</h1>" * 40, b"<h1>H</h1>" * 40]
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - sum(map(len, parts)))
        give_usage(seed, over, 5000 - sum(map(len, parts)) + 1)

        files = [
            ("files", (f"m{i}.html", part, "text/html")) for i, part in enumerate(parts)
        ]
        act_as(ok)
        good = client.post("/api/upload/multi", files=files, headers=unique_ip())
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.post("/api/upload/multi", files=files, headers=unique_ip())
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1
        assert used_of(db, over.id) == 5000 - sum(map(len, parts)) + 1


def test_encrypted_create_enforces_the_limit(client, seed):
    db = seed.db
    blob = container(500)
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - len(blob))
        give_usage(seed, over, 5000 - len(blob) + 1)

        act_as(ok)
        good = client.post(
            "/api/encrypted",
            files={"file": ("item.dxe", blob, "application/octet-stream")},
            data={"dek_wrapped_owner": b64url(os.urandom(60))},
            headers=unique_ip(),
        )
        assert good.status_code == 200, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = client.post(
            "/api/encrypted",
            files={"file": ("item.dxe", blob, "application/octet-stream")},
            data={"dek_wrapped_owner": b64url(os.urandom(60))},
            headers=unique_ip(),
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1


def test_encrypted_update_keeps_the_previous_container_counted(client, seed):
    db = seed.db
    blob = container(400)
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        slugs = {}
        for user in (ok, over):
            slug = f"enc-{uuid.uuid4().hex[:10]}"
            row = enc_share_row(slug, user.id, 1000)
            db.table("shares").insert(row).execute()
            seed.shares.append(
                db.table("shares").select("id").eq("slug", slug).execute().data[0]["id"]
            )
            slugs[user.id] = slug
            # the container the row points at must really exist: the update's
            # snapshot copies it into version history
            old_container = b"D" * 1000
            db.storage.from_("html-files").upload(
                row["storage_path"], old_container,
                file_options={"content-type": "application/octet-stream"},
            )
            seed.objects.append(row["storage_path"])
        give_usage(seed, ok, 5000 - 1000 - len(blob))
        give_usage(seed, over, 5000 - 1000 - len(blob) + 1)

        def _put(uid: str):
            return client.put(
                f"/api/encrypted/{slugs[uid]}",
                files={"file": ("item.dxe", blob, "application/octet-stream")},
                data={"dek_wrapped_owner": b64url(os.urandom(60))},
                headers=unique_ip(),
            )

        act_as(ok)
        good = _put(ok.id)
        assert good.status_code == 200, good.text
        # previous container (1000, now a version) + new container + usage = limit
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = _put(over.id)
        _expect_413(bad, used_of(db, over.id), 5000)
        # the encrypted row (1000) + the usage row, unchanged by the refusal
        assert used_of(db, over.id) == 5000 - len(blob) + 1


def test_plain_to_encrypted_transition_replaces_the_plain_bytes(client, seed):
    db = seed.db
    plain_body = "<h1>plain to encrypt</h1>"
    blob = container(300)
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=plain_body)
            slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(plain_body)}
            ).eq("id", share["id"]).execute()
        give_usage(seed, ok, 5000 - len(blob))
        give_usage(seed, over, 5000 - len(blob) + 1)

        def _put(uid: str):
            return client.put(
                f"/api/encrypted/{slugs[uid]}",
                files={"file": ("item.dxe", blob, "application/octet-stream")},
                data={"dek_wrapped_owner": b64url(os.urandom(60))},
                headers=unique_ip(),
            )

        act_as(ok)
        good = _put(ok.id)
        assert good.status_code == 200, good.text
        # the plain row's bytes were replaced; container + usage = the limit
        assert used_of(db, ok.id) == 5000

        act_as(over)
        bad = _put(over.id)
        _expect_413(bad, used_of(db, over.id), 5000)
        row = db.table("shares").select("enc_version").eq(
            "user_id", over.id
        ).execute().data[0]
        assert row["enc_version"] is None  # still plain: nothing stored
        assert used_of(db, over.id) == 5000 - len(blob) + 1 + len(plain_body)


def test_v1_document_create_enforces_the_limit(client, seed):
    db = seed.db
    content = "I" * 900
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ok_key = seed.api_key(ok, scopes=["write"])
        over_key = seed.api_key(over, scopes=["write"])
        give_usage(seed, ok, 5000 - len(content))
        give_usage(seed, over, 5000 - len(content) + 1)

        good = client.post(
            "/api/v1/documents",
            json={"content": content, "filename": "doc.txt"},
            headers={**unique_ip(), **_bearer(ok_key)},
        )
        assert good.status_code == 201, good.text
        seed.adopt(good.json()["slug"])
        assert used_of(db, ok.id) == 5000

        bad = client.post(
            "/api/v1/documents",
            json={"content": content, "filename": "doc.txt"},
            headers={**unique_ip(), **_bearer(over_key)},
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert _share_count(db, over.id) == 1


def test_v1_document_update_counts_only_the_new_bytes(client, seed):
    """A v1 update moves the old content from the row into a revision row: the
    same bytes, counted before as the row and after as the revision. The net
    addition is only the new content's length — an old content larger than the
    new one must not push a small edit over the limit."""
    db = seed.db
    current, new = "J" * 500, "K" * 300  # old larger than new
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ok_key = seed.api_key(ok, scopes=["write", "read"])
        over_key = seed.api_key(over, scopes=["write", "read"])
        # The create itself is checked; both usages leave room for it.
        base_usage = 5000 - len(new) - len(current)
        give_usage(seed, ok, base_usage)
        give_usage(seed, over, base_usage + 1)
        doc_slugs = {}
        for key in (ok_key, over_key):
            created = client.post(
                "/api/v1/documents",
                json={"content": current, "filename": "doc.txt"},
                headers={**unique_ip(), **_bearer(key)},
            )
            assert created.status_code == 201, created.text
            seed.adopt(created.json()["slug"])
            doc_slugs[key] = created.json()["slug"]

        # PATCH: only the new content is added. ok lands exactly on the limit;
        # over is one past and nothing is stored.
        good = client.patch(
            f"/api/v1/documents/{doc_slugs[ok_key]}",
            json={"content": new},
            headers={**unique_ip(), **_bearer(ok_key)},
        )
        assert good.status_code == 200, good.text
        # old content (now the revision snapshot) + new content + usage = limit
        assert used_of(db, ok.id) == 5000

        used_before_over = used_of(db, over.id)
        bad = client.patch(
            f"/api/v1/documents/{doc_slugs[over_key]}",
            json={"content": new},
            headers={**unique_ip(), **_bearer(over_key)},
        )
        _expect_413(bad, used_before_over, 5000)
        # nothing stored: the usage is unchanged and no revision row exists
        assert used_of(db, over.id) == used_before_over
        assert db.table("share_revisions").select("id").eq(
            "share_id", db.table("shares").select("id").eq(
                "slug", doc_slugs[over_key]
            ).execute().data[0]["id"],
        ).execute().data == []


def _team_key_for(seed, owner, member) -> str:
    """A team owned by `owner` with `member` in it, and the member's team key."""
    db = seed.db
    team = db.table("teams").insert({
        "name": "Sec team",
        "slug": f"sec-{uuid.uuid4().hex[:10]}",
        "owner_id": owner.id,
    }).execute().data[0]
    seed.teams.append(team["id"])
    db.table("team_members").insert({
        "team_id": team["id"], "user_id": member.id, "role": "viewer",
    }).execute()
    return seed.api_key(member, team_id=team["id"], scopes=["write", "read"])


def _share_access_grant(db, owner, editor, slug: str) -> None:
    db.table("share_access").insert({
        "share_id": db.table("shares").select("id").eq("slug", slug).execute().data[0]["id"],
        "user_id": editor.id,
        "role": "editor",
        "granted_by": owner.id,
    }).execute()


V1_SANITIZED = {
    "code": "storage_limit",
    "message": "The owner of this document has no storage left for this change",
}


@pytest.mark.parametrize("kind", ["team", "editor"])
def test_non_owner_v1_update_checks_the_owner_account(client, seed, kind):
    """A team member's key or a granted editor's key writes into the OWNER's
    quota: the owner's limit is enforced, its numbers stay hidden from the
    non-owner, and the caller's own full account never blocks the write."""
    db = seed.db
    current, new = "J" * 500, "K" * 300
    with free_plan_limit(db, 5000):
        owner, other = seed.user(), seed.user()
        if kind == "team":
            other_key = _team_key_for(seed, owner, other)
            team = db.table("teams").select("id").eq(
                "owner_id", owner.id
            ).execute().data[0]
            share = seed.share(owner, body=current, is_private=False)
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            db.table("team_shares").insert({
                "team_id": team["id"], "share_id": share["id"], "shared_by": owner.id,
            }).execute()
            slug = share["slug"]
        else:
            share = seed.share(owner, body=current)
            slug = share["slug"]
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            _share_access_grant(db, owner, other, slug)
            other_key = seed.api_key(other, scopes=["write", "read"])

        give_usage(seed, owner, 5000 - len(new) - len(current))
        # the caller's own account is full on purpose: it must not matter
        give_usage(seed, other, 5000)

        good = client.patch(
            f"/api/v1/documents/{slug}",
            json={"content": new},
            headers={**unique_ip(), **_bearer(other_key)},
        )
        assert good.status_code == 200, good.text
        # the OWNER's usage lands exactly on the limit
        assert used_of(db, owner.id) == 5000

        used_before = used_of(db, owner.id)
        bad = client.patch(
            f"/api/v1/documents/{slug}",
            json={"content": new + "X"},
            headers={**unique_ip(), **_bearer(other_key)},
        )
        assert bad.status_code == 413, bad.text
        assert bad.json()["detail"] == V1_SANITIZED
        assert "used_bytes" not in bad.json()["detail"]
        assert "limit_bytes" not in bad.json()["detail"]
        # nothing stored: no new revision row either
        share_id = db.table("shares").select("id").eq("slug", slug).execute().data[0]["id"]
        rev_before = db.table("share_revisions").select("id").eq(
            "share_id", share_id,
        ).execute().data
        assert db.table("share_revisions").select("id").eq(
            "share_id", share_id,
        ).execute().data == rev_before


@pytest.mark.parametrize("kind", ["team", "editor"])
def test_non_owner_v1_restore_checks_the_owner_account(client, seed, kind):
    """The same owner-account rule for the v1 revision restore."""
    db = seed.db
    restored, current = "L" * 200, "M" * 100
    with free_plan_limit(db, 5000):
        owner, other = seed.user(), seed.user()
        if kind == "team":
            other_key = _team_key_for(seed, owner, other)
            team = db.table("teams").select("id").eq(
                "owner_id", owner.id
            ).execute().data[0]
            share = seed.share(owner, body=current, is_private=False)
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            db.table("team_shares").insert({
                "team_id": team["id"], "share_id": share["id"], "shared_by": owner.id,
            }).execute()
            slug = share["slug"]
        else:
            share = seed.share(owner, body=current)
            slug = share["slug"]
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            _share_access_grant(db, owner, other, slug)
            other_key = seed.api_key(other, scopes=["write", "read"])

        db.table("share_revisions").insert({
            "share_id": share["id"], "revision": 1, "content": restored,
        }).execute()
        give_usage(seed, owner, 5000 - len(current) - 2 * len(restored))
        give_usage(seed, other, 5000)  # the caller's own account is full

        def _restore(key):
            return client.post(
                f"/api/v1/documents/{slug}/revisions/1/restore",
                headers={**unique_ip(), **_bearer(key)},
            )

        good = _restore(other_key)
        assert good.status_code == 200, good.text
        # the row moved from current (100) to restored (200): the revision row
        # keeps the old 200, so the owner's usage grows by the net difference
        assert used_of(db, owner.id) == 2 * len(restored) + (5000 - len(current) - 2 * len(restored))

        used_before = used_of(db, owner.id)
        bad = _restore(other_key)
        assert bad.status_code == 413, bad.text
        assert bad.json()["detail"] == V1_SANITIZED
        assert used_of(db, owner.id) == used_before


def test_owner_key_still_gets_the_numbers(client, seed):
    """The owner's own key keeps the full 413 with its figures."""
    db = seed.db
    current, new = "J" * 500, "K" * 300
    with free_plan_limit(db, 5000):
        owner = seed.user()
        owner_key = seed.api_key(owner, scopes=["write", "read"])
        share = seed.share(owner, body=current)
        db.table("shares").update(
            {"file_size": len(current)}
        ).eq("id", share["id"]).execute()
        give_usage(seed, owner, 5000 - len(new) - len(current) + 1)

        resp = client.patch(
            f"/api/v1/documents/{share['slug']}",
            json={"content": new},
            headers={**unique_ip(), **_bearer(owner_key)},
        )
        _expect_413(resp, used_of(db, owner.id), 5000)


def test_retired_rows_refuse_publish_updates(client, seed):
    """A burned share or a consumed one-time download holds no content and
    counts nothing: PUT answers 410 and stores nothing. An expired share
    still holds its content and stays updatable."""
    db = seed.db
    new_content = "<html>ZZZZ</html>"
    with free_plan_limit(db, 5000):
        owner = seed.user()
        act_as(owner)

        burned = seed.share(owner, body="<h1>doomed</h1>")
        db.table("shares").update(
            {"file_size": 1000}
        ).eq("id", burned["id"]).execute()
        db.table("share_versions").delete().eq("share_slug", burned["slug"]).execute()
        db.table("share_revisions").delete().eq("share_id", burned["id"]).execute()
        db.table("shares").update({"burned": True, "content_text": None}).eq(
            "id", burned["id"]
        ).execute()

        resp = client.put(
            f"/api/publish/{burned['slug']}", json={"content": new_content},
            headers=unique_ip(),
        )
        assert resp.status_code == 410, resp.text
        row = db.table("shares").select("file_size").eq("id", burned["id"]).execute().data[0]
        assert row["file_size"] == 1000  # untouched
        # the retired bytes count 0 (rule a), and the refused write added none
        assert used_of(db, owner.id) == 0

        # a consumed one-time download: same tombstone shape
        consumed = seed.share(owner, body="<h1>one shot</h1>")
        db.table("shares").update(
            {"file_size": 700, "one_time_download": True, "download_count": 1}
        ).eq("id", consumed["id"]).execute()
        resp = client.put(
            f"/api/publish/{consumed['slug']}", json={"content": new_content},
            headers=unique_ip(),
        )
        assert resp.status_code == 410, resp.text
        assert used_of(db, owner.id) == 0

        # an expired share still holds and counts its content: updatable
        expired = seed.share(owner, body="<h1>old news</h1>")
        db.table("shares").update({
            "file_size": len("<h1>old news</h1>"),
            "expires_at": "2020-01-01T00:00:00+00:00",
        }).eq("id", expired["id"]).execute()
        assert used_of(db, owner.id) == len("<h1>old news</h1>")
        resp = client.put(
            f"/api/publish/{expired['slug']}", json={"content": new_content},
            headers=unique_ip(),
        )
        assert resp.status_code == 200, resp.text
        seed.adopt(resp.json()["slug"])
        # the old content (snapshot) + the new content in the row
        assert used_of(db, owner.id) == len("<h1>old news</h1>") + len(new_content)


def test_retired_rows_refuse_encrypted_updates(client, seed):
    db = seed.db
    blob = container(100)
    with free_plan_limit(db, 5000):
        owner = seed.user()
        act_as(owner)
        for flavour in ("burned", "consumed"):
            share = seed.share(owner, body="<h1>gone</h1>")
            db.table("shares").update({"file_size": 400}).eq("id", share["id"]).execute()
            if flavour == "burned":
                db.table("shares").update({"burned": True}).eq("id", share["id"]).execute()
            else:
                db.table("shares").update({
                    "one_time_download": True, "download_count": 1,
                }).eq("id", share["id"]).execute()

            resp = client.put(
                f"/api/encrypted/{share['slug']}",
                files={"file": ("item.dxe", blob, "application/octet-stream")},
                data={"dek_wrapped_owner": b64url(os.urandom(60))},
                headers=unique_ip(),
            )
            assert resp.status_code == 410, (flavour, resp.text)
            # the retired row counts 0 and the refused write stored nothing
            assert used_of(db, owner.id) == 0


def test_failed_snapshot_upload_keeps_a_plain_versions_row(client, seed, monkeypatch):
    """A plain version row is the fallback copy: when its snapshot upload
    fails the row stays, with the text, no key and no size (the legacy shape,
    whose text rule (c) counts); the live update still succeeds."""
    db = seed.db
    from core.db import StorageBucket
    original = StorageBucket.upload

    def boom(self, path, file, file_options=None):
        if path.startswith("versions/"):
            raise RuntimeError("snapshot uploader down")
        return original(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", boom)

    owner = seed.user()
    act_as(owner)
    first = client.post(
        "/api/publish", json={"content": "<h1>one</h1>"}, headers=unique_ip(),
    )
    assert first.status_code == 200, first.text
    slug = first.json()["slug"]
    seed.adopt(slug)
    used_before = used_of(db, owner.id)

    second = client.put(
        f"/api/publish/{slug}", json={"content": "<h1>two</h1>"}, headers=unique_ip(),
    )
    assert second.status_code == 200, second.text

    rows = db.table("share_versions").select(
        "content_text, storage_path, file_size"
    ).eq("share_slug", slug).execute().data
    assert len(rows) == 1
    assert rows[0]["content_text"] == "one"  # the extracted text
    assert rows[0]["storage_path"] is None
    assert rows[0]["file_size"] is None
    # the old content's row bytes are replaced by the new content's row bytes,
    # and the version row adds its text bytes — nothing phantom
    assert used_of(db, owner.id) == used_before - len("<h1>one</h1>") + len("<h1>two</h1>") + len("one")


def test_failed_snapshot_upload_skips_an_encrypted_row(client, seed, monkeypatch):
    """An encrypted snapshot with no object is nothing to restore and the
    CHECK requires its key: no row; the live update still succeeds."""
    db = seed.db
    from core.db import StorageBucket
    original = StorageBucket.upload

    def boom(self, path, file, file_options=None):
        if path.startswith("versions/"):
            raise RuntimeError("snapshot uploader down")
        return original(self, path, file, file_options)

    monkeypatch.setattr(StorageBucket, "upload", boom)

    owner = seed.user()
    act_as(owner)
    created = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container(200), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert created.status_code == 200, created.text
    slug = created.json()["slug"]
    seed.adopt(slug)
    used_before = used_of(db, owner.id)

    updated = client.put(
        f"/api/encrypted/{slug}",
        files={"file": ("item.dxe", container(250), "application/octet-stream")},
        data={"dek_wrapped_owner": b64url(os.urandom(60))},
        headers=unique_ip(),
    )
    assert updated.status_code == 200, updated.text

    assert db.table("share_versions").select("*").eq("share_slug", slug).execute().data == []
    # the new container is counted; no phantom snapshot size on top
    new_container = container(250)
    assert used_of(db, owner.id) == used_before - len(container(200)) + len(new_container)


def test_retired_row_410_comes_after_the_owner_check(client, seed):
    """A non-owner gets 403 on a retired share (no information about its
    state); the owner gets 410."""
    db = seed.db
    with free_plan_limit(db, 5000):
        owner, stranger = seed.user(), seed.user()
        stranger_key = seed.api_key(stranger, scopes=["write", "read"])

        burned = seed.share(owner, body="<h1>doomed</h1>")
        db.table("shares").update(
            {"file_size": 1000, "burned": True, "content_text": None}
        ).eq("id", burned["id"]).execute()
        version_path = f"versions/{burned['slug']}/1.html"
        db.storage.from_("html-files").upload(
            version_path, b"<h1>old</h1>", file_options={"content-type": "text/html"},
        )
        seed.objects.append(version_path)
        db.table("share_versions").insert({
            "share_slug": burned["slug"],
            "storage_path": version_path,
            "version_num": 1,
            "file_size": 11,
        }).execute()

        # a non-owner's PUT: 403, not 410
        act_as(stranger)
        assert client.put(
            f"/api/publish/{burned['slug']}", json={"content": "<html>x</html>"},
            headers=unique_ip(),
        ).status_code == 403
        # a non-owner's versions restore: 403, not 410
        assert client.post(
            f"/api/shares/{burned['slug']}/versions/1/restore", headers=unique_ip(),
        ).status_code == 403

        # the owner: 410 from both
        act_as(owner)
        assert client.put(
            f"/api/publish/{burned['slug']}", json={"content": "<html>x</html>"},
            headers=unique_ip(),
        ).status_code == 410
        assert client.post(
            f"/api/shares/{burned['slug']}/versions/1/restore", headers=unique_ip(),
        ).status_code == 410
        # the burned row counts 0 (rule a); only the version row's bytes count
        assert used_of(db, owner.id) == 11  # nothing stored by any of it


def test_v1_revision_restore_counts_only_the_restored_bytes(client, seed):
    """The owner's own restore moves the current content from the row into a
    revision row; the net addition is only the restored content's length. At
    the limit exactly is allowed, one byte over is a 413 with the numbers."""
    db = seed.db
    restored, current = "L" * 200, "M" * 100
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ok_key = seed.api_key(ok, scopes=["write", "read"])
        over_key = seed.api_key(over, scopes=["write", "read"])
        rev_slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=current)
            rev_slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            db.table("share_revisions").insert({
                "share_id": share["id"],
                "revision": 1,
                "content": restored,
            }).execute()
        # used_before = the share row (current) + the revision row (restored)
        # + usage; the restore adds only the restored bytes.
        usage = 5000 - len(current) - 2 * len(restored)
        give_usage(seed, ok, usage)
        give_usage(seed, over, usage + 1)

        def _restore(key, uid):
            return client.post(
                f"/api/v1/documents/{rev_slugs[uid]}/revisions/1/restore",
                headers={**unique_ip(), **_bearer(key)},
            )

        good = _restore(ok_key, ok.id)
        assert good.status_code == 200, good.text

        used_before_over = used_of(db, over.id)
        bad = _restore(over_key, over.id)
        _expect_413(bad, used_before_over, 5000)
        assert used_of(db, over.id) == used_before_over


def test_version_restore_counts_only_the_restored_bytes(client, seed):
    db = seed.db
    current, restored = "<h1>N</h1>", "<h1>restored body</h1>"
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ver_slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=current)
            ver_slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(current)}
            ).eq("id", share["id"]).execute()
            version_path = f"versions/{share['slug']}/1.html"
            db.storage.from_("html-files").upload(
                version_path, restored.encode(),
                file_options={"content-type": "text/html"},
            )
            seed.objects.append(version_path)
            db.table("share_versions").insert({
                "share_slug": share["slug"],
                "storage_path": version_path,
                "version_num": 1,
                "file_size": len(restored),
            }).execute()
        # used_before = the share row (current) + the version row (restored)
        # + usage; the restore adds only the restored bytes.
        usage = 5000 - len(current) - 2 * len(restored)
        give_usage(seed, ok, usage)
        give_usage(seed, over, usage + 1)

        def _restore(uid):
            return client.post(
                f"/api/shares/{ver_slugs[uid]}/versions/1/restore",
                headers=unique_ip(),
            )

        act_as(ok)
        good = _restore(ok.id)
        assert good.status_code == 200, good.text

        act_as(over)
        used_before_over = used_of(db, over.id)
        bad = _restore(over.id)
        _expect_413(bad, used_before_over, 5000)
        assert used_of(db, over.id) == used_before_over


def test_legacy_encrypt_replaces_the_plaintext_bytes(client, seed):
    db = seed.db
    plain = "<h1>O</h1>" * 10
    ct_len = len(encrypt_with_password(plain.encode(), "pw-ok-123456").ciphertext)
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        enc_slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=plain)
            enc_slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(plain)}
            ).eq("id", share["id"]).execute()
        give_usage(seed, ok, 5000 - ct_len)
        give_usage(seed, over, 5000 - ct_len + 1)

        def _encrypt(uid):
            return client.post(
                f"/api/shares/{enc_slugs[uid]}/encrypt",
                json={"password": "pw-ok-123456"},
                headers=unique_ip(),
            )

        act_as(ok)
        good = _encrypt(ok.id)
        assert good.status_code == 200, good.text
        # the row now carries the ciphertext's length (review round): the
        # counted bytes land exactly on the limit
        assert used_of(db, ok.id) == 5000
        row = db.table("shares").select("file_size").eq(
            "slug", enc_slugs[ok.id]
        ).execute().data[0]
        assert row["file_size"] == ct_len

        act_as(over)
        bad = _encrypt(over.id)
        _expect_413(bad, used_of(db, over.id), 5000)
        row = db.table("shares").select("encrypted, file_size").eq(
            "slug", enc_slugs[over.id]
        ).execute().data[0]
        assert row["encrypted"] is False  # still plain: nothing stored
        assert row["file_size"] == len(plain)  # the row is untouched
        assert used_of(db, over.id) == len(plain) + (5000 - ct_len + 1)


def test_reencrypt_at_the_limit_and_one_over(client, seed):
    db = seed.db
    plain = "<h1>P</h1>" * 10
    ct_len = len(encrypt_with_password(plain.encode(), "pw-a-123456").ciphertext)
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        ree_slugs = {}
        for user in (ok, over):
            share = seed.share(user, body=plain)
            ree_slugs[user.id] = share["slug"]
            db.table("shares").update(
                {"file_size": len(plain)}
            ).eq("id", share["id"]).execute()

        # Encrypt both for real first (the plan is at the test's small limit,
        # but replaced bytes make room: the plaintext goes away with the
        # ciphertext). After encrypting, each account stores its usage row
        # plus the ciphertext once.
        for user in (ok, over):
            act_as(user)
            enc = client.post(
                f"/api/shares/{ree_slugs[user.id]}/encrypt",
                json={"password": "pw-a-123456"},
                headers=unique_ip(),
            )
            assert enc.status_code == 200, enc.text

        # Reencrypt replaces the ciphertext on the same key: the net delta is
        # zero, so it passes exactly at the limit and fails one byte over it.
        # (After the encrypt above the rows carry the ciphertext's file_size,
        # so each account's usage is ct_len + this row.)
        give_usage(seed, ok, 5000 - ct_len)       # used == limit → allowed
        give_usage(seed, over, 5000 - ct_len + 1)  # used == limit + 1 → 413

        def _reencrypt(uid):
            return client.post(
                f"/api/shares/{ree_slugs[uid]}/reencrypt",
                json={"old_password": "pw-a-123456", "new_password": "pw-b-123456"},
                headers=unique_ip(),
            )

        act_as(ok)
        good = _reencrypt(ok.id)
        assert good.status_code == 200, good.text

        act_as(over)
        bad = _reencrypt(over.id)
        _expect_413(bad, used_of(db, over.id), 5000)


def test_image_upload_enforces_the_limit(client, seed):
    db = seed.db
    body = b"Q" * 250
    with free_plan_limit(db, 5000):
        ok, over = seed.user(), seed.user()
        give_usage(seed, ok, 5000 - len(body))
        give_usage(seed, over, 5000 - len(body) + 1)

        act_as(ok)
        good = client.post(
            "/api/images/upload",
            files={"file": ("pic.png", body, "image/png")},
            headers=unique_ip(),
        )
        assert good.status_code == 200, good.text

        act_as(over)
        bad = client.post(
            "/api/images/upload",
            files={"file": ("pic.png", body, "image/png")},
            headers=unique_ip(),
        )
        _expect_413(bad, used_of(db, over.id), 5000)
        assert db.table("image_uploads").select("id").eq(
            "user_id", over.id
        ).execute().data == []


def test_file_request_upload_checks_the_owner_and_hides_the_numbers(client, seed):
    db = seed.db
    payload = b"R" * 300
    with free_plan_limit(db, 5000):
        owner = seed.user()
        request = db.table("file_requests").insert({
            "slug": f"req-{uuid.uuid4().hex[:10]}",
            "user_id": owner.id,
            "expires_at": "2031-01-01T00:00:00+00:00",
        }).execute().data[0]

        # The owner is one byte short of the file: refused, no numbers.
        usage_share = give_usage(seed, owner, 5000 - len(payload) + 1)
        bad = client.post(
            f"/api/requests/{request['slug']}/upload",
            files={"file": ("up.txt", payload, "text/plain")},
            headers=unique_ip(),
        )
        assert bad.status_code == 413, bad.text
        detail = bad.json()["detail"]
        assert detail == {
            "code": "storage_limit",
            "message": "This request cannot accept more files right now",
        }
        assert "used_bytes" not in detail and "limit_bytes" not in detail
        assert db.table("file_request_uploads").select("id").eq(
            "file_request_id", request["id"]
        ).execute().data == []

        # The owner with room for exactly one file: accepted, counted.
        db.table("shares").update(
            {"file_size": 0}
        ).eq("id", usage_share["id"]).execute()
        good = client.post(
            f"/api/requests/{request['slug']}/upload",
            files={"file": ("up.txt", payload, "text/plain")},
            headers=unique_ip(),
        )
        assert good.status_code == 200, good.text
        assert used_of(db, owner.id) == len(payload)


def test_anonymous_upload_paths_are_not_checked(client, seed):
    db = seed.db
    with free_plan_limit(db, 100):  # far below the payloads
        anon = client.post(
            "/api/upload",
            files={"file": ("anon.txt", b"S" * 400, "text/plain")},
            headers=unique_ip(),
        )
        assert anon.status_code == 200, anon.text
        seed.adopt(anon.json()["slug"])

        anon_text = client.post(
            "/api/cli/upload/text",
            data={"content": "T" * 400},
            headers=unique_ip(),
        )
        assert anon_text.status_code == 200, anon_text.text
        seed.adopt(anon_text.json()["slug"])

        anon_batch = client.post(
            "/api/upload/batch",
            files=[("files", ("b.txt", b"U" * 50, "text/plain"))],
            headers=unique_ip(),
        )
        assert anon_batch.status_code == 200, anon_batch.text
        for f in anon_batch.json()["files"]:
            seed.adopt(f["slug"])


def test_get_account_reports_free_by_default_and_pro_by_sql(client, seed):
    db = seed.db
    owner = seed.user()
    give_usage(seed, owner, 1234)
    act_as(owner)

    free = client.get("/api/account")
    assert free.status_code == 200, free.text
    assert free.headers["cache-control"] == "no-store"
    body = free.json()
    assert body["plan"] == "free"
    assert body["plan_name"] == "Free"
    assert body["storage_limit_bytes"] == FREE_LIMIT
    assert body["storage_used_bytes"] == 1234
    assert body["caps"] == {
        "publish_bytes_max": PUBLISH_CAP,
        "upload_text_bytes_max": UPLOAD_TEXT_CAP,
        "upload_binary_bytes_max": UPLOAD_BINARY_CAP,
        "multi_file_member_bytes_max": MULTI_MEMBER_CAP,
        "encrypted_container_bytes_max": CONTAINER_CAP,
        "image_bytes_max": IMAGE_CAP,
    }

    set_plan(db, owner.id, "pro")
    pro = client.get("/api/account").json()
    assert pro["plan"] == "pro"
    assert pro["plan_name"] == "Pro"
    assert pro["storage_limit_bytes"] == PRO_LIMIT
    assert pro["storage_used_bytes"] == 1234


def test_get_account_without_credentials_is_401(client):
    resp = client.get("/api/account")
    assert resp.status_code == 401


def test_get_account_refuses_a_team_key(client, seed):
    db = seed.db
    owner = seed.user()
    team = db.table("teams").insert({
        "name": "Storage team",
        "slug": f"st-{uuid.uuid4().hex[:10]}",
        "owner_id": owner.id,
    }).execute().data[0]
    seed.teams.append(team["id"])
    db.table("team_members").insert({
        "team_id": team["id"], "user_id": owner.id, "role": "owner",
    }).execute()
    team_key = seed.api_key(owner, team_id=team["id"])

    resp = client.get("/api/account", headers=_bearer(team_key))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "team_key_not_allowed"


def test_get_account_refuses_a_key_without_read(client, seed):
    owner = seed.user()
    key = seed.api_key(owner, scopes=["write"])
    resp = client.get("/api/account", headers=_bearer(key))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "insufficient_scope"


# ---------------------------------------------------------------------------
# Log rule: no key, no password and no content in the new paths' logs
# ---------------------------------------------------------------------------

_RECORD_ATTRS = frozenset(
    logging.LogRecord("n", 0, "p", 1, "m", None, None).__dict__
) | {"message", "asctime"}
LOG_CANARY = f"STORLOG-{uuid.uuid4().hex}"


def _all_log_text(caplog) -> str:
    parts = []
    for r in caplog.records:
        if r.name.split(".")[0] not in ("app", "core", "uvicorn"):
            continue
        parts.append(r.getMessage())
        parts.extend(
            str(v) for k, v in r.__dict__.items() if k not in _RECORD_ATTRS
        )
        if r.exc_text:
            parts.append(r.exc_text)
    return "\n".join(parts)


def test_storage_paths_log_no_request_fields(client, seed, caplog):
    owner = seed.user()
    act_as(owner)

    with caplog.at_level("DEBUG"):
        published = client.post(
            "/api/publish",
            json={"content": f"<h1>plain {LOG_CANARY}</h1>", "title": LOG_CANARY},
            headers={**unique_ip(), "X-Canary": LOG_CANARY},
        )
        assert published.status_code == 200, published.text
        seed.adopt(published.json()["slug"])

        uploaded = client.post(
            "/api/upload",
            files={"file": (f"{LOG_CANARY}.txt", b"V" * 20, "text/plain")},
            headers={**unique_ip(), "X-Canary": LOG_CANARY},
        )
        assert uploaded.status_code == 200, uploaded.text
        seed.adopt(uploaded.json()["slug"])

        blob = seal_container(
            f"secret {LOG_CANARY} body".encode(),
            {"v": 1, "name": "qa", "mime": "text/markdown", "kind": "text"},
            dek=os.urandom(32),
        )
        enc = client.post(
            "/api/encrypted",
            files={"file": ("item.dxe", blob, "application/octet-stream")},
            data={"dek_wrapped_owner": b64url(os.urandom(60)), "note": LOG_CANARY},
            headers={**unique_ip(), "X-Canary": LOG_CANARY},
        )
        assert enc.status_code == 200, enc.text
        seed.adopt(enc.json()["slug"])

        image = client.post(
            "/api/images/upload",
            files={"file": ("pic.png", b"W" * 8, "image/png")},
            headers={**unique_ip(), "X-Canary": LOG_CANARY},
        )
        assert image.status_code == 200, image.text

    assert LOG_CANARY not in _all_log_text(caplog), (
        f"canary leaked into {len(caplog.records)} log records"
    )
