"""Regression tests: an anonymous share expires 30 days after upload (F-2).

On main the multi-file upload wrote no ``expires_at`` at all, so an anonymous
multi-file share lived forever: both the read path and the cleanup loop key
on ``expires_at``. The single upload already wrote one, but its default was
hardcoded and anonymous uploads could not be tuned.

The routes now write ``expires_at`` for uploads without an account from
``settings.anon_share_expiry_days`` (default 30), and an expired anonymous
share answers 404 — the answer a missing share gives — on every public read
path, instead of the owned-share 410, so a stale anonymous link is
indistinguishable from one that was never there. Rows that exist before the
deploy keep whatever they carry: an expiry is written only at upload time.

Red on main: the multi upload left ``expires_at`` NULL, an expired anonymous
share answered 410 (content) or 200 (member list, download status), and
``anon_share_expiry_days`` did not exist.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.config import settings
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip

BOUNDARY = "expBoundary"


def _raw_multipart(parts: list[tuple[str, str, bytes, str]]) -> bytes:
    chunks = []
    for field, name, body, content_type in parts:
        chunks.append(
            b"--" + BOUNDARY.encode() + b"\r\n"
            b'Content-Disposition: form-data; name="' + field.encode()
            + b'"; filename="' + name.encode("utf-8") + b'"\r\n'
            + b"Content-Type: " + content_type.encode() + b"\r\n\r\n"
            + body + b"\r\n"
        )
    chunks.append(b"--" + BOUNDARY.encode() + b"--\r\n")
    return b"".join(chunks)


def _raw_post(client, url: str, parts):
    return client.post(
        url,
        content=_raw_multipart(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **unique_ip()},
    )


def _seed_expired_anon_share(seed, *, days_past: float = 1.0) -> dict:
    """An anonymous multi-file share that expired `days_past` ago, with two children."""
    slug = f"acl-exp-{uuid.uuid4().hex[:12]}"
    path1 = f"shares/{slug}/001-a.html"
    path2 = f"shares/{slug}/002-b.html"
    for path in (path1, path2):
        seed.db.storage.from_("html-files").upload(
            path, b"<p>x</p>", file_options={"content-type": "text/html"}
        )
    row = seed.db.table("shares").insert({
        "slug": slug,
        "user_id": None,
        "storage_path": path1,
        "filename": "a.html",
        "mime_type": "text/html",
        "source": "upload",
        "expires_at": (datetime.now(timezone.utc) - timedelta(days=days_past)).isoformat(),
        "delete_token": f"tok-{uuid.uuid4().hex}",
    }).execute().data[0]
    seed.db.table("share_files").insert([
        {"share_id": row["id"], "storage_path": path1, "filename": "a.html",
         "mime_type": "text/html", "file_size": 5, "sort_order": 0},
        {"share_id": row["id"], "storage_path": path2, "filename": "b.html",
         "mime_type": "text/html", "file_size": 5, "sort_order": 1},
    ]).execute()
    # Teardown removes the rows and the objects (the read-path auto-delete may
    # have removed both already; a delete of a missing id is a no-op).
    seed.shares.append(row["id"])
    seed.objects.extend([path1, path2])
    return {"row": row, "path2": path2}


# ---------------------------------------------------------------------------
# The upload writes the expiry
# ---------------------------------------------------------------------------

def test_multi_anon_upload_writes_a_30_day_expiry(client, seed):
    act_as(None)
    resp = _raw_post(
        client, "/api/upload/multi",
        [("files", "a.html", b"<p>1</p>", "text/html"),
         ("files", "b.html", b"<p>2</p>", "text/html")],
    )
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    seed.adopt(slug)

    row = seed.db.table("shares").select("expires_at, user_id").eq("slug", slug).execute().data[0]
    assert row["user_id"] is None
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(days=30) - timedelta(minutes=5) <= delta <= timedelta(days=30) + timedelta(minutes=5)


def test_single_anon_upload_expiry_follows_the_setting(client, seed, monkeypatch):
    if not hasattr(settings, "anon_share_expiry_days"):
        pytest.fail("settings.anon_share_expiry_days is missing: the F-2 expiry is not on this branch")
    monkeypatch.setattr(settings, "anon_share_expiry_days", 1)
    act_as(None)
    resp = _raw_post(client, "/api/upload", [("file", "p.html", b"<p>hi</p>", "text/html")])
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])

    row = seed.db.table("shares").select("expires_at").eq("slug", resp.json()["slug"]).execute().data[0]
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(days=1) - timedelta(minutes=5) <= delta <= timedelta(days=1) + timedelta(minutes=5)


def test_an_authenticated_upload_keeps_no_anon_default_expiry_change(client, seed, monkeypatch):
    """The expiry writes only on uploads without an account: an owned multi
    share keeps the no-expiry shape it had."""
    if not hasattr(settings, "anon_share_expiry_days"):
        pytest.fail("settings.anon_share_expiry_days is missing: the F-2 expiry is not on this branch")
    monkeypatch.setattr(settings, "anon_share_expiry_days", 1)
    owner = seed.user()
    act_as(owner)
    resp = _raw_post(
        client, "/api/upload/multi",
        [("files", "a.html", b"<p>1</p>", "text/html")],
    )
    assert resp.status_code == 200, resp.text
    slug = resp.json()["slug"]
    seed.adopt(slug)
    row = seed.db.table("shares").select("expires_at, user_id").eq("slug", slug).execute().data[0]
    assert row["user_id"] == owner.id
    assert row["expires_at"] is None


def test_batch_anon_expiry_follows_the_setting(client, seed, monkeypatch):
    """The batch route reads ANON_SHARE_EXPIRY_DAYS for uploads without an
    account, like the single and multi routes — not the fixed 30-day default."""
    if not hasattr(settings, "anon_share_expiry_days"):
        pytest.fail("settings.anon_share_expiry_days is missing: the F-2 expiry is not on this branch")
    monkeypatch.setattr(settings, "anon_share_expiry_days", 1)
    act_as(None)
    resp = _raw_post(
        client, "/api/upload/batch",
        [("files", "a.html", b"<p>1</p>", "text/html")],
    )
    assert resp.status_code == 200, resp.text
    batch = resp.json()
    seed.groups.append(batch["group_slug"])
    slug = batch["files"][0]["slug"]
    seed.adopt(slug)

    row = seed.db.table("shares").select("expires_at, user_id").eq("slug", slug).execute().data[0]
    assert row["user_id"] is None
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(days=1) - timedelta(minutes=5) <= delta <= timedelta(days=1) + timedelta(minutes=5)


def test_single_anon_upload_clamps_an_explicit_expiry_at_the_setting(client, seed, monkeypatch):
    """ANON_SHARE_EXPIRY_DAYS is a ceiling for uploads without an account on
    the single route: an explicit expires_in can ask for less, never for more."""
    if not hasattr(settings, "anon_share_expiry_days"):
        pytest.fail("settings.anon_share_expiry_days is missing: the F-2 expiry is not on this branch")
    monkeypatch.setattr(settings, "anon_share_expiry_days", 1)
    act_as(None)
    resp = client.post(
        "/api/upload",
        files=[("file", ("p.html", b"<p>hi</p>", "text/html"))],
        data={"expires_in": "30d"},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])

    row = seed.db.table("shares").select("expires_at").eq("slug", resp.json()["slug"]).execute().data[0]
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(days=1) - timedelta(minutes=5) <= delta <= timedelta(days=1) + timedelta(minutes=5)


def test_single_anon_upload_keeps_a_shorter_explicit_expiry(client, seed, monkeypatch):
    """A shorter ask stays: the ceiling never lengthens a share."""
    if not hasattr(settings, "anon_share_expiry_days"):
        pytest.fail("settings.anon_share_expiry_days is missing: the F-2 expiry is not on this branch")
    monkeypatch.setattr(settings, "anon_share_expiry_days", 30)
    act_as(None)
    resp = client.post(
        "/api/upload",
        files=[("file", ("p.html", b"<p>hi</p>", "text/html"))],
        data={"expires_in": "24h"},
        headers=unique_ip(),
    )
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])

    row = seed.db.table("shares").select("expires_at").eq("slug", resp.json()["slug"]).execute().data[0]
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    delta = expires - datetime.now(timezone.utc)
    assert timedelta(hours=24) - timedelta(minutes=5) <= delta <= timedelta(hours=24) + timedelta(minutes=5)


# ---------------------------------------------------------------------------
# An expired anonymous share is no longer readable: 404 on every public read
# ---------------------------------------------------------------------------

def test_expired_anon_share_content_answers_404(client, seed):
    seeded = _seed_expired_anon_share(seed)
    act_as(None)
    resp = client.get(f"/api/shares/{seeded['row']['slug']}/content", headers=unique_ip())
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Share not found"
    # The read also removed the row through the app's own delete.
    gone = seed.db.table("shares").select("id").eq("slug", seeded["row"]["slug"]).execute()
    assert gone.data == []


def test_expired_anon_share_meta_status_and_files_answer_404(client, seed):
    seeded = _seed_expired_anon_share(seed)
    act_as(None)
    slug = seeded["row"]["slug"]
    meta = client.get(f"/api/shares/{slug}", headers=unique_ip())
    assert meta.status_code == 404, meta.text
    status = client.get(f"/api/shares/{slug}/download-status", headers=unique_ip())
    assert status.status_code == 404, status.text
    files = client.get(f"/api/shares/{slug}/files", headers=unique_ip())
    assert files.status_code == 404, files.text


def test_expired_owned_share_keeps_the_410(client, seed):
    """The owned-share contract is unchanged: an expired share with an owner
    still answers the 410 the page knows."""
    seeded = _seed_expired_anon_share(seed)
    owner = seed.user()
    seed.db.table("shares").update({"user_id": owner.id}).eq("id", seeded["row"]["id"]).execute()
    act_as(None)
    resp = client.get(f"/api/shares/{seeded['row']['slug']}/content", headers=unique_ip())
    assert resp.status_code == 410, resp.text
    assert resp.json()["detail"] == "Share has expired"


# ---------------------------------------------------------------------------
# Expiry is checked first: burned or consumed changes nothing once expired
# ---------------------------------------------------------------------------

def test_an_expired_burned_anon_share_answers_404_on_content(client, seed):
    """A share burned and then expired is, for a visitor, the same missing
    share — not the burned tombstone."""
    seeded = _seed_expired_anon_share(seed)
    seed.db.table("shares").update({"burned": True}).eq("id", seeded["row"]["id"]).execute()
    act_as(None)
    resp = client.get(f"/api/shares/{seeded['row']['slug']}/content", headers=unique_ip())
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Share not found"


def test_an_expired_consumed_anon_share_answers_404_on_content(client, seed):
    """A used-up one-time link that then expired answers the missing-share 404."""
    seeded = _seed_expired_anon_share(seed)
    seed.db.table("shares").update({
        "one_time_download": True, "download_count": 1,
    }).eq("id", seeded["row"]["id"]).execute()
    act_as(None)
    resp = client.get(f"/api/shares/{seeded['row']['slug']}/content", headers=unique_ip())
    assert resp.status_code == 404, resp.text


def test_an_expired_burned_anon_share_answers_404_on_download_status(client, seed):
    seeded = _seed_expired_anon_share(seed)
    seed.db.table("shares").update({"burned": True}).eq("id", seeded["row"]["id"]).execute()
    act_as(None)
    resp = client.get(f"/api/shares/{seeded['row']['slug']}/download-status", headers=unique_ip())
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Share not found"


# ---------------------------------------------------------------------------
# The cleanup loop removes the row, the children and every object
# ---------------------------------------------------------------------------

async def test_cleanup_removes_expired_anon_share_children_and_objects(seed):
    seeded = _seed_expired_anon_share(seed)
    row = seeded["row"]

    from app.services.cleanup import cleanup_expired_shares
    deleted = await cleanup_expired_shares()
    assert deleted >= 1

    gone = seed.db.table("shares").select("id").eq("slug", row["slug"]).execute()
    assert gone.data == []
    children = seed.db.table("share_files").select("id").eq("share_id", row["id"]).execute()
    assert children.data == []

    storage = get_admin_client().storage.from_("html-files")
    for path in (row["storage_path"], seeded["path2"]):
        with pytest.raises(Exception):
            storage.download(path)
