<!-- refreshed: 2026-08-16 -->
# Architecture

**Analysis Date:** 2026-08-16

## System Overview

```text
┌─────────────────────────────────────────────────────────────┐
│                     FastAPI App (`app/main.py`)              │
├───────────┬───────────┬───────────┬───────────┬─────────────┤
│  v1 (API  │ dashboard │  public   │ internal  │    auth     │
│   key)    │  (JWT)    │ (no auth) │  (JWT)    │   (JWT)     │
│ `app/v1/` │`app/dash- │`app/pub-  │`app/inter-│ `app/auth/` │
│           │ board/`   │ lic/`     │ nal/`     │             │
└─────┬─────┴─────┬─────┴─────┬─────┴─────┬─────┴──────┬──────┘
      │  Dependencies: `app/dependencies.py` (User/ApiKeyAuth) │
      ▼           ▼           ▼           ▼            ▼
┌─────────────────────────────────────────────────────────────┐
│  Core layer — `core/`                                        │
│  db shim (`core/db.py`) · security (`core/security.py`)     │
│  rate limit · encryption · logging · nanoid · extract_text  │
└──────────────┬─────────────────────────┬────────────────────┘
               ▼                         ▼
┌──────────────────────────┐  ┌──────────────────────────────┐
│ PostgreSQL via asyncpg   │  │ MinIO/S3 via boto3           │
│ (`core/db.py` bg loop)   │  │ (`core/db.py` .storage)      │
└──────────────────────────┘  └──────────────────────────────┘
External: Firebase Auth cert endpoint (JWT verify, `core/security.py`)
```

## Component Responsibilities

| Component | Responsibility | File |
|-----------|----------------|------|
| App entry | FastAPI app, CORS, router registration, `/health` | `app/main.py` |
| Auth deps | `get_current_user`, `get_optional_user`, `get_api_key`, `get_client_ip` | `app/dependencies.py` |
| v1 API | API-key-authenticated document CRUD + key management | `app/v1/documents.py`, `app/v1/keys.py`, `app/v1/revisions.py` |
| Dashboard | JWT-authenticated team/invite/domain management | `app/dashboard/teams.py`, `app/dashboard/team_invites.py`, `app/dashboard/team_helpers.py`, `app/dashboard/domains.py`, `app/dashboard/invitations.py` |
| Public | Unauthenticated share/search/analytics/oembed/profiles/etc. | `app/public/*.py` (aggregated in `app/public/router.py`) |
| Internal | Upload/publish/images/downloads/file requests (JWT or optional JWT) | `app/internal/upload.py`, `app/internal/publish.py`, `app/internal/images.py`, `app/internal/file_requests.py` |
| Auth session | Firebase session provisioning | `app/auth/router.py`, `app/auth/session.py` |
| DB/Storage shim | PostgREST-compatible fluent API over asyncpg + boto3/MinIO | `core/db.py` |
| Client accessors | `get_admin_client`/`get_anon_client`/`get_user_client` (all same singleton) | `core/supabase.py` |
| Security | Firebase ID token verification (x509 certs, 1h cache), API key hashing, bcrypt | `core/security.py` |
| Config | Pydantic `Settings` from `.env` | `core/config.py` |
| Background jobs | 5-min cleanup of expired file-request uploads / old revisions | `app/services/cleanup.py` |
| DTOs | Pydantic request/response models | `models/*.py` |

## Pattern Overview

**Overall:** Layered monolith — router packages grouped by auth boundary, over a shared core layer, over a hand-rolled PostgREST-compatible data shim.

**Key Characteristics:**
- Routers are grouped by *authentication method*, not by domain: `v1` (API key), `dashboard`/`internal`/`auth` (Firebase JWT), `public` (none)
- All DB/storage access goes through one fluent shim (`core/db.py`); routes never write raw SQL
- Authorization is enforced in application code (explicit `user_id`/role checks), not DB RLS — all three client accessors return the same singleton
- Sync `execute()` calls are bridged into async routes with `asyncio.to_thread()`

## Layers

**Routing layer (`app/`):**
- Purpose: HTTP endpoints, request validation, auth via `Depends()`
- Location: `app/v1/`, `app/dashboard/`, `app/public/`, `app/internal/`, `app/auth/`
- Contains: `APIRouter` modules; each package has a `router.py` aggregator included by `app/main.py` with prefixes `/api/v1`, `/api/dashboard`, `/api`, `/api`, `/api/auth`
- Depends on: `app/dependencies.py`, `core/`, `models/`
- Used by: `app/main.py`

**Dependency layer (`app/dependencies.py`):**
- Purpose: Extracts `User` (Firebase JWT) and `ApiKeyAuth` (`shk_`/`sht_` key) dataclasses; client IP
- Depends on: `core/security.py`, `core/supabase.py`

**Core layer (`core/`):**
- Purpose: Infrastructure and cross-cutting utilities
- Contains: `db.py`, `security.py`, `config.py`, `rate_limit.py`, `encryption.py` (AES-256-GCM), `exceptions.py`, `logging_config.py`, `middleware.py`, `nanoid.py`, `extract_text.py`, `language_detect.py`, `thumbnail.py`
- Used by: all router packages and `app/services/`

**Model layer (`models/`):**
- Purpose: Pydantic DTOs (`share.py`, `team.py`, `api_key.py`, `analytics.py`, `domain.py`, `file_request.py`)
- No behavior; imported by routers

**Data layer (`core/db.py`):**
- Purpose: Postgres (asyncpg pool on a dedicated background event-loop thread) + MinIO (`client.storage.from_()` via boto3), plus `.rpc()` for Postgres functions (e.g. `check_rate_limit`)

