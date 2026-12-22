"""The daily upload quota of uploads without an account (F-2).

One address may upload ``anon_daily_quota_bytes`` per UTC calendar day
without an account. The count lives in the database table
``anon_upload_quota``, claimed atomically through the ``anon_quota_try_add``
RPC, so it survives a restart and counts across pods. The address itself is
never stored — only an HMAC-SHA256 of it under ``ANON_QUOTA_IP_HMAC_KEY`` —
and the cleanup loop prunes rows older than two days, so a key rotation
loses at most two days of counts and no address is kept long.

Which address: the same one every per-address limit here uses —
``get_client_ip`` trusts ``CF-Connecting-IP`` (set by Cloudflare's edge) and
falls back to the connection's peer. Behind Cloudflare that is the visitor's
real address. A request that bypasses Cloudflare and reaches the origin
directly can forge the header; the existing limits accept the same trade.
One /64 IPv6 prefix counts as one address (a visitor picks any address of
its prefix), so the HMAC is taken over the prefix; IPv4 stays per address.

Fail-open, like every limit here: with the quota switched off, without the
HMAC key, on a database error, or when the request's address could not be
resolved, the upload is allowed and the reason is logged once.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from core.config import settings
from core.rate_limit import RateLimitResult, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

# A missing key is reported once, not once per upload.
_key_warning_logged = False


def anon_quota_active() -> bool:
    """True when the quota can count: switched on, with a key to HMAC under."""
    global _key_warning_logged
    if not settings.anon_daily_quota_enabled:
        return False
    if not settings.anon_quota_ip_hmac_key:
        if not _key_warning_logged:
            logger.error(
                "ANON_DAILY_QUOTA_ENABLED is on but ANON_QUOTA_IP_HMAC_KEY is empty: "
                "the daily anonymous upload quota stays off"
            )
            _key_warning_logged = True
        return False
    return True


def _bucket_address(ip: str) -> str:
    """The address a quota bucket is cut for.

    A visitor on an IPv6 network picks any address of its /64 at will, so
    one /64 prefix counts as one address: the HMAC is taken over the prefix.
    An IPv4-mapped address (::ffff:a.b.c.d) counts as the IPv4 address it
    carries, and plain IPv4 stays counted per address.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        mapped = addr.ipv4_mapped
        if mapped is not None:
            return str(mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address)
    return ip


def _address_hmac(ip: str) -> str:
    """The stored form of an address: never the address itself."""
    return hmac.new(
        settings.anon_quota_ip_hmac_key.encode("utf-8"),
        _bucket_address(ip).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def claim_anon_quota(ip: str, total_bytes: int) -> bool:
    """Atomically claim ``total_bytes`` of today's ceiling for ``ip``.

    False means refused and nothing counted: the caller must store nothing
    and answer 429. The claim is one RPC against the database, so two pods
    count the same address together.
    """
    if not anon_quota_active():
        return True
    if not ip or ip == "0.0.0.0":
        # The address could not be resolved: counting would put every such
        # visitor into one bucket, which is exactly what the quota must not
        # do to a stranger's traffic.
        logger.warning("Anonymous quota skipped: the request's address is unknown")
        return True
    try:
        client = get_admin_client()
        resp = client.rpc(
            "anon_quota_try_add",
            {
                "p_ip_hmac": _address_hmac(ip),
                "p_day": _today(),
                "p_bytes": int(total_bytes),
                "p_max_bytes": int(settings.anon_daily_quota_bytes),
            },
        ).execute()
        data = resp.data
        if isinstance(data, list):
            return bool(data) and bool(data[0])
        return bool(data)
    except Exception:
        logger.warning("Anonymous quota RPC failed for an upload; failing open", exc_info=True)
        return True


def refund_anon_quota(ip: str, total_bytes: int | None) -> None:
    """Give claimed bytes back (best effort) after a failed upload.

    A refund is the claim RPC with a negative total: the GREATEST guards in
    the function keep the day's total from going below zero.
    """
    if not (anon_quota_active() and ip and ip != "0.0.0.0" and total_bytes):
        return
    try:
        client = get_admin_client()
        client.rpc(
            "anon_quota_try_add",
            {
                "p_ip_hmac": _address_hmac(ip),
                "p_day": _today(),
                "p_bytes": -int(total_bytes),
                "p_max_bytes": 9223372036854775807,
            },
        ).execute()
    except Exception:
        logger.warning("Anonymous quota refund failed", exc_info=True)


def anon_quota_exceeded(ip: str) -> HTTPException:
    """The 429 for a refused claim: a plain message and a Retry-After until UTC midnight."""
    now = datetime.now(timezone.utc)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    rate = RateLimitResult(
        success=False,
        limit=int(settings.anon_daily_quota_bytes),
        remaining=0,
        reset=int(midnight.timestamp()),
    )
    return rate_limit_exceeded(
        rate,
        "Daily anonymous upload limit reached. "
        "Try again tomorrow, or sign in to upload with your account.",
    )


async def prune_old_anon_quota_rows() -> None:
    """Drop the count rows older than two days (called by the cleanup loop)."""
    before = (datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()
    try:
        client = get_admin_client()
        client.rpc("anon_quota_prune", {"p_before": before}).execute()
    except Exception:
        logger.warning("Anonymous quota prune failed", exc_info=True)
