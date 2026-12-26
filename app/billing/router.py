"""The billing endpoints: the plans, the checkout, and PayPal's webhook.

All PayPal calls are server to server. The browser only goes to PayPal's
approve page and comes back to one of the two return URLs. The API never
sends PayPal the account's email or name.

Log rule: these handlers log ids, statuses, event types and the period, and
in one warning the PayPal host of the configured environment. Never a request
or response body, a header value, a payer email or name.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.billing.config import (
    CANCEL_PATH,
    CURRENCY,
    LIVE_STATUSES,
    PAYING_STATUSES,
    PRO_PLANS,
    RETURN_PATH,
    SUBSCRIPTION_STATUSES,
    WEBHOOK_EVENT_TYPES,
    approve_host,
    billing_configured,
    manage_url,
    plan_id_for,
)
from app.billing.paypal import PayPalError, paypal
from app.dependencies import User, get_client_ip, get_current_user
from app.internal.upload_body import own_body_limit
from core.config import settings
from core.rate_limit import check_billing_create_rate_limit, check_webhook_rate_limit, check_webhook_rate_limit_all, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Billing"])

MAX_WEBHOOK_BYTES = 256 * 1024
PLANS_CACHE_CONTROL = "public, max-age=300"
# What PayPal signs with, and what the postback check needs back (without the
# `paypal-` prefix, dashes as underscores).
_SIGNATURE_HEADERS = (
    "paypal-auth-algo",
    "paypal-cert-url",
    "paypal-transmission-id",
    "paypal-transmission-sig",
    "paypal-transmission-time",
)
PAYPAL_UNAVAILABLE = "PayPal could not be reached. Try again later."


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


# ---------------------------------------------------------------------------
# GET /api/billing/plans — public, cacheable
# ---------------------------------------------------------------------------

@router.get("/billing/plans")
async def get_plans():
    """What Pro costs, in the one place it is written (app/billing/config.py).

    `available` is false until the PayPal credentials and plan ids are
    configured: the web then shows no checkout."""
    return JSONResponse(
        content={
            "available": billing_configured(),
            "currency": CURRENCY,
            "plans": [
                {
                    "period": plan.period,
                    "price": plan.price,
                    "interval_unit": plan.interval_unit,
                    "interval_count": plan.interval_count,
                }
                for plan in PRO_PLANS.values()
            ],
        },
        headers={"Cache-Control": PLANS_CACHE_CONTROL},
    )


# ---------------------------------------------------------------------------
# POST /api/billing/subscriptions — the checkout (Firebase session only)
# ---------------------------------------------------------------------------

@router.post("/billing/subscriptions", status_code=201)
async def create_subscription(request: Request, user: User = Depends(get_current_user)):
    """Start a Pro subscription: PayPal answers an approve link, the browser
    goes there, and PayPal's webhook says when the subscription is active.

    A subscription of this account that still waits for approval, for the
    same period, is answered again with its approve link: nothing is retired
    and nothing is created."""
    if not billing_configured():
        raise _error(503, "billing_not_configured", "Billing is not available yet")
    rate = await asyncio.to_thread(check_billing_create_rate_limit, user.id)
    if not rate.success:
        raise rate_limit_exceeded(rate)
    period = await _read_period(request)
    client = get_admin_client()

    live = await asyncio.to_thread(
        lambda: client.table("paypal_subscriptions").select("id, status, period")
        .eq("user_id", user.id)
        .in_("status", sorted(LIVE_STATUSES))
        .execute()
    )
    statuses = {row["status"]: row["id"] for row in live.data or []}
    periods = {row["id"]: row["period"] for row in live.data or []}
    if PAYING_STATUSES & statuses.keys():
        raise _error(409, "already_subscribed", "This account already has a Pro subscription")
    pending_id = statuses.get("APPROVAL_PENDING")
    if pending_id is not None:
        if periods.get(pending_id) == period:
            # A checkout that was started and never finished, asked for again: answer with that subscription.
            again = await _pending_again(pending_id, period)
            if again is not None:
                return again
        await _retire_pending(client, pending_id)

    try:
        created = await paypal.create_subscription(plan_id_for(period), {
            "return_url": settings.frontend_url.rstrip("/") + RETURN_PATH,
            "cancel_url": settings.frontend_url.rstrip("/") + CANCEL_PATH,
            "user_action": "SUBSCRIBE_NOW",
            "shipping_preference": "NO_SHIPPING",
        })
    except PayPalError:
        raise _error(502, "paypal_unavailable", PAYPAL_UNAVAILABLE) from None
    subscription_id = created.get("id")
    if not isinstance(subscription_id, str) or not subscription_id:
        logger.warning("PayPal created a subscription without an id for user %s", user.id)
        raise _error(502, "paypal_unavailable", PAYPAL_UNAVAILABLE)

    try:
        await asyncio.to_thread(
            lambda: client.table("paypal_subscriptions").insert({
                "id": subscription_id,
                "user_id": user.id,
                "period": period,
                "paypal_plan_id": plan_id_for(period),
                "status": "APPROVAL_PENDING",
            }).execute()
        )
    except asyncpg.UniqueViolationError:
        # Another live subscription landed first (a webhook or a racing checkout).
        raise _error(409, "already_subscribed", "This account already has a Pro subscription") from None

    answer = {"subscription_id": subscription_id, "period": period, "status": "APPROVAL_PENDING"}
    approve_url = _approve_url(created.get("links"), subscription_id)
    if approve_url:
        answer["approve_url"] = approve_url
    logger.info("Subscription %s created for user %s (%s)", subscription_id, user.id, period)
    return answer


async def _pending_again(subscription_id: str, period: str) -> dict | None:
    """The answer of a checkout that finds this account's own subscription still
    waiting for approval, for the same period: that subscription again, with the
    approve link PayPal still holds for it. Nothing is retired and nothing is
    created.

    PayPal already holds it as APPROVED or ACTIVE (the buyer approved, and
    the event has not landed): 409, the same answer as a paying row here. None
    when PayPal cannot be reached, answers an error, or gives no approve link
    on the host of the configured environment: the checkout then takes its
    usual path."""
    try:
        held = await paypal.get_subscription(subscription_id)
    except PayPalError:
        return None  # already logged with its status and debug id
    if isinstance(held, dict) and held.get("status") in PAYING_STATUSES:
        raise _error(409, "already_subscribed", "This account already has a Pro subscription")
    approve_url = _approve_url(held.get("links") if isinstance(held, dict) else None, subscription_id)
    if not approve_url:
        return None
    return {"subscription_id": subscription_id, "period": period, "status": "APPROVAL_PENDING", "approve_url": approve_url}


async def _read_period(request: Request) -> str:
    # Deep nesting raises RecursionError from request.json(); it is no body this route can read, like text that is not JSON.
    try:
        payload = await request.json()
    except (ValueError, RecursionError):
        payload = None
    period = payload.get("period") if isinstance(payload, dict) else None
    # A list or an object is not a period. Without the look at the type the lookup below raises TypeError, which is a 500.
    if not isinstance(period, str) or period not in PRO_PLANS:
        raise _error(400, "unknown_period", "period must be one of: " + ", ".join(PRO_PLANS))
    return period


async def _retire_pending(client, subscription_id: str) -> None:
    """Close a subscription still waiting for approval, so the account can
    start a new one.

    One conditional update claims the row: it changes the status only while it
    is still APPROVAL_PENDING. A webhook that changed it meanwhile (the buyer
    approved, so it is APPROVED or ACTIVE) keeps what it wrote, and this
    answers 409 without calling PayPal. After the claim, the cancel at PayPal
    is best effort: its failure is logged and the row stays closed.

    The claim also sets last_event_at to now: PayPal still sends the CREATED
    event of a subscription a few seconds after it was closed here, and that
    event, created before the claim, is stale. Without the time it would
    turn the closed row back to APPROVAL_PENDING."""
    claimed = await asyncio.to_thread(
        lambda: client.table("paypal_subscriptions").update({"status": "CANCELLED", "last_event_at": "now()"})
        .eq("id", subscription_id)
        .eq("status", "APPROVAL_PENDING")
        .execute()
    )
    if not claimed.data:
        raise _error(409, "already_subscribed", "This account already has a Pro subscription")
    try:
        await paypal.cancel_subscription(subscription_id)
    except PayPalError:
        pass  # already logged with its status and debug id; the row is closed anyway
    logger.info("Pending subscription %s cancelled", subscription_id)


def _approve_url(links, subscription_id: str) -> str | None:
    """PayPal's `approve` link, only on the host of the configured environment."""
    for link in links if isinstance(links, list) else []:
        if not (isinstance(link, dict) and link.get("rel") == "approve" and isinstance(link.get("href"), str)):
            continue
        parsed = urlparse(link["href"])
        if parsed.scheme == "https" and parsed.hostname == approve_host():
            return link["href"]
        logger.warning(
            "Approve link of subscription %s is not on https://%s; approve_url omitted",
            subscription_id, approve_host(),
        )
    return None


