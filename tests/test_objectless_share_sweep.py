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

import uuid
from datetime import datetime, timedelta, timezone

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


async def _sweep() -> int:
    from app.services.cleanup import cleanup_objectless_shares
    return await cleanup_objectless_shares()


# ---------------------------------------------------------------------------
# The kept row goes, and the slug is free again right away
# ---------------------------------------------------------------------------

async def test_sweep_removes_an_old_objectless_row_and_frees_the_slug(seed):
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
# A failed listing is never an absent object: that row is kept and the sweep
# goes on with the others
# ---------------------------------------------------------------------------

async def test_a_failed_listing_keeps_its_row_and_the_sweep_continues(seed, monkeypatch):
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
