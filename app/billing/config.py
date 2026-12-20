"""What Pro costs, and how billing is switched on.

The prices live here and nowhere else: the web reads them from
`GET /api/billing/plans`, which reads `PRO_PLANS`.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.config import settings

PRODUCT_NAME = "DropItX Pro"
CURRENCY = "USD"

# PayPal's subscription statuses. One in LIVE_STATUSES is a live subscription,
# and the partial unique index on paypal_subscriptions allows one per account.
LIVE_STATUSES = frozenset({"APPROVAL_PENDING", "APPROVED", "ACTIVE"})
SUBSCRIPTION_STATUSES = LIVE_STATUSES | frozenset({"SUSPENDED", "CANCELLED", "EXPIRED"})

# The statuses that answer "already subscribed" at the checkout.
PAYING_STATUSES = frozenset({"APPROVED", "ACTIVE"})


@dataclass(frozen=True)
class ProPlan:
    period: str
    price: str  # a decimal string, as PayPal's API takes it: never a float
    interval_unit: str  # PayPal's frequency unit
    interval_count: int


PRO_PLANS: dict[str, ProPlan] = {
    "monthly": ProPlan(period="monthly", price="9.00", interval_unit="MONTH", interval_count=1),
    "yearly": ProPlan(period="yearly", price="79.00", interval_unit="YEAR", interval_count=1),
}

_BASE_URLS = {
    "sandbox": "https://api-m.sandbox.paypal.com",
    "live": "https://api-m.paypal.com",
}
# Where PayPal hosts the buyer's pages. An approve link is returned only on this host.
_WWW_HOSTS = {
    "sandbox": "www.sandbox.paypal.com",
    "live": "www.paypal.com",
}
_MANAGE_PATH = "/myaccount/autopay/connect/"

# The events the webhook handles, in PayPal's own names. The setup command
# subscribes the webhook to exactly these.
WEBHOOK_EVENT_TYPES = (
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

# Where PayPal sends the browser back to.
RETURN_PATH = "/dashboard/billing/welcome"
CANCEL_PATH = "/dashboard/billing/cancelled"


def is_live() -> bool:
    return settings.paypal_env == "live"


def base_url() -> str:
    """The PayPal REST host of the configured environment."""
    return _BASE_URLS[settings.paypal_env]


def approve_host() -> str:
    """The only host an approve link may be on."""
    return _WWW_HOSTS[settings.paypal_env]


def manage_url() -> str:
    """Where the buyer sees and cancels the automatic payment on PayPal."""
    return f"https://{approve_host()}{_MANAGE_PATH}"


def billing_configured() -> bool:
    """The checkout works only with a client id, a secret and both plan ids."""
    return bool(
        settings.paypal_client_id
        and settings.paypal_client_secret
        and settings.paypal_plan_monthly_id
        and settings.paypal_plan_yearly_id
    )


def plan_id_for(period: str) -> str:
    return settings.paypal_plan_monthly_id if period == "monthly" else settings.paypal_plan_yearly_id
