<!-- generated-by: gsd-doc-writer -->

# Configuration

All runtime configuration for the DropItX API is supplied via environment variables. There is no YAML/TOML application config file — settings are loaded once at startup by Pydantic `BaseSettings` in [`core/config.py`](../core/config.py), with logging knobs read directly from the environment in [`app/main.py`](../app/main.py). In production the values come from the Kubernetes ConfigMap and Secret in `phuongddx/vps192-k8s-config` (see [DEPLOYMENT.md](DEPLOYMENT.md)); local development uses a `.env` file.

> Secret values (Supabase keys) are never committed. Reference them by env var name only and set them in the Kubernetes Secret or your local `.env`.

## Environment variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `FIREBASE_PROJECT_ID` | **Yes** | — | Firebase project ID, used to verify the `aud`/`iss` claims of incoming Firebase ID tokens and session cookies against Google's certs. |
| `STORAGE_PUBLIC_URL` | No | `http://localhost:9000` | Browser-facing base URL of the object store. Public asset URLs (editor images, thumbnails) are `{STORAGE_PUBLIC_URL}/{bucket}/{key}`; only keys under `html-files/public/` are anonymously readable. |
| `SUPABASE_ANON_KEY` | **Yes** | — | Supabase anon/public key. Used by the base client (`core/supabase.py`) for user-context and anonymous calls where Row-Level Security applies. |
| `SUPABASE_SERVICE_ROLE_KEY` | **Yes** | — | Supabase service-role key. Bypasses RLS. Used by `get_admin_client()` for internal/admin operations. Keep secret. |
| `ALLOWED_ORIGINS` | No | `http://localhost:3000` | Comma-separated CORS origins (e.g. `http://localhost:3000,https://yourdomain.com`). The literal `*` disables credentials and allows all origins. |
| `FRONTEND_URL` | No | `http://localhost:3000` | Frontend base URL. Used to build share (`/s/`), group (`/g/`), request (`/r/`), and invite (`/invite/`) links returned by the API. |
| `ENV` | No | `production` | Environment label. Controls log format only: `production` → JSON lines, anything else → human-readable. Read via `os.getenv` in `app/main.py`. |
| `LOG_LEVEL` | No | `INFO` | Root log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). Read via `os.getenv` in `app/main.py`. |
| `PAYPAL_ENV` | No | `sandbox` | PayPal environment for Pro subscriptions, `sandbox` or `live`. It selects the REST host (`https://api-m.sandbox.paypal.com` or `https://api-m.paypal.com`). `live` refuses to start unless `PAYPAL_ALLOW_LIVE` is exactly `true`. |
| `PAYPAL_CLIENT_ID` | No | empty | Client id of the PayPal REST app. Billing is off until it, the secret and both plan ids are set. |
| `PAYPAL_CLIENT_SECRET` | No | empty | Secret of the PayPal REST app. Read from the environment only: never logged, never returned. |
| `PAYPAL_WEBHOOK_ID` | No | empty | Id of the webhook PayPal posts events to (`POST /api/webhooks/paypal`). Without it the webhook answers 400. |
| `PAYPAL_PRODUCT_ID` | No | empty | The PayPal product "DropItX Pro". The setup command prints it. |
| `PAYPAL_PLAN_MONTHLY_ID` | No | empty | The PayPal plan for the monthly Pro price. |
| `PAYPAL_PLAN_YEARLY_ID` | No | empty | The PayPal plan for the yearly Pro price. |
| `PAYPAL_ALLOW_LIVE` | No | empty | The live lock. `PAYPAL_ENV=live` starts only when this is exactly `true`. |
| `PAYPAL_FULL_REFUND_ENDS_PRO` | No | `true` | A full refund, or a reversal, of the current period ends Pro: the subscription is closed and cancelled at PayPal, and no data is deleted. `true` or `false` only. Unset is `true`. Any other value (`True`, `1`, a typo) refuses to start the app, naming the setting and its value. |
| `PAYPAL_WEBHOOK_POSTS_PER_MINUTE` | No | `600` | PayPal webhook posts from all addresses together in a minute. The address of a post can be picked by a caller that reaches the origin without the proxy, so the limit per address (120) is no ceiling. Over it a post is not verified and answers 503 with `Retry-After`, so PayPal sends the event again. A value below 1 refuses to start the app. |

The container image listens on port `8000` (hardcoded in the `Dockerfile` start command); it does not read a `PORT` variable. Production values for these settings live in `vps192-k8s-config`, not in this repository.

## Config file format

Settings are declared as a Pydantic `BaseSettings` subclass in [`core/config.py`](../core/config.py):

