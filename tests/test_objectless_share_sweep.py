"""NEX-65 3B-3: the sweep removes a share row whose object never appeared.

A row-first create that kept its row in doubt — the insert committed, then
the re-read or the undo failed — holds its slug until ``expires_at``: the
expiry sweep deletes only rows past that time, and the plain-copy sweep
touches neither rows nor unclaimed objects, so nothing else frees the name
(PR #81, known limit). The new ``cleanup_objectless_shares`` takes such a
row down once the object has had a grace window to appear and did not: the
object listing under the row's exact key is the only proof. An empty
listing deletes the row by id (its ``share_files`` go with it); a failed
listing keeps the row and is logged — a failed check is never an absent
object.

Red on a72ffd0: the sweep does not exist, so every test below fails on the
import; the kept-row situation itself is the documented known limit.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from core.db import StorageBucket
from core.supabase import get_admin_client

BUCKET = "html-files"


def _old_enough(age_minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=age_minutes)).isoformat()


def _objectless_row(seed, *, age_minutes: float = 60.0, burned: bool = False,
                    content_only: bool = False, multi: bool = False) -> dict:
    """A share row the way a kept in-doubt create leaves one: the slug is
    claimed, the file never appeared. ``expires_at`` stays in the future, so
    only the new sweep can act on the row."""
    slug = f"objless-{uuid.uuid4().hex[:12]}"
    path = None if content_only else (
        f"shares/{slug}/{uuid.uuid4().hex[:6]}-a.html" if multi else f"shares/{slug}.html"
    )
    row = {
        "slug": slug,
        "filename": "a.html",
        "mime_type": "text/html",
        "source": "upload",
        "user_id": None,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "created_at": _old_enough(age_minutes),
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }
    if path:
        row["storage_path"] = path
    if content_only:
        row["content"] = "<h1>live text paste</h1>"
    if burned:
        row["burned"] = True
    created = seed.db.table("shares").insert(row).execute().data[0]
    seed.shares.append(created["id"])
    return created


def _row_exists(slug: str) -> bool:
    found = get_admin_client().table("shares").select("id").eq("slug", slug).execute()
    return bool(found.data)


def _bucket_witness(seed) -> str:
    """One real object in html-files, so the bucket answers the sweep's
    liveness check: a real bucket always holds other files."""
    path = f"shares/witness-{uuid.uuid4().hex[:12]}.txt"
    seed.db.storage.from_(BUCKET).upload(
        path, b"witness", file_options={"content-type": "text/plain"},
    )
    seed.objects.append(path)
    return path


async def _sweep() -> int:
    from app.services.cleanup import cleanup_objectless_shares
    return await cleanup_objectless_shares()


# ---------------------------------------------------------------------------
# The kept row goes, and the slug is free again right away
# ---------------------------------------------------------------------------

async def test_sweep_removes_an_old_objectless_row_and_frees_the_slug(seed):
    # The positive case: a real orphan goes while the bucket holds other files.
    _bucket_witness(seed)
    row = _objectless_row(seed)
    deleted = await _sweep()
    assert deleted >= 1
    assert not _row_exists(row["slug"])
    # The slug is insertable again — the user-visible point of the sweep.
    again = seed.db.table("shares").insert({
        "slug": row["slug"],
        "filename": "a.html",
        "mime_type": "text/html",
        "source": "upload",
        "user_id": None,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "storage_path": f"shares/{row['slug']}.html",
    }).execute()
    seed.shares.append(again.data[0]["id"])


# ---------------------------------------------------------------------------
# A row whose object did appear is a share someone uploaded — never touched
# ---------------------------------------------------------------------------

async def test_sweep_keeps_a_row_whose_object_exists(seed):
    row = _objectless_row(seed)
    seed.db.storage.from_(BUCKET).upload(
        row["storage_path"], b"<p>real</p>", file_options={"content-type": "text/html"},
    )
    seed.objects.append(row["storage_path"])
    await _sweep()
    assert _row_exists(row["slug"])


# ---------------------------------------------------------------------------
# Inside the grace window nothing is decided yet
# ---------------------------------------------------------------------------

async def test_sweep_keeps_a_fresh_objectless_row(seed):
    row = _objectless_row(seed, age_minutes=1.0)
    await _sweep()
    assert _row_exists(row["slug"])


# ---------------------------------------------------------------------------
# A text paste lives in the row and names no file — not the sweep's kind
# ---------------------------------------------------------------------------

async def test_sweep_keeps_a_content_only_row(seed):
    row = _objectless_row(seed, content_only=True)
    await _sweep()
    assert _row_exists(row["slug"])


# ---------------------------------------------------------------------------
# A burned share keeps its row as a tombstone without its content by design
# ---------------------------------------------------------------------------

async def test_sweep_keeps_a_burned_tombstone(seed):
    row = _objectless_row(seed, burned=True)
    await _sweep()
    assert _row_exists(row["slug"])


# ---------------------------------------------------------------------------
# The member file rows go with the share (ON DELETE CASCADE)
# ---------------------------------------------------------------------------

async def test_sweep_takes_the_share_files_with_the_row(seed):
    _bucket_witness(seed)
    row = _objectless_row(seed, multi=True)
    seed.db.table("share_files").insert({
        "share_id": row["id"],
        "storage_path": f"shares/{row['slug']}/001-b.html",
        "filename": "b.html",
        "mime_type": "text/html",
        "file_size": 5,
        "sort_order": 1,
    }).execute()
    await _sweep()
    children = get_admin_client().table("share_files").select("id").eq("share_id", row["id"]).execute()
    assert children.data == []


# ---------------------------------------------------------------------------
# Review points on the first sweep version — each pins one of them
# ---------------------------------------------------------------------------

def _api_document_row(seed, *, age_minutes: float = 60.0) -> dict:
    """A v1 API document: source 'api', its object lives in the 'shares'
    bucket under '<user id>/<slug>' — only upload/editor sources live in
    html-files (app/v1/documents.py, bucket_for in document_helpers)."""
    slug = f"objless-doc-{uuid.uuid4().hex[:8]}"
    path = f"api-doc-{uuid.uuid4().hex[:8]}/{slug}"
    row = seed.db.table("shares").insert({
        "slug": slug,
        "filename": "doc.md",
        "mime_type": "text/markdown",
        "source": "api",
        "user_id": None,
        "storage_path": path,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "created_at": _old_enough(age_minutes),
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }).execute().data[0]
    seed.shares.append(row["id"])
    return row


async def test_sweep_keeps_an_api_document_whose_object_is_in_the_shares_bucket(seed):
    row = _api_document_row(seed)
    seed.db.storage.from_("shares").upload(
        row["storage_path"], b"# doc", file_options={"content-type": "text/markdown"},
    )
    try:
        await _sweep()
        assert _row_exists(row["slug"])
    finally:
        # The Seed teardown removes objects from html-files only; this test's
        # object lives in the shares bucket. A leftover here would make a
        # later test's bucket-liveness check see the bucket as non-empty.
        seed.db.storage.from_("shares").remove([row["storage_path"]])


async def test_sweep_keeps_a_used_one_time_share(seed):
    """A consumed one-time download had its file removed and keeps its row on
    purpose: the link answers 410, not 404, and the slug stays taken."""
    slug = f"objless-otd-{uuid.uuid4().hex[:8]}"
    row = seed.db.table("shares").insert({
        "slug": slug,
        "filename": "a.html",
        "mime_type": "text/html",
        "source": "upload",
        "user_id": None,
        "storage_path": f"shares/{slug}.html",
        "one_time_download": True,
        "download_count": 1,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "created_at": _old_enough(60.0),
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }).execute().data[0]
    seed.shares.append(row["id"])
    await _sweep()
    assert _row_exists(row["slug"])


async def test_sweep_keeps_a_row_whose_storage_path_moved_mid_check(seed, monkeypatch):
    """An edit moves storage_path to a fresh key and removes the old object.
    If that lands between the sweep's listing and its delete, the stale
    delete must remove nothing: the delete binds to the checked id AND the
    checked path."""
    row = _objectless_row(seed)
    moved_path = row["storage_path"] + ".moved"
    original_list = StorageBucket.list

    def list_that_moves_the_row(self, prefix="", limit=1000):
        # The edit lands while the sweep is looking: the row now points at a
        # new key, and the old object is gone — an empty listing is the true
        # answer for the key the sweep checked.
        seed.db.table("shares").update({"storage_path": moved_path}).eq("id", row["id"]).execute()
        return original_list(self, prefix, limit)

    monkeypatch.setattr(StorageBucket, "list", list_that_moves_the_row)
    await _sweep()
    reread = get_admin_client().table("shares").select("id, storage_path").eq("id", row["id"]).execute()
    assert reread.data and reread.data[0]["storage_path"] == moved_path, (
        "the sweep deleted a share that had moved to a new file"
    )


async def test_sweep_reaches_a_stranded_row_beyond_a_page_of_healthy_ones(seed):
    """51 healthy shares, then the stranded one, then 9 more healthy: paging
    by created_at must reach the stranded row in one pass instead of
    stalling on the first page of healthy rows."""
    def _healthy(age_minutes: float) -> dict:
        row = _objectless_row(seed, age_minutes=age_minutes)
        seed.db.storage.from_(BUCKET).upload(
            row["storage_path"], b"<p>real</p>", file_options={"content-type": "text/html"},
        )
        seed.objects.append(row["storage_path"])
        return row

    healthy = [_healthy(120.0) for _ in range(51)]
    stranded = _objectless_row(seed, age_minutes=90.0)
    healthy += [_healthy(60.0) for _ in range(9)]

    await _sweep()
    assert not _row_exists(stranded["slug"]), "the stranded row beyond the first page was never reached"
    for row in healthy:
        assert _row_exists(row["slug"]), f"a healthy share was deleted: {row['slug']}"


async def test_sweep_deletes_nothing_when_many_rows_have_no_file(seed, caplog):
    """Storage that answers but holds nothing (fresh disk, a restore still in
    flight) makes every listing come back empty without an error. More than
    a few such rows in one pass is the tell: nothing is deleted and the one
    error names the count and the buckets."""
    caplog.set_level(logging.ERROR, logger="app.services.cleanup")
    stranded = [_objectless_row(seed, age_minutes=60.0) for _ in range(5)]
    await _sweep()
    for row in stranded:
        assert _row_exists(row["slug"]), "the sweep deleted rows while storage answered empty across the board"
    stopped = [rec for rec in caplog.records if "Objectless sweep stopped" in rec.getMessage()]
    assert stopped, "the brake deleted nothing but never logged why"
    assert str(len(stranded)) in stopped[0].getMessage()
    assert "html-files" in stopped[0].getMessage()


async def test_sweep_never_takes_a_row_older_than_the_window(seed):
    """The pass looks only inside a bounded age window (24 hours, a named
    constant): a 25-hour-old row is never a candidate, whatever its storage
    looks like."""
    row = _objectless_row(seed, age_minutes=25 * 60)
    await _sweep()
    assert _row_exists(row["slug"])


def _bucket_answers_empty(monkeypatch, bucket: str, dead_key: str | None = None):
    """Make `bucket` answer empty to exactly the calls the sweep's liveness
    check makes — `list(prefix="", limit=1)` — and, when `dead_key` is
    given, to that one key's listing, so a candidate exists regardless of
    what other suites left in the shared container. Every other listing
    behaves as the real storage has it. (CI runs the whole suite in one
    MinIO, so by the time this file runs the real buckets always hold
    other tests' files — an empty REAL bucket is only provable on a fresh
    local container, which the first green run did.)"""
    original_list = StorageBucket.list

    def list_with_dead_bucket(self, prefix="", limit=1000):
        if self._bucket == bucket and (prefix == "" or (dead_key and prefix == dead_key)):
            return []
        return original_list(self, prefix, limit)

    monkeypatch.setattr(StorageBucket, "list", list_with_dead_bucket)


def _bucket_probe_raises(monkeypatch, bucket: str):
    """Make the sweep's liveness check on `bucket` raise, the way a storage
    error would; every other listing behaves as the real storage has it."""
    original_list = StorageBucket.list

    def list_that_fails_the_probe(self, prefix="", limit=1000):
        if prefix == "" and self._bucket == bucket:
            raise OSError("simulated storage failure on the liveness check")
        return original_list(self, prefix, limit)

    monkeypatch.setattr(StorageBucket, "list", list_that_fails_the_probe)


async def test_a_failing_liveness_check_deletes_nothing_and_logs(seed, monkeypatch, caplog):
    """Point A's failure road: when the check itself raises, that is not an
    empty answer — nothing is deleted from that bucket and one error is
    logged. Red on db33a6b: there was no check, and the rows went."""
    caplog.set_level(logging.ERROR, logger="app.services.cleanup")
    _bucket_probe_raises(monkeypatch, BUCKET)
    stranded = [_objectless_row(seed, age_minutes=60.0) for _ in range(2)]
    await _sweep()
    for row in stranded:
        assert _row_exists(row["slug"]), "the sweep deleted rows while its own check was failing"
    failed = [rec for rec in caplog.records if "liveness check" in rec.getMessage()]
    assert failed, "the failing check deleted nothing but never logged why"
    assert "html-files" in failed[0].getMessage()


async def test_sweep_deletes_nothing_when_a_bucket_answers_empty(seed, monkeypatch, caplog):
    """The brake needs more than 3 candidates, so with 3 file-less rows and a
    bucket that holds nothing at all, all 3 used to die. Before any delete
    the sweep asks the candidate's own bucket for one object of any name; an
    empty answer spares that bucket's rows and is logged."""
    caplog.set_level(logging.ERROR, logger="app.services.cleanup")
    _bucket_answers_empty(monkeypatch, BUCKET)
    stranded = [_objectless_row(seed, age_minutes=60.0) for _ in range(3)]
    await _sweep()
    for row in stranded:
        assert _row_exists(row["slug"]), "the sweep deleted rows while the bucket itself answered empty"
    stopped = [rec for rec in caplog.records if "answers empty" in rec.getMessage()]
    assert stopped, "the empty-bucket check deleted nothing but never logged why"
    assert str(len(stranded)) in stopped[0].getMessage()
    assert "html-files" in stopped[0].getMessage()


