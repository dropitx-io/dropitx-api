"""The PayPal REST client. Every call to PayPal goes through `PayPalClient._request`.

httpx with a 10 s timeout, and one in-memory access token that is fetched
again shortly before it expires. Log rule: a failed call logs the HTTP status
and PayPal's debug id, or, when PayPal does not answer, the method, the path
and the exception class. It never logs a body, a header value, the secret or
the token.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from urllib.parse import quote

import httpx

from app.billing.config import base_url
from core.config import settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
TOKEN_PATH = "/v1/oauth2/token"
# A token is fetched again this many seconds before PayPal says it runs out.
TOKEN_MARGIN_SECONDS = 60.0
_JSON = {"Content-Type": "application/json"}
# The shape of PayPal's issue codes, SUBSCRIPTION_STATUS_INVALID is one.
_ISSUE_SHAPE = re.compile(r"^[A-Z0-9_]+$")


class PayPalError(Exception):
    """A call failed: PayPal answered an error status, or did not answer at all."""

    def __init__(self, status_code: int | None, debug_id: str | None = None,
                 issue: str | None = None):
        self.status_code = status_code
        self.debug_id = debug_id
        # The issue code of an error body's first detail, when it has PayPal's
        # own shape. No other text of a body is kept.
        self.issue = issue
        super().__init__(f"PayPal call failed (status {status_code}, debug_id {debug_id})")


def _debug_id(response: httpx.Response) -> str | None:
    """PayPal's debug id from an error body, and nothing else from that body."""
    try:
        body = response.json()
    except ValueError:
        return None
    debug_id = body.get("debug_id") if isinstance(body, dict) else None
    return debug_id if isinstance(debug_id, str) else None


def _issue_of(response: httpx.Response) -> str | None:
    """PayPal's issue code from the first item of an error body's details, and
    nothing else from that body: only a string of capitals, digits and
    underscores passes."""
    try:
        body = response.json()
    except ValueError:
        return None
    details = body.get("details") if isinstance(body, dict) else None
    if not isinstance(details, list) or not details or not isinstance(details[0], dict):
        return None
    issue = details[0].get("issue")
    # fullmatch, not match: the $ of the pattern alone lets a final newline
    # through, and a newline must not get into a log line.
    if isinstance(issue, str) and _ISSUE_SHAPE.fullmatch(issue):
        return issue
    return None


class PayPalMissingId(PayPalError):
    """PayPal answered, and its answer has no id: a call whose result cannot be used."""

    def __init__(self) -> None:
        super().__init__(None)


def _id_of(document: dict) -> str:
    """The `id` of a resource PayPal created, or a PayPalError (no status) when it is missing."""
    resource_id = document.get("id")
    if not isinstance(resource_id, str) or not resource_id:
        raise PayPalMissingId()
    return resource_id


