# Testing Patterns

**Analysis Date:** 2026-08-16

## Test Framework

**Runner:**
- pytest >= 8.0 with pytest-asyncio >= 0.24 (`asyncio_mode = "auto"`)
- Config: `pyproject.toml` `[tool.pytest.ini_options]` (`testpaths = ["tests"]`)

**Assertion Library:**
- Plain pytest `assert` + `pytest.raises`

**Run Commands:**
```bash
pytest                             # all tests (integration files need docker compose up -d)
pytest tests/test_preview.py -v    # single file
pytest -k "test_name" -v           # single test by name
docker compose up -d               # Postgres + MinIO for integration-style tests
```

## Test File Organization

**Location:**
- Separate `tests/` directory (not co-located); ~2,700 lines across 11 files

**Naming:**
- `tests/test_{feature}.py` (e.g., `test_file_requests.py`, `test_encryption.py`, `test_rate_limit_boundaries.py`)

**Structure:**
```
tests/
├── test_all_endpoints.py       # route wiring/status codes over ASGI, no live DB
├── test_dependencies.py        # auth dependency unit tests (Firebase JWT)
├── test_encryption.py          # pure crypto unit tests, no I/O
├── test_file_requests.py       # TestClient + mocked DB client
└── ...                         # auth_session, custom_domains, preview, profiles, etc.
```

No shared `conftest.py` — fixtures are defined per-file and duplicated where needed.

## Test Structure

**Suite Organization:**
```python
class TestKeyGeneration:
    def test_generate_key_bundle(self):
        bundle = generate_encryption_key()
        assert isinstance(bundle, KeyBundle)
```
- Classes group related cases (`TestBase64Helpers`, `TestCreateFileRequest`); simple modules use bare functions
- Section dividers (`# ----`) separate fixture blocks from test groups
- Big docstring inventories at module top (`tests/test_all_endpoints.py` lists all 52+ endpoints)

**Patterns:**
- Setup via fixtures, including `@pytest.fixture(autouse=True)` for settings mocking and dependency-override cleanup
- Sync tests call async deps with `asyncio.run(...)` (`tests/test_dependencies.py`); HTTP tests use `TestClient` or `AsyncClient(transport=ASGITransport(app=app))`

## Mocking

**Framework:** `unittest.mock` (`patch`, `MagicMock`, `AsyncMock`)

**Patterns:**
```python
@pytest.fixture(autouse=True)
def mock_settings():
    with patch("core.config.settings") as mock:
        mock.firebase_project_id = "test-project"
        mock.cors_origins = ["*"]
        yield mock

@patch("app.dependencies.verify_firebase_jwt")
def test_claims_valid_token(mock_verify):
    mock_verify.return_value = {"sub": "uid-1"}
```
- Auth bypass via FastAPI `app.dependency_overrides[get_current_user] = ...`, with an autouse `cleanup_overrides` fixture clearing overrides after each test (`tests/test_file_requests.py`)
- DB shim mocked by patching `get_admin_client` and returning `MagicMock` chains that mimic `.table().select().eq().execute()`

**What to Mock:**
- `core.config.settings` (avoids `.env` requirement), Firebase JWT verification, `get_admin_client` DB access, storage calls

**What NOT to Mock:**
- Pure crypto in `core/encryption.py` (tested directly), route wiring/status codes, Pydantic validation

## Fixtures and Factories

**Test Data:**
```python
def _make_file_request_row(**overrides):
    row = {...defaults...}
    row.update(overrides)
    return row
```
- Row-factory helper functions with `**overrides` per test file; `MOCK_SETTINGS` dicts for settings values

**Location:**
- Inline in each test file; no `tests/fixtures/` directory

## Coverage

**Requirements:** None enforced; no coverage tooling configured

**View Coverage:**
```bash
pip install pytest-cov && pytest --cov=app --cov=core   # not currently set up
```

## Test Types

**Unit Tests:**
- `test_encryption.py`, `test_dependencies.py` — pure functions and auth deps, fully mocked/no I/O

**Integration Tests:**
- Most other files hit the FastAPI app via `TestClient` with the DB client mocked; some files expect a live local Postgres/MinIO (`docker compose up -d` first per `CLAUDE.md`)
- `test_all_endpoints.py` verifies every route exists and returns expected status codes over ASGI transport without a live DB

**E2E Tests:**
- Not used for the API. The Node CLI (`cli/`) has its own `npm test` → `bash test.sh`

## Common Patterns

**Async Testing:**
```python
async def test_x(client):            # asyncio_mode = "auto", no marker needed
    ...
asyncio.run(get_firebase_claims(_req()))   # sync test invoking async dep
```

**Error Testing:**
```python
with pytest.raises(HTTPException) as exc:
    asyncio.run(get_firebase_claims(_req()))
assert exc.value.status_code == 401
```

---

*Testing analysis: 2026-08-16*