async def test_sweep_spares_only_the_empty_bucket(seed, monkeypatch, caplog):
    """The liveness check is per bucket: the shares bucket answers empty
    while html-files holds files, so the API-document candidate is spared
    and the html-files orphan still goes."""
    caplog.set_level(logging.ERROR, logger="app.services.cleanup")
    api_row = _api_document_row(seed)
    _bucket_answers_empty(monkeypatch, "shares", dead_key=api_row["storage_path"])
    _bucket_witness(seed)
    orphan = _objectless_row(seed)
    await _sweep()
    assert _row_exists(api_row["slug"]), "the api document was deleted while its bucket answered empty"
    assert not _row_exists(orphan["slug"]), "the html-files orphan was spared along with the empty bucket"
    stopped = [rec for rec in caplog.records if "answers empty" in rec.getMessage()]
    assert stopped and "shares" in stopped[0].getMessage()


async def test_sweep_keeps_a_one_time_share_used_mid_pass(seed, monkeypatch):
    """The row is read with download_count 0, then the link is used while the
    sweep is listing: the file goes, the row keeps its storage_path. The
    delete must still not match — it binds the read download_count (and
    burned=false) too, so the 410 record survives and the slug stays taken."""
    slug = f"objless-otd-{uuid.uuid4().hex[:8]}"
    row = seed.db.table("shares").insert({
        "slug": slug,
        "filename": "a.html",
        "mime_type": "text/html",
        "source": "upload",
        "user_id": None,
        "storage_path": f"shares/{slug}.html",
        "one_time_download": True,
        "download_count": 0,
        "delete_token": f"tok-{uuid.uuid4().hex}",
        "created_at": _old_enough(60.0),
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    }).execute().data[0]
    seed.shares.append(row["id"])
    original_list = StorageBucket.list

    def list_that_consumes_the_link(self, prefix="", limit=1000):
        if prefix == row["storage_path"]:
            # The first reader opens the link while the sweep is looking: the
            # content retires (file removed, count moved, not burned).
            seed.db.storage.from_(BUCKET).remove([row["storage_path"]])
            seed.db.table("shares").update({"download_count": 1}).eq("id", row["id"]).execute()
        return original_list(self, prefix, limit)

    monkeypatch.setattr(StorageBucket, "list", list_that_consumes_the_link)
    await _sweep()
    reread = get_admin_client().table("shares").select("id, download_count").eq("id", row["id"]).execute()
    assert reread.data and reread.data[0]["download_count"] == 1, (
        "the consumed one-time link lost its 410 record"
    )


