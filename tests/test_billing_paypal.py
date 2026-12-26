"""PayPal Subscriptions billing (Pro checkout): live-DB tests, PayPal faked.

Covers the twelve cases of the billing brief, one per invariant (I1 to I9):
a webhook changes something only after PayPal's postback check says SUCCESS
(I1); an event id applies once (I2); per subscription events apply in
create_time order (I3); each status maps to Pro, Free or no change (I4); no
transition touches user content (I5); one live subscription per account (I6);
logs hold ids, statuses and event types only (I7); the tables store no payer,
card or address data (I8); with billing unconfigured nothing calls PayPal and
no plan changes (I9).

PayPal never answers here: every call goes to httpx.MockTransport.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import asyncpg
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.billing import router as billing_router
from app.billing import setup
from app.billing.config import PRO_PLANS, base_url, billing_configured, manage_url
from app.billing.paypal import PayPalClient, PayPalError
from app.billing.paypal import paypal as paypal_client
from app.billing.router import _retire_pending, account_billing
from app.main import app
from core import rate_limit
from core.config import Settings, settings
from tests.conftest import act_as, unique_ip
from tests.test_e2ee_log_rule import _all_log_text
from tests.test_storage_accounting import (
    FREE_LIMIT,
    PRO_LIMIT,
    _share_count,
    used_of,
)
from tests.test_vaults_sync import _db_text_hits, run_sql

# The events the webhook handles: PayPal's own names.
PROCESSED_EVENT_TYPES = (
    "BILLING.SUBSCRIPTION.CREATED",
    "BILLING.SUBSCRIPTION.ACTIVATED",
    "BILLING.SUBSCRIPTION.UPDATED",
    "BILLING.SUBSCRIPTION.CANCELLED",
    "BILLING.SUBSCRIPTION.SUSPENDED",
    "BILLING.SUBSCRIPTION.EXPIRED",
    "BILLING.SUBSCRIPTION.PAYMENT.FAILED",
    "PAYMENT.SALE.COMPLETED",
    "PAYMENT.SALE.REFUNDED",
    "PAYMENT.SALE.REVERSED",
    "PAYMENT.CAPTURE.REFUNDED",
    "PAYMENT.CAPTURE.REVERSED",
)

FAKE_CLIENT_ID = "test-client-id"
FAKE_CLIENT_SECRET = "test-client-secret"
FAKE_WEBHOOK_ID = "test-webhook-id"
FAKE_PLAN_IDS = {"monthly": "P-TESTMONTHLY", "yearly": "P-TESTYEARLY"}
FAKE_TOKEN = "fake-access-token"
SANDBOX_HOST = "api-m.sandbox.paypal.com"
MANAGE_URL = "https://www.sandbox.paypal.com/myaccount/autopay/connect/"

WH_HEADERS = {
    "paypal-auth-algo": "SHA256withRSA",
    "paypal-cert-url": "https://api.sandbox.paypal.com/v1/notifications/certs/CERT-FAKE",
    "paypal-transmission-id": "transmission-canary",
    "paypal-transmission-sig": "signature-canary",
    "paypal-transmission-time": "2026-12-19T05:00:01Z",
    "content-type": "application/json",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def tag() -> str:
    return uuid.uuid4().hex[:12]


def sub_row(db, user_id: str, *, status: str = "APPROVAL_PENDING", period: str = "monthly",
            sub_id: str | None = None, plan_id: str = "P-TESTPLAN") -> str:
    """Insert a subscription row for `user_id` and return its id."""
    sub_id = sub_id or f"I-{tag().upper()}"
    db.table("paypal_subscriptions").insert({
        "id": sub_id,
        "user_id": user_id,
        "period": period,
        "paypal_plan_id": plan_id,
        "status": status,
    }).execute()
    return sub_id


def set_plan(db, uid: str, plan_id: str) -> None:
    db.table("account_plans").insert({"user_id": uid, "plan_id": plan_id}).execute()


def apply(db, event_id: str, event_type: str, sub_id: str | None, status: str, when: str):
    """Call apply_paypal_event the way the webhook handler does."""
    return db.rpc("apply_paypal_event", {
        "p_event_id": event_id,
        "p_event_type": event_type,
        "p_subscription_id": sub_id,
        "p_status": status,
        "p_event_time": when,
    }).execute().data


def sub_status(db, sub_id: str) -> str | None:
    rows = db.table("paypal_subscriptions").select("status").eq("id", sub_id).execute().data
    return rows[0]["status"] if rows else None


def plan_of(db, user_id: str) -> str:
    rows = db.table("account_plans").select("plan_id").eq("user_id", user_id).execute().data
    return rows[0]["plan_id"] if rows else "free"


def event_ids(db) -> list[str]:
    return [r["id"] for r in db.table("paypal_webhook_events").select("id").execute().data]


def billing_event(event_type: str, sub_id: str | None = None, status: str | None = None, *,
                  event_id: str | None = None, create_time: str = "2026-12-19T05:00:00Z",
                  resource: dict | None = None) -> dict:
    """A BILLING.SUBSCRIPTION.* event: its resource is the subscription itself."""
    if sub_id is None:
        resource = resource or {}
    else:
        resource = {"id": sub_id, "status": status, **(resource or {})}
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "subscription",
        "event_type": event_type,
        "summary": f"{event_type} for a subscription",
        "resource": resource,
    }


def sale_event(sub_id: str, *, event_id: str | None = None,
               create_time: str = "2026-12-19T05:00:00Z") -> dict:
    """A PAYMENT.SALE.COMPLETED event: the sale names the subscription, and a payer."""
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "sale",
        "event_type": "PAYMENT.SALE.COMPLETED",
        "summary": "Payment completed for $ 5.0 USD",
        "resource": {
            "id": f"SALE-{tag().upper()}",
            "state": "completed",
            # A sale amount of its own: the prices are written once, in the config.
            "amount": {"total": "5.00", "currency": "USD", "details": {"subtotal": "5.00"}},
            "billing_agreement_id": sub_id,
            "create_time": create_time,
            "update_time": create_time,
        },
    }


def post_webhook(client, content, headers: dict | None = None):
    """POST to the webhook with exactly `headers` (none of the defaults added)."""
    return client.post("/api/webhooks/paypal", content=content, headers=headers)


def post_event(client, event: dict, headers: dict | None = None):
    """Post one event from an address of its own. The webhook is rate limited
    per address (120 a minute), and one run of this file posts 66 events
    through this helper: from one address, two runs inside a minute answer 429."""
    return post_webhook(client, json.dumps(event), {**WH_HEADERS, **unique_ip(), **(headers or {})})


def writes(fake) -> list[httpx.Request]:
    """The requests a fake PayPal received that change something (no token fetch, no GET)."""
    return [r for r in fake.requests if r.method == "POST" and r.url.path != "/v1/oauth2/token"] \
        + [r for r in fake.requests if r.method == "PATCH"]


# ---------------------------------------------------------------------------
# A fake PayPal behind httpx.MockTransport
# ---------------------------------------------------------------------------

class FakePayPal:
    """Answers the calls app/billing makes, and records each request.

    `unreachable` holds the paths that raise a connection error, `verify_status`
    is what the postback check answers, `create_status` the status of a create
    call (201 works, anything else is a PayPal error).
    """

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.postback_raw: list[bytes] = []
        self.postbacks: list[dict] = []
        self.unreachable: set[str] = set()
        self.verify_status = "SUCCESS"
        self.create_status = 201
        self.approve_host: str | None = "www.sandbox.paypal.com"
        self.cancel_status = 204
        # An optional JSON error body for every cancel answer, and a queue of
        # (status, body) answers taken one per cancel call, for a test that
        # cancels twice. With both unset the answer has no body, as before.
        self.cancel_body: dict | None = None
        self.cancel_queue: list[tuple[int, dict | None]] | None = None
        self.created: list[dict] = []
        self.cancelled: list[str] = []
        self.products: list[dict] = []
        self.plans: list[dict] = []
        self.webhooks: dict[str, dict] = {}
        self.patches: list[dict] = []
        self._n = 0
        # What PayPal answers to a fetch of one subscription (the checkout's reuse of a pending one).
        self.fetched: list[str] = []
        self.get_status = 200
        self.get_approve_host: str | None = "www.sandbox.paypal.com"
        self.held_status = "APPROVAL_PENDING"
        # The plans PayPal refuses, by billing cycle ("MONTH", "YEAR"); and a create whose answer has no id.
        self.fail_plan_periods: set[str] = set()
        self.answer_without_id = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        if path in self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        if path == "/v1/oauth2/token":
            pair = f"{FAKE_CLIENT_ID}:{FAKE_CLIENT_SECRET}".encode()
            assert request.headers["authorization"] == "Basic " + base64.b64encode(pair).decode()
            assert request.content == b"grant_type=client_credentials"
            return httpx.Response(200, json={
                "access_token": FAKE_TOKEN, "token_type": "Bearer", "expires_in": 31999,
            })
        assert request.headers["authorization"] == f"Bearer {FAKE_TOKEN}", "no or wrong bearer token"
        body = json.loads(request.content) if request.content else None

        if path == "/v1/notifications/verify-webhook-signature":
            self.postback_raw.append(request.content)
            self.postbacks.append(body)
            return httpx.Response(200, json={"verification_status": self.verify_status})

        if path == "/v1/billing/subscriptions" and method == "POST":
            if self.create_status != 201:
                # An error body with a debug id, and data that must never reach our log.
                return httpx.Response(self.create_status, json={
                    "name": "UNPROCESSABLE_ENTITY",
                    "debug_id": "DEBUG-FAKE-1",
                    "details": [{"issue": "buyer-personal@example.com cannot be used"}],
                })
            self._n += 1
            sub_id = f"I-FAKE{self._n:05d}"
            self.created.append({
                "request_id": request.headers.get("paypal-request-id"), "body": body,
            })
            links = []
            if self.approve_host:
                links.append({
                    "href": f"https://{self.approve_host}/webapps/billing/subscriptions?ba_token=BA-{sub_id}",
                    "rel": "approve", "method": "GET",
                })
            links.append({"href": f"https://{SANDBOX_HOST}/v1/billing/subscriptions/{sub_id}",
                          "rel": "self", "method": "GET"})
            return httpx.Response(201, json={
                "id": sub_id, "status": "APPROVAL_PENDING", "plan_id": body["plan_id"], "links": links,
            })

        if path.startswith("/v1/billing/subscriptions/") and method == "GET":
            fetched_id = path.rsplit("/", 1)[1]
            self.fetched.append(fetched_id)
            if self.get_status != 200:
                return httpx.Response(self.get_status, json={"name": "NOT_FOUND", "debug_id": "DEBUG-FAKE-GET"})
            links = [{"href": f"https://{SANDBOX_HOST}/v1/billing/subscriptions/{fetched_id}",
                      "rel": "self", "method": "GET"}]
            # PayPal gives an approve link while the subscription is pending only.
            if self.get_approve_host and self.held_status == "APPROVAL_PENDING":
                links.insert(0, {
                    "href": f"https://{self.get_approve_host}/webapps/billing/subscriptions?ba_token=BA-{fetched_id}",
                    "rel": "approve", "method": "GET",
                })
            return httpx.Response(200, json={
                "id": fetched_id, "status": self.held_status, "plan_id": "P-TESTPLAN", "links": links,
            })

        if path.endswith("/cancel"):
            self.cancelled.append(path)
            assert body == {"reason": "OTHER"}
            status, error_body = self.cancel_status, self.cancel_body
            if self.cancel_queue:
                status, error_body = self.cancel_queue.pop(0)
            if error_body is not None:
                return httpx.Response(status, json=error_body)
            return httpx.Response(self.cancel_status)

        # --- setup command -------------------------------------------------
        if path == "/v1/catalogs/products" and method == "POST":
            product = {"id": f"PROD-FAKE{len(self.products) + 1}", **body}
            if self.answer_without_id:
                del product["id"]
            self.products.append(product)
            return httpx.Response(201, json=product)

        if path == "/v1/billing/plans" and method == "POST":
            unit = body["billing_cycles"][0]["frequency"]["interval_unit"]
            period = {"MONTH": "MONTHLY", "YEAR": "YEARLY"}[unit]
            if unit in self.fail_plan_periods:
                return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY", "debug_id": "DEBUG-FAKE-PLAN"})
            plan = {"id": f"P-FAKE-{period}", "product_id": body["product_id"],
                    "status": "ACTIVE", "name": body["name"]}
            self.plans.append({"sent": body, "answer": plan})
            return httpx.Response(201, json=plan)

        if path == "/v1/notifications/webhooks" and method == "GET":
            return httpx.Response(200, json={"webhooks": list(self.webhooks.values())})

        if path == "/v1/notifications/webhooks" and method == "POST":
            hook = {"id": f"WEBHOOK-FAKE{len(self.webhooks) + 1}", **body}
            self.webhooks[hook["id"]] = hook
            return httpx.Response(201, json=hook)

        if path.startswith("/v1/notifications/webhooks/") and method == "GET":
            hook = self.webhooks[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json=hook)

        if path.startswith("/v1/notifications/webhooks/") and method == "PATCH":
            hook = self.webhooks[path.rsplit("/", 1)[1]]
            self.patches.append({"id": hook["id"], "ops": body})
            for op in body:
                assert op["op"] == "replace"
                hook[op["path"].lstrip("/")] = op["value"]
            return httpx.Response(200, json=hook)

        return httpx.Response(404, json={"name": "NOT_FOUND", "debug_id": "DEBUG-FAKE-404"})


@pytest.fixture
def fake_paypal():
    """Mount the fake as PayPal's sandbox host; a call to any other host fails the test."""
    fake = FakePayPal()

    def guard(request: httpx.Request) -> httpx.Response:
        assert request.url.host == SANDBOX_HOST, f"unexpected PayPal host {request.url.host}"
        return fake(request)

    paypal_client.set_transport(httpx.MockTransport(guard))
    yield fake
    paypal_client.set_transport(None)


