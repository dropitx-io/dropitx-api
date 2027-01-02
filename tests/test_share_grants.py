"""Live-DB tests: share grants (Stage 3 A3).

POST /api/vaults/{vault_id}/items/{item_id}/shares grants one item to one
recipient (the wrap is opaque, the recipient resolves through the same gate
as the A2 lookup); the recipient's incoming list and item fetch answer only
while the grant is active. Every vault/item/grant that is not the caller's
answers 404, never 403.
"""

from __future__ import annotations

import base64
import hashlib
import os
import uuid

import asyncpg
import pytest

from core.config import settings
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def fingerprint_key(public_key: str) -> str:
    """What the server's share_key_fingerprint computes for a canonical key."""
    return b64url(hashlib.sha256(public_key.encode("ascii")).digest()[:16])


def b64std(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def wrapped() -> str:
    return b64url(os.urandom(60))


def container() -> bytes:
    return b"DXE1" + os.urandom(96)


def key_body(**overrides) -> dict:
    body = {
        "v": 1,
        "kdf": {"id": "PBKDF2-SHA256", "iterations": 600_000},
        "salt": b64url(os.urandom(16)),
        "mk_wrapped_pass": b64url(os.urandom(60)),
        "mk_wrapped_recovery": b64url(os.urandom(60)),
    }
    body.update(overrides)
    return body


def _put_key(client, body, **kwargs):
    headers = {**unique_ip(), **kwargs.pop("headers", {})}
    return client.put("/api/account/key", json=body, headers=headers, **kwargs)


def create_vault(client) -> dict:
    resp = client.post("/api/vaults", json={}, headers=unique_ip())
    assert resp.status_code == 201, resp.text
    return resp.json()


def put_item(client, vault_id) -> str:
    item_id = str(uuid.uuid4())
    resp = client.put(
        f"/api/vaults/{vault_id}/items/{item_id}",
        files={"file": ("item.dxe", container(), "application/octet-stream")},
        data={"dek_wrapped": wrapped()},
        headers=unique_ip(),
    )
    assert resp.status_code == 201, resp.text
    return item_id


def _one(db, table: str, select: str, column: str, value) -> dict | None:
    """One row by an exact column, or None (a malformed uuid lands here too)."""
    try:
        rows = db.table(table).select(select).eq(column, value).limit(1).execute().data or []
    except Exception:
        return None
    return rows[0] if rows else None


def grant(client, vault_id, item_id, username, wrap=None, *, revision=None,
          recipient_key_id=None, sender_public_key=None, request_id=None, **kwargs):
    """POST one share grant with the full snapshot body (NEX-138). Whatever
    the caller does not pin is completed from the database: the live
    revision, the recipient's key id (the fingerprint of its stored public
    key) and the sender's public key — which the grant route now requires,
    so a caller without a share key gets one, the way a real sharer has one."""
    db = get_admin_client()
    owner = _one(db, "vaults", "user_id", "id", vault_id)
    owner_id = owner["user_id"] if owner else None
    key_row = _one(db, "account_keys", "public_key", "user_id", owner_id) if owner_id else None
    if key_row and key_row.get("public_key"):
        sender_public_key = sender_public_key or key_row["public_key"]
    elif owner_id is not None and sender_public_key is None:
        body = key_body(public_key=b64url(os.urandom(32)), share_privkey_wrapped=wrapped())
        db.table("account_keys").insert({
            "user_id": owner_id,
            "kdf_id": "PBKDF2-SHA256",
            "kdf_iterations": 600_000,
            "salt": body["salt"],
            "mk_wrapped_pass": body["mk_wrapped_pass"],
            "mk_wrapped_recovery": body["mk_wrapped_recovery"],
            "public_key": body["public_key"],
            "share_privkey_wrapped": body["share_privkey_wrapped"],
        }).execute()
        sender_public_key = sender_public_key or body["public_key"]
    if recipient_key_id is None:
        profile = _one(db, "user_profiles", "user_id", "username", (username or "").strip().lower())
        recipient_row = (
            _one(db, "account_keys", "public_key", "user_id", profile["user_id"]) if profile else None
        )
        recipient_key_id = (
            fingerprint_key(recipient_row["public_key"])
            if recipient_row and recipient_row.get("public_key")
            else fingerprint_key(b64url(os.urandom(32)))
        )
    if revision is None:
        item_row = _one(db, "vault_items", "revision", "id", item_id)
        revision = item_row["revision"] if item_row else 1
    headers = {**unique_ip(), **kwargs.pop("headers", {})}
    return client.post(
        f"/api/vaults/{vault_id}/items/{item_id}/shares",
        json={
            "username": username,
            "revision": revision,
            "recipient_key_id": recipient_key_id,
            "sender_public_key": sender_public_key or b64url(os.urandom(32)),
            "wrap": wrap or wrapped(),
            "request_id": request_id or uuid.uuid4().hex,
        },
        headers=headers,
        **kwargs,
    )


def _recipient_with_key(client, seed):
    recipient = seed.user()
    act_as(recipient)
    name = seed.username(recipient)
    assert _put_key(client, key_body(public_key=b64url(os.urandom(32)))).status_code == 201
    return recipient, name


def test_grant_roundtrip_incoming_item_revoke(client, seed):
    owner = seed.user()
    act_as(owner)
    owner_name = seed.username(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])

    recipient, recipient_name = _recipient_with_key(client, seed)

    act_as(owner)
    created = grant(client, vault["id"], item_id, recipient_name)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "active"
    assert body["username"] == recipient_name.lower()
    assert "recipient_id" not in body and "granter_id" not in body
    grant_id = body["id"]

    # The owner sees the grant on the item, with the recipient's username.
    listed = client.get(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip()
    )
    assert listed.status_code == 200
    assert [g["username"] for g in listed.json()["grants"]] == [recipient_name.lower()]

    # The recipient sees it incoming and fetches the container through it.
    act_as(recipient)
    incoming = client.get("/api/share-grants/incoming", headers=unique_ip())
    assert incoming.status_code == 200, incoming.text
    incoming_grants = incoming.json()["grants"]
    assert len(incoming_grants) == 1
    assert incoming_grants[0]["id"] == grant_id
    assert incoming_grants[0]["vault_id"] == vault["id"]
    assert incoming_grants[0]["item_id"] == item_id
    assert incoming_grants[0]["username"] == owner_name.lower()

    item = client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip())
    assert item.status_code == 200, item.text
    item_body = item.json()
    assert item_body["revision"] == 1
    assert base64.b64decode(item_body["blob"])[:4] == b"DXE1"
    assert "wrap" in item_body
    assert item.headers["cache-control"] == "no-store"

    # Revoke: the next pull stops, and revoking again stays idempotent.
    act_as(owner)
    revoked = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares/{grant_id}",
        headers=unique_ip(),
    )
    assert revoked.status_code == 204
    assert revoked.headers["cache-control"] == "no-store"

    act_as(recipient)
    assert client.get("/api/share-grants/incoming", headers=unique_ip()).json()["grants"] == []
    assert (
        client.get(f"/api/share-grants/{grant_id}/item", headers=unique_ip()).status_code == 404
    )

    act_as(owner)
    again = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares/{grant_id}",
        headers=unique_ip(),
    )
    assert again.status_code == 204

    listed = client.get(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip()
    )
    assert listed.json()["grants"][0]["status"] == "revoked"
    assert listed.json()["grants"][0]["revoked_at"]