# ---------------------------------------------------------------------------
# POST /api/webhooks/paypal — PayPal tells us what happened
# ---------------------------------------------------------------------------

@router.post("/webhooks/paypal")
async def paypal_webhook(request: Request):
    """Receive one PayPal event. Nothing is stored or changed before PayPal's
    postback check answers SUCCESS. A 200 tells PayPal the event is handled;
    a 503 makes PayPal send it again (up to 25 times over 3 days)."""
    if not billing_configured() or not settings.paypal_webhook_id:
        raise _error(400, "webhook_not_configured", "PayPal webhook is not configured")
    # Before anything is read: every post costs one verify call at PayPal.
    rate = await asyncio.to_thread(check_webhook_rate_limit, get_client_ip(request))
    if not rate.success:
        raise rate_limit_exceeded(rate)
    # Then one ceiling for all addresses together, still before anything is read: the
    # address of a post can be picked by the caller. Over it the answer is a 503 with
    # Retry-After, so PayPal sends the event again.
    ceiling = await asyncio.to_thread(check_webhook_rate_limit_all, settings.paypal_webhook_posts_per_minute)
    if not ceiling.success:
        busy = _error(503, "webhook_busy", "PayPal events are arriving faster than they are handled. Send it again.")
        busy.headers = {"Retry-After": str(ceiling.retry_after)}
        raise busy

    own_body_limit(request)  # this route counts its own bytes
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
        raise _error(413, "body_too_large", "Webhook body is too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_WEBHOOK_BYTES:
            raise _error(413, "body_too_large", "Webhook body is too large")
    raw = bytes(body)

    # Deep nesting makes json.loads raise RecursionError, which is no ValueError: it is a body that is not a JSON object, like any other.
    try:
        event = json.loads(raw)
    except (ValueError, RecursionError):
        event = None
    if not isinstance(event, dict):
        raise _error(400, "invalid_json", "Body is not a JSON object")

    signature = {}
    for header in _SIGNATURE_HEADERS:
        value = request.headers.get(header)
        if not value:
            raise _error(400, "missing_signature_header", "PayPal signature headers are incomplete")
        signature[header.removeprefix("paypal-").replace("-", "_")] = value

    try:
        verified = await paypal.verify_webhook_signature(signature, settings.paypal_webhook_id, raw)
    except PayPalError:
        raise _error(503, "paypal_unavailable", "PayPal could not verify this event. Send it again.") from None
    if verified != "SUCCESS":
        # The event id comes from a body nobody verified: it is not logged.
        logger.warning("PayPal webhook rejected: verification_status=%s", verified)
        raise _error(400, "invalid_signature", "PayPal could not verify this event")

    return {"result": await _process_event(event)}


def _event_id_of(event: dict) -> str | None:
    event_id = event.get("id")
    return event_id if isinstance(event_id, str) else None


def _log_id(value: str | None) -> str | None:
    """At most the first 64 characters of an id for a log line."""
    if value is None:
        return None
    return value[:64]


def _is_id(value) -> bool:
    return isinstance(value, str) and value != ""


def _money(value) -> Decimal | None:
    """Money as PayPal writes it, a decimal string, as a Decimal: never a float. None when it cannot be read."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


async def _record_sale(event_id: str | None, resource: dict) -> None:
    """Put a sale on record before apply_paypal_event runs, whatever that
    answers (applied, stale or duplicate): a refund or a reversal names the
    sale by its id. The amount is money as PayPal writes it. A sale already on
    record stays as it is."""
    sale_id = resource.get("id")
    subscription_id = resource.get("billing_agreement_id")
    if not (_is_id(sale_id) and _is_id(subscription_id)):
        return  # the event is answered ignored below, with its own warning
    amount = resource.get("amount")
    total = amount.get("total") if isinstance(amount, dict) else None
    currency = amount.get("currency") if isinstance(amount, dict) else None
    paid = _money(total)
    if paid is None or not _is_id(currency):
        logger.warning("PayPal sale %s has no usable amount or currency; it is not on record", sale_id)
        return
    try:
        await asyncio.to_thread(
            lambda: get_admin_client().table("paypal_sales").insert({
                "id": sale_id,
                "subscription_id": subscription_id,
                "amount_value": paid,
                "currency": currency,
                "sale_at": _event_time(resource.get("create_time")),
            }).execute()
        )
    except asyncpg.UniqueViolationError:
        pass  # the sale is on record already


async def _process_event(event: dict) -> str:
    """Apply one verified event and return apply_paypal_event's word, or
    `ignored` when there is nothing here to apply."""
    event_type = event.get("event_type")
    event_id = _event_id_of(event)
    if event_type not in WEBHOOK_EVENT_TYPES:
        return "ignored"

    resource = event.get("resource")
    resource = resource if isinstance(resource, dict) else {}
    if event_type == "PAYMENT.SALE.REFUNDED":
        return await _refunded(event, event_id, resource)
    if event_type == "PAYMENT.SALE.REVERSED":
        # The resource is the sale: when it is not on record yet, the event puts it there.
        await _record_sale(event_id, resource)
        return await _reversed(event, event_id, resource)
    if event_type == "PAYMENT.CAPTURE.REFUNDED":
        # The resource is the refund of PayPal's payments v2 (a refund made with
        # POST /v2/payments/captures/{id}/refund): the sale on record is the capture
        # of the link with rel "up", and PayPal's refunded total so far is inside
        # seller_payable_breakdown. Nothing is recorded from it: a refund carries no
        # billing agreement id.
        breakdown = resource.get("seller_payable_breakdown")
        return await _refunded(
            event, event_id, resource,
            sale_id=_up_link_id(resource),
            refunded=_money(_field(breakdown if isinstance(breakdown, dict) else {},
                                   "total_refunded_amount", "value")),
        )
    if event_type == "PAYMENT.CAPTURE.REVERSED":
        # The resource is the capture of PayPal's payments v2, and its id is the
        # sale id on record. Not _record_sale: a capture has no billing agreement id.
        return await _reversed(event, event_id, resource)
    if event_type == "PAYMENT.SALE.COMPLETED":
        # The resource is the sale: it names the subscription it paid for.
        await _record_sale(event_id, resource)
        subscription_id = resource.get("billing_agreement_id")
        status = "ACTIVE"
    else:
        subscription_id = resource.get("id")
        status = resource.get("status")
    if (not event_id or not isinstance(subscription_id, str) or not subscription_id
            or not isinstance(status, str) or status not in SUBSCRIPTION_STATUSES):
        logger.warning("PayPal event %s (%s) has no usable subscription id or status; ignored",
                       event_id, event_type)
        return "ignored"

    applied = await asyncio.to_thread(
        lambda: get_admin_client().rpc("apply_paypal_event", {
            "p_event_id": event_id,
            "p_event_type": event_type,
            "p_subscription_id": subscription_id,
            "p_status": status,
            "p_event_time": _event_time(event.get("create_time")),
        }).execute()
    )
    result = applied.data
    if result == "blocked":
        # The subscription went live at PayPal while its account already has a live one: an
        # old approve link used after another subscription was activated. Cancel it there, best
        # effort, so PayPal does not bill it again.
        try:
            await paypal.cancel_subscription(subscription_id)
            ended = "It was cancelled at PayPal"
        except PayPalError as exc:
            if exc.issue == "SUBSCRIPTION_STATUS_INVALID":
                # PayPal answers this 422 when the subscription is not active or
                # suspended there any more: a second cancel of one blocked twice.
                # Nothing is left to cancel, so this is a success.
                ended = "It is already cancelled at PayPal"
            else:
                ended = "Cancelling it at PayPal failed, so cancel it there by hand"
        logger.error(
            "PayPal event %s (%s) was blocked: subscription %s cannot go live, "
            "its account already has a live subscription. %s: its first payment "
            "needs a refund by hand in the PayPal dashboard",
            event_id, event_type, subscription_id, ended,
        )
    else:
        logger.info("PayPal event %s (%s) for subscription %s: %s",
                    event_id, event_type, subscription_id, result)
    return result


async def _sale(sale_id: str) -> dict | None:
    """The sale on record with that id, or None.

    An id the database client cannot carry (a NUL gives SQLSTATE 22021, a
    lone surrogate a DataError) is no sale on record, not a 500.
    """
    try:
        rows = await asyncio.to_thread(
            lambda: get_admin_client().table("paypal_sales").select("id, subscription_id, amount_value")
            .eq("id", sale_id).limit(1).execute()
        )
    except (asyncpg.PostgresError, UnicodeEncodeError):
        return None
    return (rows.data or [None])[0]


async def _event_on_record(event_id: str | None) -> bool:
    """True when apply_paypal_event recorded that event before: a replay of it is a duplicate."""
    if not _is_id(event_id):
        return False
    rows = await asyncio.to_thread(
        lambda: get_admin_client().table("paypal_webhook_events").select("id").eq("id", event_id).limit(1).execute()
    )
    return bool(rows.data)


async def _newest_sale(subscription_id: str) -> dict | None:
    """The newest sale on record for the subscription, by the time of the sale and then by the time it was recorded."""
    rows = await asyncio.to_thread(
        lambda: get_admin_client().table("paypal_sales").select("id, sale_at, created_at")
        .eq("subscription_id", subscription_id).execute()
    )
    return max(rows.data or [], key=lambda sale: (_as_time(sale.get("sale_at")), _as_time(sale.get("created_at"))), default=None)


async def _subscription_status(subscription_id: str) -> str | None:
    rows = await asyncio.to_thread(
        lambda: get_admin_client().table("paypal_subscriptions").select("status")
        .eq("id", subscription_id).limit(1).execute()
    )
    return (rows.data or [{}])[0].get("status")


def _as_time(value) -> datetime:
    """A time the database gave (a datetime, or its text), or the earliest one when it is missing."""
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


async def _refunded(event: dict, event_id: str | None, resource: dict,
                    sale_id=None, refunded: Decimal | None = None) -> str:
    """PAYMENT.SALE.REFUNDED and PAYMENT.CAPTURE.REFUNDED: the resource is the
    refund. It names the sale and says how much of that sale PayPal refunded
    so far. The v1 refund carries both in the resource (`sale_id` and
    `total_refunded_amount`); the v2 refund's come from its caller, which reads
    the capture of the `up` link and `seller_payable_breakdown`. A refund of a
    sale that is not on record is ignored with one warning."""
    sale_id = sale_id if sale_id is not None else resource.get("sale_id")
    if refunded is None:
        refunded = _money(_field(resource, "total_refunded_amount", "value"))
    if not _is_id(sale_id) or refunded is None:
        logger.warning("PayPal event %s (%s) has no usable sale id or refunded total; ignored",
                       event_id, event.get("event_type"))
        return "ignored"
    sale = await _sale(sale_id)
    if sale is None:
        logger.warning("PayPal refund %s names sale %s, which is not on record; ignored",
                       _log_id(resource.get("id") if _is_id(resource.get("id")) else None) or "without an id", _log_id(sale_id))
        return "ignored"
    return await _close_for_sale(event, event_id, sale, refunded >= Decimal(str(sale["amount_value"])))


async def _reversed(event: dict, event_id: str | None, resource: dict) -> str:
    """PAYMENT.SALE.REVERSED and PAYMENT.CAPTURE.REVERSED: the resource is the
    sale (payments v1) or the capture (payments v2), and its id is the sale id
    on record. A reversal is handled like a full refund of the sale. The
    reversal of an id that is not on record is ignored with one warning: a
    capture carries no billing agreement id, so nothing could be recorded
    from the event."""
    sale_id = resource.get("id")
    sale = await _sale(sale_id) if _is_id(sale_id) else None
    if sale is None:
        logger.warning("PayPal event %s (%s) names sale %s, which is not on record and could not be recorded from the event; ignored",
                       event_id, event.get("event_type"), sale_id)
        return "ignored"
    return await _close_for_sale(event, event_id, sale, True)


def _up_link_id(resource: dict) -> str | None:
    """The id a payments-v2 resource names one level up: the last path segment
    of its link with rel "up" (a v2 refund names its capture that way). None
    when there is no such link, or its href names nothing."""
    links = resource.get("links")
    for link in links if isinstance(links, list) else []:
        if not (isinstance(link, dict) and link.get("rel") == "up" and isinstance(link.get("href"), str)):
            continue
        # An href urlparse refuses (an unmatched "[", or a character that
        # NFKC-normalises to one of "/#?@:[") counts as no `up` link, so the
        # event is ignored with the usual one warning instead of a 500.
        try:
            segments = [s for s in urlparse(link["href"]).path.split("/") if s]
        except ValueError:
            continue
        if segments:
            return segments[-1]
    return None


def _field(resource: dict, name: str, key: str):
    value = resource.get(name)
    return value.get(key) if isinstance(value, dict) else None


async def _close_for_sale(event: dict, event_id: str | None, sale: dict, whole: bool) -> str:
    """The one decision a refund and a reversal share. `sale` was paid back
    whole (`whole`), and it is the newest sale of a live subscription: the
    subscription is closed with this event itself, as CANCELLED with the
    event's id, whatever event was applied before it. The order of events
    does not decide a refund: apply_paypal_event answers stale for no
    refund and no reversal, and the row's clock does not go back. The
    account is back on Free in the same transaction, and a replay is a
    duplicate. Then the subscription is
    cancelled at PayPal, best effort, so that PayPal does not bill it again.
    A replay of the event answers `duplicate`. Anything else answers
    `ignored` and changes nothing. No data is touched:
    an account over the Free limit is read-only for new uploads, as after any
    downgrade."""
    subscription_id = sale["subscription_id"]
    if not whole:
        logger.info("PayPal event %s: sale %s was paid back in part only; nothing changes", event_id, sale["id"])
        return "ignored"
    if not settings.full_refund_ends_pro:
        logger.info("PayPal event %s: sale %s was paid back whole, and PAYPAL_FULL_REFUND_ENDS_PRO is off; nothing changes",
                    event_id, sale["id"])
        return "ignored"
    if await _event_on_record(event_id):
        # A replay: the subscription was closed with this very event before.
        logger.info("PayPal event %s was applied before: duplicate", event_id)
        return "duplicate"
    newest = await _newest_sale(subscription_id)
    status = await _subscription_status(subscription_id)
    if newest is None or newest["id"] != sale["id"] or status not in LIVE_STATUSES:
        logger.info("PayPal event %s: sale %s is not the newest sale of a live subscription; nothing changes",
                    event_id, sale["id"])
        return "ignored"
    applied = await asyncio.to_thread(
        lambda: get_admin_client().rpc("apply_paypal_event", {
            "p_event_id": event_id,
            "p_event_type": event.get("event_type"),
            "p_subscription_id": subscription_id,
            "p_status": "CANCELLED",
            "p_event_time": _event_time(event.get("create_time")),
        }).execute()
    )
    result = applied.data
    if result == "duplicate":
        # A copy of this event was applied at the same moment, and that copy closed the subscription.
        logger.info("PayPal event %s was applied before: duplicate", event_id)
        return result
    if result != "applied":
        # Nothing else will close it, and the customer has the money back: one line at ERROR, not at INFO.
        logger.error(
            "PayPal event %s (%s) did not close subscription %s, although its newest sale %s was "
            "paid back whole: apply_paypal_event answered %s. Cancel the subscription in PayPal, "
            "and put the account on Free by hand",
            event_id, event.get("event_type"), subscription_id, sale["id"], result,
        )
        return result
    try:
        await paypal.cancel_subscription(subscription_id)
    except PayPalError:
        pass  # already logged with its status and debug id; the row is closed anyway
    logger.info(
        "Subscription %s is closed after event %s: its newest sale %s was paid back whole. "
        "The account is back on Free, and no data is touched",
        subscription_id, event_id, sale["id"],
    )
    return result


def _event_time(value) -> datetime | None:
    """The event's create_time, the order PayPal created its events in."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# The billing object of GET /api/account
# ---------------------------------------------------------------------------

async def account_billing(client, user_id: str) -> dict:
    """The account's latest subscription, as GET /api/account reports it.
    `status` is PayPal's status in lower case, or "none" without a subscription.
    `manage_url` is where the buyer cancels on PayPal, with a live subscription only.

    With billing not configured nothing is read: a database that predates
    the billing tables answers, with "none"."""
    if not billing_configured():
        return {"available": False, "status": "none", "period": None, "since": None, "manage_url": None}
    latest = await asyncio.to_thread(
        lambda: client.table("paypal_subscriptions").select("status, period, created_at")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    row = (latest.data or [{}])[0]
    status = row.get("status")
    return {
        "available": billing_configured(),
        "status": status.lower() if status else "none",
        "period": row.get("period"),
        "since": row.get("created_at"),
        "manage_url": manage_url() if status in LIVE_STATUSES else None,
    }