@pytest.fixture
def configured(monkeypatch):
    """Billing configured for the sandbox, with the credentials the fake checks."""
    monkeypatch.setattr(settings, "paypal_env", "sandbox")
    monkeypatch.setattr(settings, "paypal_client_id", FAKE_CLIENT_ID)
    monkeypatch.setattr(settings, "paypal_client_secret", FAKE_CLIENT_SECRET)
    monkeypatch.setattr(settings, "paypal_webhook_id", FAKE_WEBHOOK_ID)
    monkeypatch.setattr(settings, "paypal_plan_monthly_id", FAKE_PLAN_IDS["monthly"])
    monkeypatch.setattr(settings, "paypal_plan_yearly_id", FAKE_PLAN_IDS["yearly"])


@pytest.fixture(autouse=True)
def empty_event_log():
    """The webhook event table is empty before and after every test here: the
    tests assert "nothing stored" exactly, and the table has no owner row to
    cascade from."""
    run_sql("DELETE FROM paypal_webhook_events")
    # The ceiling of the webhook over all addresses together counts the posts of a minute: each test starts with it empty.
    run_sql("DELETE FROM rate_limits WHERE key = 'webhook:all'")
    yield
    run_sql("DELETE FROM paypal_webhook_events")


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def test_billing_tables_store_ids_status_and_times_only():
    """I8: no payer, card or address column exists on the three billing tables."""
    columns = run_sql(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_name IN ('paypal_subscriptions', 'paypal_webhook_events', 'paypal_sales') ORDER BY 1, 2"
    )
    assert {(c["table_name"], c["column_name"]) for c in columns} == {
        ("paypal_subscriptions", "id"),
        ("paypal_subscriptions", "user_id"),
        ("paypal_subscriptions", "period"),
        ("paypal_subscriptions", "paypal_plan_id"),
        ("paypal_subscriptions", "status"),
        ("paypal_subscriptions", "last_event_at"),
        ("paypal_subscriptions", "created_at"),
        ("paypal_subscriptions", "updated_at"),
        ("paypal_webhook_events", "id"),
        ("paypal_webhook_events", "event_type"),
        ("paypal_webhook_events", "subscription_id"),
        ("paypal_webhook_events", "received_at"),
        ("paypal_sales", "id"),
        ("paypal_sales", "subscription_id"),
        ("paypal_sales", "amount_value"),
        ("paypal_sales", "currency"),
        ("paypal_sales", "sale_at"),
        ("paypal_sales", "created_at"),
    }


# ---------------------------------------------------------------------------
# apply_paypal_event: one transaction, one word
# ---------------------------------------------------------------------------

def test_applied_event_sets_status_and_pro_plan(seed):
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    word = apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE",
                 "2026-12-19T05:00:00Z")

    assert word == "applied"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    row = db.table("paypal_subscriptions").select("last_event_at").eq("id", sub_id).execute().data[0]
    assert datetime.fromisoformat(row["last_event_at"]) == datetime(2026, 12, 19, 5, 0, tzinfo=timezone.utc)


def test_duplicate_event_id_is_applied_once(seed):
    """I2: the second delivery of one event answers duplicate and changes nothing."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    event_id = f"WH-{tag()}"

    first = apply(db, event_id, "BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE",
                  "2026-12-19T05:00:00Z")
    second = apply(db, event_id, "BILLING.SUBSCRIPTION.CANCELLED", sub_id, "CANCELLED",
                   "2026-12-19T06:00:00Z")

    assert (first, second) == ("applied", "duplicate")
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    assert len(db.table("paypal_webhook_events").select("id").eq("id", event_id).execute().data) == 1


@pytest.mark.parametrize("status", ["APPROVAL_PENDING", "APPROVED"])
def test_pending_and_approved_events_keep_the_plan(seed, status):
    db = seed.db
    pro, free = seed.user(), seed.user()
    set_plan(db, pro.id, "pro")
    pro_sub = sub_row(db, pro.id)
    free_sub = sub_row(db, free.id)

    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.UPDATED", pro_sub, status,
                 "2026-12-19T05:00:00Z") == "applied"
    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.UPDATED", free_sub, status,
                 "2026-12-19T05:00:00Z") == "applied"

    assert sub_status(db, pro_sub) == status and plan_of(db, pro.id) == "pro"
    assert sub_status(db, free_sub) == status and plan_of(db, free.id) == "free"


def test_unknown_subscription_answers_unknown_and_changes_no_plan(seed):
    db = seed.db
    owner = seed.user()

    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.ACTIVATED", "I-NOPE", "ACTIVE",
                 "2026-12-19T05:00:00Z") == "unknown"

    assert plan_of(db, owner.id) == "free"


def test_older_event_is_stale_and_an_equal_time_applies(seed):
    """I3: create_time orders events per subscription; an older one is acknowledged, not applied."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")

    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.CANCELLED", sub_id, "CANCELLED",
                 "2026-12-19T06:00:00Z") == "applied"
    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE",
                 "2026-12-19T05:59:59Z") == "stale"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert plan_of(db, owner.id) == "free"

    # Equal times apply: another event with the same create_time is not older.
    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.SUSPENDED", sub_id, "SUSPENDED",
                 "2026-12-19T06:00:00Z") == "applied"
    assert sub_status(db, sub_id) == "SUSPENDED"


# ---------------------------------------------------------------------------
# Config: prices, availability, the live lock (brief case 12)
# ---------------------------------------------------------------------------

def test_plans_endpoint_returns_the_configured_prices(client, configured):
    resp = client.get("/api/billing/plans")

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "public, max-age=300"
    # The one place outside the config module where the prices are written:
    # this expectation is what catches a wrong price typed into the config.
    assert resp.json() == {
        "available": True,
        "currency": "USD",
        "plans": [
            {"period": "monthly", "price": "9.00", "interval_unit": "MONTH", "interval_count": 1},
            {"period": "yearly", "price": "79.00", "interval_unit": "YEAR", "interval_count": 1},
        ],
    }


def test_plans_endpoint_says_unavailable_without_credentials(client):
    assert billing_configured() is False

    resp = client.get("/api/billing/plans")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["available"] is False
    assert body["currency"] == "USD"
    assert [p["period"] for p in body["plans"]] == ["monthly", "yearly"]


@pytest.mark.parametrize("missing", [
    "paypal_client_id", "paypal_client_secret", "paypal_plan_monthly_id", "paypal_plan_yearly_id",
])
def test_billing_is_configured_only_with_client_id_secret_and_both_plan_ids(configured, monkeypatch, missing):
    assert billing_configured() is True

    monkeypatch.setattr(settings, missing, "")

    assert billing_configured() is False


def test_webhook_id_is_not_part_of_billing_configured(configured, monkeypatch):
    monkeypatch.setattr(settings, "paypal_webhook_id", "")
    assert billing_configured() is True


def test_live_environment_refuses_to_start_without_paypal_allow_live_true():
    """PAYPAL_ENV=live starts only with PAYPAL_ALLOW_LIVE exactly `true`."""
    with pytest.raises(ValidationError):
        Settings(paypal_env="live")
    with pytest.raises(ValidationError):
        Settings(paypal_env="live", paypal_allow_live="True")
    with pytest.raises(ValidationError):
        Settings(paypal_env="live", paypal_allow_live="1")

    assert Settings(paypal_env="live", paypal_allow_live="true").paypal_env == "live"
    # Unset means sandbox; a value that is neither sandbox nor live never starts.
    assert Settings(paypal_env="").paypal_env == "sandbox"
    assert Settings().paypal_env == "sandbox"
    with pytest.raises(ValidationError):
        Settings(paypal_env="production")


def test_base_and_manage_urls_follow_the_environment(monkeypatch):
    monkeypatch.setattr(settings, "paypal_env", "sandbox")
    assert base_url() == f"https://{SANDBOX_HOST}"
    assert manage_url() == MANAGE_URL

    monkeypatch.setattr(settings, "paypal_env", "live")
    assert base_url() == "https://api-m.paypal.com"
    assert manage_url() == "https://www.paypal.com/myaccount/autopay/connect/"


# ---------------------------------------------------------------------------
# Webhook: nothing changes before PayPal says SUCCESS (I1, I9)
# ---------------------------------------------------------------------------