class PayPalClient:
    def __init__(self) -> None:
        # None is httpx's own transport; a test mounts an httpx.MockTransport here.
        self._transport: httpx.BaseTransport | None = None
        self._http: httpx.AsyncClient | None = None
        self._token: str | None = None
        self._token_key: tuple[str, str] | None = None
        self._token_expires_at = 0.0
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def set_transport(self, transport: httpx.BaseTransport | None) -> None:
        """Mount a transport, or pass None to go back to httpx's own."""
        self._transport = transport
        self._http = None
        self._token = None

    # --- the one way out ---------------------------------------------------
    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | list | None = None,
        content: bytes | None = None,
        headers: dict | None = None,
        bearer: bool = True,
    ) -> httpx.Response:
        """One call to PayPal. Raises PayPalError on no answer or a non-2xx status."""
        request_headers = dict(headers or {})
        if bearer:
            request_headers["Authorization"] = f"Bearer {await self._access_token()}"
        try:
            response = await self._client().request(
                method, base_url() + path, json=json_body, content=content, headers=request_headers,
            )
        except httpx.HTTPError as exc:
            # The class name only: an exception message can echo request details.
            logger.warning("PayPal %s %s failed: %s", method, path, type(exc).__name__)
            raise PayPalError(None) from None
        if response.status_code // 100 != 2:
            debug_id, issue = _debug_id(response), _issue_of(response)
            logger.warning(
                "PayPal %s %s answered %s debug_id=%s issue=%s",
                method, path, response.status_code, debug_id, issue,
            )
            raise PayPalError(response.status_code, debug_id, issue)
        return response

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=self._transport)
        return self._http

    # --- access token ------------------------------------------------------
    async def _access_token(self) -> str:
        key = (base_url(), settings.paypal_client_id)
        if self._token is None or self._token_key != key or time.monotonic() >= self._token_expires_at:
            await self._fetch_token(key)
        return self._token

    async def _fetch_token(self, key: tuple[str, str]) -> None:
        # The lock belongs to the running loop: under a test client every
        # request can run on a loop of its own.
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        async with self._lock:
            if self._token is not None and self._token_key == key and time.monotonic() < self._token_expires_at:
                return
            pair = f"{settings.paypal_client_id}:{settings.paypal_client_secret}".encode()
            response = await self._request(
                "POST", TOKEN_PATH,
                content=b"grant_type=client_credentials",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Authorization": "Basic " + base64.b64encode(pair).decode(),
                },
                bearer=False,
            )
            try:
                body = response.json()
                token = body["access_token"]
                expires_in = float(body["expires_in"])
            except (ValueError, KeyError, TypeError) as exc:
                raise PayPalError(response.status_code) from exc
            self._token, self._token_key = token, key
            self._token_expires_at = time.monotonic() + expires_in - TOKEN_MARGIN_SECONDS

    # --- Subscriptions API -------------------------------------------------
    async def create_subscription(self, plan_id: str, application_context: dict) -> dict:
        """Create a subscription in APPROVAL_PENDING. The call carries a
        PayPal-Request-Id, as PayPal's samples do. This client does not retry
        a call."""
        response = await self._request(
            "POST", "/v1/billing/subscriptions",
            json_body={"plan_id": plan_id, "application_context": application_context},
            headers={"PayPal-Request-Id": str(uuid.uuid4())},
        )
        return response.json()

    async def get_subscription(self, subscription_id: str) -> dict:
        """The subscription as PayPal holds it: its status and its links. PayPal
        gives an approve link while it is waiting for approval."""
        response = await self._request(
            "GET", f"/v1/billing/subscriptions/{quote(subscription_id, safe='')}",
        )
        return response.json()

    async def cancel_subscription(self, subscription_id: str) -> None:
        path = f"/v1/billing/subscriptions/{quote(subscription_id, safe='')}/cancel"
        await self._request("POST", path, json_body={"reason": "OTHER"})

    # --- Webhooks API ------------------------------------------------------
    async def verify_webhook_signature(self, signature: dict[str, str], webhook_id: str,
                                       raw_event: bytes) -> str | None:
        """Postback check. The event goes back exactly as it was received:
        PayPal warns that a parsed and re-serialised copy can fail verification."""
        content = b"{" + b",".join(
            json.dumps(name).encode() + b":" + json.dumps(value).encode()
            for name, value in signature.items()
        ) + b',"webhook_id":' + json.dumps(webhook_id).encode() \
            + b',"webhook_event":' + raw_event + b"}"
        response = await self._request(
            "POST", "/v1/notifications/verify-webhook-signature", content=content, headers=_JSON,
        )
        try:
            status = response.json().get("verification_status")
        except (ValueError, AttributeError) as exc:
            raise PayPalError(response.status_code) from exc
        return status if isinstance(status, str) else None

    # --- Catalog Products and Plans APIs (the setup command) ---------------
    async def create_product(self, name: str, description: str) -> str:
        response = await self._request(
            "POST", "/v1/catalogs/products",
            json_body={"name": name, "description": description, "type": "SERVICE"},
            headers=_JSON,
        )
        return _id_of(response.json())

    async def create_plan(self, plan: dict) -> str:
        response = await self._request("POST", "/v1/billing/plans", json_body=plan, headers=_JSON)
        return _id_of(response.json())

    async def list_webhooks(self) -> list[dict]:
        response = await self._request("GET", "/v1/notifications/webhooks")
        return response.json().get("webhooks") or []

    async def get_webhook(self, webhook_id: str) -> dict | None:
        """The webhook, or None when PayPal has none with that id."""
        try:
            response = await self._request(
                "GET", f"/v1/notifications/webhooks/{quote(webhook_id, safe='')}",
            )
        except PayPalError as exc:
            if exc.status_code == 404:
                return None
            raise
        return response.json()

    async def create_webhook(self, url: str, event_types: list[str]) -> str:
        response = await self._request(
            "POST", "/v1/notifications/webhooks",
            json_body={"url": url, "event_types": [{"name": name} for name in event_types]},
            headers=_JSON,
        )
        return _id_of(response.json())

    async def update_webhook(self, webhook_id: str, ops: list[dict]) -> None:
        """Replace fields of a webhook (a JSON Patch with `replace` operations only)."""
        path = f"/v1/notifications/webhooks/{quote(webhook_id, safe='')}"
        await self._request("PATCH", path, json_body=ops, headers=_JSON)


paypal = PayPalClient()
