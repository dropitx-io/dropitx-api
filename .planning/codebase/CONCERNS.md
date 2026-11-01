# Codebase Concerns

**Analysis Date:** 2026-08-16

## Tech Debt

**Documentation drift — auth migrated to Firebase, docs still say Supabase JWKS:**
- Issue: `core/security.py` verifies **Firebase ID tokens** (`verify_firebase_jwt`, x509 certs keyed by `kid`, `firebase_project_id` in `core/config.py`), but `CLAUDE.md`, `README.md`, and `docs/system-architecture.md` still describe JWT verification against Supabase's JWKS endpoint and list `SUPABASE_URL`/`SUPABASE_ANON_KEY` as auth requirements. Neither `CLAUDE.md` nor `README.md` mentions Firebase at all (0 hits).
- Files: `core/security.py`, `core/config.py:5-10`, `CLAUDE.md`, `README.md`, `docs/system-architecture.md`
- Impact: New contributors and deploy configs (env vars) will wire the wrong auth backend; `FIREBASE_PROJECT_ID` is required but undocumented in the main docs.
- Fix approach: Update CLAUDE.md/README auth sections and `.env.example`/`render.yaml` env var lists to Firebase; keep Supabase vars documented only for the URL-building leftover (below).

**`settings.supabase_url` still used to build public storage URLs:**
- Issue: 11 call sites format share/thumbnail URLs as `{supabase_url}/storage/v1/object/public/html-files/...` even though storage is MinIO now. If `SUPABASE_URL` is unset (default `""`), returned `share_url`/thumbnail URLs are broken relative paths.
- Files: `app/internal/upload.py:271,436`, `app/internal/multi_upload.py:140`, `app/internal/images.py:81`, `app/internal/publish.py:110,359`, `app/public/preview.py:252,264`, `app/public/oembed.py:109`, `core/thumbnail.py:75`
- Impact: URL generation silently depends on a legacy setting that no longer means "storage host"; mid-migration hybrid coupling.
- Fix approach: Introduce a dedicated `public_storage_base_url` setting resolved from the MinIO/CDN endpoint; replace all 11 call sites.

**Three overlapping schema directories, no single migration tool:**
- Issue: `infra/init/` (fresh local DB source of truth), `supabase/migrations/` (legacy cloud history), and `migrations/` (later incremental patches) coexist with no ordering/versioning tool; `k8s/auth-stub.sql` stubs `auth.*` so Supabase-written SQL applies on vanilla Postgres.
- Files: `infra/init/01_schema.sql`, `infra/init/02_rpc_functions.sql`, `supabase/migrations/`, `migrations/`, `k8s/auth-stub.sql`, `k8s/migrate-job.yaml`
- Impact: Schema changes must be manually mirrored; easy for local, k8s, and any lingering Supabase-cloud deployments to diverge silently.
- Fix approach: Adopt a real migration runner (e.g. Alembic or plain numbered SQL applied by `migrate-job`), collapse `infra/init/` into its baseline, and freeze/archive `supabase/migrations/`.

**Stale Render deployment path:**
- Issue: `render.yaml` predates both the local-Postgres/MinIO migration and the Firebase auth migration; it assumes cloud Supabase for data + storage. Active deployment is the newer `k8s/` manifests (and Dokploy tunnel exposure per the security audit).
- Files: `render.yaml`, `k8s/*.yaml`
- Impact: Deploying via Render blueprint produces a broken or misconfigured instance.
- Fix approach: Either update `render.yaml` env vars (DATABASE_URL, S3_*, FIREBASE_PROJECT_ID) or delete it and document k8s as the only path.

**Hand-rolled PostgREST shim (`core/db.py`) is a growing bespoke ORM:**
- Issue: 533-line shim reimplements PostgREST filter operators, nested-select JOIN parsing, and S3 storage, plus a module-global daemon-thread event loop (`_start_background_loop`, `core/db.py:34-61`) bridging sync callers to asyncpg. All new query shapes must be added here.
- Files: `core/db.py`
- Impact: Single point of failure with no test coverage of its own; the background loop is process-global state that complicates testing, reload, and multi-worker debugging; subtle bugs (e.g. the `profiles.py` `true`/`True` NameError class of error) originate at this seam.
- Fix approach: Add dedicated unit tests for the shim's filter/JOIN parsing; longer term, migrate routes to direct asyncpg/SQL or SQLAlchemy Core and retire the shim.

## Known Bugs

