"""Create what PayPal needs for DropItX Pro, once.

    python -m app.billing.setup --webhook-url https://api.example.com/api/webhooks/paypal

Reads the same PAYPAL_* settings as the API. Creates the product "DropItX Pro"
when PAYPAL_PRODUCT_ID is unset, the two plans of PRO_PLANS when their ids are
unset, and makes sure one webhook serves the URL with the events the API
handles. Prints the ids as env lines, to copy into the environment. Run it
again with the ids set and it changes nothing. When a call fails, it prints
the ids it obtained before the failure, then a line that names the step
that stopped, so a second run goes on from there. Never prints the secret.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from app.billing.config import CURRENCY, PRODUCT_NAME, PRO_PLANS, WEBHOOK_EVENT_TYPES
from app.billing.paypal import PayPalError, PayPalMissingId, paypal
from core.config import settings

PRODUCT_DESCRIPTION = "More storage and more vaults on DropItX."


def _plan_body(period: str, product_id: str) -> dict:
    plan = PRO_PLANS[period]
    return {
        "product_id": product_id,
        "name": f"{PRODUCT_NAME} {plan.period.capitalize()}",
        "description": f"{PRODUCT_DESCRIPTION} Billed every {'month' if period == 'monthly' else 'year'}.",
        "billing_cycles": [
            {
                "frequency": {"interval_unit": plan.interval_unit, "interval_count": plan.interval_count},
                "tenure_type": "REGULAR",
                "sequence": 1,
                # 0: the regular cycle runs until cancelled.
                "total_cycles": 0,
                "pricing_scheme": {"fixed_price": {"value": plan.price, "currency_code": CURRENCY}},
            }
        ],
        "payment_preferences": {
            "auto_bill_outstanding": True,
            "setup_fee": {"value": "0", "currency_code": CURRENCY},
            "setup_fee_failure_action": "CONTINUE",
            "payment_failure_threshold": 3,
        },
    }


async def _ensure_webhook(url: str) -> str:
    """The id of the webhook that serves `url` with WEBHOOK_EVENT_TYPES: an
    existing one (PATCHed when its URL or events differ), else a new one."""
    wanted = [{"name": event_type} for event_type in WEBHOOK_EVENT_TYPES]
    if settings.paypal_webhook_id:
        webhook = await paypal.get_webhook(settings.paypal_webhook_id)
    else:
        webhook = next((h for h in await paypal.list_webhooks() if h.get("url") == url), None)
    if webhook is None:
        return await paypal.create_webhook(url, list(WEBHOOK_EVENT_TYPES))

    ops = []
    if webhook.get("url") != url:
        ops.append({"op": "replace", "path": "/url", "value": url})
    if [e.get("name") for e in webhook.get("event_types") or []] != [e["name"] for e in wanted]:
        ops.append({"op": "replace", "path": "/event_types", "value": wanted})
    if ops:
        await paypal.update_webhook(webhook["id"], ops)
    return webhook["id"]


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.billing.setup",
        description="Create the PayPal product, plans and webhook for DropItX Pro.",
    )
    parser.add_argument(
        "--webhook-url", required=True,
        help="Public HTTPS URL PayPal posts events to (it delivers to port 443 only).",
    )
    args = parser.parse_args(argv)
    url = args.webhook_url
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        parser.error("--webhook-url must be an https URL: PayPal delivers webhooks to HTTPS port 443 only")
    if not settings.paypal_client_id or not settings.paypal_client_secret:
        print("PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET must be set.", file=sys.stderr)
        return 2

    product_id = settings.paypal_product_id
    plan_ids = {
        "monthly": settings.paypal_plan_monthly_id,
        "yearly": settings.paypal_plan_yearly_id,
    }
    webhook_id = settings.paypal_webhook_id
    step = "creating the product"
    try:
        if not product_id:
            product_id = await paypal.create_product(PRODUCT_NAME, PRODUCT_DESCRIPTION)
        for period, plan_id in plan_ids.items():
            if not plan_id:
                step = f"creating the {period} plan"
                plan_ids[period] = await paypal.create_plan(_plan_body(period, product_id))
        step = "checking the webhook"
        webhook_id = await _ensure_webhook(url)
    except PayPalError as exc:
        # What was obtained before the failure goes out first, as env lines: a second run reuses them.
        _print_ids(product_id, plan_ids, webhook_id)
        # The status and PayPal's debug id only: never a body, never the secret.
        if isinstance(exc, PayPalMissingId):
            why = "PayPal's answer had no id"
        elif exc.status_code is None:
            # A network failure has no status: PayPal did not answer.
            why = "PayPal did not answer"
        else:
            why = f"PayPal call failed (HTTP {exc.status_code}, debug_id {exc.debug_id})"
        print(
            f"Setup stopped while {step}: {why}. Set the ids above in the environment "
            "and run again to go on from there.",
            file=sys.stderr,
        )
        return 1

    _print_ids(product_id, plan_ids, webhook_id)
    return 0


def _print_ids(product_id: str, plan_ids: dict[str, str], webhook_id: str) -> None:
    """The ids as env lines, those that are set, always in the same order."""
    if product_id:
        print(f"PAYPAL_PRODUCT_ID={product_id}")
    if plan_ids["monthly"]:
        print(f"PAYPAL_PLAN_MONTHLY_ID={plan_ids['monthly']}")
    if plan_ids["yearly"]:
        print(f"PAYPAL_PLAN_YEARLY_ID={plan_ids['yearly']}")
    if webhook_id:
        print(f"PAYPAL_WEBHOOK_ID={webhook_id}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
