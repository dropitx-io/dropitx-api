from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from core.config import settings
from app.v1.router import router as v1_router
from app.dashboard.router import router as dashboard_router, invite_actions
from app.public.router import router as public_router
from app.internal.router import router as internal_router
from app.auth.router import router as auth_router
from app.billing.router import router as billing_router
from app.internal.upload_body import DefaultBodyLimit


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the app's own logging and the expiry cleanup loop with the server.

    Under pytest (``PYTEST_CURRENT_URL`` in the environment) neither runs: the
    suite's log tests capture through pytest's own handler, and the cleanup
    loop must never touch a test database. Uvicorn's access lines are left as
    they were: the app's own lines are new, nothing written today is lost."""
    under_pytest = "PYTEST_CURRENT_URL" in os.environ
    task: asyncio.Task | None = None
    disk_task: asyncio.Task | None = None
    if not under_pytest:
        from core.logging_config import sanitize_uvicorn_error_handler, setup_logging

        setup_logging(level=settings.log_level)
        # Nothing written today is lost: the access lines stay at INFO, and so
        # do the server's own startup and shutdown lines on uvicorn.error.
        logging.getLogger("uvicorn.access").setLevel(logging.INFO)
        logging.getLogger("uvicorn.error").setLevel(logging.INFO)
        # The server's error records ("Exception in ASGI application") go
        # through the app's sanitizing formatter, so a failed row write never
        # prints its row on the server's own path.
        sanitize_uvicorn_error_handler()
        from app.services.cleanup import run_cleanup_loop
        from app.services.disk_watch import run_disk_watch_loop

        task = asyncio.create_task(run_cleanup_loop())
        disk_task = asyncio.create_task(run_disk_watch_loop())
    try:
        yield
    finally:
        for started in (task, disk_task):
            if started is not None:
                started.cancel()
                try:
                    await started
                except asyncio.CancelledError:
                    pass


_tags_metadata = [
    {
        "name": "Health",
        "description": "Health check endpoint.",
    },
    {
        "name": "Documents",
        "description": "Document CRUD operations. Authenticated via API key (`shk_` / `sht_` prefix).",
    },
    {
        "name": "API Keys",
        "description": "Create, list, and revoke API keys. Authenticated via JWT.",
    },
    {
        "name": "Teams",
        "description": "Team and member management. Authenticated via JWT.",
    },
    {
        "name": "Team Invites",
        "description": "Team invitation lifecycle — create, list, revoke, resend, bulk invite.",
    },
    {
        "name": "Team Events & Shares",
        "description": "Audit events and shared content within a team.",
    },
    {
        "name": "Invitations",
        "description": "List, accept, and decline invitations received by the current user.",
    },
    {
        "name": "Tags",
        "description": "Tag CRUD and share-tag assignment. Authenticated via JWT.",
    },
    {
        "name": "Folders",
        "description": "Folder CRUD and share-folder organization. Authenticated via JWT.",
    },
    {
        "name": "Upload",
        "description": "Upload HTML/Markdown files for sharing. Optional JWT auth.",
    },
    {
        "name": "Publish",
        "description": "Publish editor content as a shareable URL. Requires JWT.",
    },
    {
        "name": "Images",
        "description": "Upload embedded images for the editor. Requires JWT.",
    },
    {
        "name": "Shares",
        "description": "Public share operations — delete, password protect, unlock.",
    },
    {
        "name": "Search",
        "description": "Public full-text search across shares.",
    },
    {
        "name": "Analytics",
        "description": "Anonymous view tracking. Always returns 200.",
    },
    {
        "name": "oEmbed",
        "description": "oEmbed discovery endpoint for share embedding.",
    },
    {
        "name": "Billing",
        "description": "The Pro plans, the PayPal checkout and PayPal's webhook.",
    },
]

app = FastAPI(
    title="DropItX API",
    description=(
        "Backend for DropItX — a file and text sharing platform with team collaboration.\n\n"
        "**Authentication methods:**\n"
        "- **JWT (Firebase Auth):** `Authorization: Bearer <firebase_id_token>` — used for dashboard, upload, publish, image, and /api/auth/session endpoints\n"
        "- **API Key:** `Authorization: Bearer shk_...` or `sht_...` — used for v1 document endpoints\n\n"
        "**Rate limiting:**\n"
        "- Upload/publish: per-IP, configurable\n"
        "- Analytics: 60/min per IP (fail-open)\n"
        "- oEmbed: 60/min per IP (fail-open)\n"
        "- Password unlock: 5 per 10min per IP+slug"
    ),
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=_tags_metadata,
    contact={"name": "DropItX", "url": "https://dropitx.com"},
    license_info={"name": "Private"},
    lifespan=lifespan,
)

