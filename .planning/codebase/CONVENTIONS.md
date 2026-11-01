# Coding Conventions

**Analysis Date:** 2026-08-16

## Naming Patterns

**Files:**
- Python modules: `snake_case.py` (e.g., `app/public/file_requests.py`, `core/logging_config.py`)
- Private/internal helper modules prefixed with underscore: `app/public/_share_auth.py`
- Route modules named after resource: `shares.py`, `teams.py`, `keys.py`; helpers as `{domain}_helpers.py` (`app/dashboard/team_helpers.py`, `app/v1/document_helpers.py`)
- Each route package has a `router.py` aggregator (`app/public/router.py`, `app/dashboard/router.py`, etc.)

**Functions:**
- `snake_case`, verb-first: `get_star_status`, `create_share`, `verify_firebase_jwt`
- Private module-level helpers prefixed underscore: `_cleanup_storage`, `_b64encode`, `_make_file_request_row`
- Async route handlers throughout; sync only for pure utilities

**Variables:**
- `snake_case`; response objects conventionally named `*_resp` (e.g., `share_resp`, `count_resp`)
- Module constants `UPPER_SNAKE` (e.g., `MOCK_SETTINGS` in tests)

**Types:**
- Pydantic models in `PascalCase` with role suffixes: `ShareBase`, `ShareCreate`, `ShareUpdate`, `ShareResponse`, `RevisionListResponse` (`models/share.py`)
- Route-local response models defined inline at top of route module (e.g., `StarStatus`, `StarAction` in `app/public/stars.py`)
- Modern union syntax: `str | None`, not `Optional[str]`

## Code Style

**Formatting:**
- No formatter config detected (no black/ruff/flake8/isort config in `pyproject.toml` or repo root)
- De facto style: 4-space indent, double quotes, `from __future__ import annotations` in newer modules

**Linting:**
- Not detected. Follow existing style manually.

## Import Organization

**Order (observed, e.g., `app/public/stars.py`):**
1. `from __future__ import annotations` (when present)
2. Stdlib (`asyncio`, `logging`, `json`)
3. Third-party (`fastapi`, `pydantic`, `httpx`)
4. Local (`app.dependencies`, `core.supabase`, `core.config`, `models.*`)

**Path Aliases:**
- None; absolute imports from top-level packages `app`, `core`, `models`

## Error Handling

**Patterns:**
- Routes raise `fastapi.HTTPException(status_code=..., detail=...)` directly for expected failures (404, 401, 403)
- Domain exceptions defined in `core/exceptions.py` (`RateLimitError` with `retry_after`, `ShareNotFoundError`, `SharePasswordRequired`) plus uniform `ErrorResponse` envelope (`error`, `detail`, `request_id`)
- Compensating cleanup on partial failure: storage uploaded but DB insert fails → `_cleanup_storage` / `_cleanup_batch` in `app/internal/upload.py`
- Auth dependency failures return 401 via `HTTPException` in `app/dependencies.py`

## Logging

**Framework:** stdlib `logging` with custom formatters in `core/logging_config.py`

**Patterns:**
- Every module: `logger = logging.getLogger(__name__)` (36 modules)
- JSON one-line logs in production (`ENV=production`) via `JSONFormatter`; human-readable `ReadableFormatter` in dev
- Request ID propagated via `ContextVar` (`request_id_var`), set by `RequestTrackingMiddleware` in `core/middleware.py`
- Structured extras supported on records: `status_code`, `method`, `path`, `duration_ms`, `client_ip`

## Comments

**When to Comment:**
- Module docstrings on every file (one-line purpose)
- Section dividers with `# ---------------------------------------------------------------------------` used widely in route modules and tests
- Inline comments explain intent/steps ("Get share id from slug") — existing codebase style, though sparse

**Docstrings:**
- Short one-line docstrings on route handlers and Pydantic models; no formal JSDoc/Sphinx convention

## Function Design

**Size:** Route handlers can be long (upload flows); helpers extracted as `_private` functions in the same module

**Parameters:** FastAPI `Depends()` for auth (`get_current_user`, `get_optional_user`, `get_api_key`), path/query params typed

**Return Values:** Pydantic response models or plain dicts; DB access always via `await asyncio.to_thread(lambda: client.table(...)...execute())`

## Module Design

**Exports:** No `__all__`; direct imports. `core/supabase.py` is a thin re-export facade over `core/db.py`

**Barrel Files:** `router.py` per package aggregates sub-routers; registered in `app/main.py`

**Node.js CLI (`cli/`):** separate conventions — CommonJS, `bin/dropitx.js` entry, tests via `bash test.sh`; do not apply Python conventions there

---

*Convention analysis: 2026-08-16*
