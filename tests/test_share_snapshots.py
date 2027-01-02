"""Live-DB tests: a grant pins one version of its item (NEX-138, D1).

The create carries revision, recipient_key_id, sender_public_key and
request_id; one transaction checks the live revision, both share keys and
the sharer's quota, then stores the wrap, the container copy and the ids
together. The read answers the pinned version with its keys. A repeated
request_id replays its own first grant with its real status; anything
different about the repeat is a conflict. Revoking or deleting frees the
stored copy.
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import asyncpg

from core.config import settings
from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip
from tests.test_share_after_edit import SHARE_CONTEXT, save, seal, unwrap, wrap
from tests.test_share_grants import (
    _one,
    _put_key,
    _recipient_with_key,
    b64url,
    create_vault,
    fingerprint_key,
    grant,
    key_body,
    put_item,
    wrapped,
)

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_SQL = ROOT / "migrations" / "018_share_grant_snapshots.sql"
SNAPSHOT_INIT = ROOT / "infra" / "init" / "15_share_grant_snapshots.sql"
HISTORY_SQL = ROOT / "migrations" / "019_share_key_history.sql"
HISTORY_INIT = ROOT / "infra" / "init" / "16_share_key_history.sql"

FREE_PLAN_BYTES = 1_000_000_000


def _share_ready(client, seed, *, with_item: bool = True):
    """(owner, recipient, recipient_name, vault_id, item_id, sender_key): an
    owner that holds a share key, one recipient, and — unless with_item is
    False — one item at revision 1. Tests that store their own container pass
    with_item=False and create the item with `store`."""
    owner = seed.user()
    act_as(owner)
    sender_key = b64url(os.urandom(32))
    assert _put_key(client, key_body(public_key=sender_key, share_privkey_wrapped=wrapped())).status_code == 201
    vault_id = create_vault(client)["id"]
    item_id = put_item(client, vault_id) if with_item else None
    recipient, name = _recipient_with_key(client, seed)
    return owner, recipient, name, vault_id, item_id, sender_key


def _store(client, vault_id, item_id: str, text: bytes) -> tuple[bytes, bytes]:
    """Create the item at revision 1 with its own data key: (container, data_key)."""
    data_key = os.urandom(32)
    stored = save(
        client, vault_id, item_id, seal(data_key, item_id, text), data_key, os.urandom(32), 0
    )
    assert stored.status_code == 201, stored.text
    return base64.b64encode(b""), data_key


def _store_version(client, vault_id, item_id: str, text: bytes) -> bytes:
    """Create or replace one version (CAS on the live revision); returns its
    container bytes."""
    db = get_admin_client()
    item = _one(db, "vault_items", "revision", "id", item_id)
    expected = item["revision"] if item else 0
    data_key = os.urandom(32)
    container = seal(data_key, item_id, text)
    stored = save(client, vault_id, item_id, container, data_key, os.urandom(32), expected)
    # 201 = created (revision 1), 200 = replaced.
    assert stored.status_code in (200, 201), stored.text
    return container


def _used(db, user_id: str) -> int:
    return int(db.rpc("account_storage_used", {"p_user_id": user_id}).execute().data)


def _rotate(client, new_key: str) -> str:
    """Rotate the caller's share key, return the row's next updated_at."""
    current = client.get("/api/account/key", headers=unique_ip()).json()["updated_at"]
    rotated = _put_key(
        client,
        {
            **key_body(public_key=new_key, share_privkey_wrapped=wrapped()),
            "prev_updated_at": current,
        },
    )
    assert rotated.status_code == 200, rotated.text
    return rotated.json()["updated_at"]


def test_the_read_answers_the_shared_version_with_its_keys(client, seed):
    owner, recipient, name, vault_id, _item, sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    version_1 = _store_version(client, vault_id, item_id, b"# Note\n\nversion 1\n")
    share_kek, data_key = os.urandom(32), os.urandom(32)
    sent_wrap = wrap(share_kek, data_key, SHARE_CONTEXT)

    created = grant(client, vault_id, item_id, name, wrap=sent_wrap)
    assert created.status_code == 201, created.text

    act_as(recipient)
    got = client.get(f"/api/share-grants/{created.json()['id']}/item", headers=unique_ip())
    assert got.status_code == 200, got.text
    body = got.json()
    recipient_key = seed.db.table("account_keys").select("public_key").eq(
        "user_id", recipient.id
    ).limit(1).execute().data[0]["public_key"]
    assert body["item_id"] == item_id
    assert body["revision"] == 1
    assert body["sender_public_key"] == sender_key
    assert body["recipient_key_id"] == fingerprint_key(recipient_key)
    assert body["wrap"] == sent_wrap
    assert base64.b64decode(body["blob"]) == version_1
    assert unwrap(share_kek, sent_wrap, SHARE_CONTEXT) == data_key


def test_a_stale_revision_is_refused_and_stores_nothing(client, seed):
    owner, _recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    _store_version(client, vault_id, item_id, b"v1")
    _store_version(client, vault_id, item_id, b"v2")

    stale = grant(client, vault_id, item_id, name, revision=1)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == {"code": "revision_conflict"}
    rows = seed.db.table("vault_item_keys").select("id").eq("item_id", item_id).execute()
    assert rows.data == []

    fresh = grant(client, vault_id, item_id, name, revision=2)
    assert fresh.status_code == 201, fresh.text


def test_the_sender_key_is_checked(client, seed):
    owner, _recipient, name, vault_id, item_id, sender_key = _share_ready(client, seed)
    act_as(owner)

    # An account without a share key cannot share at all.
    keyless = seed.user()
    act_as(keyless)
    keyless_vault = create_vault(client)["id"]
    keyless_item = put_item(client, keyless_vault)
    missing = grant(
        client, keyless_vault, keyless_item, name, sender_public_key=b64url(os.urandom(32))
    )
    assert missing.status_code == 409, missing.text
    assert missing.json()["detail"] == {"code": "sender_key_missing"}

    # A sender_public_key that is not the stored one is a stale cache.
    act_as(owner)
    stale_sender = grant(
        client, vault_id, item_id, name, sender_public_key=b64url(os.urandom(32))
    )
    assert stale_sender.status_code == 409, stale_sender.text
    assert stale_sender.json()["detail"] == {"code": "sender_key_changed"}

    # After a rotation, only the new key shares.
    act_as(owner)
    new_key = b64url(os.urandom(32))
    _rotate(client, new_key)
    old = grant(client, vault_id, item_id, name, sender_public_key=sender_key)
    assert old.status_code == 409, old.text
    assert old.json()["detail"] == {"code": "sender_key_changed"}
    fresh = grant(client, vault_id, item_id, name, sender_public_key=new_key)
    assert fresh.status_code == 201, fresh.text


def test_the_recipient_key_is_checked(client, seed):
    owner, recipient, name, vault_id, item_id, _sender_key = _share_ready(client, seed)
    act_as(owner)

    wrong_id = grant(
        client, vault_id, item_id, name, recipient_key_id=fingerprint_key(b64url(os.urandom(32)))
    )
    assert wrong_id.status_code == 409, wrong_id.text
    assert wrong_id.json()["detail"] == {"code": "recipient_key_changed"}

    recipient_row = seed.db.table("account_keys").select("public_key").eq(
        "user_id", recipient.id
    ).limit(1).execute().data[0]
    right_id = grant(
        client, vault_id, item_id, name, recipient_key_id=fingerprint_key(recipient_row["public_key"])
    )
    assert right_id.status_code == 201, right_id.text
    # The same recipient and item cannot hold two active grants, so the
    # rotation case below revokes this one first.
    revoked = client.delete(
        f"/api/vaults/{vault_id}/items/{item_id}/shares/{right_id.json()['id']}", headers=unique_ip()
    )
    assert revoked.status_code == 204, revoked.text

    # After the recipient rotates, the pinned id no longer matches.
    act_as(recipient)
    new_recipient_key = b64url(os.urandom(32))
    _rotate(client, new_recipient_key)
    act_as(owner)
    rotated = grant(
        client,
        vault_id,
        item_id,
        name,
        recipient_key_id=fingerprint_key(recipient_row["public_key"]),
        request_id="second-grant",
    )
    assert rotated.status_code == 409, rotated.text
    assert rotated.json()["detail"] == {"code": "recipient_key_changed"}
    fresh = grant(
        client,
        vault_id,
        item_id,
        name,
        recipient_key_id=fingerprint_key(new_recipient_key),
        request_id="second-grant",
    )
    assert fresh.status_code == 201, fresh.text


def test_a_repeated_request_id_replays_and_conflicts(client, seed):
    owner, _recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    _store_version(client, vault_id, item_id, b"v1")
    _other, other_name = _recipient_with_key(client, seed)
    act_as(owner)

    first_wrap = wrap(os.urandom(32), os.urandom(32), SHARE_CONTEXT)
    first = grant(client, vault_id, item_id, name, wrap=first_wrap, request_id="replay-1")
    assert first.status_code == 201, first.text
    grant_id = first.json()["id"]

    replayed = grant(client, vault_id, item_id, name, wrap=first_wrap, request_id="replay-1")
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["id"] == grant_id
    assert replayed.json()["status"] == "active"

    different_wrap = grant(client, vault_id, item_id, name, wrap=wrapped(), request_id="replay-1")
    assert different_wrap.status_code == 409, different_wrap.text
    assert different_wrap.json()["detail"] == {"code": "request_id_conflict"}

    different_recipient = grant(client, vault_id, item_id, other_name, request_id="replay-1")
    assert different_recipient.status_code == 409, different_recipient.text
    assert different_recipient.json()["detail"] == {"code": "request_id_conflict"}

    # A revision that moved on still conflicts on the request_id first.
    _store_version(client, vault_id, item_id, b"v2")
    moved = grant(
        client, vault_id, item_id, name, wrap=first_wrap, revision=2, request_id="replay-1"
    )
    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"] == {"code": "request_id_conflict"}

    # The replay answers the first grant's real status, revoked included: the
    # same tuple as the first call, its stored revision included.
    revoked = client.delete(
        f"/api/vaults/{vault_id}/items/{item_id}/shares/{grant_id}", headers=unique_ip()
    )
    assert revoked.status_code == 204, revoked.text
    after_revoke = grant(
        client, vault_id, item_id, name, wrap=first_wrap, revision=1, request_id="replay-1"
    )
    assert after_revoke.status_code == 200, after_revoke.text
    assert after_revoke.json()["id"] == grant_id
    assert after_revoke.json()["status"] == "revoked"

    # A new request_id shares again after the revoke.
    fresh = grant(
        client, vault_id, item_id, name, wrap=first_wrap, revision=2, request_id="replay-2"
    )
    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["id"] != grant_id


def test_the_snapshot_counts_against_the_sharers_quota_and_a_revoke_frees_it(client, seed):
    owner, _recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    version_1 = _store_version(client, vault_id, item_id, b"v1")

    used_before = _used(seed.db, owner.id)
    first = grant(client, vault_id, item_id, name, wrap=wrapped())
    assert first.status_code == 201, first.text
    used_after = _used(seed.db, owner.id)
    assert used_after == used_before + len(version_1) + 512

    # Room for the sharer's one snapshot, but not for a second one: the
    # refused grant goes to another recipient (one active grant per pair).
    _other, other_name = _recipient_with_key(client, seed)
    act_as(owner)
    try:
        seed.db.table("plans").update({"storage_limit_bytes": used_after + 100}).eq("id", "free").execute()
        refused = grant(client, vault_id, item_id, other_name, wrap=wrapped(), request_id="quota-second")
        assert refused.status_code == 413, refused.text
        assert refused.json()["detail"]["code"] == "storage_limit"
        assert refused.json()["detail"]["limit_bytes"] == used_after + 100
    finally:
        seed.db.table("plans").update({"storage_limit_bytes": FREE_PLAN_BYTES}).eq("id", "free").execute()

    # The revoke frees the stored copy (the row stays, like a tombstone);
    # the refused share fits now.
    revoked = client.delete(
        f"/api/vaults/{vault_id}/items/{item_id}/shares/{first.json()['id']}", headers=unique_ip()
    )
    assert revoked.status_code == 204, revoked.text
    assert _used(seed.db, owner.id) == used_before + 512
    fits = grant(client, vault_id, item_id, other_name, wrap=wrapped(), request_id="quota-second")
    assert fits.status_code == 201, fits.text


def test_a_revoke_during_a_read_never_answers_partly(client, seed):
    owner, recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    version_1 = _store_version(client, vault_id, item_id, b"v1")

    async def revoke(grant_id):
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(
                "UPDATE vault_item_keys SET status = 'revoked', revoked_at = now(), blob = NULL "
                "WHERE id = $1",
                uuid.UUID(grant_id),
            )
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        for round_index in range(25):
            created = grant(
                client, vault_id, item_id, name, wrap=wrapped(), request_id=f"race-{round_index}"
            )
            assert created.status_code == 201, created.text
            grant_id = created.json()["id"]
            act_as(recipient)
            url = f"/api/share-grants/{grant_id}/item"
            read = pool.submit(lambda url=url: client.get(url, headers=unique_ip()))
            end = pool.submit(asyncio.run, revoke(grant_id))
            answer = read.result()
            end.result()
            act_as(owner)
            assert answer.status_code in (200, 404), answer.text
            if answer.status_code == 200:
                body = answer.json()
                assert body["revision"] == 1 and body["item_id"] == item_id
                assert base64.b64decode(body["blob"]) == version_1
                assert set(body) == {
                    "item_id", "revision", "recipient_key_id", "sender_public_key", "wrap", "blob",
                }


def test_deleting_the_item_frees_the_stored_copy(client, seed):
    owner, recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    version_1 = _store_version(client, vault_id, item_id, b"v1")

    used_before = _used(seed.db, owner.id)
    created = grant(client, vault_id, item_id, name, wrap=wrapped())
    assert created.status_code == 201, created.text
    assert _used(seed.db, owner.id) == used_before + len(version_1) + 512

    deleted = client.delete(
        f"/api/vaults/{vault_id}/items/{item_id}", params={"expected_revision": 1}, headers=unique_ip()
    )
    assert deleted.status_code == 200, deleted.text
    act_as(recipient)
    got = client.get(f"/api/share-grants/{created.json()['id']}/item", headers=unique_ip())
    assert got.status_code == 404, got.text
    act_as(owner)
    # Both copies are gone; the item's and the grant's rows stay (512 each).
    assert _used(seed.db, owner.id) == used_before - len(version_1) + 512


# ---------------------------------------------------------------------------
# The two migration files and their live-database twins
# ---------------------------------------------------------------------------

def _body(path: Path) -> str:
    text = path.read_text()
    return text[text.index("-- ========================================================================="):]


def test_the_snapshot_migration_is_the_same_sql_as_its_init_file():
    assert _body(SNAPSHOT_INIT) == _body(SNAPSHOT_SQL)


def test_the_history_migration_is_the_same_sql_as_its_init_file():
    assert _body(HISTORY_INIT) == _body(HISTORY_SQL)


def test_both_migrations_apply_twice(client, seed):
    owner, _recipient, name, vault_id, _item, _sender_key = _share_ready(client, seed, with_item=False)
    act_as(owner)
    item_id = str(uuid.uuid4())
    version_1 = _store_version(client, vault_id, item_id, b"v1")
    created = grant(client, vault_id, item_id, name, wrap=wrapped())
    assert created.status_code == 201, created.text

    async def apply_twice():
        conn = await asyncpg.connect(settings.database_url)
        try:
            for _ in range(2):
                await conn.execute(SNAPSHOT_SQL.read_text())
                await conn.execute(HISTORY_SQL.read_text())
            grant_count = await conn.fetchval(
                "SELECT count(*) FROM pg_proc WHERE proname = 'vault_grant_item'"
            )
            functions = await conn.fetchval(
                "SELECT count(*) FROM pg_proc WHERE proname IN "
                "('account_share_key_rotate', 'share_key_fingerprint', 'vault_items_end_shares')"
            )
            live = await conn.fetchval(
                "SELECT status FROM vault_item_keys WHERE id = $1", uuid.UUID(created.json()["id"])
            )
            used = await conn.fetchval("SELECT account_storage_used($1)", owner.id)
            return grant_count, functions, live, used
        finally:
            await conn.close()

    grant_count, functions, live, used = asyncio.run(apply_twice())
    # The 7-argument grant function is gone; its replacement is the only one.
    assert grant_count == 1
    assert functions == 3
    assert live == "active"
    assert used >= len(version_1) + 512