## Data Flow

### Primary Request Path (e.g. create share via upload)

1. Request hits router (`app/internal/upload.py`), auth resolved via `Depends(get_current_user)` (`app/dependencies.py`)
2. Route validates input (Pydantic model from `models/`), applies rate limit (`core/rate_limit.py` → Postgres RPC `check_rate_limit`)
3. Storage upload: `asyncio.to_thread(lambda: client.storage.from_("html-files").upload(...))` (`core/db.py`)
4. DB insert via shim: `client.table("shares").insert({...}).execute()`; on insert failure a compensating delete removes the orphaned storage object
5. Response DTO returned; slugs/tokens generated with `core/nanoid.py`

### Public read flow

1. `GET /api/shares/{slug}/content` (`app/public/shares.py`), password/burn checks via `app/public/_share_auth.py`
2. Content fetched from DB/storage through the shim
3. Analytics tracked fire-and-forget (`app/public/analytics.py`)

### Background cleanup

1. Startup task launches loop in `app/services/cleanup.py` (5-min interval)
2. Deletes expired file-request uploads and old share revisions via the shim

**State Management:**
- Stateless HTTP; all state in Postgres + MinIO. Module-level singletons for DB pool, event loop, and Firebase cert cache.

## Key Abstractions

**PostgREST shim (`DatabaseClient`):**
- Purpose: Drop-in replacement for supabase-py's fluent API (`.table().select().eq().execute()`, `.rpc()`, `.storage.from_()`)
- Examples: `core/db.py`, re-exported through `core/supabase.py`
- Pattern: Query-builder + background event loop; supports nested-select JOIN parsing (`"*, teams(id,name)"`) and PostgREST filter operators (`eq`, `is_`, `in_`, ...). Extend the shim for new query shapes — do not write raw SQL in routes.

**Auth dataclasses:**
- Purpose: `User` (Firebase JWT identity) and `ApiKeyAuth` (key identity with optional `team_id`)
- Examples: `app/dependencies.py`
- Pattern: Frozen dataclasses injected via FastAPI `Depends()`

**Role hierarchy:**
- Purpose: Team permissions — `owner (3) > editor (2) > viewer (1)`
- Examples: `app/dashboard/team_helpers.py`

## Entry Points

**ASGI app:**
- Location: `app/main.py` (`uvicorn app.main:app`)
- Triggers: HTTP requests
- Responsibilities: CORS middleware, router registration, `/health`, exception handlers, startup of background cleanup

**Background cleanup:**
- Location: `app/services/cleanup.py`
- Triggers: App startup; runs every 300s

## Architectural Constraints

- **Threading:** FastAPI async event loop + `asyncio.to_thread()` worker threads for every DB/storage call; `core/db.py` additionally runs its own dedicated event-loop thread for asyncpg. Never call the shim's sync `execute()` directly from the request event loop.
- **Global state:** Module-level singletons in `core/db.py` (`_loop`, `_pool`), `core/security.py` (`_CERTS_CACHE` Firebase cert cache, 1h TTL), `core/config.py` (`settings`).
- **Auth split:** Firebase Auth verifies JWTs (requires `FIREBASE_PROJECT_ID`); data/storage are fully local (Postgres + MinIO). `supabase_url` remains only for building public storage object URLs.
- **No RLS:** Authorization must be explicit in route code — the DB has no anon/service-role distinction locally.

## Anti-Patterns

### Raw SQL in routes

**What happens:** A route needs a query shape the shim lacks and reaches for `asyncpg` directly.
**Why it's wrong:** Bypasses the single data-access seam; breaks parity with the shim's filter/JOIN semantics and connection management.
**Do this instead:** Extend `core/db.py` (query builder / operator support) and use the fluent API.

### Blocking shim calls in async routes

**What happens:** Calling `client.table(...).execute()` directly inside an `async def` route.
**Why it's wrong:** `execute()` is synchronous and blocks the request event loop.
**Do this instead:** Wrap in `asyncio.to_thread(lambda: ...)` as done throughout `app/services/cleanup.py` and existing routes.

### Relying on client choice for authorization

**What happens:** Assuming `get_anon_client()` vs `get_admin_client()` differ in privilege.
**Why it's wrong:** All three accessors in `core/supabase.py` return the same singleton — there is no RLS locally.
**Do this instead:** Enforce ownership/role checks explicitly in the route (see `app/dashboard/team_helpers.py`).

## Error Handling

**Strategy:** Custom exceptions in `core/exceptions.py` (`RateLimitError`, `ShareNotFoundError`, `SharePasswordRequired`) with global handlers registered in `app/main.py`; routes also raise `fastapi.HTTPException` directly for auth failures.

**Patterns:**
- 401 from dependency layer on missing/invalid token or unknown API key (`app/dependencies.py`)
- Compensating transaction: storage cleanup when DB insert fails after upload
- Analytics endpoints always return 200 (fail-open)

## Cross-Cutting Concerns

**Logging:** `core/logging_config.py` — JSON in production (`ENV=production`), human-readable in dev; request ID tracking; middleware in `core/middleware.py`
**Validation:** Pydantic DTOs in `models/` + FastAPI parameter validation
**Authentication:** Firebase ID token verification against Google's x509 certs (`core/security.py`, `verify_firebase_jwt`); API keys stored as SHA-256 hashes, prefixes `shk_` (personal) / `sht_` (team)
**Rate limiting:** Postgres RPC `check_rate_limit` via `core/rate_limit.py`, per-IP, configurable fail-open/fail-closed

---

*Architecture analysis: 2026-08-16*