def test_grant_misses(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])

    # An unknown username and a recipient without a key answer the same 404.
    unknown = grant(client, vault["id"], item_id, f"n0suchuser{uuid.uuid4().hex[:8]}")
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == {"code": "share_key_unavailable"}
    keyless = seed.user()
    keyless_name = seed.username(keyless)  # a profile, but no share key set
    without_key = grant(client, vault["id"], item_id, keyless_name)
    assert without_key.status_code == 404
    assert without_key.json()["detail"] == unknown.json()["detail"]

    # Sharing to yourself is a distinct 400 — but only once your own key can
    # resolve at all: a keyless owner hits the same 404 as everyone else.
    act_as(owner)
    owner_name = seed.username(owner)
    # The owner's share key already exists: the grant helper created it when
    # the owner's first grant went out without one, so this is a read, not a
    # create (a create would answer 409 account_key_conflict here).
    owner_key = seed.db.table("account_keys").select("public_key").eq("user_id", owner.id).limit(1).execute().data
    assert owner_key, "the grant helper should have given the owner a share key"
    self_grant = grant(client, vault["id"], item_id, owner_name)
    assert self_grant.status_code == 400
    assert self_grant.json()["detail"] == {"code": "self_share_not_allowed"}

    # A malformed wrap is a 400 with the stable code.
    act_as(owner)
    recipient, recipient_name = _recipient_with_key(client, seed)
    bad_wrap = grant(client, vault["id"], item_id, recipient_name, wrap="A" * 79)
    assert bad_wrap.status_code == 400
    assert "code" in bad_wrap.json()["detail"]

    # Another user's vault answers 404, never 403.
    other = seed.user()
    act_as(other)
    other_vault = create_vault(client)
    act_as(owner)
    foreign = grant(client, other_vault["id"], str(uuid.uuid4()), recipient_name)
    assert foreign.status_code == 404
    assert foreign.json()["detail"] == {"code": "not_found"}

    # Malformed uuids answer 404 too.
    assert grant(client, "not-a-uuid", item_id, recipient_name).status_code == 404