**`GET /health/deep` returns 404 (deferred from phase 01):**
- Symptoms: `tests/test_all_endpoints.py::TestHealth::test_health_deep` gets 404 instead of 200 — route mismatch/removal, not a DB-down degraded response.
- Files: `app/main.py`, `tests/test_all_endpoints.py`
- Trigger: Any request to `/health/deep`.
- Workaround: None; documented in `.planning/phases/01-security-hardening/deferred-items.md`.

**`set_password` returns 404 before auth check:**
- Symptoms: `POST /shares/{slug}/set-password` with no auth and a nonexistent slug returns 404 instead of 401 — the handler fetches the share row before the auth guard.
- Files: `app/public/shares.py`, `tests/test_public_api_validation.py::TestSetPassword`
- Trigger: Unauthenticated request to a nonexistent slug.
- Workaround: None; minor slug-existence oracle for unauthenticated callers.

**Comments validation reports only `content` errors:**
- Symptoms: 422 responses omit `author_name` field errors (`TestShareComments` failures, 3 tests).
- Files: `app/public/shares.py` (comments handler)
- Trigger: POST comment with missing/empty `author_name`.
- Workaround: None; deferred in phase 01.

## Security Considerations

**Prior critical findings (audit 2026-08-12) — verified fixed:**
- `POST /shares/{slug}/encrypt` now enforces ownership (`authorize_owner` at `app/public/encryption.py:184`, requires JWT owner or `delete_token`).
- `GET /api/download/group/{slug}` now rate-limited (`check_bulk_download_rate_limit`, 10/min/IP, `app/internal/download.py:80`).
- `app/public/profiles.py:71` `true` → `True` NameError fixed.
- Public share reads now use `check_public_read_rate_limit` (60/min/IP, `app/public/encryption.py:135`, `core/rate_limit.py`).

**Rate limiting is mostly fail-open and DB-dependent:**
- Risk: All limiters delegate to Postgres RPC `check_rate_limit`; upload/oembed/bulk-download/public-read tiers are **fail-open** — if the DB is degraded or the RPC errors, limits vanish exactly when the system is under stress. Only password guessing is fail-closed.
- Files: `core/rate_limit.py:41-103`
- Current mitigation: Per-tier fail-open/fail-closed choice is explicit and logged.
- Recommendations: Consider fail-closed (or in-process fallback limiter) for the bulk-download and upload tiers; monitor RPC failure warnings.

**Bulk ZIP download still buffers entirely in memory:**
- Risk: `download_group` builds the whole archive in `io.BytesIO` (`app/internal/download.py:65,125`). Rate limit (10/min/IP, fail-open) bounds request count but not per-request size — one heavy group can still pull multi-GB into process memory.
- Files: `app/internal/download.py`
- Current mitigation: Per-IP rate limit only.
- Recommendations: Cap total group size before zipping; stream the archive instead of buffering.

**`GET /api/domains/resolve/{domain}` publicly reachable (audit Medium, status unverified as fixed):**
- Risk: Reverse-proxy-only endpoint leaks team_id/slug/plan/brand assets for verified domains; hidden from docs but not access-restricted.
- Files: `app/dashboard/domains.py:352`
- Recommendations: Gate behind an internal shared-secret header set by the proxy, or rate-limit by IP. Verify whether phase 01 addressed this.

