# External Integrations

**Analysis Date:** 2026-08-16

## APIs & External Services

**Auth (external):**
- Firebase Auth (Google Identity Platform) - verifies frontend-issued Firebase ID tokens
  - SDK/Client: none (hand-rolled verification via python-jose, `core/security.py:verify_firebase_jwt`)
  - Cert source: `https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com` fetched with httpx, 1-hour cache with kid-miss refetch
  - Auth config: `FIREBASE_PROJECT_ID` env var (audience + `https://securetoken.google.com/{project}` issuer)

**Legacy Supabase:**
- `SUPABASE_URL` retained only to build public storage object URLs (upload/publish/images/preview/thumbnail/oembed flows) — not used for auth or data (`core/config.py:8-10`)
- `core/supabase.py` re-exports `get_admin_client`/`get_anon_client`/`get_user_client` — all return the same local `DatabaseClient` singleton from `core/db.py`

**DNS:**
- dnspython used for custom-domain verification (`app/dashboard/domains.py`)

## Data Storage

**Databases:**
- PostgreSQL 16 (local/self-hosted; `postgres:16-alpine` in `docker-compose.yml`, `k8s/postgres.yaml`)
  - Connection: `DATABASE_URL` (default `postgresql://dropitx:dropitx_local_dev@localhost:5432/dropitx`)
  - Client: asyncpg via PostgREST-compatible shim `core/db.py` (`.table().select/insert/update/delete()`, `.rpc()`); shim runs a dedicated background event loop thread
  - Schema: `infra/init/01_schema.sql` + `02_rpc_functions.sql` (fresh local DB), incremental patches in `migrations/`, historical Supabase schema in `supabase/migrations/`; `k8s/auth-stub.sql` stubs `auth.*` on vanilla Postgres

**File Storage:**
- MinIO (S3-compatible), boto3 client in `core/db.py:441` via `.storage.from_()`
  - Connection: `S3_ENDPOINT` / `S3_ACCESS_KEY` / `S3_SECRET_KEY`
  - Buckets: `html-files` (upload/publish), `shares` (v1 API documents) — auto-created by `createbuckets` service in `docker-compose.yml`; k8s: `k8s/minio.yaml`

**Caching:**
- None (in-process caches only: Firebase certs 1h in `core/security.py`)

## Authentication & Identity

**Auth Provider:**
- Firebase Auth (ID tokens, RS256) — `app/dependencies.py:get_firebase_claims`/`get_current_user`/`get_optional_user`
- API keys: `shk_` (personal) / `sht_` (team) prefixes, SHA-256 hashed, validated in `app/dependencies.py:get_api_key`; generation/hashing in `core/security.py`
- Passwords (share protection): bcrypt 12 rounds (`core/security.py`)
- Session/user provisioning routes: `app/auth/router.py`, `app/auth/session.py`; Firebase uid migrations `migrations/007_firebase_uid_text.sql`, `008_provision_firebase_user.sql`
- Authorization enforced at app layer (explicit user_id/role checks, `app/dashboard/team_helpers.py`) — no RLS locally

## Monitoring & Observability

**Error Tracking:**
- None (no Sentry or similar detected)

**Logs:**
- Structured logging via `core/logging_config.py` — JSON in production (`ENV=production`), human-readable in dev; request ID tracking via `core/middleware.py`

## CI/CD & Deployment

**Hosting:**
- Kubernetes (`k8s/`: `namespace.yaml`, `postgres.yaml`, `minio.yaml`, `api.yaml`, `migrate-job.yaml`, `create-secret.sh`) — active path
- Render (`render.yaml`, python runtime, uvicorn start) — legacy path

**CI Pipeline:**
- None detected (no `.github/workflows/` in this repo)

## Environment Configuration

**Required env vars:**
- `FIREBASE_PROJECT_ID` (auth), `DATABASE_URL` (Postgres), `S3_ENDPOINT`/`S3_ACCESS_KEY`/`S3_SECRET_KEY` (MinIO), `ALLOWED_ORIGINS` (CORS), `FRONTEND_URL` (invite links, oEmbed), `SUPABASE_URL` (legacy public storage URLs)

**Secrets location:**
- `.env` locally (present, not read); `k8s/create-secret.sh` for cluster secrets; Render dashboard (`sync: false` env vars)

## Webhooks & Callbacks

**Incoming:**
- None

**Outgoing:**
- None (only outbound calls: Firebase cert fetch, DNS lookups for custom domains)

## Rate Limiting

- Postgres RPC `check_rate_limit` (`infra/init/02_rpc_functions.sql`) called from `core/rate_limit.py`, per-IP buckets, configurable fail-open/fail-closed

---

*Integration audit: 2026-08-16*