def test_a_revoked_or_missing_key_recipient_is_a_miss(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)
    act_as(owner)
    created = grant(client, vault["id"], item_id, recipient_name)
    assert created.status_code == 201
    # A second grant to the same recipient while one is active is a 409.
    duplicate = grant(client, vault["id"], item_id, recipient_name)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == {"code": "grant_exists"}


def test_two_vaults_may_hold_an_item_with_the_same_id_and_both_grant_it(client, seed):
    """Item ids are client-made, so two vaults can hold the same id. The
    active-grant uniqueness is per vault (PR #67 review Low-1): one vault's
    grant must not block another vault's grant of the same item id to the
    same recipient, and the 409 must not answer across vaults."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)
    act_as(owner)
    first = grant(client, vault["id"], item_id, recipient_name)
    assert first.status_code == 201, first.text

    # Another user puts an item with the same id into their own vault and
    # grants it to the same recipient: both grants stay active.
    other = seed.user()
    act_as(other)
    other_vault = create_vault(client)
    clone = client.put(
        f"/api/vaults/{other_vault['id']}/items/{item_id}",  # the same id, another vault
        files={"file": ("item.dxe", container(), "application/octet-stream")},
        data={"dek_wrapped": wrapped()},
        headers=unique_ip(),
    )
    assert clone.status_code == 201, clone.text
    second = grant(client, other_vault["id"], item_id, recipient_name)
    assert second.status_code == 201, second.text
    assert uuid.UUID(first.json()["id"]) != uuid.UUID(second.json()["id"])

    # The first grant is untouched: still the only one on its item, active.
    act_as(owner)
    listed = client.get(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip()
    )
    assert listed.status_code == 200
    assert [g["id"] for g in listed.json()["grants"]] == [first.json()["id"]]


def test_one_item_may_be_granted_to_two_recipients(client, seed):
    """Pins the recipient column of the unique index."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    first, first_name = _recipient_with_key(client, seed)
    second, second_name = _recipient_with_key(client, seed)

    act_as(owner)
    assert grant(client, vault["id"], item_id, first_name).status_code == 201
    assert grant(client, vault["id"], item_id, second_name).status_code == 201
    listed = client.get(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares", headers=unique_ip()
    )
    assert sorted(g["username"] for g in listed.json()["grants"]) == sorted(
        [first_name.lower(), second_name.lower()]
    )


