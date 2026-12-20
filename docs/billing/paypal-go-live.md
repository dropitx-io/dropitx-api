# DropItX Pro: going live with PayPal

This is the checklist for turning Pro subscriptions on with real money. Do the
[sandbox test](sandbox-test.md) first. Until step 6 is done, nothing changes
for users: without the live keys the API answers "billing not available".

## Before live keys

- The cluster answers the origin only from Cloudflare. The API trusts the
  `CF-Connecting-IP` header for its rate limits, so a caller that reaches the
  origin directly can pick the address of each request. The router in
  `phuongddx/vps192-k8s-config` must allow `api.dropitx.site` from
  Cloudflare's IP ranges only.
- A rate-limit rule at Cloudflare on the webhook path `/api/webhooks/paypal`.
  The webhook ceiling over all addresses is no wall against a flood: five
  addresses at 120 posts a minute fill it, and real events answer
  `503 webhook_busy` for as long as the flood lasts.
- The billing hardening that follows PR #41 is merged and deployed.
- `infra/init/11_paypal_billing.sql` is applied again by hand to the live
  database before this version is deployed (after that, step 5). The file
  now takes the right of PUBLIC to
  execute `apply_paypal_event` away, locks the account inside the function,
  and lets a full refund close a subscription whatever event came before it.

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

Run this from a checkout of the API, with its Python environment active.
A command line is saved in the shell history, so the live keys do not go on
one. There are two ways to keep them out.

With 1Password. Put the keys in an item, and give `op run` a file that holds
references to them, so the file holds no secret either. The file lives in your
configuration folder, outside the checkout, so a `git add -A` cannot stage it:

```bash
LIVE_ENV="${XDG_CONFIG_HOME:-$HOME/.config}/dropitx/paypal-live.env"
mkdir -p "$(dirname "$LIVE_ENV")"
(umask 077; cat > "$LIVE_ENV") <<'EOF'
PAYPAL_ENV=live
PAYPAL_ALLOW_LIVE=true
PAYPAL_CLIENT_ID=op://<vault>/<item>/<field of the client id>
PAYPAL_CLIENT_SECRET=op://<vault>/<item>/<field of the secret>
EOF
op run --env-file="$LIVE_ENV" -- \
python -m app.billing.setup --webhook-url https://api.dropitx.site/api/webhooks/paypal
```

Without 1Password. Write the same lines, with the real values, into a file
that only you can read, in your configuration folder, outside the checkout.
Load it into a shell you close afterwards, and remove the file before you go
on:

```bash
LIVE_ENV="${XDG_CONFIG_HOME:-$HOME/.config}/dropitx/paypal-live.env"
mkdir -p "$(dirname "$LIVE_ENV")"
(umask 077; cat > "$LIVE_ENV")    # paste the lines, then press Ctrl-D
set -a; . "$LIVE_ENV"; set +a
rm "$LIVE_ENV"
python -m app.billing.setup --webhook-url https://api.dropitx.site/api/webhooks/paypal
```

The command registers the webhook at the URL exactly as it is given. Read it
once more before you run: a mistyped host would send every event, with the
buyer's data in it, to another server.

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
It is safe to run more than once. It adds three tables and one function.
On a database that has them already, it replaces the function with the
file's version and takes the right of PUBLIC to execute it away, and
changes nothing else. Apply it as the database role the API connects with
(it keeps the right to call `apply_paypal_event`), or grant that role
EXECUTE afterwards. As that role, this must answer `t`:

```sql
SELECT has_function_privilege(current_user,
  'apply_paypal_event(text,text,text,text,timestamptz)', 'EXECUTE');
```

## 6. Merge the promotion PR

CI on `main` opens the promotion PR. Merge it and the new API is live. PayPal
then delivers its events to `https://api.dropitx.site/api/webhooks/paypal`.

## 7. Web switches

Turn the Pro pricing on in the web when it may go public. The web reads the
prices and `available` from `GET /api/billing/plans`, so nothing is written a
second time.

## Refunds

Refund in PayPal's dashboard, on the transaction of the sale, or with the
refunds call of PayPal's payments API. Nothing is refunded from here: the API
only reads what PayPal then sends. The call decides which event arrives: the
v1 call (`POST /v1/payments/sale/{id}/refund`) sends
`PAYMENT.SALE.REFUNDED`, and the v2 call
(`POST /v2/payments/captures/{id}/refund`) sends `PAYMENT.CAPTURE.REFUNDED`.
Which of the two a refund made in PayPal's dashboard sends is not verified;
both are handled here. Both families follow the same rules:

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

A live database gets `infra/init/11_paypal_billing.sql` applied again by hand
BEFORE this version of the API is deployed (the file is idempotent, and it
changes nothing for the previous version). After this deploy, run the
setup command again (step 3): the webhook must get the four refund and
reversal events now — `PAYMENT.SALE.REFUNDED`, `PAYMENT.SALE.REVERSED`,
`PAYMENT.CAPTURE.REFUNDED`, `PAYMENT.CAPTURE.REVERSED` — and the command
corrects a webhook that lacks them.

Why the order matters: until the function is updated, a full refund by the
v2 call whose event is older than the subscription's last event is
acknowledged as stale and does not close the subscription; a replay of that
event answers `duplicate`, so the subscription is closed by hand, as the
error line in the log says.

### When the log asks for a refund by hand

The line names a subscription and says its first payment needs a refund by
hand. It means PayPal made a subscription live that could not go live here,
because its account already has a live one, and the API already cancelled it
at PayPal. The line can appear twice for one subscription.

What to do: open PayPal, find the sale of the subscription the line names,
and refund that sale once. Nothing else is needed.

A warning that a refund "names sale ..., which is not on record" means the
refund arrived before PayPal's event for its sale. Find that sale in PayPal.
If the refund was full, cancel its subscription by hand in PayPal: the
`CANCELLED` event then ends Pro.

**Reversals.** PayPal can take a payment back (a chargeback is one reason):
a reversed sale sends `PAYMENT.SALE.REVERSED`, and PayPal reversing a payment
capture sends `PAYMENT.CAPTURE.REVERSED`. Both are handled like a full refund
of that sale, under the same setting. Run the setup command again after the
deploy so that the webhook gets all four refund and reversal events.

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
