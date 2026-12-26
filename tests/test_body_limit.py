"""Every request body is bounded while it is read (NEX-109).

The API runs in 512 Mi and the framework reads a whole JSON body into memory
before it looks at who is asking. These tests drive the app over ASGI and count
how many body bytes it actually takes.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from app.main import app
from tests.conftest import act_as, unique_ip

CHUNK = 16 * 1024
DEFAULT_LIMIT = 64 * 1024
WRITE_METHODS = ("post", "put", "patch", "delete")

# Routes that set a limit of their own: uploads and documents (NEX-64) and vaults.
OWN_LIMIT = {
    ("post", "/api/v1/documents"),
    ("patch", "/api/v1/documents/{slug}"),
    ("post", "/api/publish"),
    ("put", "/api/publish/{slug}"),
    ("post", "/api/upload"),
    ("post", "/api/upload/batch"),
    ("post", "/api/upload/multi"),
    ("post", "/api/images/upload"),
    ("post", "/api/cli/upload"),
    ("post", "/api/cli/upload/text"),
    ("post", "/api/requests/{slug}/upload"),
    ("post", "/api/encrypted"),
    ("put", "/api/encrypted/{slug}"),
    ("post", "/api/vaults"),
    ("patch", "/api/vaults/{vault_id}"),
    ("put", "/api/vaults/{vault_id}/items/{item_id}"),
}
# The PayPal webhook counts its own bytes, to 256 KiB.
LIMITS = {("post", "/api/webhooks/paypal"): 256 * 1024}

_OPERATIONS = [
    (method, path, "requestBody" in operation)
    for path, item in app.openapi()["paths"].items()
    for method, operation in item.items()
    if method in WRITE_METHODS
]


def send(
    method: str, path: str, chunks: int, *, declare: bool = False,
    headers: dict | None = None, seen: dict | None = None,
):
    """Run one request of `chunks` x 16 KiB; returns (status, body, bytes the app took)."""
    path = path.replace("{version_num}", "1").replace("{revision}", "1")
    while "{" in path:
        start, end = path.index("{"), path.index("}")
        path = path[:start] + str(uuid.uuid4()) + path[end + 1:]
    sent = {"content-type": "application/json", **unique_ip(), **(headers or {})}
    if declare:
        sent["content-length"] = str(chunks * CHUNK)
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method.upper(), "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "client": ("127.0.0.1", 50000), "server": ("test", 80),
        "headers": [(k.lower().encode(), v.encode()) for k, v in sent.items()],
    }
    taken, status, body = 0, None, b""

    async def receive():
        nonlocal taken
        if taken >= chunks * CHUNK:
            return {"type": "http.disconnect"}
        first = taken == 0
        taken += CHUNK
        data = (b'{"x":"' if first else b"a" * 6) + b"a" * (CHUNK - 6)
        return {"type": "http.request", "body": data, "more_body": taken < chunks * CHUNK}

    async def reply(message):
        nonlocal status, body
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    asyncio.run(app(scope, receive, reply))
    if seen is not None:
        seen.update(scope)
    return status, body, taken


@pytest.mark.parametrize(
    "method,path,has_body",
    [op for op in _OPERATIONS if (op[0], op[1]) not in OWN_LIMIT],
    ids=lambda value: str(value),
)
@pytest.mark.parametrize("declare", [False, True], ids=["chunked", "declared"])
def test_a_large_body_is_not_read(client, method, path, has_body, declare):
    limit = LIMITS.get((method, path), DEFAULT_LIMIT)

    status, body, taken = send(method, path, 256, declare=declare)  # 4 MiB, no credentials

    assert taken <= (0 if declare else limit + CHUNK), (status, body[:200])
    if has_body:
        assert status == 413, (status, body[:200])
        assert json.loads(body) == {"detail": "Request body too large. Maximum size is 64 KB."}


def test_the_listed_routes_exist():
    assert OWN_LIMIT <= {(method, path) for method, path, _ in _OPERATIONS}


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/api/v1/documents"),
        ("patch", "/api/v1/documents/{slug}"),
        ("post", "/api/publish"),
        ("put", "/api/publish/{slug}"),
    ],
)
def test_a_document_body_is_not_read_without_credentials(client, method, path):
    status, body, taken = send(method, path, 640)  # 10 MiB, inside the document limit

    assert (status, taken) == (401, 0), (status, body[:200])


def test_the_longest_comment_still_fits(client, seed):
    """5000 characters, each escaped to 12 bytes by a client that keeps JSON ASCII."""
    owner = seed.user()
    share = seed.share(owner, is_private=False)
    act_as(None)
    payload = json.dumps({"author_name": "\U0001F600" * 100, "content": "\U0001F600" * 5000})
    assert DEFAULT_LIMIT > len(payload) > 60_000

    resp = client.post(
        f"/api/shares/{share['slug']}/comments", content=payload,
        headers={"content-type": "application/json", **unique_ip()},
    )

    assert resp.status_code == 200, resp.text


def test_the_paypal_webhook_takes_more_than_the_default(client, monkeypatch):
    from core.config import settings

    for name in (
        "paypal_client_id", "paypal_client_secret", "paypal_webhook_id",
        "paypal_plan_monthly_id", "paypal_plan_yearly_id",
    ):
        monkeypatch.setattr(settings, name, "test-value")

    status, body, taken = send("post", "/api/webhooks/paypal", 8)  # 128 KiB

    assert taken == 8 * CHUNK and status == 400, (status, body[:200])
    assert b"invalid_json" in body


@pytest.mark.parametrize(
    "method,path", sorted(op for op in OWN_LIMIT if not op[1].startswith("/api/vaults"))
)
def test_a_route_with_its_own_limit_is_left_to_it(client, method, path):
    """Each must say so, or the 64 KB default would apply to its uploads.
    (The vault routes say so after sign-in; their own tests push large items.)"""
    scope: dict = {}
    send(method, path, 1, seen=scope)
    assert scope.get("dropitx.own_body_limit") is True
