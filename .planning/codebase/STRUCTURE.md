# Codebase Structure

**Analysis Date:** 2026-08-16

## Directory Layout

```
dropitx-api/
├── app/                    # FastAPI application (routers grouped by auth boundary)
│   ├── main.py             # ASGI entry point, router registration, /health
│   ├── dependencies.py     # Auth dependencies (User, ApiKeyAuth, client IP)
│   ├── auth/               # /api/auth — Firebase session provisioning (router.py, session.py)
│   ├── v1/                 # /api/v1 — API-key document CRUD, keys, revisions
│   ├── dashboard/          # /api/dashboard — JWT team/invite/domain management
│   ├── public/             # /api — unauthenticated shares/search/analytics/oembed/...
│   ├── internal/           # /api — JWT upload/publish/images/downloads/file requests
│   └── services/           # Background tasks (cleanup.py)
├── core/                   # Infrastructure layer (db shim, security, config, utils)
├── models/                 # Pydantic DTOs (share, team, api_key, analytics, domain, file_request)
├── tests/                  # pytest suites (test_*.py)
├── infra/init/             # Local Postgres bootstrap SQL (docker-entrypoint-initdb.d)
├── supabase/migrations/    # Original Supabase-cloud schema history (pre-local migration)
├── migrations/             # Incremental SQL patches (NNN_description.sql)
├── k8s/                    # Kubernetes manifests (local Postgres/MinIO stack)
├── cli/                    # Separate Node.js CLI subproject (npm `dropitx`), not part of Python build
├── docs/                   # Project docs
├── plans/                  # Plans and reports
├── docker-compose.yml      # Local Postgres + MinIO + bucket creation
├── Dockerfile              # API container image
├── render.yaml             # Render deployment blueprint (legacy cloud-Supabase path)
├── pyproject.toml          # Python packaging + dev deps
├── requirements.txt        # Runtime deps
└── uv.lock                 # Reproducible installs
```

## Directory Purposes

**`app/`:**
- Purpose: All HTTP routing; each subpackage owns one auth boundary
- Contains: `APIRouter` modules; each subpackage has a `router.py` aggregator
- Key files: `app/main.py`, `app/dependencies.py`, `app/public/router.py`, `app/dashboard/team_helpers.py`

**`core/`:**
- Purpose: Infrastructure and shared utilities
- Contains: `db.py` (PostgREST-compatible shim over asyncpg + MinIO/boto3), `supabase.py` (client accessors), `security.py` (Firebase JWT verify, API key/password hashing), `config.py` (Settings), `rate_limit.py`, `encryption.py`, `exceptions.py`, `logging_config.py`, `middleware.py`, `nanoid.py`, `extract_text.py`, `language_detect.py`, `thumbnail.py`

**`models/`:**
- Purpose: Pydantic request/response DTOs, one module per domain
- Key files: `models/share.py`, `models/team.py`, `models/api_key.py`

**Schema directories (three, different roles):**
- `infra/init/` — `01_schema.sql`, `02_rpc_functions.sql`; source of truth for a fresh local DB, applied on first `docker compose up -d`
- `supabase/migrations/` — dated files (`20260529_base_schema.sql`, ...); historical cloud schema
- `migrations/` — numbered patches (`001_...` through `008_provision_firebase_user.sql`) layered on either backend

**`k8s/`:**
- Purpose: Actively-developed deployment path — `namespace.yaml`, `postgres.yaml`, `minio.yaml`, `api.yaml`, `migrate-job.yaml`, `create-secret.sh`, `auth-stub.sql` (stubs `auth.*` on vanilla Postgres)

**`tests/`:**
- Purpose: pytest suites; `tests/test_all_endpoints.py` runs over ASGI transport without a live DB, others need `docker compose up -d`

**`cli/`:**
- Purpose: Node.js CLI for the same API; own `package.json`; excluded from Python build

## Key File Locations

**Entry Points:**
- `app/main.py`: ASGI app (`uvicorn app.main:app`)

**Configuration:**
- `core/config.py`: Pydantic Settings (reads `.env`)
- `.env.example` / `.env.local.example`: env var baselines (existence only)
- `docker-compose.yml`: local infra

**Core Logic:**
- `core/db.py`: all DB/storage access
- `app/dependencies.py`: auth extraction
- `app/dashboard/team_helpers.py`: centralized role checks

**Testing:**
- `tests/test_*.py`; run with `pytest`

## Naming Conventions

**Files:**
- snake_case Python modules named after the resource: `file_requests.py`, `team_invites.py`
- Private/shared helpers prefixed with underscore: `app/public/_share_auth.py`
- Helper modules suffixed `_helpers`: `team_helpers.py`, `document_helpers.py`
- Tests: `tests/test_<area>.py`
- Migrations: `migrations/NNN_description.sql`; Supabase history: `YYYYMMDD_description.sql`

**Directories:**
- Router packages named by auth boundary/audience: `v1`, `dashboard`, `public`, `internal`, `auth`

## Where to Add New Code

**New Feature (endpoint group):**
- Primary code: new module in the matching auth-boundary package (`app/public/`, `app/dashboard/`, `app/internal/`, or `app/v1/`), then register its router in that package's `router.py`
- DTOs: `models/<domain>.py`
- Tests: `tests/test_<feature>.py`

**New query shape:**
- Extend `core/db.py` (shim), never raw SQL in routes

**Schema change:**
- Update/add SQL in `infra/init/` for fresh local DBs, and add a numbered patch in `migrations/` for existing DBs; check whether the cloud-Supabase path needs mirroring

**Utilities:**
- Shared helpers: `core/` (infra-level) or an `_`-prefixed module inside the router package (route-level)

**Background jobs:**
- `app/services/`, wired at startup in `app/main.py`

## Special Directories

**`dropitx_api.egg-info/`:**
- Purpose: Python packaging metadata
- Generated: Yes
- Committed: Yes (present in repo)

**`graphify-out/`, `.planning/`, `plans/`:**
- Purpose: Tooling/planning artifacts
- Generated: Yes (tooling)
- Committed: Partially (planning artifacts tracked; not runtime code)

**`__pycache__/`:**
- Generated: Yes
- Committed: No

---

*Structure analysis: 2026-08-16*
