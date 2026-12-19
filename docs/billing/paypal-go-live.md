# DropItX Pro: going live with PayPal

This is the checklist for turning Pro subscriptions on with real money. Do the
[sandbox test](sandbox-test.md) first. Until step 6 is done, nothing changes
for users: without the live keys the API answers "billing not available".

## 1. PayPal Business account

1. Create a PayPal Business account, or use the one you have.
2. Verify it. PayPal's own checklist starts here: an unverified account cannot
   take live payments.
3. Check the account settings (seller preferences, contact email). Make them
   match what you used in the sandbox.

## 2. Live REST app

In the PayPal Developer Dashboard (<https://developer.paypal.com/dashboard/>),
open **Apps & Credentials**, select the **Live** tab and create an app. Copy
the **Client ID** and the **Secret**.

These are live keys. Keep them out of chat, tickets and git.

## 3. Create the product, the plans and the webhook

Run this from a checkout of the API, with its Python environment active:

```bash
PAYPAL_ENV=live PAYPAL_ALLOW_LIVE=true \
PAYPAL_CLIENT_ID=<live client id> PAYPAL_CLIENT_SECRET=<live secret> \
python -m app.billing.setup --webhook-url https://api.dropitx.site/api/webhooks/paypal
```

It prints four lines:

```env
PAYPAL_PRODUCT_ID=...
PAYPAL_PLAN_MONTHLY_ID=...
PAYPAL_PLAN_YEARLY_ID=...
PAYPAL_WEBHOOK_ID=...
```

Running it again with those ids set changes nothing.

When a call fails, the command prints the ids it obtained before, then a
line that names the step that stopped. Set those ids in the environment and
run it again: it goes on from there.

`PAYPAL_ALLOW_LIVE=true` is the live lock. Without it, the API and this
command refuse to start when `PAYPAL_ENV=live`.

## 4. Put the values in the cluster

In `phuongddx/vps192-k8s-config`, edit the secret
`secrets/vps192/dropitx-api/app-secrets`. It is encrypted with SOPS, and the
deployment reads it with `envFrom`. Add:

```env
PAYPAL_ENV=live
PAYPAL_ALLOW_LIVE=true
PAYPAL_CLIENT_ID=<live client id>
PAYPAL_CLIENT_SECRET=<live secret>
PAYPAL_PRODUCT_ID=<from step 3>
PAYPAL_PLAN_MONTHLY_ID=<from step 3>
PAYPAL_PLAN_YEARLY_ID=<from step 3>
PAYPAL_WEBHOOK_ID=<from step 3>
```

`FRONTEND_URL` must be the real site. PayPal sends the browser back to
`{FRONTEND_URL}/dashboard/billing/welcome` after approval, and to
`{FRONTEND_URL}/dashboard/billing/cancelled` after a cancel.

## 5. The live database

Before the first deploy that carries this code, apply
`infra/init/11_paypal_billing.sql` to the live database by hand. The live
database is not rebuilt from `infra/init`. `migrations/013_paypal_billing.sql`
is only a copy kept beside the other patches, so use the `infra/init` file.
It is safe to run more than once. It adds three tables and one function, and
changes nothing else.

## 6. Merge the promotion PR

CI on `main` opens the promotion PR. Merge it and the new API is live. PayPal
then delivers its events to `https://api.dropitx.site/api/webhooks/paypal`.

## 7. Web switches

Turn the Pro pricing on in the web when it may go public. The web reads the
prices and `available` from `GET /api/billing/plans`, so nothing is written a
second time.

## Refunds

Refund in PayPal's dashboard, on the transaction of the sale. Nothing is
refunded from here: the API only reads what PayPal then sends.

- A **full refund** of the current period ends Pro at once. The current
  period is the newest sale of a live subscription, and the refund is full
  once PayPal's refunded total reaches the amount of the sale. The
  subscription is closed, the account is back on Free, and the subscription
  is cancelled at PayPal so that PayPal does not bill it again.
- A **partial refund** changes nothing. Several partial refunds count as the
  full refund once their total reaches the amount of the sale.
- A refund of an older period changes nothing.
- No data is ever deleted. An account over the Free limit stays readable and
  is read-only for new uploads, as after any downgrade.

The setting is `PAYPAL_FULL_REFUND_ENDS_PRO`, default `true`. It takes `true`
or `false`; left empty it is `true`. With `false`, refund and reversal events
are answered `ignored` and nothing changes. With any other value, such as
`True` or a typo, the app refuses to start and names the setting and its value.

After this deploy, run the setup command again (step 3): the webhook must
get `PAYMENT.SALE.REFUNDED`, and the command corrects a webhook that lacks it.

**Reversals.** PayPal can take a sale back (a chargeback is one reason):
`PAYMENT.SALE.REVERSED` is handled like a full refund of that sale, under
the same setting. Run the setup command again after the deploy so that the
webhook gets both events.

## PayPal's own go-live checklist

The items on <https://developer.paypal.com/api/rest/production>, and where each
one is covered:

- Verify your PayPal Business account before you go live. Step 1.
- Configure your live PayPal account settings and profile, as in sandbox testing. Step 1.
- Direct your PayPal API calls to the PayPal live host. `PAYPAL_ENV=live` selects `https://api-m.paypal.com`. Step 4.
- Get your live API credentials and use them everywhere. Never mix them with the sandbox ones. Steps 2 and 4.
- Configure any needed third-party authorizations. Not needed here. The API calls PayPal for its own account only.
- If you use the PayPal SDKs, create an SDK API profile. Not needed here. The API calls the REST API directly.
- Configure webhooks for PayPal REST API event notifications. Step 3.
