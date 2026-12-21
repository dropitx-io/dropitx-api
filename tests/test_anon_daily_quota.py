"""Regression tests: 1 GB a day per address for uploads without an account (F-2).

The count lives in the database (``anon_upload_quota``), claimed atomically
through the ``anon_quota_try_add`` RPC, so it survives a restart and counts
across pods. The address itself is never stored — only an HMAC-SHA256 of it
under ``ANON_QUOTA_IP_HMAC_KEY`` — and rows older than two days are pruned.
An upload without an account is refused with 429 and a Retry-After once its
address's total would pass the ceiling, and nothing is stored for it.
Authenticated uploads are never counted.

Red on main: the settings and the ``core.anon_quota`` module did not exist,
so every upload was allowed and no count row appeared.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_mod
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.config import settings
from tests.conftest import act_as, unique_ip

BOUNDARY = "qtaBoundary"


def _require_settings(monkeypatch, *, enabled=True, key="test-key", daily_bytes=16):
    for name in ("anon_daily_quota_enabled", "anon_daily_quota_bytes", "anon_quota_ip_hmac_key"):
        if not hasattr(settings, name):
            pytest.fail(f"settings.{name} is missing: the F-2 quota is not on this branch")
    monkeypatch.setattr(settings, "anon_daily_quota_enabled", enabled)
    monkeypatch.setattr(settings, "anon_daily_quota_bytes", daily_bytes)
    monkeypatch.setattr(settings, "anon_quota_ip_hmac_key", key)


def _raw_post(client, url, *, name="p.html", body=b"<p>x</p>", ip=None, field="file"):
    chunks = [
        b"--" + BOUNDARY.encode() + b"\r\n"
        b'Content-Disposition: form-data; name="' + field.encode() + b'"; filename="'
        + name.encode("utf-8") + b'"\r\n'
        + b"Content-Type: text/html\r\n\r\n" + body + b"\r\n",
        b"--" + BOUNDARY.encode() + b"--\r\n",
    ]
    return client.post(
        url,
        content=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **(ip or unique_ip())},
    )


def _quota_rows(seed):
    return seed.db.table("anon_upload_quota").select("ip_hmac, day, bytes").execute().data or []


def _hmac_for(address: str, key: str = "test-key") -> str:
    return hmac_mod.new(key.encode("utf-8"), address.encode("utf-8"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------

def test_anon_uploads_over_the_daily_ceiling_are_refused_with_429(client, seed, monkeypatch):
    _require_settings(monkeypatch, daily_bytes=16)
    ip = unique_ip()  # one address for the whole test
    act_as(None)

    first = _raw_post(client, "/api/upload", body=b"<p>1</p>", ip=ip)  # 9 bytes
    assert first.status_code == 200, first.text
    seed.adopt(first.json()["slug"])

    second = _raw_post(client, "/api/upload", body=b"<p>22</p>", ip=ip)  # 9 + 10 > 16
    assert second.status_code == 429, second.text
    assert "Retry-After" in second.headers
    assert "Daily anonymous upload limit reached" in second.json()["detail"]

    # The refused upload stores nothing: the share count is unchanged.
    before = len(seed.db.table("shares").select("slug").execute().data or [])
    third = _raw_post(client, "/api/upload", body=b"<p>333</p>", ip=ip)
    assert third.status_code == 429, third.text
    after = len(seed.db.table("shares").select("slug").execute().data or [])
    assert after == before


def test_multi_upload_claims_its_whole_request_once(client, seed, monkeypatch):
    _require_settings(monkeypatch, daily_bytes=20)
    ip = unique_ip()
    act_as(None)

    whole = _raw_post(
        client, "/api/upload/multi", field="files",
        name="a.html", body=b"<p>1</p>", ip=ip,
    )
    # a one-member multi request: 9 bytes, within the ceiling
    assert whole.status_code == 200, whole.text
    seed.adopt(whole.json()["slug"])

    second = _raw_post(client, "/api/upload/multi", field="files", ip=ip)  # 9 + 9 > 20? no: 18
    assert second.status_code == 200, second.text
    seed.adopt(second.json()["slug"])

    third = _raw_post(client, "/api/upload/multi", field="files", ip=ip)  # 18 + 9 > 20
    assert third.status_code == 429, third.text


# ---------------------------------------------------------------------------
# The count: in the database, keyed by HMAC, never the address
# ---------------------------------------------------------------------------

def test_the_count_is_kept_in_the_database_never_the_address(client, seed, monkeypatch):
    _require_settings(monkeypatch, daily_bytes=100000)
    ip = unique_ip()
    address = ip["cf-connecting-ip"]
    act_as(None)

    resp = _raw_post(client, "/api/upload", ip=ip)
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])

    today = datetime.now(timezone.utc).date().isoformat()
    this_hmac = _hmac_for(address)
    rows = [
        r for r in _quota_rows(seed)
        if r["ip_hmac"] == this_hmac and str(r["day"]) == today
    ]
    assert rows, "the upload left no count row for today"
    for row in rows:
        assert address not in (row["ip_hmac"] or ""), "the address itself was stored"
        assert len(row["ip_hmac"]) == 64, "the stored key is not a sha256 hex digest"
    assert sum(row["bytes"] for row in rows) == len(b"<p>x</p>")
    # ...and the raw address appears nowhere in the table's keys.
    for row in _quota_rows(seed):
        assert address not in (row["ip_hmac"] or "")


def test_an_authenticated_upload_is_not_counted(client, seed, monkeypatch):
    _require_settings(monkeypatch, daily_bytes=5)
    owner = seed.user()
    act_as(owner)
    ip = unique_ip()

    before = len(_quota_rows(seed))
    for _ in range(2):  # far past the 5-byte ceiling
        resp = _raw_post(client, "/api/upload", ip=ip)
        assert resp.status_code == 200, resp.text
        seed.adopt(resp.json()["slug"])
    assert len(_quota_rows(seed)) == before


def test_the_quota_switches_off(client, seed, monkeypatch):
    _require_settings(monkeypatch, enabled=False, key="", daily_bytes=1)
    ip = unique_ip()
    act_as(None)
    for _ in range(3):  # past a 1-byte ceiling: all allowed while off
        resp = _raw_post(client, "/api/upload", ip=ip)
        assert resp.status_code == 200, resp.text
        seed.adopt(resp.json()["slug"])


# ---------------------------------------------------------------------------
# The RPC contract: boundary, refusal counts nothing, refund
# ---------------------------------------------------------------------------

async def test_the_rpc_refunds_and_refusals_count_nothing(seed, monkeypatch):
    from core.anon_quota import claim_anon_quota, refund_anon_quota

    _require_settings(monkeypatch, daily_bytes=100)
    ip = "10.199.199.199"
    expected_hmac = hmac_mod.new(
        b"test-key", ip.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    try:
        assert claim_anon_quota(ip, 90) is True
        assert claim_anon_quota(ip, 90) is False  # 180 > 100: refused, nothing counted
        assert claim_anon_quota(ip, 10) is True  # exactly 100: allowed

        refund_anon_quota(ip, 10)

        today = datetime.now(timezone.utc).date().isoformat()
        rows = [
            r for r in _quota_rows(seed)
            if r["ip_hmac"] == expected_hmac and str(r["day"]) == today
        ]
        assert rows and rows[0]["bytes"] == 90
    finally:
        seed.db.table("anon_upload_quota").delete().eq("ip_hmac", expected_hmac).execute()


# ---------------------------------------------------------------------------
# The prune: rows older than two days go, yesterday's stay
# ---------------------------------------------------------------------------

async def test_prune_removes_days_older_than_two(seed):
    from core.anon_quota import prune_old_anon_quota_rows

    today = datetime.now(timezone.utc).date()
    old_hmac = "a" * 64
    young_hmac = "b" * 64
    seed.db.table("anon_upload_quota").insert({
        "ip_hmac": old_hmac, "day": (today - timedelta(days=3)).isoformat(), "bytes": 5,
    }).execute()
    seed.db.table("anon_upload_quota").insert({
        "ip_hmac": young_hmac, "day": (today - timedelta(days=1)).isoformat(), "bytes": 7,
    }).execute()
    try:
        await prune_old_anon_quota_rows()
        hmacs = {r["ip_hmac"] for r in _quota_rows(seed)}
        assert old_hmac not in hmacs
        assert young_hmac in hmacs
    finally:
        seed.db.table("anon_upload_quota").delete().eq("ip_hmac", old_hmac).execute()
        seed.db.table("anon_upload_quota").delete().eq("ip_hmac", young_hmac).execute()


# ---------------------------------------------------------------------------
# Fail-open, and the refund after a failed storage write
# ---------------------------------------------------------------------------

def test_a_missing_hmac_key_fails_open_and_counts_nothing(client, seed, monkeypatch):
    """ANON_DAILY_QUOTA_ENABLED on but ANON_QUOTA_IP_HMAC_KEY empty: the
    quota stays off — the upload is allowed and no count row is written."""
    _require_settings(monkeypatch, enabled=True, key="", daily_bytes=1)
    act_as(None)
    before = len(_quota_rows(seed))
    resp = _raw_post(client, "/api/upload", ip=unique_ip())
    assert resp.status_code == 200, resp.text
    seed.adopt(resp.json()["slug"])
    assert len(_quota_rows(seed)) == before


def test_a_database_error_fails_open(monkeypatch):
    """A failing quota RPC must never refuse an upload: the claim (and the
    refund) swallow the error and the upload proceeds."""
    _require_settings(monkeypatch, daily_bytes=1)
    from core import anon_quota

    def broken_client():
        raise RuntimeError("database down")

    monkeypatch.setattr(anon_quota, "get_admin_client", broken_client)
    assert anon_quota.claim_anon_quota("10.130.0.1", 100) is True
    anon_quota.refund_anon_quota("10.130.0.1", 100)  # must not raise


def test_a_failed_storage_write_refunds_the_claimed_bytes(client, seed, monkeypatch):
    """The bytes are claimed, the storage write fails, the claim is given
    back: the address-day total is what it was before the upload."""
    from core.db import StorageBucket

    _require_settings(monkeypatch, daily_bytes=16)
    act_as(None)
    ip = unique_ip()
    expected_hmac = _hmac_for(next(iter(ip.values())))

    def failing_upload(self, path, file, file_options=None):
        raise OSError("simulated storage failure")

    monkeypatch.setattr(StorageBucket, "upload", failing_upload)
    resp = _raw_post(client, "/api/upload", ip=ip)
    assert resp.status_code == 500, resp.text

    today = datetime.now(timezone.utc).date().isoformat()
    rows = [
        r for r in _quota_rows(seed)
        if r["ip_hmac"] == expected_hmac and str(r["day"]) == today
    ]
    assert rows and rows[0]["bytes"] == 0, "the refund did not land"
    seed.db.table("anon_upload_quota").delete().eq("ip_hmac", expected_hmac).execute()


# ---------------------------------------------------------------------------
# One /64 is one address (the IPv6 prefix low of the PR #63 review)
# ---------------------------------------------------------------------------

def test_two_ipv6_addresses_of_one_prefix_share_one_hmac(monkeypatch):
    _require_settings(monkeypatch, key="test-key")
    from core.anon_quota import _address_hmac

    # One /64 is one bucket: the HMAC is taken over the /64 prefix.
    assert _address_hmac("2001:db8:aaaa::1") == _address_hmac("2001:db8:aaaa:0:ffff::9")
    # Another /64 is another bucket.
    assert _address_hmac("2001:db8:aaaa::1") != _address_hmac("2001:db8:bbbb::1")
    # IPv4 stays counted per address, stored as the same HMAC of the literal
    # address as before the /64 grouping.
    assert _address_hmac("10.1.2.3") == _hmac_for("10.1.2.3")
    assert _address_hmac("10.1.2.3") != _address_hmac("10.1.2.4")
    # Something that is not an address at all keeps per-address hashing:
    # clustering strangers into one bucket is worse than under-counting.
    assert _address_hmac("not-an-address") == _hmac_for("not-an-address")


def test_two_addresses_of_one_ipv6_prefix_share_one_ceiling(client, seed, monkeypatch):
    _require_settings(monkeypatch, daily_bytes=16)
    act_as(None)
    # A /64 of the documentation prefix, fresh per run: the shared test
    # database keeps the count rows of earlier runs, and a fixed prefix
    # would meet its own leftovers.
    hex4 = uuid.uuid4().hex[:4]
    first_ip = f"2001:db8:{hex4}::1"
    # Same /64, spelled out long (an address with "::0:" does not parse and
    # would fall back to per-address hashing — pinned in the unit test).
    second_ip = f"2001:db8:{hex4}:0:ffff:ffff:ffff:ffff"

    first = _raw_post(client, "/api/upload", body=b"<p>1</p>", ip={"cf-connecting-ip": first_ip})
    assert first.status_code == 200, first.text
    seed.adopt(first.json()["slug"])

    # Another address of the same /64 must land in the same bucket.
    second = _raw_post(
        client, "/api/upload", body=b"<p>22</p>",
        ip={"cf-connecting-ip": second_ip},
    )
    assert second.status_code == 429, second.text
    assert "Daily anonymous upload limit reached" in second.json()["detail"]
