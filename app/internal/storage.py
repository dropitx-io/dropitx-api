"""Per-account storage accounting and enforcement (Stage 1 PR 3).

`account_storage_used` (infra/init/09_plans_storage.sql) counts every byte an
account stores exactly once; the account's plan (account_plans, Free when no
row) gives the limit. `ensure_storage_capacity` is the one gate every storing
path calls BEFORE anything is written: at the limit exactly is allowed, one
byte over is a 413 `storage_limit`. Anonymous uploads (`user_id` None) are
not checked.

Nothing here changes a plan. A plan moves between Free and Pro through
PayPal's webhooks only (`apply_paypal_event`, infra/init/11_paypal_billing.sql),
and a downgrade leaves every stored byte where it is: the account stays over
the limit and reads everything, and each write that adds bytes is refused here.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# Decimal bytes, as the FAQ's "1 GB". Mirrors the seeded rows of `plans`
# (infra/init/09_plans_storage.sql); the table remains the source of truth.
FREE_PLAN_BYTES = 1_000_000_000
PRO_PLAN_BYTES = 5_000_000_000


def _human_gb(n: int) -> str:
    return f"{n / 1_000_000_000:.1f} GB"


class StorageLimitExceeded(HTTPException):
    """413 `storage_limit` carrying the account's numbers. The file-request
    upload answers a sanitized variant instead: a stranger must not learn the
    owner's usage."""

    def __init__(self, used_bytes: int, limit_bytes: int):
        super().__init__(
            status_code=413,
            detail={
                "code": "storage_limit",
                "message": (
                    f"Storage limit reached ({_human_gb(used_bytes)} of "
                    f"{_human_gb(limit_bytes)} used)"
                ),
                "used_bytes": used_bytes,
                "limit_bytes": limit_bytes,
            },
        )


def sanitized_storage_limit(message: str | None = None) -> dict:
    """The detail body for a limit refusal whose numbers belong to another
    account: the caller must not learn the account that stores the bytes."""
    return {
        "code": "storage_limit",
        "message": message or "This request cannot accept more files right now",
    }


async def read_account_usage(client, user_id: str, *, locked: bool = False) -> dict:
    """The account's plan, limit and usage — the body of GET /api/account and
    the numbers `ensure_storage_capacity` enforces against. A failing read is
    an error, never an empty answer: enforcement fails closed.

    `locked=True` reads the usage under the account's vault lock (the one a
    vault push holds), so the read waits for a push in flight and then sees its
    committed bytes. GET /api/account reads unlocked: it never waits."""
    try:
        if locked:
            used = await asyncio.to_thread(
                lambda: client.rpc(
                    "account_storage_used_locked", {"p_user_id": user_id}
                ).execute()
            )
        else:
            used = await asyncio.to_thread(
                lambda: client.rpc("account_storage_used", {"p_user_id": user_id}).execute()
            )

        assigned = await asyncio.to_thread(
            lambda: client.table("account_plans")
            .select("plan_id")
            .eq("user_id", user_id)
            .execute()
        )
        # No row means Free.
        plan_id = (assigned.data or [{}])[0].get("plan_id") or "free"

        plan = await asyncio.to_thread(
            lambda: client.table("plans")
            .select("id, name, storage_limit_bytes")
            .eq("id", plan_id)
            .execute()
        )
    except Exception as exc:
        logger.error("Storage usage read failed for user_id=%s: %s", user_id, exc)
        raise HTTPException(
            status_code=500, detail="Failed to check storage capacity",
        ) from exc

    if not plan.data:
        # The seeded row is missing (never on a database built from infra/init):
        # fall back to the plan's documented limit rather than failing reads.
        logger.warning("plan row %s missing; using the documented limit", plan_id)
        return {
            "plan": plan_id,
            "plan_name": plan_id.capitalize(),
            "storage_limit_bytes": PRO_PLAN_BYTES if plan_id == "pro" else FREE_PLAN_BYTES,
            "storage_used_bytes": int(used.data or 0),
        }

    row = plan.data[0]
    return {
        "plan": row["id"],
        "plan_name": row["name"],
        "storage_limit_bytes": int(row["storage_limit_bytes"]),
        "storage_used_bytes": int(used.data or 0),
    }


async def ensure_storage_capacity(
    client,
    user_id: str | None,
    incoming_bytes: int,
    *,
    replaced_bytes: int = 0,
) -> dict:
    """Refuse a write that would take the account over its plan's limit.

    `incoming_bytes` is what this request stores; `replaced_bytes` is what it
    frees again (an object it overwrites or retires). `user_id` None means an
    anonymous upload: no check, `{}`. At the limit exactly is allowed.

    The usage is read under the account's vault lock (`account_storage_used_locked`),
    so a share, image or file-request upload and a vault push of the same account
    do not read the usage while the other is mid-flight. The lock lasts for that
    read only: the caller's own write follows it, so two storing requests can
    still pass the check together and overshoot by at most their own sizes.
    """
    if user_id is None:
        return {}

    usage = await read_account_usage(client, user_id, locked=True)
    used = usage["storage_used_bytes"]
    limit = usage["storage_limit_bytes"]
    if used - replaced_bytes + incoming_bytes > limit:
        raise StorageLimitExceeded(used, limit)
    return usage