**No global rate-limit middleware:**
- Risk: Every route relies on its own explicit limiter call; a new public route added without one is unprotected by default (this is how the audit's findings arose).
- Files: `app/main.py` (only CORS middleware registered)
- Recommendations: Add a default per-IP middleware tier or a lint/test asserting public routes call a limiter.

**Non-atomic file-request upload count check:**
- Risk: `upload_count >= max_files` check-then-increment races under concurrent uploads; bounded by the upload rate limit but can exceed `max_files` slightly.
- Files: `app/public/file_requests.py`
- Recommendations: Move the check into a single SQL `UPDATE ... WHERE upload_count < max_files RETURNING` statement.

## Performance Bottlenecks

**Sync-over-async DB bridge doubles thread hops:**
- Problem: Every request path goes async route → `asyncio.to_thread()` → sync shim → cross-thread `run_coroutine_threadsafe` into the background loop → asyncpg.
- Files: `core/db.py:34-61` and all route modules
- Cause: PostgREST-client API compatibility preserved during migration.
- Improvement path: Expose a native async API from `core/db.py` and call it directly from routes, removing two thread hops per query.

**In-memory ZIP assembly:** see Security above (`app/internal/download.py`).

**QR/thumbnail generation is CPU-per-request:**
- Problem: `/qr/{slug}` PNG encoding and thumbnail generation run in-process with no caching noted.
- Files: `app/public/qrcode.py`, `core/thumbnail.py`
- Improvement path: Cache generated PNGs by slug (they're immutable per share).

## Fragile Areas

**`core/db.py` shim:**
- Files: `core/db.py` (533 lines)
- Why fragile: Bespoke PostgREST operator/JOIN parsing; a typo like `true` vs `True` compiles fine and 500s at runtime inside broad `try/except Exception` blocks; global loop state.
- Safe modification: Extend the shim (per CLAUDE.md) rather than raw SQL in routes; add a shim-level test for any new operator/query shape.
- Test coverage: No dedicated `tests/test_db.py`; coverage is only incidental via endpoint tests requiring live Postgres/MinIO.

**`app/public/shares.py` (656 lines):**
- Files: `app/public/shares.py`
- Why fragile: Largest route module; mixes content fetch, passwords, burn-after-read, comments, delete-token auth; ordering of fetch-vs-auth already produced the 404-before-401 bug.
- Safe modification: Keep `_authorize_owner` as the single auth gate and call it before any row-dependent branching; run `tests/test_public_api_validation.py` and `tests/test_one_time_download.py`.
- Test coverage: Partial — 4 known failing validation tests (deferred).

**Mid-migration hybrid config (`core/config.py`):**
- Files: `core/config.py`
- Why fragile: Legacy `supabase_*` settings, new `firebase_project_id`, `database_url`, `s3_*` all coexist with empty-string defaults — misconfiguration fails at request time (broken URLs, auth failures), not startup.
- Safe modification: Add startup validation for required settings per deployment mode.
- Test coverage: `tests/test_dependencies.py` covers auth deps; no config validation tests.

## Scaling Limits

**Postgres RPC-based rate limiting:**
- Current capacity: One RPC round-trip per rate-limited request.
- Limit: Rate-limit table becomes a hot write path under traffic; DB degradation disables most limits (fail-open).
- Scaling path: Move to Redis or an in-process token bucket with DB fallback.

**Single-process in-memory workloads:**
- Current capacity: ZIP building, QR/thumbnail generation, and up-to-500MB file streaming all run in the API process.
- Limit: Memory blowup under concurrent bulk downloads; k8s pod OOM.
- Scaling path: Stream responses; offload heavy media work to background workers.

## Dependencies at Risk

**Supabase Auth remnants:**
- Risk: `SUPABASE_*` settings retained only for URL building (see Tech Debt); auth already moved to Firebase. Half-removed dependency invites confusion.
- Impact: Wrong env wiring in new deployments.
- Migration plan: Finish excising Supabase — replace URL builders, drop `supabase_url`/`supabase_anon_key`/`supabase_service_role_key` from `core/config.py`.

**Firebase cert fetch is a hard runtime dependency:**
- Risk: `_fetch_firebase_certs` (`core/security.py:30`) fetches Google's x509 certs over the network with a cache; extended Google outage or egress block breaks all JWT auth.
- Impact: All dashboard/internal endpoints 401.
- Migration plan: None needed; ensure cache TTL honors `max-age` and failures log clearly.

## Missing Critical Features

**No migration runner:**
- Problem: Schema changes are hand-applied SQL files across three directories (see Tech Debt).
- Blocks: Safe automated deploys; confidence that k8s `migrate-job` and local Docker are on the same schema.

**No global rate-limit / abuse default:** see Security.

## Test Coverage Gaps

**`core/db.py` shim internals:**
- What's not tested: Filter-operator parsing, nested-select JOINs, background-loop lifecycle, storage error paths.
- Files: `core/db.py`
- Risk: Regressions in the layer every endpoint depends on go unnoticed until a 500 in production.
- Priority: High

**Live-DB test suite has 5 known failures:**
- What's not tested (reliably): `/health/deep`, comments field validation, `set_password` auth ordering — documented in `.planning/phases/01-security-hardening/deferred-items.md`.
- Files: `tests/test_all_endpoints.py`, `tests/test_public_api_validation.py`
- Risk: A red baseline masks new regressions.
- Priority: High

**Security regression tests for audit fixes:**
- What's not tested: No test asserting `/shares/{slug}/encrypt` rejects anonymous callers or that `/api/download/group/{slug}` enforces its rate limit (`tests/test_rate_limit_boundaries.py` exists but coverage of these specific routes unverified).
- Files: `app/public/encryption.py`, `app/internal/download.py`, `tests/test_rate_limit_boundaries.py`
- Risk: The exact critical vulnerability class from the 2026-08-12 audit could silently regress.
- Priority: High

**Background cleanup service:**
- What's not tested: `app/services/` expired-share and file-request-upload cleanup loops.
- Files: `app/services/`
- Risk: Orphaned storage growth or accidental deletion of live data unnoticed.
- Priority: Medium

---

*Concerns audit: 2026-08-16*
