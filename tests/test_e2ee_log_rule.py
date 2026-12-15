"""The log rule (design §12, Tameshi's finding): no handler on the E2EE paths
logs a body, a header value, a query string or any request field other than
slug, sizes, ids and status.

The JSON request-log middleware on main is dead code and stays unwired, so
these tests run the endpoints under caplog at DEBUG and assert a canary —
planted in the request fields a leaky handler would emit — is absent from
every record. The plain → encrypted path is included: it is the one flow
whose handler touches plaintext.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import uuid

from tests.conftest import act_as, unique_ip
from tests.test_e2ee import make_container, row_of

CANARY = f"DXE1LOG-{uuid.uuid4().hex}"

# The attributes every LogRecord carries; anything else on a record is an
# `extra` field a handler passed to the logger.
_RECORD_ATTRS = frozenset(
    logging.LogRecord("n", 0, "p", 1, "m", None, None).__dict__
) | {"message", "asctime"}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _all_log_text(caplog) -> str:
    """The server's own log records (app.*, core.*): the formatted message, any
    `extra` field the record carries, and a formatted exception if attached —
    a leak in any of the three counts. httpx/botocore/asyncio records belong
    to the test process's client, not to any server handler."""
    server = ("app", "core", "uvicorn")
    parts = []
    for r in caplog.records:
        if r.name.split(".")[0] not in server:
            continue
        parts.append(r.getMessage())
        parts.extend(
            str(v) for k, v in r.__dict__.items() if k not in _RECORD_ATTRS
        )
        if r.exc_text:
            parts.append(r.exc_text)
    return "\n".join(parts)


def test_encrypted_endpoints_log_no_request_fields(client, seed, caplog):
    owner = seed.user()
    act_as(owner)
    container, dek = make_container(canary=CANARY)

    with caplog.at_level("DEBUG"):
        # The canary rides in a query string, a header and an extra JSON/multipart
        # field — the fields a leaky handler would echo.
        created = client.post(
            "/api/encrypted",
            files={
                "file": ("item.dxe", container, "application/octet-stream"),
            },
            data={"dek_wrapped_owner": dek, "note": CANARY},
            headers={"X-Canary": CANARY, **unique_ip()},
        )
        slug = created.json()["slug"]
        assert created.status_code == 200, created.text
        seed.adopt(slug)

        assert client.get(
            f"/api/shares/{slug}", headers={"X-Canary": CANARY, **unique_ip()}
        ).status_code == 200
        assert client.get(
            f"/api/shares/{slug}/content", headers={"X-Canary": CANARY, **unique_ip()}
        ).status_code == 200

        updated = client.put(
            f"/api/encrypted/{slug}?canary={CANARY}",
            files={"file": ("item.dxe", make_container(canary=CANARY)[0],
                            "application/octet-stream")},
            data={"dek_wrapped_owner": b64url(os.urandom(60))},
            headers={"X-Canary": CANARY, **unique_ip()},
        )
        assert updated.status_code == 200, updated.text

        # A rejected request must not echo its fields either.
        bad = client.post(
            "/api/encrypted",
            files={"file": ("item.dxe", container, "application/octet-stream")},
            data={"dek_wrapped_owner": CANARY},
            headers=unique_ip(),
        )
        assert bad.status_code == 400

    log_text = _all_log_text(caplog)
    assert CANARY not in log_text, f"canary leaked into {len(caplog.records)} log records"


def test_account_key_endpoints_log_no_request_fields(client, seed, caplog):
    act_as(seed.user())
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
        # An unknown field a leaky logger might dump with the body.
        "note": CANARY,
    }

    with caplog.at_level("DEBUG"):
        created = client.put("/api/account/key", json=body, headers=unique_ip())
        assert created.status_code == 201, created.text

        read = client.get("/api/account/key", headers=unique_ip())
        assert read.status_code == 200

        rejected = client.put(
            "/api/account/key",
            json={**body, "salt": CANARY},
            headers=unique_ip(),
        )
        assert rejected.status_code == 400

    assert CANARY not in _all_log_text(caplog)


def test_account_key_values_never_reach_the_debug_log(client, seed, caplog):
    """N1: the data layer logs UPDATE parameters at DEBUG — an account-key
    replace must never write the salt or either wrap to any record."""
    act_as(seed.user())
    salt = b64url(os.urandom(16))
    mk_wrapped_pass = b64url(os.urandom(60))
    mk_wrapped_recovery = b64url(os.urandom(60))
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": salt,
        "mk_wrapped_pass": mk_wrapped_pass,
        "mk_wrapped_recovery": mk_wrapped_recovery,
    }

    with caplog.at_level("DEBUG"):
        created = client.put("/api/account/key", json=body, headers=unique_ip())
        assert created.status_code == 201, created.text
        replaced_salt = b64url(os.urandom(16))
        replaced = client.put(
            "/api/account/key",
            json={**body, "salt": replaced_salt, "prev_updated_at": created.json()["updated_at"]},
            headers=unique_ip(),
        )
        assert replaced.status_code == 200, replaced.text

    # DEBUG was on and the account_keys queries did run.
    assert "account_keys" in _all_log_text(caplog)
    for secret in (salt, mk_wrapped_pass, mk_wrapped_recovery, replaced_salt):
        assert secret not in _all_log_text(caplog), "key material leaked into the log"


def test_plain_to_encrypted_transition_logs_no_plaintext(client, seed, caplog):
    act_as(seed.user())
    published = client.post(
        "/api/publish",
        json={"content": f"<h1>plain {CANARY}</h1>", "title": f"title {CANARY}"},
        headers=unique_ip(),
    )
    assert published.status_code == 200, published.text
    slug = published.json()["slug"]
    seed.adopt(slug)

    container, dek = make_container(canary=CANARY)
    with caplog.at_level("DEBUG"):
        resp = client.put(
            f"/api/encrypted/{slug}",
            files={"file": ("item.dxe", container, "application/octet-stream")},
            data={"dek_wrapped_owner": dek},
            headers=unique_ip(),
        )
        assert resp.status_code == 200, resp.text

        read = client.get(f"/api/shares/{slug}/content", headers=unique_ip())
        assert read.status_code == 200

    log_text = _all_log_text(caplog)
    assert CANARY not in log_text, f"canary leaked into {len(caplog.records)} log records"