```python
class Settings(BaseSettings):
    supabase_url: str
    supabase_anon_key: str
    supabase_service_role_key: str
    allowed_origins: str = "http://localhost:3000"
    frontend_url: str = "http://localhost:3000"

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}
```

Loading behavior:

- A single `settings = Settings()` instance is constructed at import time and reused process-wide.
- `model_config.env_file = ".env"` — values are read from a `.env` file in the current working directory (UTF-8). Environment variables take precedence over `.env` values, which is how the environment variables set on the pod override the file.
- Field names map to upper-snake env vars automatically (`supabase_url` → `SUPABASE_URL`).
- `cors_origins` is a computed property (`settings.cors_origins`) that splits `ALLOWED_ORIGINS` on commas and strips whitespace; `*` short-circuits to `["*"]`.

Local `.env` template (matches `.env.example`):

```env
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_ANON_KEY=your-anon-key
SUPABASE_SERVICE_ROLE_KEY=your-service-role-key
ALLOWED_ORIGINS=http://localhost:3000,https://yourdomain.com
FRONTEND_URL=http://localhost:3000
```

The `.env` file is gitignored (see `.gitignore`); copy `.env.example` to `.env` and fill in real values.

## Required vs. optional settings

**Required (startup fails if missing):** `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`.

These are declared without defaults in `Settings`, so Pydantic raises `ValidationError` at import time if any is absent — the app will not boot. When running locally, copy `.env.example` to `.env` and supply real values. In production, supply them through the Kubernetes Secret in `vps192-k8s-config`.

**Optional (have defaults):** `ALLOWED_ORIGINS`, `FRONTEND_URL`, `ENV`, `LOG_LEVEL`, and the `PAYPAL_*` variables. The app starts with their defaults if unset.

## Defaults

| Variable | Default | Source |
|----------|---------|--------|
| `ALLOWED_ORIGINS` | `http://localhost:3000` | `core/config.py` (`Settings.allowed_origins`) |
| `FRONTEND_URL` | `http://localhost:3000` | `core/config.py` (`Settings.frontend_url`) |
| `ENV` | `production` | `app/main.py` (`os.getenv("ENV", "production")`) |
| `LOG_LEVEL` | `INFO` | `app/main.py` (`os.getenv("LOG_LEVEL", "INFO")`) |
| `PAYPAL_ENV` | `sandbox` | `core/config.py` (`Settings.paypal_env`) |
| `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `PAYPAL_WEBHOOK_ID`, `PAYPAL_PRODUCT_ID`, `PAYPAL_PLAN_MONTHLY_ID`, `PAYPAL_PLAN_YEARLY_ID`, `PAYPAL_ALLOW_LIVE` | empty | `core/config.py` (`Settings.paypal_*`) |
| `PAYPAL_FULL_REFUND_ENDS_PRO` | `true` | `core/config.py` (`Settings.paypal_full_refund_ends_pro`) |
| `PAYPAL_WEBHOOK_POSTS_PER_MINUTE` | `600` | `core/config.py` (`Settings.paypal_webhook_posts_per_minute`) |

Note the implication for local dev: leaving `ENV` unset means JSON logs, which is noisy for terminal use. Set `ENV=development` (or any non-`production` value) in your local `.env` for readable logs.

## Per-environment overrides

There is no `.env.development` / `.env.production` / `.env.test` scheme — Pydantic `BaseSettings` reads a single `.env` file. Environments are differentiated by where the variables live:

- **Local development** — populate `.env` in the project root. Override `ENV=development` and `LOG_LEVEL=DEBUG` for readable, verbose logs. Point `ALLOWED_ORIGINS` and `FRONTEND_URL` at your local frontend (default `http://localhost:3000`).
- **Test** — no dedicated test config. `pytest` (configured in `pyproject.toml` with `asyncio_mode = "auto"`, `testpaths = ["tests"]`) inherits whatever environment the test runner sees. Tests that need Supabase should set the required env vars before invoking pytest.
- **Production (vps192 k3s)** — set the variables from the table above through the ConfigMap and Secret in `vps192-k8s-config`. Environment variables set on the pod take precedence over any `.env` file. `ENV=production` (the default) enables JSON-structured logging for observability.

## CORS configuration

CORS is applied in [`app/main.py`](../app/main.py) via `fastapi.middleware.cors.CORSMiddleware`, driven by `settings.cors_origins`:

- `ALLOWED_ORIGINS` is a comma-separated list parsed into `cors_origins` by `core/config.py`.
- If `ALLOWED_ORIGINS == "*"`, the middleware allows all origins **and** disables credentials (`allow_credentials=False`).
- Otherwise, only the listed origins are allowed and `allow_credentials=True`. Methods and headers are unrestricted (`["*"]`).

