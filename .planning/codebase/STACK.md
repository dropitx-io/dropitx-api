# Technology Stack

**Analysis Date:** 2026-08-16

## Languages

**Primary:**
- Python 3.12+ (pinned in `pyproject.toml` `requires-python`, `render.yaml` PYTHON_VERSION, `Dockerfile` base image) - entire API (`app/`, `core/`, `models/`)

**Secondary:**
- SQL - schema/migrations in `infra/init/`, `migrations/`, `supabase/migrations/`, `k8s/auth-stub.sql`
- JavaScript (Node.js) - separate CLI subproject in `cli/` (npm package, not part of the Python build)

## Runtime

**Environment:**
- Python 3.12 (CPython), ASGI via Uvicorn (`uvicorn app.main:app`)

**Package Manager:**
- pip / uv (Dockerfile uses `uv pip install --system`)
- Lockfile: `uv.lock` present; `requirements.txt` + `pyproject.toml` are the manifests

## Frameworks

**Core:**
- FastAPI >=0.115.0 - web framework, routers registered in `app/main.py`
- Pydantic + pydantic-settings >=2.7.0 - DTOs in `models/`, `Settings` in `core/config.py`

**Testing:**
- pytest >=8.0 + pytest-asyncio >=0.24 (`asyncio_mode = "auto"`, `testpaths = ["tests"]` in `pyproject.toml`)
- httpx ASGI transport for endpoint tests (`tests/test_all_endpoints.py`)

**Build/Dev:**
- setuptools >=75.0 build backend
- Docker multi-stage build (`Dockerfile`), docker-compose for local infra (`docker-compose.yml`)
- No linter/formatter config detected (no ruff/black/flake8 files)

## Key Dependencies

**Critical:**
- python-jose[cryptography] >=3.3.0 - Firebase ID token RS256 verification (`core/security.py`)
- asyncpg >=0.30.0 - direct Postgres access via the PostgREST-compatible shim (`core/db.py`)
- boto3 >=1.35.0 - MinIO/S3 storage client (`core/db.py:441`)
- bcrypt >=4.2.0 - password hashing (`core/security.py`)
- cryptography >=42.0.0 - AES-256-GCM E2E encryption (`core/encryption.py`)
- httpx >=0.28.0 - outbound HTTP (Firebase cert fetch in `core/security.py`)

**Infrastructure:**
- uvicorn[standard] >=0.34.0 - ASGI server
- python-multipart >=0.0.18 - file uploads
- qrcode[pil] >=8.0 - QR code generation (`app/public/qrcode.py`)
- dnspython >=2.6.0 - custom-domain DNS verification (`app/dashboard/domains.py`)
- psycopg2-binary - installed in Docker image only (Dockerfile), for migration tooling

Note: `requirements.txt` includes asyncpg/boto3/qrcode/dnspython; `pyproject.toml` dependencies list omits them — requirements.txt is the deployable source of truth.

## Configuration

**Environment:**
- Pydantic `Settings` (`core/config.py`) loads `.env` with `extra="ignore"`
- Key settings: `firebase_project_id`, `database_url`, `s3_endpoint`/`s3_access_key`/`s3_secret_key`, `allowed_origins`, `frontend_url`, legacy `supabase_url` (public storage URL construction only, not auth)
- `.env`, `.env.example`, `.env.local.example` present (contents not read)

**Build:**
- `pyproject.toml` (packages: `app*`, `core*`, `models*`), `requirements.txt`, `Dockerfile`, `docker-compose.yml`, `render.yaml`, `k8s/*.yaml`

## Platform Requirements

**Development:**
- Python 3.12+, Docker (Postgres 16-alpine + MinIO via `docker compose up -d`; `infra/init/*.sql` auto-applied on first boot)

**Production:**
- Kubernetes (`k8s/`: namespace, postgres, minio, api, migrate-job manifests) — active path
- Render (`render.yaml`) — legacy path; env vars now Firebase-based (FIREBASE_PROJECT_ID, SUPABASE_URL, ALLOWED_ORIGINS, FRONTEND_URL)

---

*Stack analysis: 2026-08-16*