# ---------------------------------------------------------------------------
# A failed listing is never an absent object: that row is kept and the sweep
# goes on with the others
# ---------------------------------------------------------------------------

async def test_a_failed_listing_keeps_its_row_and_the_sweep_continues(seed, monkeypatch):
    _bucket_witness(seed)
    kept = _objectless_row(seed)
    gone = _objectless_row(seed)

    class _BucketWithHole:
        def __init__(self, inner, bad):
            self._inner, self._bad = inner, bad

        def list(self, prefix="", limit=1000):
            if prefix == self._bad:
                raise OSError("simulated listing failure")
            return self._inner.list(prefix, limit)

    class _NamespaceWithHole:
        def __init__(self, real, bad):
            self._real, self._bad = real, bad

        def from_(self, bucket):
            return _BucketWithHole(self._real.from_(bucket), self._bad)

    class _ClientWithHole:
        def __init__(self, real, bad):
            self._real, self._bad = real, bad
            self.storage = _NamespaceWithHole(real.storage, bad)

        def table(self, name):
            return self._real.table(name)

    monkeypatch.setattr(
        "app.services.cleanup.get_admin_client",
        lambda: _ClientWithHole(get_admin_client(), kept["storage_path"]),
    )
    deleted = await _sweep()
    assert deleted >= 1
    assert not _row_exists(gone["slug"])
    assert _row_exists(kept["slug"])
