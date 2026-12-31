"""Rate limiting via Supabase Postgres RPC 'check_rate_limit'."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import HTTPException

from core.supabase import get_admin_client

logger = logging.getLogger(__name__)


def _hashed_key(key: str) -> str:
    """A log-safe form of a rate-limit key: the keys carry the visitor's
    address in the clear (``upload:<ip>``), and a log line never does."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def bucket_address(ip: str) -> str:
    """The address a rate-limit bucket is cut for.

    A visitor on an IPv6 network picks any address of its /64 at will, so
    one /64 prefix counts as one address (the PR #66 review, Low-4 — the
    same rule the anonymous quota applies, whose helper this used to be).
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


@dataclass
class RateLimitResult:
    """Result of a rate limit check."""
    success: bool
    limit: int
    remaining: int
    reset: int  # Unix timestamp

    @property
    def retry_after(self) -> int:
        """Whole seconds until the window resets: RFC 9110 delay-seconds, at least 1."""
        return max(math.ceil(self.reset - time.time()), 1)


def rate_limit_exceeded(rate: RateLimitResult, detail: str = "Rate limit exceeded") -> HTTPException:
    """The 429 for a refused rate-limit check, telling the client how long to wait."""
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(rate.retry_after)},
    )


def _parse_reset(value) -> int:
    """Convert reset_at from RPC to unix epoch. Handles int or ISO string."""
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


def _check_rpc(
    key: str,
    max_attempts: int,
    window_secs: int,
    *,
    fail_open: bool,
) -> RateLimitResult:
    """Call Supabase RPC check_rate_limit and return structured result.

    fail_open=True  -> return success=True on DB error.
    fail_open=False -> return success=False on DB error.
    """
    default = RateLimitResult(
        success=fail_open,
        limit=max_attempts,
        remaining=max_attempts,
        reset=0,
    )
    try:
        client = get_admin_client()
        resp = client.rpc(
            "check_rate_limit",
            {
                "p_key": key,
                "p_max_attempts": max_attempts,
                "p_window_secs": window_secs,
            },
        ).execute()

        rows = resp.data or []
        if not rows:
            return default

        row = rows[0]
        return RateLimitResult(
            success=bool(row.get("success", fail_open)),
            limit=max_attempts,
            remaining=int(row.get("remaining", max_attempts)),
            reset=_parse_reset(row.get("reset_at", 0)),
        )

    except Exception:
        logger.warning("Rate limit RPC failed for key=%s", _hashed_key(key), exc_info=True)
        return default


def check_upload_rate_limit(ip: str) -> RateLimitResult:
    """10 uploads per minute per IP. Fail-open."""
    return _check_rpc(f"upload:{ip}", max_attempts=10, window_secs=60, fail_open=True)


def check_password_rate_limit(ip: str, slug: str) -> RateLimitResult:
    """5 attempts per 10 minutes per IP+slug. Fail-closed."""
    return _check_rpc(f"pwd:{ip}:{slug}", max_attempts=5, window_secs=600, fail_open=False)


def check_share_key_rate_limit(ip: str) -> RateLimitResult:
    """30 share-key lookups per minute per address. Fail-open. IPv6 folds to
    its /64 (the anon-quota rule, PR #66 review Low-4): a visitor can pick
    any address of its /64, so one prefix is one address."""
    return _check_rpc(f"sharekey:{bucket_address(ip)}", max_attempts=30, window_secs=60, fail_open=True)


def check_grant_rate_limit(ip: str) -> RateLimitResult:
    """30 share-grant writes per minute per address, IPv6 folded to /64.
    Fail-closed: a share is not written when the calls cannot be counted."""
    return _check_rpc(f"grant:{bucket_address(ip)}", max_attempts=30, window_secs=60, fail_open=False)


def check_grant_user_rate_limit(user_id: str) -> RateLimitResult:
    """The same 30 a minute per account, whatever the address. Fail-closed."""
    return _check_rpc(f"grant-user:{user_id}", max_attempts=30, window_secs=60, fail_open=False)


def check_oembed_rate_limit(ip: str) -> RateLimitResult:
    """60 oEmbed requests per minute per IP. Fail-open."""
    return _check_rpc(f"oembed:{ip}", max_attempts=60, window_secs=60, fail_open=True)


def check_bulk_download_rate_limit(ip: str) -> RateLimitResult:
    """10 bulk-download requests per minute per IP. Fail-open."""
    return _check_rpc(f"bulkdl:{ip}", max_attempts=10, window_secs=60, fail_open=True)


def check_public_read_rate_limit(ip: str) -> RateLimitResult:
    """60 public share reads (content/download/preview) per minute per IP. Fail-open."""
    return _check_rpc(f"read:{ip}", max_attempts=60, window_secs=60, fail_open=True)


def check_media_read_rate_limit(ip: str) -> RateLimitResult:
    """600 inline file requests per minute per IP, apart from the public-read bucket. Fail-open.

    Generous because a video player asks for one file in many ranges.
    """
    return _check_rpc(f"media:{ip}", max_attempts=600, window_secs=60, fail_open=True)


def check_domain_resolve_rate_limit(ip: str) -> RateLimitResult:
    """60 domain-resolve lookups per minute per IP. Fail-open."""
    return _check_rpc(f"domresolve:{ip}", max_attempts=60, window_secs=60, fail_open=True)


def check_analytics_rate_limit(ip: str) -> RateLimitResult:
    """60 view-tracking pings per minute per IP, apart from the public-read bucket. Fail-open."""
    return _check_rpc(f"analytics:{ip}", max_attempts=60, window_secs=60, fail_open=True)


def check_share_meta_rate_limit(ip: str) -> RateLimitResult:
    """300 share-metadata lookups per minute per IP, apart from the public-read bucket. Fail-open.

    Generous because a server-rendered share page and its unfurlers look metadata up repeatedly.
    """
    return _check_rpc(f"share_meta:{ip}", max_attempts=300, window_secs=60, fail_open=True)


# Vault writes (create / rename / delete a vault, push / delete an item) per user.
VAULT_WRITES_PER_MINUTE = 120


def check_vault_write_rate_limit(user_id: str) -> RateLimitResult:
    """120 vault writes per minute per user (the bucket is the account, not the IP:
    one account on many addresses is still one account). Fail-open."""
    return _check_rpc(
        f"vaultw:{user_id}",
        max_attempts=VAULT_WRITES_PER_MINUTE,
        window_secs=60,
        fail_open=True,
    )


# Subscription checkouts (POST /api/billing/subscriptions) per user.
BILLING_CREATES_PER_MINUTE = 5

# PayPal webhook posts (POST /api/webhooks/paypal) per IP.
WEBHOOK_POSTS_PER_MINUTE = 120


def check_webhook_rate_limit(ip: str) -> RateLimitResult:
    """120 webhook posts a minute per IP. Each one costs a verify call at
    PayPal, and the route is anonymous. Fail-open: when PayPal sends an event
    again it must get through."""
    return _check_rpc(
        f"webhook:{ip}",
        max_attempts=WEBHOOK_POSTS_PER_MINUTE,
        window_secs=60,
        fail_open=True,
    )


def check_webhook_rate_limit_all(per_minute: int) -> RateLimitResult:
    """The webhook posts of a minute from all addresses together. The address of
    a post can be picked by the caller when the origin answers without the
    proxy, so the limit per address is no ceiling, and each post costs a verify
    call at PayPal. Fail-open, like the limit per address."""
    return _check_rpc(
        "webhook:all",
        max_attempts=per_minute,
        window_secs=60,
        fail_open=True,
    )


def check_billing_create_rate_limit(user_id: str) -> RateLimitResult:
    """5 subscription checkouts per minute per user (the bucket is the account:
    each checkout starts a subscription at PayPal). Fail-open: the checkout
    needs the database right after, so an outage refuses it there anyway."""
    return _check_rpc(
        f"billing-create:{user_id}",
        max_attempts=BILLING_CREATES_PER_MINUTE,
        window_secs=60,
        fail_open=True,
    )