## Logging

Configured by [`core/logging_config.py`](../core/logging_config.py) at import time in `app/main.py`:

- `ENV=production` → `JSONFormatter` emits one JSON line per record (timestamp, level, logger, message, module, function, line, optional `request_id`, plus extras like `status_code`/`method`/`path`/`duration_ms`/`client_ip`).
- Any other `ENV` → `ReadableFormatter` for terminal-friendly output.
- `request_id` is propagated per-request by `RequestTrackingMiddleware` (`core/middleware.py`) via the `request_id_var` context variable.
- Noisy third-party loggers (`httpx`, `httpcore`, `uvicorn.access`, `uvicorn.error`) are forced to `WARNING`.

## Supabase client configuration

[`core/supabase.py`](../core/supabase.py) builds three client types from `settings` — there are no per-client env vars beyond the three Supabase keys:

- `get_user_client(access_token)` — base client (anon key) with `postgrest.auth(token)` applied per request; RLS enforces.
- `get_admin_client()` — new client created with `SUPABASE_SERVICE_ROLE_KEY`; bypasses RLS. Used by most routes and by the rate limiter.
- `get_anon_client()` — the cached base client (anon key, no user context) for public endpoints.

JWT verification (`core/security.py::verify_firebase_jwt`) accepts Firebase ID tokens (issuer `https://securetoken.google.com/<project>`) and Firebase session cookies (issuer `https://session.firebase.google.com/<project>`), choosing the cert set by the token's unverified `iss` claim and rejecting any other issuer. Each kind has its own cache of Google's x509 signing certs for the TTL defined by `_CERTS_TTL` (1 hour), refetched once on a `kid` miss to survive key rotation. It is controlled by `FIREBASE_PROJECT_ID` (verified as the token's `aud`/`iss`), not by `SUPABASE_URL`.

## Rate limiting

Rate limits are **not** env-driven. They are hardcoded constants in [`core/rate_limit.py`](../core/rate_limit.py) and enforced by the Supabase Postgres RPC `check_rate_limit`:

| Bucket | Limit | Window | Fail mode |
|--------|-------|--------|-----------|
| Upload (`upload:<ip>`) | 10 | 60s | Open |
| Password unlock (`pwd:<ip>:<slug>`) | 5 | 600s | Closed |
| oEmbed (`oembed:<ip>`) | 60 | 60s | Open |
| Analytics (`analytics:<ip>`) | 60 | 60s | Open |
| Subscription checkout (`billing-create:<user_id>`) | 5 | 60s | Open |

To change a limit, edit `core/rate_limit.py` (no env override exists).

## PayPal billing

Pro subscriptions run through PayPal Subscriptions. The prices live in `app/billing/config.py` and nowhere else. The web reads them from `GET /api/billing/plans`.

Billing is on when `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET` and both plan ids are set. Then `available` is true and the checkout works. Otherwise the plans answer `available: false`, the checkout answers `503 billing_not_configured`, and the webhook answers `400` without processing anything.

`python -m app.billing.setup --webhook-url <https url>` creates the PayPal product, the two plans and the webhook, and prints their ids to put in the environment. See [`billing/sandbox-test.md`](billing/sandbox-test.md) and [`billing/paypal-go-live.md`](billing/paypal-go-live.md).

## Required Supabase resources

The following must exist in the configured Supabase project for the API to function (not env vars — part of project configuration, documented in [`README.md`](../README.md) and `CLAUDE.md`):

- **Storage buckets:** `html-files` (upload/publish flows), `shares` (v1 API documents).
- **Postgres RPCs:** `check_rate_limit`, `search_shares`, `create_team_invite`, `accept_team_invite`, `decline_team_invite`, `change_team_member_role`, `remove_team_member`, `record_share_view`.

<!-- VERIFY: bucket names, RPC names, and any RLS policy details live in the Supabase project (see supabase/ migrations), not in env vars. Confirm against the deployed Supabase project dashboard. -->

## Runtime requirements

- **Python:** `>=3.12` (declared in [`pyproject.toml`](../pyproject.toml)); the container image uses Python 3.12 (`python:3.12-slim`).
- **Dependencies:** see [`requirements.txt`](../requirements.txt) (`fastapi`, `uvicorn[standard]`, `supabase`, `pydantic-settings`, `python-jose[cryptography]`, `bcrypt`, `python-multipart`, `httpx`, `qrcode[pil]`, `cryptography`, `dnspython`). A reproducible lockfile is available in `uv.lock`.
- **Start command (container):** `uvicorn app.main:app --host 0.0.0.0 --port 8000` (from the [`Dockerfile`](../Dockerfile)).
