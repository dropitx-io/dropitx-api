# DropItX Pro: the real sandbox test

Run this once sandbox keys exist. It proves the whole path against PayPal's
real sandbox: the product and plans, the approve page, the webhook, the plan
change and the cancel. No real money moves.

## What you need

- A PayPal developer account, with a sandbox **business** account (the seller)
  and a sandbox **personal** account (the buyer). Both are in the Developer
  Dashboard, under the sandbox accounts.
- A sandbox REST app. In the Dashboard, open **Apps & Credentials** on the
  **Sandbox** tab and create an app. Copy its Client ID and Secret.
- `ngrok`. It is installed on this Mac. PayPal delivers webhooks to HTTPS
  port 443 only, so the local API needs a public HTTPS address.
- The API running locally with its database, as [DEVELOPMENT.md](../DEVELOPMENT.md)
  says (`docker compose up -d`, then `uvicorn app.main:app`), with a `.env`
  copied from `.env.local.example`.

## 1. Start the API behind ngrok

```bash
ngrok http 8000
uvicorn app.main:app --port 8000
```

Note the `https://…` address ngrok prints. The webhook URL is that address
plus `/api/webhooks/paypal`.

## 2. Create the product, the plans and the webhook

```bash
PAYPAL_CLIENT_ID=<sandbox client id> PAYPAL_CLIENT_SECRET=<sandbox secret> \
python -m app.billing.setup --webhook-url <webhook url>
```

It prints `PAYPAL_PRODUCT_ID`, `PAYPAL_PLAN_MONTHLY_ID`, `PAYPAL_PLAN_YEARLY_ID`
and `PAYPAL_WEBHOOK_ID`. Put those four, with the client id and secret, into
`.env`. Leave `PAYPAL_ENV` at `sandbox`. Restart the API.

A free ngrok address changes each time ngrok starts. After a restart, run the
command again with the ids still set. It only moves the webhook to the new URL.

## 3. Subscribe as the sandbox buyer

1. Check the plans: `GET /api/billing/plans` answers `available: true`.
2. Sign in on the web, or take the Firebase ID token yourself, and start a
   subscription:

   ```bash
   curl -s -X POST http://localhost:8000/api/billing/subscriptions \
     -H "Authorization: Bearer <firebase id token>" \
     -H "Content-Type: application/json" \
     -d '{"period": "monthly"}'
   ```

3. Open `approve_url` from the answer in a private window. Log in with the
   sandbox **personal** account, then agree and subscribe.
4. PayPal sends the browser to `{FRONTEND_URL}/dashboard/billing/welcome`.
   That page is a separate task. The API part is done whatever the page shows.

## 4. What to look for

The API log holds one line per event:

```text
PayPal event WH-… (BILLING.SUBSCRIPTION.ACTIVATED) for subscription I-…: applied
```

In the database:

```sql
SELECT id, status, last_event_at FROM paypal_subscriptions ORDER BY created_at DESC LIMIT 3;
SELECT plan_id FROM account_plans WHERE user_id = '<uid>';  -- pro
SELECT id, event_type, subscription_id, received_at
  FROM paypal_webhook_events ORDER BY received_at DESC LIMIT 5;
```

`GET /api/account` answers `plan: "pro"`, `billing.status: "active"` and a
`billing.manage_url`.

The sandbox business account sees the subscription at
<https://www.sandbox.paypal.com/billing/subscriptions>. The buyer sees the
automatic payment at <https://www.sandbox.paypal.com/myaccount/autopay/connect/>.

## 5. Cancel

- **On PayPal.** Open `billing.manage_url` as the sandbox personal account and
  cancel the automatic payment. The webhook `BILLING.SUBSCRIPTION.CANCELLED`
  arrives. `GET /api/account` then says `free`. The data stays and stays
  readable. A new upload is refused with `413 storage_limit` once the account
  is over the Free limit.
- **Before approving.** Call `POST /api/billing/subscriptions` again with
  the same period: the answer carries the same subscription and its
  `approve_url` again, and nothing is cancelled or created. With another
  period, our row of the pending subscription is closed here, and the
  answer carries a new `approve_url`. PayPal does not cancel a subscription
  that nobody has approved yet: at PayPal the first one stays pending and
  its link stays usable. When a buyer approves that link while the account
  already has a live subscription, the API blocks it, cancels it at PayPal,
  and logs that its first payment needs a refund by hand.

## 6. Refund

Refund 1.00 of the subscription's payment with the v2 refunds call. The
capture id is the sale id on record (`paypal_sales.id`). Get an access token
from the client credentials first
(`POST https://api-m.sandbox.paypal.com/v1/oauth2/token`, basic auth with the
client id and secret, body `grant_type=client_credentials`):

```bash
curl -s -X POST https://api-m.sandbox.paypal.com/v2/payments/captures/<capture id>/refund \
  -H "Authorization: Bearer <access token>" \
  -H "Content-Type: application/json" \
  -d '{"amount": {"currency_code": "USD", "value": "1.00"}, "note_to_payer": "sandbox partial refund"}'
```

The v2 call makes PayPal send `PAYMENT.CAPTURE.REFUNDED`. The log then says
the sale "was paid back in part only; nothing changes", and `GET /api/account`
still says `plan: "pro"`.

Refund the rest of the sale the same way. The log then says the subscription
is closed after the refund event, because its newest sale "was paid back
whole". `GET /api/account` says `plan: "free"`, and PayPal shows the
subscription as cancelled.

A refund made with the v1 call instead (`POST /v1/payments/sale/{id}/refund`)
makes PayPal send `PAYMENT.SALE.REFUNDED`, and follows the same rules.

The sandbox has no button and no API call that sends
`PAYMENT.SALE.REVERSED`, and none that sends `PAYMENT.CAPTURE.REVERSED`.

## 7. When something does not arrive

- PayPal retries a failed delivery up to 25 times over 3 days. The webhook
  answers `503` when PayPal cannot be reached, and `400` when the signature
  check fails. It also answers `503` with the code `webhook_busy` when more
  than `PAYPAL_WEBHOOK_POSTS_PER_MINUTE` posts arrive in a minute from all
  addresses together; the event is not read, and PayPal sends it again.
  None of these stores anything.
- The Dashboard's Webhooks Events page lists the events PayPal sent to the app.
- Events sent from the Dashboard's simulator cannot pass the signature check.
  PayPal documents that the postback check is not supported for mock events.
  Test with a real sandbox payment.
- When the test is done, stop ngrok and the servers. ngrok exposes the whole
  local API to the internet while it runs. Never run this test with real user
  data in the local database.