# Added first, so it sits inside CORS: its 413 carries the CORS headers.
app.add_middleware(DefaultBodyLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins if settings.allowed_origins != "*" else ["*"],
    allow_credentials=settings.allowed_origins != "*",
    allow_methods=["*"],
    allow_headers=["*"],
    # A 429's wait time must be readable by the browser app.
    expose_headers=["Retry-After"],
)

# Stage 1 rule: no cache may ever hold an answer of the account-key and
# account endpoints — success or error. The success handlers already set the
# header; the middleware is the one place that also covers the answers raised
# before (401 without credentials, 403 for a team key) or beside (422 for a
# body that is not JSON) the handler, which FastAPI renders without it. The
# header is written unconditionally: a value another component set on these
# two paths cannot win silently.
_ACCOUNT_NO_STORE_PATHS = frozenset({"/api/account", "/api/account/key"})
# Stage 2: the vault endpoints answer ciphertext and wrapped keys; no cache may
# hold any of them either (the whole /api/vaults tree).
_VAULT_NO_STORE_PREFIX = "/api/vaults"
# Stage 3: a checkout answer names the account's subscription and no cache may
# hold it; the webhook is PayPal's and has no reason to be cached. The public
# plans (GET /api/billing/plans) are the exception: prices, cacheable for 5 minutes.
_BILLING_NO_STORE_PATHS = frozenset({"/api/billing/subscriptions", "/api/webhooks/paypal"})
# Stage 3 sharing: a share-key lookup answer is another user's wrapped key
# material with a rotation behind it; no cache may hold any of it past a
# rotation — any status, errors included (401 without credentials, 403 for a
# team key, 429 from the lookup rate limit).
_SHARE_KEY_NO_STORE_PREFIX = "/api/users/"
_SHARE_KEY_NO_STORE_SUFFIX = "/share-key"
# Stage 3 sharing: a grant answer names another user's wrapped key material;
# no cache holds any of it (the vaults prefix already covers the vault-side
# grant routes; this covers /api/share-grants/*).
_GRANT_NO_STORE_PREFIX = "/api/share-grants"


def _is_no_store_path(path: str) -> bool:
    path = path.rstrip("/")
    return (
        path in _ACCOUNT_NO_STORE_PATHS
        or path in _BILLING_NO_STORE_PATHS
        or path == _VAULT_NO_STORE_PREFIX
        or path.startswith(_VAULT_NO_STORE_PREFIX + "/")
        or (
            path.startswith(_SHARE_KEY_NO_STORE_PREFIX)
            and path.endswith(_SHARE_KEY_NO_STORE_SUFFIX)
        )
        or path.startswith(_GRANT_NO_STORE_PREFIX)
    )


@app.middleware("http")
async def no_store_on_account_answers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    response = await call_next(request)
    if _is_no_store_path(request.url.path):
        response.headers["cache-control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def unhandled_error_with_no_store(request: Request, exc: Exception) -> Response:
    """The answer of last resort for an unhandled exception.

    Starlette routes a handler registered for `Exception` to the server error
    middleware, so this replaces its own bare page for every route: the body
    and the status are exactly what it answered before, and the exception is
    still re-raised after the response, so the server logs it as before. The
    only difference is the cache header on the two account paths — this
    answer never passes through the middleware above, which is why the
    header is set here.
    """
    response = PlainTextResponse("Internal Server Error", status_code=500)
    if _is_no_store_path(request.url.path):
        response.headers["cache-control"] = "no-store"
    return response


app.include_router(v1_router, prefix="/api/v1")
app.include_router(dashboard_router, prefix="/api/dashboard")
app.include_router(invite_actions, prefix="/api")
app.include_router(public_router, prefix="/api")
app.include_router(internal_router, prefix="/api")
app.include_router(auth_router, prefix="/api/auth")
app.include_router(billing_router, prefix="/api")


@app.get("/health", tags=["Health"])
async def health_check():
    body: dict = {"status": "ok"}
    # F-2: the free space appears only while the disk alarm holds — a healthy
    # disk answers exactly what it always answered.
    from app.services.disk_watch import alarm_state

    alarm = alarm_state()
    if alarm:
        body["disk_free_percent"] = round(alarm["free_percent"], 2)
        body["disk_free_bytes"] = alarm["free_bytes"]
        body["disk_total_bytes"] = alarm["total_bytes"]
    return body