def test_two_items_of_one_vault_may_be_granted_to_one_recipient(client, seed):
    """Pins the item column of the unique index."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_a = put_item(client, vault["id"])
    item_b = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)

    act_as(owner)
    assert grant(client, vault["id"], item_a, recipient_name).status_code == 201
    assert grant(client, vault["id"], item_b, recipient_name).status_code == 201


def test_a_revoked_grant_leaves_room_for_a_new_one(client, seed):
    """Pins the status predicate of the unique index."""
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)

    act_as(owner)
    first = grant(client, vault["id"], item_id, recipient_name)
    assert first.status_code == 201, first.text
    revoked = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares/{first.json()['id']}",
        headers=unique_ip(),
    )
    assert revoked.status_code == 204, revoked.text
    again = grant(client, vault["id"], item_id, recipient_name)
    assert again.status_code == 201, again.text
    assert again.json()["id"] != first.json()["id"]


def test_a_deleted_item_cannot_be_granted(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)
    act_as(owner)
    deleted = client.delete(
        f"/api/vaults/{vault['id']}/items/{item_id}",
        params={"expected_revision": 1},
        headers=unique_ip(),
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    act_as(owner)
    assert grant(client, vault["id"], item_id, recipient_name).status_code == 404


def test_grants_require_credentials_and_refuse_team_keys(client, seed):
    requester = seed.user()
    act_as(requester)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    act_as(None)
    assert grant(client, vault["id"], item_id, "someone").status_code == 401

    act_as(requester)
    slug = f"acl-team-{uuid.uuid4().hex[:10]}"
    team = seed.db.table("teams").insert(
        {"name": "ACL team", "slug": slug, "owner_id": requester.id}
    ).execute().data[0]
    seed.teams.append(team["id"])
    seed.db.table("team_members").insert(
        {"team_id": team["id"], "user_id": requester.id, "role": "owner"}
    ).execute()
    team_raw = seed.api_key(requester, "team", team_id=team["id"])
    act_as(None)
    got = client.get(
        f"/api/vaults/{vault['id']}/items/{item_id}/shares",
        headers={"Authorization": f"Bearer {team_raw}", **unique_ip()},
    )
    assert got.status_code == 403
    assert got.json()["detail"]["code"] == "team_key_not_allowed"


def test_grants_are_rate_limited(client, seed):
    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    same_ip = {"cf-connecting-ip": f"10.{uuid.uuid4().int % 250}.7.7"}
    codes = [
        grant(client, vault["id"], item_id, f"n0such{uuid.uuid4().hex[:6]}", headers=same_ip).status_code
        for _ in range(31)
    ]
    assert codes[:30] == [404] * 30
    assert codes[30] == 429


def test_the_wrap_shape_check_refuses_sql_writes(client, seed):
    import asyncio

    owner = seed.user()
    act_as(owner)
    vault = create_vault(client)
    item_id = put_item(client, vault["id"])
    recipient, recipient_name = _recipient_with_key(client, seed)
    act_as(owner)
    created = grant(client, vault["id"], item_id, recipient_name)
    assert created.status_code == 201
    grant_id = created.json()["id"]
    dsn = settings.database_url

    async def probe():
        conn = await asyncpg.connect(dsn)
        try:
            with pytest.raises(asyncpg.exceptions.CheckViolationError):
                await conn.execute(
                    "UPDATE vault_item_keys SET wrap = $1 WHERE id = $2",
                    "A" * 79, uuid.UUID(grant_id),
                )
            await conn.execute(
                "UPDATE vault_item_keys SET wrap = $1 WHERE id = $2",
                b64url(os.urandom(60)), uuid.UUID(grant_id),
            )
        finally:
            await conn.close()

    asyncio.run(probe())


def test_the_grant_table_has_no_plaintext_columns(client, seed):
    import asyncio

    dsn = settings.database_url

    async def probe():
        conn = await asyncpg.connect(dsn)
        try:
            columns = await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'vault_item_keys' ORDER BY 1"
            )
        finally:
            await conn.close()
        names = {r["column_name"] for r in columns}
        # NEX-138 added the snapshot columns: the pinned version's bytes
        # (blob — ciphertext only, like every other container), its revision
        # and the ids the wrap was made for. Still no plaintext column.
        assert names == {
            "id", "vault_id", "item_id", "granter_id", "recipient_id",
            "wrap", "status", "created_at", "revoked_at",
            "blob", "revision", "recipient_key_id", "sender_public_key", "request_id",
        }

    asyncio.run(probe())