def test_webhook_changes_nothing_when_paypal_says_the_signature_failed(client, seed, configured, fake_paypal):
    """Brief case 1."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    fake_paypal.verify_status = "FAILURE"

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert resp.status_code == 400, resp.text
    assert event_ids(db) == []
    assert sub_status(db, sub_id) == "APPROVAL_PENDING"
    assert plan_of(db, owner.id) == "free"


@pytest.mark.parametrize("missing", [
    "paypal-auth-algo", "paypal-cert-url", "paypal-transmission-id",
    "paypal-transmission-sig", "paypal-transmission-time",
])
def test_webhook_with_a_missing_signature_header_stores_nothing(client, seed, configured, fake_paypal, missing):
    """Brief case 2: a missing header is refused before PayPal is called."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    headers = {k: v for k, v in WH_HEADERS.items() if k != missing}

    resp = post_webhook(client, json.dumps(
        billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE")), headers)

    assert resp.status_code == 400, resp.text
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"
    assert plan_of(db, owner.id) == "free"


def test_webhook_with_invalid_json_stores_nothing(client, seed, configured, fake_paypal):
    """Brief case 2."""
    db = seed.db
    owner = seed.user()

    resp = post_webhook(client, b'{"id": "WH-BROKEN", ', WH_HEADERS)

    assert resp.status_code == 400, resp.text
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and plan_of(db, owner.id) == "free"


def test_webhook_over_256_kb_is_refused_before_paypal_is_called(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    event = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE")
    event["resource"]["note"] = "x" * (256 * 1024)

    with_header = post_webhook(client, json.dumps(event), WH_HEADERS)
    # No Content-Length (as a streamed body has none): counted while reading.
    streamed = client.post(
        "/api/webhooks/paypal", content=iter([json.dumps(event).encode()]), headers=WH_HEADERS,
    )

    assert with_header.status_code == 413, with_header.text
    assert streamed.status_code == 413, streamed.text
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"


def test_webhook_answers_503_and_stores_nothing_when_paypal_is_unreachable(client, seed, configured, fake_paypal):
    """Brief case 2: PayPal retries a 503, so nothing may be half-applied."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    fake_paypal.unreachable = {"/v1/notifications/verify-webhook-signature"}

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert resp.status_code == 503, resp.text
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"
    assert plan_of(db, owner.id) == "free"


def test_webhook_with_no_webhook_id_stores_nothing(client, seed, configured, monkeypatch, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    monkeypatch.setattr(settings, "paypal_webhook_id", "")

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert resp.status_code == 400, resp.text
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"


def test_webhook_with_billing_unconfigured_calls_nothing_and_changes_no_plan(client, seed, fake_paypal):
    """I9: no credentials, no PayPal call, no stored event, no plan change."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert resp.status_code == 400, resp.text
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"
    assert plan_of(db, owner.id) == "free"


def test_webhook_posts_the_event_back_to_paypal_verbatim(client, seed, configured, fake_paypal):
    """PayPal must get the event exactly as it was sent: no re-serialised copy."""
    db = seed.db
    sub_id = sub_row(db, seed.user().id)
    raw = json.dumps(billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"),
                     indent=2, sort_keys=True)

    resp = post_webhook(client, raw, WH_HEADERS)

    assert resp.status_code == 200, resp.text
    (sent,) = fake_paypal.postbacks
    assert sent["webhook_event"] == json.loads(raw)
    assert sent["webhook_id"] == FAKE_WEBHOOK_ID
    for header in ("paypal-auth-algo", "paypal-cert-url", "paypal-transmission-id",
                   "paypal-transmission-sig", "paypal-transmission-time"):
        assert sent[header.replace("paypal-", "").replace("-", "_")] == WH_HEADERS[header]
    # The postback carries the received bytes themselves inside webhook_event.
    (raw_sent,) = fake_paypal.postback_raw
    assert raw.encode() in raw_sent
    assert json.loads(raw_sent)["webhook_event"] == json.loads(raw)


# ---------------------------------------------------------------------------
# Webhook: what a verified event does (I2 to I6)
# ---------------------------------------------------------------------------

def test_replayed_event_answers_200_and_changes_nothing(client, seed, configured, fake_paypal):
    """Brief case 3, I2."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    event = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE")

    first = post_event(client, event)
    second = post_event(client, event)

    assert (first.status_code, second.status_code) == (200, 200), second.text
    assert (first.json()["result"], second.json()["result"]) == ("applied", "duplicate")
    assert event_ids(db) == [event["id"]]
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"


def test_activated_event_upgrades_the_account(client, seed, configured, fake_paypal):
    """Brief case 4, I4."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    act_as(owner)
    account = client.get("/api/account")
    assert account.status_code == 200, account.text
    assert account.headers["cache-control"] == "no-store"
    assert account.json()["plan"] == "pro"
    created_at = db.table("paypal_subscriptions").select("created_at").eq("id", sub_id).execute().data[0]
    assert account.json()["billing"] == {
        "available": True,
        "status": "active",
        "period": "monthly",
        "since": created_at["created_at"],
        "manage_url": MANAGE_URL,
    }


def test_completed_sale_puts_the_account_on_pro(client, seed, configured, fake_paypal):
    """Brief case 4: PAYMENT.SALE.COMPLETED names the subscription and passes ACTIVE."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    resp = post_event(client, sale_event(sub_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    act_as(owner)
    assert client.get("/api/account").json()["billing"]["status"] == "active"


@pytest.mark.parametrize("status", ["CANCELLED", "SUSPENDED", "EXPIRED"])
def test_webhook_downgrade_events_put_the_account_on_free(client, seed, configured, fake_paypal, status):
    """Brief case 5, I4."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    act_as(owner)
    assert client.get("/api/account").json()["billing"]["manage_url"] == MANAGE_URL

    resp = post_event(client, billing_event(f"BILLING.SUBSCRIPTION.{status}", sub_id, status))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == status
    body = client.get("/api/account").json()
    assert body["plan"] == "free"
    assert body["billing"]["status"] == status.lower()
    # No longer a live subscription: there is nowhere to manage it.
    assert body["billing"]["manage_url"] is None


def test_older_event_is_acknowledged_and_not_applied(client, seed, configured, fake_paypal):
    """Brief case 6, I3."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")

    cancelled = post_event(client, billing_event(
        "BILLING.SUBSCRIPTION.CANCELLED", sub_id, "CANCELLED", create_time="2026-12-19T06:00:00Z"))
    older = post_event(client, billing_event(
        "BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE", create_time="2026-12-19T05:00:00Z"))

    assert cancelled.status_code == older.status_code == 200, older.text
    assert (cancelled.json()["result"], older.json()["result"]) == ("applied", "stale")
    assert sub_status(db, sub_id) == "CANCELLED"
    assert plan_of(db, owner.id) == "free"


def test_unknown_subscription_in_a_verified_event_changes_nothing(client, seed, configured, fake_paypal):
    """Brief case 9."""
    db = seed.db
    owner = seed.user()

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", "I-NOPE", "ACTIVE"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "unknown"
    assert plan_of(db, owner.id) == "free"


def test_second_subscription_cannot_become_live_while_another_is_live(client, seed, configured, fake_paypal, caplog):
    """Brief case 10, I6: blocked, logged as an error with the ids, plan follows the live one."""
    db = seed.db
    owner = seed.user()
    live = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    old = sub_row(db, owner.id, status="CANCELLED", sub_id=f"I-{tag().upper()}")
    event = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE",
                          create_time="2026-12-19T06:00:00Z")

    with caplog.at_level("ERROR"):
        resp = post_event(client, event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "blocked"
    assert sub_status(db, old) == "CANCELLED"
    assert sub_status(db, live) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(event["id"] in line and old in line and "blocked" in line for line in errors), errors


def test_event_type_outside_the_list_stores_nothing(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    resp = post_event(client, billing_event("PAYMENT.SALE.REFUNDED", sub_id, "ACTIVE"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert event_ids(db) == []
    assert sub_status(db, sub_id) == "APPROVAL_PENDING"
    assert plan_of(db, owner.id) == "free"


@pytest.mark.parametrize("status", ["PAUSED", {"nested": "not a status"}])
def test_event_with_a_status_paypal_does_not_document_is_acknowledged_not_applied(
    client, seed, configured, fake_paypal, status,
):
    """A status PayPal does not document today must not crash the webhook
    (PayPal would retry for 3 days)."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.UPDATED", sub_id, status))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert event_ids(db) == [] and sub_status(db, sub_id) == "APPROVAL_PENDING"


# ---------------------------------------------------------------------------
# Downgrade keeps the data (I5, I8): brief case 7
# ---------------------------------------------------------------------------

def test_downgrade_keeps_every_share_readable_and_refuses_new_uploads(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    set_plan(db, owner.id, "pro")
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    body = "<h1>a file well over the free plan</h1>"
    share = seed.share(owner, body=body)
    db.table("shares").update({"file_size": 1_500_000_000}).eq("id", share["id"]).execute()
    act_as(owner)

    before = client.get("/api/account").json()
    assert (before["plan"], before["storage_limit_bytes"], before["storage_used_bytes"]) == (
        "pro", PRO_LIMIT, 1_500_000_000,
    )

    resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.CANCELLED", sub_id, "CANCELLED"))

    assert resp.json()["result"] == "applied"
    # The share row and its object are untouched.
    row = db.table("shares").select("file_size, storage_path").eq("id", share["id"]).execute().data[0]
    assert row["file_size"] == 1_500_000_000
    assert db.storage.from_("html-files").download(share["storage_path"]) == body.encode()
    content = client.get(f"/api/shares/{share['slug']}/content", headers=unique_ip())
    assert content.status_code == 200, content.text
    assert content.json()["content"] == body
    # The account is Free, over the limit, and everything still counts.
    after = client.get("/api/account").json()
    assert (after["plan"], after["storage_limit_bytes"], after["storage_used_bytes"]) == (
        "free", FREE_LIMIT, 1_500_000_000,
    )
    limits = {r["id"]: r["storage_limit_bytes"]
              for r in db.table("plans").select("id, storage_limit_bytes").execute().data}
    assert limits == {"free": FREE_LIMIT, "pro": PRO_LIMIT}
    # Each new upload is refused and stores nothing.
    shares_before, used_before = _share_count(db, owner.id), used_of(db, owner.id)
    refused = client.post("/api/publish", json={"content": "<h1>new</h1>"}, headers=unique_ip())

    assert refused.status_code == 413, refused.text
    assert refused.json()["detail"]["code"] == "storage_limit"
    assert _share_count(db, owner.id) == shares_before
    assert used_of(db, owner.id) == used_before


# ---------------------------------------------------------------------------
# Privacy (I7, I8): brief case 11
# ---------------------------------------------------------------------------

def test_payer_data_reaches_no_table_and_no_log(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    payer_email = f"buyer-{tag()}@example.com"
    event = sale_event(sub_id)
    event["resource"]["payer"] = {
        "email_address": payer_email,
        "payer_id": "PAYERFAKE1",
        "name": {"given_name": "Payerfirst", "surname": "Payerlast"},
        "address": {"address_line_1": "1 Payerstreet", "postal_code": "12345"},
    }
    event["resource"]["merchant_id"] = "MERCHANTFAKE"

    with caplog.at_level("DEBUG"):
        resp = post_event(client, event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "ACTIVE"
    # No table cell holds the payer, the name, the address or the merchant.
    payer_data = (payer_email, "PAYERFAKE1", "Payerfirst", "Payerstreet", "MERCHANTFAKE")
    assert _db_text_hits(list(payer_data)) == []
    # No log line holds the payer, a header value, the client secret or the access token.
    log_text = _all_log_text(caplog)
    for needle in (*payer_data, WH_HEADERS["paypal-transmission-sig"],
                   WH_HEADERS["paypal-transmission-id"], FAKE_CLIENT_SECRET, FAKE_TOKEN):
        assert needle not in log_text, needle
    # What the log does hold: the ids and the event type.
    assert sub_id in log_text and "PAYMENT.SALE.COMPLETED" in log_text


# ---------------------------------------------------------------------------
# Create subscription: brief case 8
# ---------------------------------------------------------------------------

def create(client, period: str = "monthly"):
    return client.post("/api/billing/subscriptions", json={"period": period})


def test_create_subscription_answers_201_with_the_approve_link(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    act_as(owner)

    resp = create(client, "monthly")

    assert resp.status_code == 201, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["status"] == "APPROVAL_PENDING"
    assert body["period"] == "monthly"
    assert body["approve_url"].startswith("https://www.sandbox.paypal.com/")
    (row,) = db.table("paypal_subscriptions").select("*").eq("id", body["subscription_id"]).execute().data
    assert (row["user_id"], row["period"], row["paypal_plan_id"], row["status"]) == (
        owner.id, "monthly", FAKE_PLAN_IDS["monthly"], "APPROVAL_PENDING",
    )
    # PayPal got the plan of the period, the two return URLs and nothing about the account.
    (sent,) = fake_paypal.created
    assert sent["body"] == {
        "plan_id": FAKE_PLAN_IDS["monthly"],
        "application_context": {
            "return_url": "http://localhost:3000/dashboard/billing/welcome",
            "cancel_url": "http://localhost:3000/dashboard/billing/cancelled",
            "user_action": "SUBSCRIBE_NOW",
            "shipping_preference": "NO_SHIPPING",
        },
    }
    uuid.UUID(sent["request_id"])  # PayPal-Request-Id is a fresh uuid4
    assert client.get("/api/account").json()["billing"]["status"] == "approval_pending"


def test_create_subscription_sends_the_yearly_plan_id(client, seed, configured, fake_paypal):
    owner = seed.user()
    act_as(owner)

    resp = create(client, "yearly")

    assert resp.status_code == 201, resp.text
    assert resp.json()["period"] == "yearly"
    assert fake_paypal.created[0]["body"]["plan_id"] == FAKE_PLAN_IDS["yearly"]


def test_create_subscription_is_401_without_a_session_and_with_an_api_key(client, seed, configured, fake_paypal):
    owner = seed.user()
    app.dependency_overrides.clear()

    anonymous = create(client)
    with_key = client.post("/api/billing/subscriptions", json={"period": "monthly"},
                           headers={"Authorization": f"Bearer {seed.api_key(owner)}"})

    assert anonymous.status_code == 401, anonymous.text
    assert with_key.status_code == 401, with_key.text
    assert fake_paypal.requests == []
    assert seed.db.table("paypal_subscriptions").select("id").eq("user_id", owner.id).execute().data == []


@pytest.mark.parametrize("payload", [
    {"period": "weekly"}, {"period": ""}, {}, {"period": 1},
    # Security review L-2: a list or a dict is unhashable, and the lookup raised TypeError (a 500).
    {"period": ["monthly"]}, {"period": {"name": "monthly"}},
])
def test_create_subscription_is_400_for_an_unknown_period(client, seed, configured, fake_paypal, payload):
    owner = seed.user()
    act_as(owner)

    resp = client.post("/api/billing/subscriptions", json=payload)

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "unknown_period"
    assert fake_paypal.requests == []


def test_create_subscription_is_503_when_unconfigured(client, seed, fake_paypal):
    """I9."""
    owner = seed.user()
    act_as(owner)

    resp = create(client)

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"]["code"] == "billing_not_configured"
    assert fake_paypal.requests == []
    assert seed.db.table("paypal_subscriptions").select("id").eq("user_id", owner.id).execute().data == []


def test_create_subscription_is_409_when_the_account_is_already_subscribed(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="ACTIVE")
    act_as(owner)

    resp = create(client)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "already_subscribed"
    assert fake_paypal.requests == []
    assert len(db.table("paypal_subscriptions").select("id").eq("user_id", owner.id).execute().data) == 1


def test_create_subscription_is_502_when_paypal_fails_and_leaves_no_row(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    fake_paypal.create_status = 422

    with caplog.at_level("DEBUG"):
        resp = create(client)

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == {
        "code": "paypal_unavailable", "message": "PayPal could not be reached. Try again later.",
    }
    assert db.table("paypal_subscriptions").select("id").eq("user_id", owner.id).execute().data == []
    # The log holds the HTTP status and PayPal's debug id, never the error body.
    log_text = _all_log_text(caplog)
    assert "422" in log_text and "DEBUG-FAKE-1" in log_text
    assert "buyer-personal@example.com" not in log_text


def test_create_subscription_for_another_period_cancels_the_pending_one_first(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    old = sub_row(db, owner.id)
    act_as(owner)

    # The second checkout asks for another period: for the same period the pending one is answered again.
    resp = create(client, "yearly")

    assert resp.status_code == 201, resp.text
    assert resp.json()["subscription_id"] != old
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{old}/cancel"]
    assert sub_status(db, old) == "CANCELLED"


def test_create_subscription_marks_the_pending_row_cancelled_when_paypal_refuses(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    old = sub_row(db, owner.id)
    act_as(owner)
    fake_paypal.cancel_status = 422

    # Another period: for the same one the pending subscription is answered again, with no cancel.
    resp = create(client, "yearly")

    assert resp.status_code == 201, resp.text
    assert sub_status(db, old) == "CANCELLED"


def test_retire_pending_answers_409_for_an_active_row_without_calling_paypal(seed, configured, fake_paypal):
    """A subscription that is no longer waiting for approval stays as it is.
    The conditional update changes no row, and PayPal is not called."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")

    with pytest.raises(HTTPException) as refusal:
        asyncio.run(_retire_pending(db, sub_id))

    assert refusal.value.status_code == 409
    assert refusal.value.detail["code"] == "already_subscribed"
    assert fake_paypal.cancelled == []
    assert sub_status(db, sub_id) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"


def test_checkout_does_not_overwrite_a_subscription_activated_meanwhile(client, seed, configured,
                                                                         fake_paypal, monkeypatch):
    """The buyer's ACTIVATED event lands while the checkout runs, after it
    decided to close the pending row. The status the webhook wrote must
    survive, and no second subscription may start."""
    db = seed.db
    owner = seed.user()
    old = sub_row(db, owner.id)
    act_as(owner)
    # The buyer approved after this checkout began: the event is created after the claim closed the row, so it is not stale.
    activated = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE",
                              create_time=(datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat())
    cancel_at_paypal = paypal_client.cancel_subscription

    async def cancel_while_the_webhook_lands(subscription_id):
        assert apply(db, activated["id"], activated["event_type"], old, "ACTIVE",
                     activated["create_time"]) == "applied"
        await cancel_at_paypal(subscription_id)

    monkeypatch.setattr(paypal_client, "cancel_subscription", cancel_while_the_webhook_lands)

    # The second checkout asks for another period: for the same period the pending one is answered again.
    resp = create(client, "yearly")

    # The status the webhook wrote is still there.
    assert sub_status(db, old) == "ACTIVE", resp.text
    assert plan_of(db, owner.id) == "pro"
    # And the checkout refused to start a second subscription.
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "already_subscribed"
    assert len(db.table("paypal_subscriptions").select("id").eq("user_id", owner.id).execute().data) == 1

def test_activated_event_created_before_the_checkout_closed_the_row_is_stale(client, seed, configured, fake_paypal):
    """The buyer approved the old link before the second checkout began. Its event
    is created before the claim, so it is stale: the row the claim closed stays
    closed, and the second checkout goes on."""
    db = seed.db
    owner = seed.user()
    old = sub_row(db, owner.id)
    act_as(owner)
    before_checkout = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()

    # The second checkout asks for another period: for the same period the pending one is answered again.
    resp = create(client, "yearly")

    assert resp.status_code == 201, resp.text
    landed = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE",
                                              create_time=before_checkout))
    assert landed.status_code == 200, landed.text
    assert landed.json()["result"] == "stale"
    assert sub_status(db, old) == "CANCELLED"
    assert plan_of(db, owner.id) == "free"



def test_create_subscription_omits_the_approve_url_off_the_trusted_host(
    client, seed, configured, fake_paypal, caplog,
):
    owner = seed.user()
    act_as(owner)
    fake_paypal.approve_host = "www.paypal.evil.example"

    with caplog.at_level("WARNING"):
        resp = create(client)

    assert resp.status_code == 201, resp.text
    assert "approve_url" not in resp.json()
    assert any("approve" in r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


def test_create_subscription_omits_the_approve_url_when_paypal_sends_no_link(client, seed, configured, fake_paypal):
    owner = seed.user()
    act_as(owner)
    fake_paypal.approve_host = None

    resp = create(client)

    assert resp.status_code == 201, resp.text
    assert "approve_url" not in resp.json()


def test_create_subscription_is_limited_to_5_a_minute_per_user(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="ACTIVE")
    act_as(owner)

    answers = [create(client).status_code for _ in range(6)]

    assert answers == [409] * 5 + [429]


def test_account_billing_is_none_without_a_subscription(client, seed, configured):
    owner = seed.user()
    act_as(owner)

    assert client.get("/api/account").json()["billing"] == {
        "available": True, "status": "none", "period": None, "since": None, "manage_url": None,
    }


def test_account_billing_is_the_latest_subscription_of_a_configured_account(client, seed, configured):
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="CANCELLED", period="monthly", sub_id=f"I-{tag().upper()}")
    latest = sub_row(db, owner.id, status="APPROVAL_PENDING", period="yearly")
    act_as(owner)

    body = client.get("/api/account").json()

    assert body["billing"] == {
        "available": True, "status": "approval_pending", "period": "yearly",
        "since": db.table("paypal_subscriptions").select("created_at").eq("id", latest).execute().data[0]["created_at"],
        "manage_url": "https://www.sandbox.paypal.com/myaccount/autopay/connect/",
    }


# ---------------------------------------------------------------------------
# Setup command: python -m app.billing.setup --webhook-url <https url>
# ---------------------------------------------------------------------------

SETUP_URL = "https://tunnel.example.test/api/webhooks/paypal"
SETUP_LINES = [
    "PAYPAL_PRODUCT_ID=PROD-FAKE1",
    "PAYPAL_PLAN_MONTHLY_ID=P-FAKE-MONTHLY",
    "PAYPAL_PLAN_YEARLY_ID=P-FAKE-YEARLY",
    "PAYPAL_WEBHOOK_ID=WEBHOOK-FAKE1",
]


def run_setup(*args: str) -> int:
    return asyncio.run(setup.main(list(args)))


def test_setup_creates_the_product_the_two_plans_and_the_webhook(configured, monkeypatch, fake_paypal, capsys):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id",
                 "paypal_webhook_id"):
        monkeypatch.setattr(settings, name, "")

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 0
    assert capsys.readouterr().out.splitlines() == SETUP_LINES
    (product,) = fake_paypal.products
    assert (product["name"], product["type"]) == ("DropItX Pro", "SERVICE")
    assert [(p["answer"]["id"], p["sent"]["product_id"]) for p in fake_paypal.plans] == [
        ("P-FAKE-MONTHLY", "PROD-FAKE1"), ("P-FAKE-YEARLY", "PROD-FAKE1"),
    ]
    monthly, yearly = (p["sent"] for p in fake_paypal.plans)
    for sent, period in ((monthly, "monthly"), (yearly, "yearly")):
        plan = PRO_PLANS[period]
        assert sent["billing_cycles"] == [{
            "frequency": {"interval_unit": plan.interval_unit, "interval_count": plan.interval_count},
            "tenure_type": "REGULAR",
            "sequence": 1,
            "total_cycles": 0,
            "pricing_scheme": {"fixed_price": {"value": plan.price, "currency_code": "USD"}},
        }]
        assert "payment_preferences" in sent
    (hook,) = fake_paypal.webhooks.values()
    assert hook["url"] == SETUP_URL
    assert [e["name"] for e in hook["event_types"]] == list(PROCESSED_EVENT_TYPES)
    # The secret is never printed.
    assert FAKE_CLIENT_SECRET not in capsys.readouterr().out


def test_setup_run_again_with_the_ids_set_changes_nothing(configured, monkeypatch, fake_paypal, capsys):
    for name, value in zip(("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id",
                            "paypal_webhook_id"), (line.split("=")[1] for line in SETUP_LINES)):
        monkeypatch.setattr(settings, name, value)
    # What PayPal has from the first run: the webhook, right already.
    fake_paypal.webhooks["WEBHOOK-FAKE1"] = {
        "id": "WEBHOOK-FAKE1", "url": SETUP_URL,
        "event_types": [{"name": event_type} for event_type in PROCESSED_EVENT_TYPES],
    }

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 0
    assert capsys.readouterr().out.splitlines() == SETUP_LINES
    assert writes(fake_paypal) == []
    assert fake_paypal.created == [] and fake_paypal.products == [] and fake_paypal.plans == []
    assert fake_paypal.patches == [] and len(fake_paypal.webhooks) == 1


def test_setup_corrects_a_webhook_with_other_events_or_another_url(configured, monkeypatch, fake_paypal, capsys):
    fake_paypal.webhooks["WEBHOOK-FAKE1"] = {
        "id": "WEBHOOK-FAKE1", "url": "https://old.example.test/api/webhooks/paypal",
        "event_types": [{"name": "PAYMENT.SALE.COMPLETED"}],
    }
    monkeypatch.setattr(settings, "paypal_webhook_id", "WEBHOOK-FAKE1")

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 0
    (patch,) = fake_paypal.patches
    assert patch["ops"] == [
        {"op": "replace", "path": "/url", "value": SETUP_URL},
        {"op": "replace", "path": "/event_types", "value": [{"name": t} for t in PROCESSED_EVENT_TYPES]},
    ]
    assert capsys.readouterr().out.splitlines()[-1] == "PAYPAL_WEBHOOK_ID=WEBHOOK-FAKE1"


def test_setup_reuses_the_webhook_that_already_serves_the_url(configured, monkeypatch, fake_paypal, capsys):
    fake_paypal.webhooks["WEBHOOK-EXISTING"] = {
        "id": "WEBHOOK-EXISTING", "url": SETUP_URL,
        "event_types": [{"name": t} for t in PROCESSED_EVENT_TYPES],
    }
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "paypal_webhook_id", "")

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 0
    assert fake_paypal.patches == []
    assert len(fake_paypal.webhooks) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "PAYPAL_WEBHOOK_ID=WEBHOOK-EXISTING"


def test_setup_refuses_a_webhook_url_that_is_not_https(configured, monkeypatch, fake_paypal, capsys):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id",
                 "paypal_webhook_id"):
        monkeypatch.setattr(settings, name, "")

    with pytest.raises(SystemExit) as exit_info:
        run_setup("--webhook-url", "http://localhost:8000/api/webhooks/paypal")

    assert exit_info.value.code == 2
    assert fake_paypal.requests == []
    assert "https" in capsys.readouterr().err


def account_plan_and_limit(client) -> tuple[str, int]:
    body = client.get("/api/account").json()
    return body["plan"], body["storage_limit_bytes"]


# --- 1. The plan follows the account's live subscription, not the one event ---

def test_late_event_for_an_old_subscription_keeps_the_account_on_pro_while_another_is_active(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    act_as(owner)
    first = sub_row(db, owner.id, status="APPROVAL_PENDING")
    assert apply(db, "E1", "BILLING.SUBSCRIPTION.ACTIVATED", first, "ACTIVE", "2026-12-19T05:00:00Z") == "applied"
    assert apply(db, "E2", "BILLING.SUBSCRIPTION.SUSPENDED", first, "SUSPENDED", "2026-12-19T05:01:00Z") == "applied"
    assert plan_of(db, owner.id) == "free"
    second = sub_row(db, owner.id, status="APPROVAL_PENDING")
    assert apply(db, "E3", "BILLING.SUBSCRIPTION.ACTIVATED", second, "ACTIVE", "2026-12-19T05:02:00Z") == "applied"
    assert plan_of(db, owner.id) == "pro"

    # PayPal's event for the first subscription arrives late: newer than that subscription's last event.
    assert apply(db, "E4", "BILLING.SUBSCRIPTION.EXPIRED", first, "EXPIRED", "2026-12-19T05:03:00Z") == "applied"

    assert sub_status(db, first) == "EXPIRED"
    assert sub_status(db, second) == "ACTIVE"
    assert plan_of(db, owner.id) == "pro"
    assert account_plan_and_limit(client) == ("pro", PRO_LIMIT)


def test_event_for_the_pending_subscription_a_checkout_closed_keeps_the_account_on_pro(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    old = sub_row(db, owner.id)
    act_as(owner)

    # A second checkout closes the pending first subscription and starts the second.
    # The second checkout asks for another period: for the same one the pending subscription is answered again.
    created = create(client, "yearly")
    assert created.status_code == 201, created.text
    new = created.json()["subscription_id"]
    assert sub_status(db, old) == "CANCELLED"
    assert post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", new, "ACTIVE",
                                            create_time="2026-12-19T06:00:00Z")).json()["result"] == "applied"
    assert plan_of(db, owner.id) == "pro"

    # PayPal's CANCELLED event for the first one comes with a create_time after the claim closed it.
    after_claim = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    answer = post_event(client, billing_event("BILLING.SUBSCRIPTION.CANCELLED", old, "CANCELLED",
                                              create_time=after_claim))
    assert answer.status_code == 200, answer.text
    assert answer.json()["result"] == "applied"
    assert plan_of(db, owner.id) == "pro"
    assert account_plan_and_limit(client) == ("pro", PRO_LIMIT)


# --- 2. The claim of a pending subscription marks the row's event time ---

def test_created_event_older_than_the_claim_is_stale_and_logs_no_error(
    client, seed, configured, fake_paypal, caplog,
):
    """PayPal still sends BILLING.SUBSCRIPTION.CREATED for a subscription a checkout closed seconds before."""
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id)

    asyncio.run(_retire_pending(db, pending))
    assert sub_status(db, pending) == "CANCELLED"

    before_claim = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with caplog.at_level("ERROR"):
        resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.CREATED", pending, "APPROVAL_PENDING",
                                                create_time=before_claim))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "stale"
    assert sub_status(db, pending) == "CANCELLED"
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


# --- 3. A blocked event cancels that subscription at PayPal ---

def test_blocked_event_cancels_that_subscription_at_paypal_and_says_its_first_payment_needs_a_refund(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    live = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    old = sub_row(db, owner.id, status="CANCELLED")
    event = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE", create_time="2026-12-19T06:00:00Z")

    with caplog.at_level("ERROR"):
        resp = post_event(client, event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "blocked"
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{old}/cancel"]
    assert sub_status(db, old) == "CANCELLED"
    assert plan_of(db, owner.id) == "pro"
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, errors
    assert old in errors[0] and event["id"] in errors[0] and "blocked" in errors[0]
    assert "refund" in errors[0].lower() and "PayPal dashboard" in errors[0]


def test_blocked_event_still_answers_200_when_the_cancel_at_paypal_fails(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    old = sub_row(db, owner.id, status="CANCELLED")
    fake_paypal.cancel_status = 422

    with caplog.at_level("ERROR"):
        resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "blocked"
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{old}/cancel"]
    assert plan_of(db, owner.id) == "pro"


# --- 3b. A second cancel that PayPal answers 422: already cancelled ---------

# PayPal's 422 body for the cancel of a subscription that is not active or
# suspended (read in the sandbox on 20 Dec 2026), with its debug id made fake.
ALREADY_CANCELLED_422 = {
    "name": "UNPROCESSABLE_ENTITY",
    "details": [{
        "issue": "SUBSCRIPTION_STATUS_INVALID",
        "description": "Invalid subscription status for cancel action; "
                       "subscription status should be active or suspended.",
    }],
    "message": "The requested action could not be performed, semantically incorrect, "
               "or failed business validation.",
    "debug_id": "DEBUG-CANCEL-422",
}


def test_second_blocked_cancel_paypal_answers_422_already_cancelled_is_a_success(
    client, seed, configured, fake_paypal, caplog,
):
    """A subscription blocked by two events gets two cancel calls. The first
    cancels it; PayPal answers the second with 422 SUBSCRIPTION_STATUS_INVALID
    because it has the subscription cancelled already. That is a success: the
    second line says the subscription is already cancelled at PayPal, no line
    says "cancel it there by hand", and both lines still ask for the refund
    by hand (finding 2 of the sandbox run of 20 Dec 2026)."""
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    old = sub_row(db, owner.id, status="CANCELLED")
    cancel_path = f"/v1/billing/subscriptions/{old}/cancel"
    fake_paypal.cancel_queue = [(204, None), (422, ALREADY_CANCELLED_422)]
    first = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE",
                          create_time="2026-12-20T10:00:00Z")
    second = sale_event(old, create_time="2026-12-20T10:05:00Z")

    with caplog.at_level("ERROR"):
        first_answer = post_event(client, first)
        second_answer = post_event(client, second)

    assert first_answer.status_code == 200, first_answer.text
    assert first_answer.json()["result"] == "blocked"
    assert second_answer.status_code == 200, second_answer.text
    assert second_answer.json()["result"] == "blocked"
    assert fake_paypal.cancelled == [cancel_path, cancel_path]
    assert plan_of(db, owner.id) == "pro"
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 2, errors
    assert "It was cancelled at PayPal" in errors[0], errors[0]
    assert "It is already cancelled at PayPal" in errors[1], errors[1]
    for line in errors:
        assert "cancel it there by hand" not in line
        assert "refund" in line.lower() and "PayPal dashboard" in line
        assert old in line and "blocked" in line
    # Nothing of PayPal's error body is in the lines.
    log_text = "\n".join(errors)
    assert "semantically incorrect" not in log_text
    assert "Invalid subscription status" not in log_text


@pytest.mark.parametrize(
    "failure", ["a_500_without_an_issue", "a_422_with_another_issue", "no_answer_at_all"],
)
def test_cancel_failing_in_another_way_keeps_the_cancel_it_there_by_hand_wording(
    failure, client, seed, configured, fake_paypal, caplog,
):
    """Only SUBSCRIPTION_STATUS_INVALID means "already cancelled". A cancel
    that fails in another way — a 500 without an issue, a 422 with another
    issue, or no answer at all — keeps the wording of today."""
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    old = sub_row(db, owner.id, status="CANCELLED")
    cancel_path = f"/v1/billing/subscriptions/{old}/cancel"
    if failure == "a_500_without_an_issue":
        fake_paypal.cancel_queue = [
            (500, {"name": "INTERNAL_SERVER_ERROR", "debug_id": "DEBUG-CANCEL-500"}),
        ]
    elif failure == "a_422_with_another_issue":
        fake_paypal.cancel_queue = [(422, {
            "name": "UNPROCESSABLE_ENTITY",
            "details": [{"issue": "PERMISSION_DENIED",
                         "description": "canary-permission-description"}],
            "debug_id": "DEBUG-CANCEL-PERM",
        })]
    else:
        fake_paypal.unreachable = {cancel_path}
    event = billing_event("BILLING.SUBSCRIPTION.ACTIVATED", old, "ACTIVE",
                          create_time="2026-12-20T11:00:00Z")

    with caplog.at_level("ERROR"):
        answer = post_event(client, event)

    assert answer.status_code == 200, answer.text
    assert answer.json()["result"] == "blocked"
    if failure == "no_answer_at_all":
        assert fake_paypal.cancelled == []
    else:
        assert fake_paypal.cancelled == [cancel_path]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, errors
    assert "Cancelling it at PayPal failed, so cancel it there by hand" in errors[0], errors[0]
    assert "It is already cancelled at PayPal" not in errors[0]
    assert "refund" in errors[0].lower() and "PayPal dashboard" in errors[0]


def test_paypal_error_issue_comes_from_the_details_and_nothing_else_does(caplog):
    """PayPalError.issue is the issue of details[0] when it has PayPal's shape
    (capitals, digits, underscores), else None. Nothing else of an error body
    reaches the message of the exception or the log line of _request."""
    cases = [
        ("paypal-422-shape", ALREADY_CANCELLED_422, "SUBSCRIPTION_STATUS_INVALID"),
        ("no-details", {"name": "INTERNAL_SERVER_ERROR", "debug_id": "DEBUG-NO-DETAILS"}, None),
        ("details-not-a-list", {"details": "invalid", "debug_id": "DEBUG-NOT-LIST"}, None),
        ("empty-details", {"details": [], "debug_id": "DEBUG-EMPTY"}, None),
        ("lowercase-issue", {"details": [{"issue": "subscription_status_invalid"}]}, None),
        ("punctuated-issue", {"details": [{"issue": "SUBSCRIPTION-STATUS-INVALID"}]}, None),
        ("issue-ending-in-a-newline", {"details": [{"issue": "SUBSCRIPTION_STATUS_INVALID\n"}]}, None),
        ("not-json", None, None),
    ]
    for name, body, expected in cases:
        def handler(request: httpx.Request, _body=body) -> httpx.Response:
            if request.url.path == "/v1/oauth2/token":
                return httpx.Response(200, json={"access_token": FAKE_TOKEN, "expires_in": 300})
            if _body is None:
                return httpx.Response(500, text="<html>bad gateway</html>",
                                      headers={"content-type": "text/html"})
            return httpx.Response(422, json=_body)

        paypal = PayPalClient()
        paypal.set_transport(httpx.MockTransport(handler))
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            with pytest.raises(PayPalError) as raised:
                asyncio.run(paypal.cancel_subscription("I-ISSUETEST"))
        exc = raised.value
        assert exc.issue == expected, name
        assert exc.status_code == (500 if body is None else 422), name
        assert exc.debug_id == (body or {}).get("debug_id"), name
        assert str(exc) == (
            f"PayPal call failed (status {exc.status_code}, debug_id {exc.debug_id})"
        ), name
        warnings = [r.getMessage() for r in caplog.records]
        assert len(warnings) == 1, (name, warnings)
        assert f"issue={expected}" in warnings[0], (name, warnings[0])
        for forbidden in ("Invalid subscription status", "semantically incorrect",
                          "bad gateway", "canary-permission-description", "details"):
            assert forbidden not in str(exc), (name, str(exc))
            assert forbidden not in warnings[0], (name, warnings[0])


# --- 4. The checkout reuses a pending subscription of the same period ---

PENDING_APPROVE = "https://www.sandbox.paypal.com/webapps/billing/subscriptions?ba_token=BA-"


def test_checkout_answers_with_the_pending_subscription_of_the_same_period_and_creates_nothing(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id, period="monthly")
    act_as(owner)

    resp = create(client, "monthly")

    assert resp.status_code == 201, resp.text
    assert resp.json() == {
        "subscription_id": pending, "period": "monthly", "status": "APPROVAL_PENDING",
        "approve_url": PENDING_APPROVE + pending,
    }
    assert fake_paypal.fetched == [pending]
    assert fake_paypal.created == []
    assert fake_paypal.cancelled == []
    assert sub_status(db, pending) == "APPROVAL_PENDING"


def test_checkout_for_another_period_retires_the_pending_one_and_creates_a_new_one(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id, period="monthly")
    act_as(owner)

    resp = create(client, "yearly")

    assert resp.status_code == 201, resp.text
    assert resp.json()["subscription_id"] != pending
    assert resp.json()["period"] == "yearly"
    assert fake_paypal.fetched == []
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{pending}/cancel"]
    assert len(fake_paypal.created) == 1
    assert sub_status(db, pending) == "CANCELLED"


def test_checkout_creates_a_new_one_when_paypal_gives_no_approve_link_for_the_pending_one(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id)
    act_as(owner)
    fake_paypal.get_approve_host = None

    resp = create(client)

    assert resp.status_code == 201, resp.text
    assert resp.json()["subscription_id"] != pending
    assert "approve_url" in resp.json()
    assert fake_paypal.fetched == [pending]
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{pending}/cancel"]
    assert len(fake_paypal.created) == 1


def test_checkout_creates_a_new_one_when_paypal_cannot_fetch_the_pending_one(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id)
    act_as(owner)
    fake_paypal.unreachable.add(f"/v1/billing/subscriptions/{pending}")

    resp = create(client)

    assert resp.status_code == 201, resp.text
    assert resp.json()["subscription_id"] != pending
    assert fake_paypal.cancelled == [f"/v1/billing/subscriptions/{pending}/cancel"]
    assert len(fake_paypal.created) == 1


def test_checkout_answers_409_when_paypal_already_holds_the_pending_one_as_paying(
    client, seed, configured, fake_paypal,
):
    """The buyer approved, and the ACTIVATED event has not landed. PayPal holds the
    subscription as ACTIVE and gives no approve link: the checkout must not cancel
    a subscription that is already paying, and starts no second one."""
    db = seed.db
    owner = seed.user()
    pending = sub_row(db, owner.id)
    act_as(owner)
    fake_paypal.held_status = "ACTIVE"

    resp = create(client)

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "already_subscribed"
    assert fake_paypal.cancelled == []
    assert fake_paypal.created == []
    assert sub_status(db, pending) == "APPROVAL_PENDING"


# ---------------------------------------------------------------------------
# Fix round 2, the rest: the webhook log line and its limit, the billing object, the setup output
# ---------------------------------------------------------------------------

# --- 5. A rejected webhook logs the verification status only ---

def test_rejected_webhook_logs_the_verification_status_and_never_the_event_id(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_row(db, owner.id)
    fake_paypal.verify_status = "FAILURE"

    with caplog.at_level("WARNING"):
        resp = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", "I-UNKNOWN", "ACTIVE",
                                                event_id="WH-UNVERIFIED-EVENT-ID"))

    assert resp.status_code == 400
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("verification_status=FAILURE" in line for line in warnings), warnings
    assert not any("WH-UNVERIFIED-EVENT-ID" in line for line in warnings), warnings

# --- 6. The webhook is rate limited per IP ---

def test_webhook_is_limited_per_ip_and_paypal_is_not_asked_to_verify_over_the_limit(
    client, seed, configured, fake_paypal, monkeypatch,
):
    monkeypatch.setattr(rate_limit, "WEBHOOK_POSTS_PER_MINUTE", 3)
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    headers = {**WH_HEADERS, **unique_ip()}
    content = json.dumps(billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    answers = [post_webhook(client, content, headers).status_code for _ in range(4)]

    assert answers == [200, 200, 200, 429]
    assert len(fake_paypal.postbacks) == 3
    # Another address has a bucket of its own.
    assert post_webhook(client, content, {**WH_HEADERS, **unique_ip()}).status_code == 200

class _ClientThatRaisesWhenQueried:
    """Stands for a database without the billing tables: any query raises."""

    def table(self, *args, **kwargs):
        raise RuntimeError("relation paypal_subscriptions does not exist")


# --- 7. The billing object without a query when billing is not configured ---

NONE_BILLING = {"available": False, "status": "none", "period": None, "since": None, "manage_url": None}


def test_account_billing_without_billing_configured_answers_none_without_a_query(seed, monkeypatch):
    for name in ("paypal_client_id", "paypal_client_secret"):
        monkeypatch.setattr(settings, name, "")

    assert asyncio.run(account_billing(_ClientThatRaisesWhenQueried(), "any-user")) == NONE_BILLING


def test_account_of_a_database_without_the_billing_tables_still_answers_200(client, seed, monkeypatch):
    """Billing is not configured and the query would raise: the account answers, and says none."""
    for name in ("paypal_client_id", "paypal_client_secret"):
        monkeypatch.setattr(settings, name, "")
    owner = seed.user()
    act_as(owner)

    resp = client.get("/api/account")

    assert resp.status_code == 200, resp.text
    assert resp.json()["billing"] == NONE_BILLING

# --- 8. The setup command says what it obtained and where it stopped ---

def test_setup_failure_prints_the_ids_obtained_so_far_and_names_the_step(configured, monkeypatch, fake_paypal, capsys):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id", "paypal_webhook_id"):
        monkeypatch.setattr(settings, name, "")
    fake_paypal.fail_plan_periods = {"YEAR"}

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == ["PAYPAL_PRODUCT_ID=PROD-FAKE1", "PAYPAL_PLAN_MONTHLY_ID=P-FAKE-MONTHLY"]
    assert "yearly plan" in err
    assert "HTTP 422" in err and "DEBUG-FAKE-PLAN" in err
    assert "Nothing else was changed" not in err


def test_setup_prints_that_paypals_answer_had_no_id(configured, monkeypatch, fake_paypal, capsys):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id", "paypal_webhook_id"):
        monkeypatch.setattr(settings, name, "")
    fake_paypal.answer_without_id = True

    code = run_setup("--webhook-url", SETUP_URL)

    assert code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "no id" in err and "product" in err


# ---------------------------------------------------------------------------
# 9. Refunds and reversals: the event shapes captured on the real PayPal sandbox
#    on 19 Dec 2026 (PAYMENT.SALE.COMPLETED, PAYMENT.SALE.REFUNDED), and the
#    documented shape of PAYMENT.SALE.REVERSED
# ---------------------------------------------------------------------------

SALE_EVENT_TIME = "2026-12-19T09:43:05.183Z"
SALE_TIME = "2026-12-19T09:43:01Z"


def sale_completed(sub_id: str, sale_id: str, *, total: str = "9.00", event_id: str | None = None,
                   create_time: str = SALE_EVENT_TIME, sale_at: str = SALE_TIME) -> dict:
    """PAYMENT.SALE.COMPLETED as PayPal sent it: the resource is the sale."""
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "sale",
        "event_type": "PAYMENT.SALE.COMPLETED",
        "summary": f"Payment completed for $ {Decimal(total)} USD",
        "resource": {
            "id": sale_id,
            "state": "completed",
            "amount": {"total": total, "currency": "USD", "details": {"subtotal": total}},
            "payment_mode": "INSTANT_TRANSFER",
            "transaction_fee": {"value": "0.61", "currency": "USD"},
            "invoice_number": "",
            "billing_agreement_id": sub_id,
            "create_time": sale_at,
            "update_time": sale_at,
        },
    }


def sale_refunded(sale_id: str, *, amount: str = "1.00", total_refunded: str = "1.00",
                  refund_id: str | None = None, event_id: str | None = None,
                  create_time: str = "2026-12-19T09:43:53.708Z",
                  refunded_at: str = "2026-12-19T09:43:49Z") -> dict:
    """PAYMENT.SALE.REFUNDED as PayPal sent it: the resource is the refund."""
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "refund",
        "event_type": "PAYMENT.SALE.REFUNDED",
        "summary": f"A $ {Decimal(amount)} USD sale payment was refunded",
        "resource": {
            "id": refund_id or f"REFUND-{tag().upper()}",
            "state": "completed",
            "amount": {"total": amount, "currency": "USD"},
            "refund_from_received_amount": {"value": amount, "currency": "USD"},
            "refund_from_transaction_fee": {"value": "0.00", "currency": "USD"},
            "total_refunded_amount": {"value": total_refunded, "currency": "USD"},
            "refund_to_payer": {"value": amount, "currency": "USD"},
            "invoice_number": "",
            "sale_id": sale_id,
            "create_time": refunded_at,
            "update_time": refunded_at,
            "refund_reason_code": "REFUND",
        },
    }


def sale_reversed(sale_id: str, *, sub_id: str | None = None, total: str = "9.00",
                  event_id: str | None = None, create_time: str = "2026-12-19T09:50:00.000Z",
                  sale_at: str = SALE_TIME) -> dict:
    """PAYMENT.SALE.REVERSED as PayPal's payments v1 documentation describes the
    sale: its id, amount, state, reason_code, an optional billing_agreement_id,
    create_time and parent_payment."""
    resource = {
        "id": sale_id,
        "state": "reversed",
        "amount": {"total": total, "currency": "USD"},
        "reason_code": "CHARGEBACK",
        "create_time": sale_at,
        "update_time": "2026-12-19T09:50:00Z",
        "parent_payment": sale_id,
    }
    if sub_id is not None:
        resource["billing_agreement_id"] = sub_id
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "sale",
        "event_type": "PAYMENT.SALE.REVERSED",
        "summary": "A sale was reversed",
        "resource": resource,
    }


def capture_refunded(sale_id: str, *, amount: str = "1.00", total_refunded: str = "1.00",
                     refund_id: str | None = None, event_id: str | None = None,
                     create_time: str = "2026-12-19T09:43:53.708Z",
                     refunded_at: str = "2026-12-19T09:43:49Z",
                     with_up_link: bool = True, with_running_total: bool = True) -> dict:
    """PAYMENT.CAPTURE.REFUNDED in the exact shape of the two real sandbox
    events of 20 Dec 2026: the resource is the refund of PayPal's payments v2.
    The sale it names is the capture of the link with rel "up", and PayPal's
    refunded total so far is seller_payable_breakdown.total_refunded_amount.
    The ids are made here and the payer is merchant@example.com: nothing from
    the real sandbox events is kept."""
    event_id = event_id or f"WH-{tag().upper()}"
    resource = {
        "id": refund_id or f"REFUND-{tag().upper()}",
        "amount": {"currency_code": "USD", "value": amount},
        "note_to_payer": "",
        "seller_payable_breakdown": {
            "gross_amount": {"currency_code": "USD", "value": amount},
            "paypal_fee": {"currency_code": "USD", "value": "0.00"},
            "net_amount": {"currency_code": "USD", "value": amount},
        },
        "status": "COMPLETED",
        "create_time": refunded_at,
        "update_time": refunded_at,
        "payer": {"email_address": "merchant@example.com", "merchant_id": f"SHOP-{tag().upper()}"},
    }
    if with_running_total:
        resource["seller_payable_breakdown"]["total_refunded_amount"] = {
            "currency_code": "USD", "value": total_refunded,
        }
    links = [{"href": f"https://api.sandbox.paypal.com/v2/payments/refunds/{resource['id']}",
              "rel": "self", "method": "GET"}]
    if with_up_link:
        links.append({"href": f"https://api.sandbox.paypal.com/v2/payments/captures/{sale_id}",
                      "rel": "up", "method": "GET"})
    resource["links"] = links
    return {
        "id": event_id,
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "refund",
        "resource_version": "2.0",
        "event_type": "PAYMENT.CAPTURE.REFUNDED",
        "summary": f"A $ {Decimal(amount)} USD capture payment was refunded",
        "resource": resource,
        "links": [
            {"href": f"https://api.sandbox.paypal.com/v1/notifications/webhooks-events/{event_id}",
             "rel": "self", "method": "GET"},
            {"href": f"https://api.sandbox.paypal.com/v1/notifications/webhooks-events/{event_id}/resend",
             "rel": "resend", "method": "POST"},
        ],
    }


def capture_reversed(sale_id: str, *, total: str = "9.00", event_id: str | None = None,
                     create_time: str = "2026-12-19T09:50:00.000Z",
                     reversed_at: str = "2026-12-19T09:50:00Z") -> dict:
    """PAYMENT.CAPTURE.REVERSED as PayPal's payments v2 documents the capture:
    its id, status, amount, create_time, update_time and links. The sandbox
    cannot send this event: the shape comes from PayPal's documentation and a
    real capture object, not from a live event."""
    return {
        "id": event_id or f"WH-{tag().upper()}",
        "event_version": "1.0",
        "create_time": create_time,
        "resource_type": "capture",
        "resource_version": "2.0",
        "event_type": "PAYMENT.CAPTURE.REVERSED",
        "summary": "A payment capture was reversed",
        "resource": {
            "id": sale_id,
            "status": "COMPLETED",
            "amount": {"currency_code": "USD", "value": total},
            "create_time": reversed_at,
            "update_time": reversed_at,
            "links": [{"href": f"https://api.sandbox.paypal.com/v2/payments/captures/{sale_id}",
                       "rel": "self", "method": "GET"}],
        },
    }


def paying_subscription(db, owner) -> str:
    """An active subscription on a Pro account."""
    set_plan(db, owner.id, "pro")
    return sub_row(db, owner.id, status="ACTIVE")


def sales_of(db, sub_id: str) -> list[dict]:
    return db.table("paypal_sales").select("id, subscription_id, amount_value, currency, sale_at") \
        .eq("subscription_id", sub_id).order("created_at").execute().data


def cancel_path(sub_id: str) -> str:
    return f"/v1/billing/subscriptions/{sub_id}/cancel"


def test_a_sale_event_applies_once_and_its_sale_is_recorded_once(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    event = sale_completed(sub_id, sale_id)

    assert post_event(client, event).json()["result"] == "applied"
    assert post_event(client, event).json()["result"] == "duplicate"

    assert [sale["id"] for sale in sales_of(db, sub_id)] == [sale_id]


# --- R8: the sale is on record whatever apply_paypal_event answered ---


def test_r8_activated_first_then_a_sale_with_an_earlier_create_time_is_stale_and_on_record(client, seed, configured, fake_paypal):
    """Seen twice on the real sandbox: the SALE event comes after the ACTIVATED
    event and was created before it."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id)
    act_as(owner)
    activated = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE",
                                                 create_time="2026-12-19T09:44:00.000Z"))
    assert activated.json()["result"] == "applied"
    sale_id = f"SALE-{tag().upper()}"

    resp = post_event(client, sale_completed(sub_id, sale_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "stale"
    # The sale is on record whatever apply_paypal_event answered, with its amount and its time.
    sales = sales_of(db, sub_id)
    assert [(sale["id"], Decimal(str(sale["amount_value"])), sale["currency"]) for sale in sales] == [(sale_id, Decimal("9.00"), "USD")]
    assert datetime.fromisoformat(str(sales[0]["sale_at"])) == datetime(2026, 12, 19, 9, 43, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("value, ends", [("true", True), ("false", False), ("", True)])
def test_the_refund_setting_is_true_or_false_and_unset_is_the_default(monkeypatch, value, ends):
    """Security review L-4. A typo, or `True`, `1`, `yes`, used to start the app with the rule off and nobody learned of it. Now the app starts only with the setting unset, `true` or `false`; unset is the default, on."""
    monkeypatch.setattr(settings, "paypal_full_refund_ends_pro", value)

    assert settings.full_refund_ends_pro is ends
    assert Settings(paypal_full_refund_ends_pro=value).full_refund_ends_pro is ends


@pytest.mark.parametrize("value", ["True", "TRUE", "1", "yes", "on", "ture", "flase", "false "])
def test_any_other_refund_setting_refuses_to_start_and_names_the_setting_and_its_value(value):
    with pytest.raises(ValidationError) as refused:
        Settings(paypal_full_refund_ends_pro=value)

    errors = refused.value.errors()
    assert len(errors) == 1
    assert "PAYPAL_FULL_REFUND_ENDS_PRO" in errors[0]["msg"] and repr(value) in errors[0]["msg"]


@pytest.mark.parametrize("value", ["0", "-5", 0, -5])
def test_a_webhook_ceiling_below_one_refuses_to_start(value):
    """Security review Low-2. A ceiling of 0 or less started the app and then answered `503 webhook_busy` to almost every webhook. The app refuses to start on a value below 1, like the refund setting does."""
    with pytest.raises(ValidationError) as refused:
        Settings(paypal_webhook_posts_per_minute=value)

    errors = refused.value.errors()
    assert len(errors) == 1
    assert "PAYPAL_WEBHOOK_POSTS_PER_MINUTE" in errors[0]["msg"]


@pytest.mark.parametrize("value", ["1", 600])
def test_a_webhook_ceiling_of_one_or_more_starts(value):
    assert Settings(paypal_webhook_posts_per_minute=value).paypal_webhook_posts_per_minute == int(value)


CANARY_SECRET = "CANARY-SECRET-" + "ab12cd34" * 6 + "-TAIL-7c1b9e2d4f6a8b0c"


@pytest.mark.parametrize("name, command", [
    ("setup-command", [sys.executable, "-m", "app.billing.setup",
                       "--webhook-url", "https://example.com/api/webhooks/paypal"]),
    ("api-start", [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"]),
])
def test_a_live_lock_refusal_prints_no_part_of_the_secret(name, command):
    """QA m2 and security review Low-4. The live lock and the PAYPAL_ENV check sat on the whole settings object, so pydantic's own output printed the end of its input dict, and with live keys the client secret is the last setting given: its last characters reached the console. The refusal prints the messages only."""
    env = dict(os.environ)
    env.pop("PAYPAL_ALLOW_LIVE", None)  # the lock missing
    env.update({
        "PAYPAL_ENV": "live",
        "PAYPAL_CLIENT_ID": "CANARY-CLIENT-ID",
        "PAYPAL_CLIENT_SECRET": CANARY_SECRET,
    })
    run = subprocess.run(command, capture_output=True, text=True,
                         cwd=Path(__file__).resolve().parents[1], env=env, timeout=120)
    out = run.stdout + run.stderr

    assert run.returncode != 0, out
    # The refusal happened, and says why.
    assert "PAYPAL_ENV=live needs PAYPAL_ALLOW_LIVE=true" in out, out
    # No part of the secret is in the output, and none of pydantic's input is either.
    assert CANARY_SECRET not in out, out
    assert CANARY_SECRET[-18:] not in out, out
    assert "input_value" not in out, out


# --- R1 to R3: a partial refund changes nothing; a full refund ends Pro ---

def test_r1_partial_refund_changes_nothing(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"

    resp = post_event(client, sale_refunded(sale_id, amount="1.00", total_refunded="1.00"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []


def test_r2_full_refund_ends_pro_cancels_the_subscription_and_applies_once(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    sale_event_id = f"WH-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id, event_id=sale_event_id)).json()["result"] == "applied"
    refund = sale_refunded(sale_id, amount="9.00", total_refunded="9.00", create_time="2026-12-19T09:44:30.192Z")

    with caplog.at_level("INFO"):
        resp = post_event(client, refund)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert account_plan_and_limit(client) == ("free", FREE_LIMIT)
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    assert event_ids(db) == [sale_event_id, refund["id"]]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(sub_id in line and sale_id in line for line in infos), infos

    # The same event again: a replay is a duplicate, and PayPal is not called a second time.
    again = post_event(client, refund)

    assert again.status_code == 200, again.text
    assert again.json()["result"] == "duplicate"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    assert event_ids(db) == [sale_event_id, refund["id"]]


def test_r3_second_partial_refund_whose_total_reaches_the_sale_ends_pro(client, seed, configured, fake_paypal):
    """Two partial refunds: 1.00, then 8.00, which brings PayPal's total to the 9.00 of the sale."""
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    first = post_event(client, sale_refunded(sale_id, amount="1.00", total_refunded="1.00"))
    assert first.json()["result"] == "ignored"

    second = post_event(client, sale_refunded(sale_id, amount="8.00", total_refunded="9.00",
                                              create_time="2026-12-19T09:44:30.192Z", refunded_at="2026-12-19T09:44:25Z"))

    assert second.status_code == 200, second.text
    assert second.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert account_plan_and_limit(client) == ("free", FREE_LIMIT)
    assert fake_paypal.cancelled == [cancel_path(sub_id)]


# --- R4 to R6: what is not a full refund of the current period, and the setting off ---

def test_r4_full_refund_of_an_older_sale_changes_nothing(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    older, newer = f"SALE-{tag().upper()}", f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, older, create_time=SALE_EVENT_TIME, sale_at=SALE_TIME)) \
        .json()["result"] == "applied"
    later_sale = "2027-01-19T09:43:01Z"
    assert post_event(client, sale_completed(sub_id, newer, create_time="2027-01-19T09:43:05.183Z",
                                             sale_at=later_sale)).json()["result"] == "applied"

    resp = post_event(client, sale_refunded(older, amount="9.00", total_refunded="9.00",
                                            create_time="2027-01-19T10:00:00.000Z", refunded_at="2027-01-19T09:59:00Z"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    assert [sale["id"] for sale in sales_of(db, sub_id)] == [older, newer]


def test_r5_refund_of_a_sale_not_on_record_is_ignored_with_a_warning(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    unknown_sale = f"SALE-{tag().upper()}"

    with caplog.at_level("WARNING"):
        resp = post_event(client, sale_refunded(unknown_sale, amount="9.00", total_refunded="9.00"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and unknown_sale in warnings[0], warnings
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    assert sales_of(db, sub_id) == []


def test_r6_with_the_setting_off_a_full_refund_changes_nothing(client, seed, configured, fake_paypal, monkeypatch):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    monkeypatch.setattr(settings, "paypal_full_refund_ends_pro", "false")

    resp = post_event(client, sale_refunded(sale_id, amount="9.00", total_refunded="9.00"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []


# --- R7: a refund that ends Pro keeps the data ---

def test_r7_a_refund_that_ends_pro_keeps_every_share_readable_and_refuses_new_uploads(
    client, seed, configured, fake_paypal,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    body = "<h1>a file well over the free plan</h1>"
    share = seed.share(owner, body=body)
    db.table("shares").update({"file_size": 1_500_000_000}).eq("id", share["id"]).execute()
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    before = client.get("/api/account").json()
    assert (before["plan"], before["storage_limit_bytes"], before["storage_used_bytes"]) == (
        "pro", PRO_LIMIT, 1_500_000_000,
    )

    resp = post_event(client, sale_refunded(sale_id, amount="9.00", total_refunded="9.00"))

    assert resp.json()["result"] == "applied"
    # The share row and its object are untouched.
    row = db.table("shares").select("file_size, storage_path").eq("id", share["id"]).execute().data[0]
    assert row["file_size"] == 1_500_000_000
    assert db.storage.from_("html-files").download(share["storage_path"]) == body.encode()
    content = client.get(f"/api/shares/{share['slug']}/content", headers=unique_ip())
    assert content.status_code == 200, content.text
    assert content.json()["content"] == body
    # The account is Free, over the limit, and everything still counts.
    after = client.get("/api/account").json()
    assert (after["plan"], after["storage_limit_bytes"], after["storage_used_bytes"]) == (
        "free", FREE_LIMIT, 1_500_000_000,
    )
    # Each new upload is refused and stores nothing.
    shares_before, used_before = _share_count(db, owner.id), used_of(db, owner.id)
    refused = client.post("/api/publish", json={"content": "<h1>new</h1>"}, headers=unique_ip())

    assert refused.status_code == 413, refused.text
    assert refused.json()["detail"]["code"] == "storage_limit"
    assert _share_count(db, owner.id) == shares_before
    assert used_of(db, owner.id) == used_before


# --- R9: the setup command subscribes the refund and reversal events and corrects an older webhook ---

def test_r9_setup_subscribes_the_refund_and_reversal_events_and_corrects_a_webhook_that_lacks_them(
    configured, monkeypatch, fake_paypal,
):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id"):
        monkeypatch.setattr(settings, name, "")
    older = [t for t in PROCESSED_EVENT_TYPES if t not in ("PAYMENT.SALE.REFUNDED", "PAYMENT.SALE.REVERSED")]
    fake_paypal.webhooks["WEBHOOK-OLDER"] = {
        "id": "WEBHOOK-OLDER", "url": SETUP_URL, "event_types": [{"name": t} for t in older],
    }
    monkeypatch.setattr(settings, "paypal_webhook_id", "WEBHOOK-OLDER")

    assert run_setup("--webhook-url", SETUP_URL) == 0

    names = [e["name"] for e in fake_paypal.webhooks["WEBHOOK-OLDER"]["event_types"]]
    assert names == list(PROCESSED_EVENT_TYPES)
    assert "PAYMENT.SALE.REFUNDED" in names and "PAYMENT.SALE.REVERSED" in names
    assert "PAYMENT.CAPTURE.REFUNDED" in names and "PAYMENT.CAPTURE.REVERSED" in names
    assert fake_paypal.patches == [
        {"id": "WEBHOOK-OLDER", "ops": [{"op": "replace", "path": "/event_types",
                                          "value": [{"name": t} for t in PROCESSED_EVENT_TYPES]}]},
    ]


# The ten events PayPal's webhook was subscribed to before the v2 capture
# events were handled: what a webhook created before this change has.
TEN_OLD_EVENTS = (
    "BILLING.SUBSCRIPTION.CREATED",
    "BILLING.SUBSCRIPTION.ACTIVATED",
    "BILLING.SUBSCRIPTION.UPDATED",
    "BILLING.SUBSCRIPTION.CANCELLED",
    "BILLING.SUBSCRIPTION.SUSPENDED",
    "BILLING.SUBSCRIPTION.EXPIRED",
    "BILLING.SUBSCRIPTION.PAYMENT.FAILED",
    "PAYMENT.SALE.COMPLETED",
    "PAYMENT.SALE.REFUNDED",
    "PAYMENT.SALE.REVERSED",
)


def test_r9b_the_setup_command_corrects_a_webhook_that_has_the_ten_old_events(
    configured, monkeypatch, fake_paypal,
):
    """A webhook subscribed to exactly the ten old events must be patched to the
    twelve of PROCESSED_EVENT_TYPES: the setup command subscribes a webhook to
    exactly WEBHOOK_EVENT_TYPES and corrects one that differs."""
    fake_paypal.webhooks["WEBHOOK-OLDER"] = {
        "id": "WEBHOOK-OLDER", "url": SETUP_URL,
        "event_types": [{"name": t} for t in TEN_OLD_EVENTS],
    }
    monkeypatch.setattr(settings, "paypal_webhook_id", "WEBHOOK-OLDER")

    assert run_setup("--webhook-url", SETUP_URL) == 0

    names = [e["name"] for e in fake_paypal.webhooks["WEBHOOK-OLDER"]["event_types"]]
    assert names == list(PROCESSED_EVENT_TYPES)
    assert len(names) == 12
    assert fake_paypal.patches == [
        {"id": "WEBHOOK-OLDER", "ops": [{"op": "replace", "path": "/event_types",
                                          "value": [{"name": t} for t in PROCESSED_EVENT_TYPES]}]},
    ]


# --- R10: no payer data and no refund body in a table or a log line ---

def test_r10_no_payer_data_and_no_refund_body_reaches_a_table_or_a_log(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id, refund_id = f"SALE-{tag().upper()}", f"REFUND-{tag().upper()}"
    sale = sale_completed(sub_id, sale_id)
    sale["resource"]["payer"] = {"email_address": f"buyer-{tag()}@example.com", "payer_id": "PAYERFAKE9"}
    canary_invoice = f"INV-{tag().upper()}"
    sale["resource"]["invoice_number"] = canary_invoice
    refund = sale_refunded(sale_id, refund_id=refund_id, amount="9.00", total_refunded="9.00")
    refund["resource"]["invoice_number"] = canary_invoice
    refund["resource"]["note"] = "buyer-personal@example.com"

    with caplog.at_level("DEBUG"):
        assert post_event(client, sale).json()["result"] == "applied"
        assert post_event(client, refund).json()["result"] == "applied"

    assert sub_status(db, sub_id) == "CANCELLED"
    payer_or_body = ("buyer-personal@example.com", "PAYERFAKE9", canary_invoice, "total_refunded_amount",
                     "refund_to_payer", "refund_reason_code", "REFUND\"")
    assert _db_text_hits(list(payer_or_body)) == []
    log_text = _all_log_text(caplog)
    for needle in (*payer_or_body, "transaction_fee", "INSTANT_TRANSFER"):
        assert needle not in log_text, needle
    # What the log does hold: the ids.
    assert sale_id in log_text and sub_id in log_text


# --- R11 to R15: a reversal is handled like a full refund of that sale ---

def test_r11_reversal_of_the_newest_sale_of_a_live_subscription_ends_pro_and_applies_once(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    event = sale_reversed(sale_id)

    with caplog.at_level("INFO"):
        resp = post_event(client, event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert account_plan_and_limit(client) == ("free", FREE_LIMIT)
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(sub_id in line and sale_id in line for line in infos), infos

    again = post_event(client, event)

    assert again.status_code == 200, again.text
    assert again.json()["result"] == "duplicate"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]


def test_r12_reversal_of_an_older_sale_changes_nothing(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    older, newer = f"SALE-{tag().upper()}", f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, older)).json()["result"] == "applied"
    assert post_event(client, sale_completed(sub_id, newer, create_time="2027-01-19T09:43:05.183Z",
                                             sale_at="2027-01-19T09:43:01Z")).json()["result"] == "applied"

    resp = post_event(client, sale_reversed(older, create_time="2027-01-19T10:00:00.000Z"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []


def test_r13_with_the_setting_off_a_reversal_changes_nothing(client, seed, configured, fake_paypal, monkeypatch):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    monkeypatch.setattr(settings, "paypal_full_refund_ends_pro", "false")

    resp = post_event(client, sale_reversed(sale_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []


def test_r14_reversal_of_a_sale_not_on_record_that_cannot_be_recorded_is_ignored_with_a_warning(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    unknown_sale = f"SALE-{tag().upper()}"

    with caplog.at_level("WARNING"):
        resp = post_event(client, sale_reversed(unknown_sale))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and unknown_sale in warnings[0], warnings
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    assert sales_of(db, sub_id) == []


def test_a_reversal_of_a_sale_not_on_record_is_recorded_from_the_event(client, seed, configured, fake_paypal):
    """The event carries billing_agreement_id and an amount: the sale is put on record from it."""
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"

    resp = post_event(client, sale_reversed(sale_id, sub_id=sub_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert [sale["id"] for sale in sales_of(db, sub_id)] == [sale_id]
    assert sub_status(db, sub_id) == "CANCELLED"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]


def test_r15_a_new_webhook_is_subscribed_to_the_reversal_and_the_refund_events(configured, monkeypatch, fake_paypal):
    for name in ("paypal_product_id", "paypal_plan_monthly_id", "paypal_plan_yearly_id", "paypal_webhook_id"):
        monkeypatch.setattr(settings, name, "")

    assert run_setup("--webhook-url", SETUP_URL) == 0

    names = [e["name"] for e in next(iter(fake_paypal.webhooks.values()))["event_types"]]
    assert "PAYMENT.SALE.REFUNDED" in names
    assert "PAYMENT.SALE.REVERSED" in names
    assert "PAYMENT.CAPTURE.REFUNDED" in names
    assert "PAYMENT.CAPTURE.REVERSED" in names


# ---------------------------------------------------------------------------
# R16 to R23: PayPal's v2 capture events follow the same rules
#
# A refund made with POST /v2/payments/captures/{id}/refund (the v2 call) makes
# PayPal send PAYMENT.CAPTURE.REFUNDED, and a reversal of a capture sends
# PAYMENT.CAPTURE.REVERSED. The refund shape below is the shape of the two real
# sandbox events of 20 Dec 2026; the reversal shape comes from PayPal's
# documentation and a real capture object (the sandbox cannot send it).
# ---------------------------------------------------------------------------

def test_r16_a_full_v2_refund_of_the_newest_sale_of_a_live_subscription_ends_pro(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    sale_event_id = f"WH-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id, event_id=sale_event_id)).json()["result"] == "applied"
    refund = capture_refunded(sale_id, amount="9.00", total_refunded="9.00",
                              create_time="2026-12-19T09:44:30.192Z")

    with caplog.at_level("INFO"):
        resp = post_event(client, refund)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert account_plan_and_limit(client) == ("free", FREE_LIMIT)
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    assert event_ids(db) == [sale_event_id, refund["id"]]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(sub_id in line and sale_id in line and "paid back whole" in line for line in infos), infos

    # The same event again: a replay is a duplicate, and PayPal is not called a second time.
    again = post_event(client, refund)

    assert again.status_code == 200, again.text
    assert again.json()["result"] == "duplicate"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    assert event_ids(db) == [sale_event_id, refund["id"]]


def test_r17_a_partial_v2_refund_changes_nothing(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    sale_event_id = f"WH-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id, event_id=sale_event_id)).json()["result"] == "applied"

    with caplog.at_level("INFO"):
        resp = post_event(client, capture_refunded(sale_id, amount="1.00", total_refunded="1.00"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    # The refund is ignored, so only the sale's event is on record.
    assert event_ids(db) == [sale_event_id]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("paid back in part only" in line for line in infos), infos


def test_r18_a_full_v2_refund_of_an_older_sale_changes_nothing(client, seed, configured, fake_paypal, caplog):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    older, newer = f"SALE-{tag().upper()}", f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, older, create_time=SALE_EVENT_TIME, sale_at=SALE_TIME)) \
        .json()["result"] == "applied"
    assert post_event(client, sale_completed(sub_id, newer, create_time="2027-01-19T09:43:05.183Z",
                                             sale_at="2027-01-19T09:43:01Z")).json()["result"] == "applied"

    with caplog.at_level("INFO"):
        resp = post_event(client, capture_refunded(older, amount="9.00", total_refunded="9.00",
                                                   create_time="2027-01-19T10:00:00.000Z"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    assert [sale["id"] for sale in sales_of(db, sub_id)] == [older, newer]
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any(older in line and "is not the newest sale of a live subscription" in line for line in infos), infos


@pytest.mark.parametrize("setting, closes", [(None, True), ("true", True), ("false", False)])
def test_r19_a_v2_reversal_follows_the_setting(client, seed, configured, fake_paypal, monkeypatch, setting, closes):
    """A reversal of a capture is whole, and follows PAYPAL_FULL_REFUND_ENDS_PRO
    like a v1 reversal: unset (the default) and `true` close the subscription;
    `false` changes nothing."""
    if setting is not None:
        monkeypatch.setattr(settings, "paypal_full_refund_ends_pro", setting)
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"

    resp = post_event(client, capture_reversed(sale_id))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == ("applied" if closes else "ignored")
    assert sub_status(db, sub_id) == ("CANCELLED" if closes else "ACTIVE")
    assert account_plan_and_limit(client) == (("free", FREE_LIMIT) if closes else ("pro", PRO_LIMIT))
    assert fake_paypal.cancelled == ([cancel_path(sub_id)] if closes else [])


def test_r20_a_v2_event_for_an_id_not_on_record_is_ignored_with_one_warning_and_no_row(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    unknown_capture = f"SALE-{tag().upper()}"
    unknown_reversed = f"SALE-{tag().upper()}"

    with caplog.at_level("WARNING"):
        refunded = post_event(client, capture_refunded(unknown_capture, amount="9.00", total_refunded="9.00"))
    refunded_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    caplog.clear()
    with caplog.at_level("WARNING"):
        reversed_ = post_event(client, capture_reversed(unknown_reversed))
    reversed_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]

    assert refunded.status_code == 200, refunded.text
    assert reversed_.status_code == 200, reversed_.text
    assert refunded.json()["result"] == "ignored"
    assert reversed_.json()["result"] == "ignored"
    assert len(refunded_warnings) == 1 and unknown_capture in refunded_warnings[0], refunded_warnings
    assert len(reversed_warnings) == 1 and unknown_reversed in reversed_warnings[0], reversed_warnings
    assert "PAYMENT.CAPTURE.REVERSED" in reversed_warnings[0]
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    assert sales_of(db, sub_id) == []
    assert event_ids(db) == []


def test_r21_a_v2_refund_without_an_up_link_or_without_a_running_total_is_ignored_with_one_warning(
    client, seed, configured, fake_paypal, caplog,
):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    sale_event_id = f"WH-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id, event_id=sale_event_id)).json()["result"] == "applied"

    with caplog.at_level("WARNING"):
        without_link = post_event(client, capture_refunded(sale_id, amount="9.00", total_refunded="9.00",
                                                           with_up_link=False))
    link_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    caplog.clear()
    with caplog.at_level("WARNING"):
        without_total = post_event(client, capture_refunded(sale_id, amount="9.00", total_refunded="9.00",
                                                            with_running_total=False))
    total_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]

    assert without_link.status_code == 200, without_link.text
    assert without_link.json()["result"] == "ignored"
    assert without_total.status_code == 200, without_total.text
    assert without_total.json()["result"] == "ignored"
    assert len(link_warnings) == 1 and len(total_warnings) == 1, (link_warnings, total_warnings)
    assert plan_of(db, owner.id) == "pro"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert fake_paypal.cancelled == []
    # Both refunds are ignored, so only the sale's event is on record.
    assert event_ids(db) == [sale_event_id]


def test_r23_apply_paypal_event_closes_for_a_capture_refund_older_than_the_last_event(seed):
    """The database rule of H3 covers the v2 family too: a PAYMENT.CAPTURE.REFUNDED
    close applies even when its create_time is older than the row's
    last_event_at, and the row's clock does not go back for it."""
    db = seed.db
    owner = seed.user()
    sub_id = sub_row(db, owner.id, status="ACTIVE")
    set_plan(db, owner.id, "pro")
    assert apply(db, f"WH-{tag()}", "BILLING.SUBSCRIPTION.UPDATED", sub_id, "ACTIVE",
                 "2026-12-19T11:05:00Z") == "applied"

    assert apply(db, f"WH-{tag()}", "PAYMENT.CAPTURE.REFUNDED", sub_id, "CANCELLED",
                 "2026-12-19T11:03:00Z") == "applied"

    assert sub_status(db, sub_id) == "CANCELLED"
    assert plan_of(db, owner.id) == "free"
    last = run_sql("SELECT last_event_at FROM paypal_subscriptions WHERE id = $1", sub_id)
    assert last[0]["last_event_at"] == datetime(2026, 12, 19, 11, 5, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Hardening round (19 Dec 2026): what the security review and the QA report of
# PR #41 left open. H1 and H2: a bad body is a 400, never a crash. H3: a full
# refund or a reversal is never refused for the order of events. H6: the plan
# is not written from rows another event is changing. H7: the webhook has one
# ceiling over all addresses together.
# ---------------------------------------------------------------------------

NESTED = b"[" * 50_000 + b"]" * 50_000
VERIFY_PATH = "/v1/notifications/verify-webhook-signature"


def verify_calls(fake) -> int:
    return sum(1 for r in fake.requests if r.url.path == VERIFY_PATH)


# --- H1, H2: a bad body is a 400, never a crash ---

def test_h1_webhook_body_nested_too_deeply_is_400_and_nothing_reaches_paypal(client, seed, configured, fake_paypal, caplog):
    """Security review L-1. json.loads raises RecursionError on deep nesting, and only ValueError was caught: the anonymous route crashed, the caller got no clean answer, and a long traceback went to the log."""
    db = seed.db
    owner = seed.user()
    with caplog.at_level("DEBUG"):
        resp = post_webhook(client, NESTED, WH_HEADERS)

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "invalid_json"
    assert fake_paypal.requests == []
    assert event_ids(db) == [] and plan_of(db, owner.id) == "free"
    assert [r.getMessage() for r in caplog.records if r.exc_info] == []


def test_h2_checkout_body_nested_too_deeply_is_400_and_nothing_reaches_paypal(client, seed, configured, fake_paypal):
    """The same nesting in the body of the checkout: request.json() raises RecursionError there too."""
    owner = seed.user()
    act_as(owner)
    # Under the 64 KB a JSON route takes (NEX-109), still too deep for json.loads.
    nested = b"[" * 30_000 + b"]" * 30_000
    body = b'{"period": "monthly", "x": ' + nested + b"}"

    resp = client.post("/api/billing/subscriptions", content=body, headers={"content-type": "application/json"})

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "unknown_period"
    assert fake_paypal.requests == []


# --- H3: a full refund or a reversal is never refused for the order of events ---

def _newer_event_first(client, sub_id: str) -> str:
    """A sale paid at 11:01, and an event of the subscription created at 11:05, applied. The sale's id."""
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id, create_time="2026-12-19T11:02:00.000Z",
                                             sale_at="2026-12-19T11:01:00Z")).json()["result"] == "applied"
    assert post_event(client, billing_event("BILLING.SUBSCRIPTION.UPDATED", sub_id, "ACTIVE",
                                            create_time="2026-12-19T11:05:00.000Z")).json()["result"] == "applied"
    return sale_id


def test_h3_full_refund_created_before_a_newer_event_still_ends_pro_and_its_replay_is_a_duplicate(
    client, seed, configured, fake_paypal,
):
    """QA report N2 and security review L-3. A newer event of the subscription was applied first, so the full refund, created before it, answered stale for good: the customer had the money back and kept Pro, and a resend was a duplicate. The refund reads the sale, not the order of events."""
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = _newer_event_first(client, sub_id)
    refund = sale_refunded(sale_id, amount="9.00", total_refunded="9.00", create_time="2026-12-19T11:03:00.000Z")

    resp = post_event(client, refund)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert account_plan_and_limit(client) == ("free", FREE_LIMIT)
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    # The row's clock did not go back to the refund's time. So an event created between the two, arriving now, is stale: it cannot open the closed subscription again.
    last = run_sql("SELECT last_event_at FROM paypal_subscriptions WHERE id = $1", sub_id)
    assert last[0]["last_event_at"] == datetime(2026, 12, 19, 11, 5, tzinfo=timezone.utc)
    between = post_event(client, billing_event("BILLING.SUBSCRIPTION.UPDATED", sub_id, "ACTIVE",
                                               create_time="2026-12-19T11:04:00.000Z"))
    assert between.json()["result"] == "stale"
    assert sub_status(db, sub_id) == "CANCELLED" and plan_of(db, owner.id) == "free"

    # Its replay answers duplicate, and PayPal is not called a second time.
    again = post_event(client, refund)

    assert again.status_code == 200, again.text
    assert again.json()["result"] == "duplicate"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]


def test_h3b_reversal_created_before_a_newer_event_still_ends_pro(client, seed, configured, fake_paypal):
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = _newer_event_first(client, sub_id)
    event = sale_reversed(sale_id, sub_id=sub_id, create_time="2026-12-19T11:03:00.000Z")

    resp = post_event(client, event)

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "applied"
    assert sub_status(db, sub_id) == "CANCELLED"
    assert plan_of(db, owner.id) == "free"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]
    assert post_event(client, event).json()["result"] == "duplicate"
    assert fake_paypal.cancelled == [cancel_path(sub_id)]


def test_h3c_with_the_setting_off_a_full_refund_created_before_a_newer_event_changes_nothing(
    client, seed, configured, fake_paypal, monkeypatch,
):
    monkeypatch.setattr(settings, "paypal_full_refund_ends_pro", "false")
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = _newer_event_first(client, sub_id)

    resp = post_event(client, sale_refunded(sale_id, amount="9.00", total_refunded="9.00",
                                            create_time="2026-12-19T11:03:00.000Z"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["result"] == "ignored"
    assert sub_status(db, sub_id) == "ACTIVE"
    assert account_plan_and_limit(client) == ("pro", PRO_LIMIT)
    assert fake_paypal.cancelled == []


class _Answered:
    """What a call of the rpc builder returned: apply_paypal_event answered `word`."""

    def __init__(self, word: str):
        self.data = word

    def execute(self):
        return self


def test_h3d_a_full_refund_the_database_did_not_close_is_one_error_line(
    client, seed, configured, fake_paypal, caplog, monkeypatch,
):
    """When the database does not close the subscription, although the sale is the newest sale of a live one, one line at ERROR names the sale, the subscription and the reason. It was one at INFO, and nobody saw it."""
    db = seed.db
    owner = seed.user()
    sub_id = paying_subscription(db, owner)
    act_as(owner)
    sale_id = f"SALE-{tag().upper()}"
    assert post_event(client, sale_completed(sub_id, sale_id)).json()["result"] == "applied"
    real = billing_router.get_admin_client

    class Refusing:
        def table(self, name):
            return real().table(name)

        def rpc(self, name, params):
            return _Answered("unknown") if name == "apply_paypal_event" else real().rpc(name, params)

    monkeypatch.setattr(billing_router, "get_admin_client", lambda: Refusing())
    with caplog.at_level("INFO"):
        resp = post_event(client, sale_refunded(sale_id, amount="9.00", total_refunded="9.00"))

    assert resp.json()["result"] == "unknown"
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, caplog.text
    assert sale_id in errors[0] and sub_id in errors[0] and "unknown" in errors[0]


# --- H6: the plan is not written from rows another event is changing ---

async def _wait_until_waiting(conn, watcher):
    """Return once a statement of `conn` waits for a lock. Raise after five seconds: it never waited."""
    pid = conn.get_server_pid()
    for _ in range(500):
        if await watcher.fetchval("SELECT count(*) FROM pg_locks WHERE pid = $1 AND NOT granted", pid):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the second event never waited for the first")


def test_h6_two_events_on_two_subscriptions_of_one_account_at_once_end_with_the_plan_following_the_rows(seed):
    """QA report m3. Transaction A applies CANCELLED to one subscription of an account and stays open. B applies EXPIRED to another subscription of the same account: B read the first as still ACTIVE, decided on Pro, and wrote Pro after A had cancelled it."""
    db = seed.db
    owner = seed.user()
    set_plan(db, owner.id, "pro")
    first = sub_row(db, owner.id, status="ACTIVE")
    second = sub_row(db, owner.id, status="EXPIRED")
    when = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)
    call = "SELECT apply_paypal_event($1, $2, $3, $4, $5)"

    async def race():
        url = os.environ["DATABASE_URL"]
        a, b, watcher = await asyncpg.connect(url), await asyncpg.connect(url), await asyncpg.connect(url)
        try:
            await a.execute("BEGIN")
            assert await a.fetchval(call, "WH-RACE-A", "BILLING.SUBSCRIPTION.CANCELLED", first, "CANCELLED", when) == "applied"
            later = asyncio.create_task(
                b.fetchval(call, "WH-RACE-B", "BILLING.SUBSCRIPTION.EXPIRED", second, "EXPIRED", when))
            await _wait_until_waiting(b, watcher)
            await a.execute("COMMIT")
            return await asyncio.wait_for(later, timeout=5)
        finally:
            try:
                await a.execute("ROLLBACK")
            except asyncpg.PostgresError:
                pass  # the transaction was committed, or never began
            for conn in (a, b, watcher):
                await conn.close()

    assert asyncio.run(race()) == "applied"

    assert sub_status(db, first) == "CANCELLED" and sub_status(db, second) == "EXPIRED"
    assert plan_of(db, owner.id) == "free"


# --- H7: the webhook has one ceiling over all addresses together ---

def test_h7_webhook_posts_from_all_addresses_together_have_one_ceiling(client, seed, configured, fake_paypal, monkeypatch):
    """Security review M-1, the half that is ours. A caller can pick the address of each post when the origin answers without the proxy, so the limit per address is no ceiling: all posts together have one. Over it a post is not read and not verified, and the 503 with Retry-After makes PayPal send the event again."""
    monkeypatch.setattr(settings, "paypal_webhook_posts_per_minute", 3)
    db = seed.db
    sub_id = sub_row(db, seed.user().id)
    for _ in range(3):
        assert post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE")).status_code == 200
    assert verify_calls(fake_paypal) == 3

    fourth = post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE"))

    assert fourth.status_code == 503, fourth.text
    assert int(fourth.headers["retry-after"]) >= 1
    assert verify_calls(fake_paypal) == 3


def test_h7b_the_ceiling_fails_open_when_the_rate_limit_store_is_down(client, seed, configured, fake_paypal, monkeypatch):
    """As the limit per address does: when PayPal sends an event again it must get through."""
    monkeypatch.setattr(settings, "paypal_webhook_posts_per_minute", 3)
    db = seed.db
    sub_id = sub_row(db, seed.user().id)

    def down():
        raise RuntimeError("rate limit store down")

    monkeypatch.setattr(rate_limit, "get_admin_client", down)
    for _ in range(4):
        assert post_event(client, billing_event("BILLING.SUBSCRIPTION.ACTIVATED", sub_id, "ACTIVE")).status_code == 200
    assert verify_calls(fake_paypal) == 4
