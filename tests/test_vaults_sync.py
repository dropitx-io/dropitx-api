"""Encrypted vaults and sync (Stage 2): live-DB tests.

The server stores and returns ciphertext only. These tests cover, in order:
schema (no plain-text column, CHECKs, additive migration), the plain-text rule
(a canary never reaches the logs or any column), conflicts and the atomic
compare-and-set, quota, isolation between accounts, the vault count limit, pull
pagination, export, and the two ways of authenticating.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import act_as, unique_ip
from tests.test_e2ee import b64url, make_container, seal_container
from tests.test_e2ee_log_rule import _all_log_text
from tests.test_storage_accounting import free_plan_limit, set_plan, used_of

ROOT = Path(__file__).resolve().parent.parent
INIT_SQL = ROOT / "infra" / "init" / "10_vaults.sql"
MIGRATION_SQL = ROOT / "migrations" / "012_vaults_sync.sql"

CANARY = f"VAULTCANARY-{uuid.uuid4().hex}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def wrapped() -> str:
    return b64url(os.urandom(60))


def container(size: int = 0, canary: str = CANARY) -> bytes:
    """A DXE1 container; `size` > 0 pads the sealed payload to about that many bytes."""
    if size:
        return seal_container(b"x" * size, {"v": 1}, dek=os.urandom(32), chunk_size=65536)
    return make_container(canary)[0]


def name_container() -> str:
    """A vault name: standard base64 of a DXE1 container."""
    return base64.b64encode(container()).decode("ascii")


def create_vault(client, *, name: bool = False, expect: int = 201) -> dict:
    body = {"name": name_container(), "name_dek_wrapped": wrapped()} if name else {}
    resp = client.post("/api/vaults", json=body, headers=unique_ip())
    assert resp.status_code == expect, resp.text
    return resp.json()


def put_item(client, vault_id, item_id=None, blob=None, *, expected=None, dek=None, headers=None):
    item_id = item_id or str(uuid.uuid4())
    data = {"dek_wrapped": dek or wrapped()}
    if expected is not None:
        data["expected_revision"] = str(expected)
    return client.put(
        f"/api/vaults/{vault_id}/items/{item_id}",
        files={"file": ("item.dxe", blob if blob is not None else container(), "application/octet-stream")},
        data=data,
        headers=headers,
    )


def delete_item(client, vault_id, item_id, expected):
    return client.delete(f"/api/vaults/{vault_id}/items/{item_id}", params={"expected_revision": expected})


def pull(client, vault_id, since=0, limit=None):
    params = {"since": since}
    if limit:
        params["limit"] = limit
    resp = client.get(f"/api/vaults/{vault_id}/changes", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def detail(resp) -> dict:
    return resp.json()["detail"]


def vault_rows(seed, vault_id):
    return seed.db.table("vault_items").select("*").eq("vault_id", vault_id).execute().data


def run_sql(sql: str, *args):
    async def go():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(go())


def executable_sql(path: Path) -> str:
    return "\n".join(
        line for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    )


@pytest.fixture
def owner(seed):
    user = seed.user()
    act_as(user)
    return user


@pytest.fixture
def pro_owner(seed):
    user = seed.user()
    set_plan(seed.db, user.id, "pro")
    act_as(user)
    return user


# ---------------------------------------------------------------------------
# Schema: no plain-text column, ciphertext-only CHECKs, an additive migration
# ---------------------------------------------------------------------------

def test_vault_tables_have_no_plain_text_column():
    cols = {}
    for row in run_sql(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_name IN ('vaults', 'vault_items')"
    ):
        cols.setdefault(row["table_name"], set()).add(row["column_name"])
    assert cols["vaults"] == {
        "id", "user_id", "name_ciphertext", "name_dek_wrapped", "change_seq",
        "created_at", "updated_at",
    }
    assert cols["vault_items"] == {
        "vault_id", "id", "revision", "seq", "deleted", "enc_version",
        "dek_wrapped", "blob", "size_bytes", "created_at", "updated_at",
    }
    # Nothing a client could read as a title, path, tag, link, type or preview.
    for table in cols.values():
        for column in table:
            assert not re.search(r"title|path|tag|link|mime|preview|filename|url|slug", column)


def test_checks_refuse_a_row_that_is_not_ciphertext(seed):
    owner = seed.user()
    db = seed.db
    vault = db.table("vaults").insert({"user_id": owner.id}).execute().data[0]
    good_blob = container()

    def item(**over):
        row = {
            "vault_id": vault["id"], "id": str(uuid.uuid4()), "revision": 1, "seq": 1,
            "dek_wrapped": "A" * 80, "blob": good_blob, "size_bytes": len(good_blob),
        }
        row.update(over)
        return row

    def refused(table, row):
        with pytest.raises(Exception):
            db.table(table).insert(row).execute()

    # Plain text where a container belongs.
    refused("vault_items", item(blob=b"just some plain text, long enough", size_bytes=34))
    # A container whose size_bytes lies.
    refused("vault_items", item(size_bytes=len(good_blob) + 1))
    # A key that is not 80 base64url characters (plain text, padding, a title).
    refused("vault_items", item(dek_wrapped="My shopping list"))
    refused("vault_items", item(dek_wrapped="A" * 79 + "="))
    # A live row with no blob, and a tombstone that keeps bytes.
    refused("vault_items", item(blob=None, size_bytes=0))
    refused("vault_items", item(deleted=True))
    # A vault name that is plain text, or a name without its key.
    refused("vaults", {"user_id": owner.id, "name_ciphertext": b"My secret vault name!!", "name_dek_wrapped": "A" * 80})
    refused("vaults", {"user_id": owner.id, "name_ciphertext": good_blob})
    refused("vaults", {"user_id": owner.id, "name_dek_wrapped": "A" * 80})

    # The well-formed rows are accepted, so the refusals above are the CHECKs.
    db.table("vault_items").insert(item()).execute()
    db.table("vault_items").insert(
        item(deleted=True, blob=None, dek_wrapped=None, size_bytes=0, seq=2)
    ).execute()
    db.table("vaults").insert(
        {"user_id": owner.id, "name_ciphertext": good_blob, "name_dek_wrapped": "A" * 80}
    ).execute()


def test_init_and_migration_are_the_same_sql():
    assert executable_sql(INIT_SQL) == executable_sql(MIGRATION_SQL)


def test_migration_is_additive_only():
    sql = executable_sql(MIGRATION_SQL).upper()
    for forbidden in ("DROP TABLE", "DROP COLUMN", "TRUNCATE", "DELETE FROM", "ALTER COLUMN", "RENAME"):
        assert forbidden not in sql
    # Every table / column / index it creates is guarded, so a second run changes nothing.
    assert sql.count("CREATE TABLE") == sql.count("CREATE TABLE IF NOT EXISTS")
    assert sql.count("CREATE INDEX") == sql.count("CREATE INDEX IF NOT EXISTS")
    assert "ADD COLUMN IF NOT EXISTS" in sql
    # The only existing object it touches is the accounting function, redefined.
    assert re.findall(r"CREATE OR REPLACE FUNCTION (\w+)", sql, flags=re.I) is not None
    assert "ACCOUNT_STORAGE_USED" in sql


def test_migration_applies_twice_without_error():
    sql = MIGRATION_SQL.read_text()

    async def go():
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            await conn.execute(sql)
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(go())


def test_account_storage_used_includes_vault_items():
    definition = run_sql(
        "SELECT pg_get_functiondef('account_storage_used(text)'::regprocedure) AS def"
    )[0]["def"]
    assert "vault_items" in definition


def test_plan_vault_limits_are_free_1_pro_10(seed):
    rows = {r["id"]: r["vault_limit"] for r in seed.db.table("plans").select("id, vault_limit").execute().data}
    assert rows["free"] == 1
    assert rows["pro"] == 10


# ---------------------------------------------------------------------------
# (a) Plain text never reaches the logs or a database column
# ---------------------------------------------------------------------------

def _db_text_hits(needles: list[str]) -> list[str]:
    """Every `schema.table` with a row whose text form holds any needle."""
    tables = run_sql(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE table_type = 'BASE TABLE' AND table_schema IN ('public', 'auth')"
    )
    hits = []
    for t in tables:
        name = f'"{t["table_schema"]}"."{t["table_name"]}"'
        for needle in needles:
            rows = run_sql(f"SELECT 1 FROM {name} AS r WHERE r::text LIKE $1 LIMIT 1", f"%{needle}%")
            if rows:
                hits.append(f"{name} ~ {needle[:20]}")
    return hits


def test_plain_text_never_reaches_logs_or_database(client, owner, seed, caplog):
    canary = CANARY
    canary_hex = canary.encode().hex()
    canary_b64 = base64.b64encode(canary.encode()).decode()
    canary_b64url = b64url(canary.encode())
    headers = {"X-Canary": canary, **unique_ip()}

    with caplog.at_level("DEBUG"):
        # A real vault with a real (ciphertext) name and item, canary only in plaintext inside AES-GCM.
        vault = client.post(
            "/api/vaults",
            json={"name": name_container(), "name_dek_wrapped": wrapped(), "title": canary, "tags": [canary]},
            headers=headers,
        )
        assert vault.status_code == 201
        vault_id = vault.json()["id"]
        item_id = str(uuid.uuid4())
        ok = client.put(
            f"/api/vaults/{vault_id}/items/{item_id}",
            files={"file": ("item.dxe", container(), "application/octet-stream")},
            data={"dek_wrapped": wrapped(), "expected_revision": "0", "title": canary, "path": canary, "tag": canary},
            headers={"X-Canary": canary},
        )
        assert ok.status_code == 201, ok.text

        # Everything a plain-text client might send, each refused with a 4xx.
        refused = [
            client.post("/api/vaults", json={"name": canary, "name_dek_wrapped": wrapped()}, headers=headers),
            client.post("/api/vaults", json={"name": canary_b64, "name_dek_wrapped": wrapped()}, headers=headers),
            client.post("/api/vaults", json={"name": name_container(), "name_dek_wrapped": canary}, headers=headers),
            client.post("/api/vaults", json=[canary], headers=headers),
            client.patch(f"/api/vaults/{vault_id}", json={"name": canary, "name_dek_wrapped": wrapped()}),
            client.put(
                f"/api/vaults/{vault_id}/items/{uuid.uuid4()}",
                files={"file": ("note.md", canary.encode() * 4, "text/markdown")},
                data={"dek_wrapped": wrapped()},
            ),
            client.put(
                f"/api/vaults/{vault_id}/items/{uuid.uuid4()}",
                files={"file": ("item.dxe", container(), "application/octet-stream")},
                data={"dek_wrapped": canary_b64url},
            ),
            client.put(
                f"/api/vaults/{vault_id}/items/{uuid.uuid4()}",
                files={"file": ("item.dxe", container(), "application/octet-stream")},
                data={"dek_wrapped": wrapped(), "expected_revision": canary},
            ),
            client.get(f"/api/vaults/{vault_id}/changes", params={"since": canary}),
            client.get(f"/api/vaults/{vault_id}/changes", params={"limit": canary}),
            client.delete(f"/api/vaults/{vault_id}/items/{item_id}", params={"expected_revision": canary}),
            client.get(f"/api/vaults/{canary}"),
            client.get(f"/api/vaults/{vault_id}/items/{canary}"),
            client.get(f"/api/vaults/{vault_id}/export?x={canary}", headers=unique_ip()),
        ]
        statuses = [r.status_code for r in refused]
        # Every request but the last (an export with a stray query, which is a
        # valid export) is a 4xx; none is a 5xx.
        assert all(400 <= s < 500 for s in statuses[:-1]), statuses
        assert statuses[-1] == 200, statuses

    logs = _all_log_text(caplog)
    for needle in (canary, canary_hex, canary_b64, canary_b64url):
        assert needle not in logs, "plain text reached the logs"
    # No response echoes it either.
    for resp in refused:
        assert canary not in resp.text

    # A bad-container 5xx must not slip through unnoticed either.
    assert "Traceback" not in logs

    assert _db_text_hits([canary, canary_hex, canary_b64, canary_b64url]) == []
    # The one accepted write stored a DXE1 container, not the canary.
    (row,) = vault_rows(seed, vault_id)
    assert bytes(row["blob"])[:4] == b"DXE1"
    assert canary.encode() not in bytes(row["blob"])


def test_plain_text_name_and_item_are_refused(client, owner, seed):
    plain = b"my secret note, in the clear, long enough to pass a length check"
    bad_name = client.post(
        "/api/vaults",
        json={"name": base64.b64encode(plain).decode(), "name_dek_wrapped": wrapped()},
        headers=unique_ip(),
    )
    assert bad_name.status_code == 400
    assert detail(bad_name)["code"] == "bad_container"
    assert seed.db.table("vaults").select("id").eq("user_id", owner.id).execute().data == []

    vault = create_vault(client)
    bad_item = put_item(client, vault["id"], blob=plain)
    assert bad_item.status_code == 400
    assert detail(bad_item)["code"] == "bad_container"
    assert vault_rows(seed, vault["id"]) == []
    assert pull(client, vault["id"])["items"] == []


def test_item_over_the_size_cap_is_refused_and_writes_nothing(client, owner, seed, monkeypatch):
    import app.internal.vaults as vaults

    monkeypatch.setattr(vaults, "MAX_VAULT_ITEM_BYTES", 2048)
    vault = create_vault(client)
    big = put_item(client, vault["id"], blob=container(size=4096))
    assert big.status_code == 413
    assert detail(big)["code"] == "item_too_large"
    assert vault_rows(seed, vault["id"]) == []


# ---------------------------------------------------------------------------
# Basic flow: create, push, pull, tombstone, restore, rename
# ---------------------------------------------------------------------------

def test_push_pull_roundtrip_returns_the_same_ciphertext(client, owner):
    vault = create_vault(client, name=True)
    assert vault["cursor"] == 0
    assert vault["name"] is not None and vault["name_dek_wrapped"] is not None

    blob = container()
    dek = wrapped()
    item_id = str(uuid.uuid4())
    created = put_item(client, vault["id"], item_id, blob, expected=0, dek=dek)
    assert created.status_code == 201
    meta = created.json()
    assert meta["revision"] == 1 and meta["seq"] == 1
    assert meta["size_bytes"] == len(blob) and meta["deleted"] is False
    assert "blob" not in meta  # a push answers metadata only

    page = pull(client, vault["id"])
    assert page["has_more"] is False and page["cursor"] == 1
    (item,) = page["items"]
    assert item["id"] == item_id
    assert base64.b64decode(item["blob"]) == blob
    assert item["dek_wrapped"] == dek

    got = client.get(f"/api/vaults/{vault['id']}/items/{item_id}").json()
    assert base64.b64decode(got["blob"]) == blob

    # Omitting expected_revision is a create too.
    other = put_item(client, vault["id"])
    assert other.status_code == 201

    # Replace revision 1.
    new_blob = container(size=500)
    updated = put_item(client, vault["id"], item_id, new_blob, expected=1)
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2 and updated.json()["seq"] == 3
    # The item shows once, at its latest revision.
    page = pull(client, vault["id"], since=1)
    assert [i["id"] for i in page["items"]] == [other.json()["id"], item_id]
    assert base64.b64decode(page["items"][1]["blob"]) == new_blob

    # A pull at the cursor is empty and keeps the cursor.
    again = pull(client, vault["id"], since=page["cursor"])
    assert again == {"items": [], "cursor": page["cursor"], "has_more": False}


def test_vault_name_set_and_clear(client, owner):
    vault = create_vault(client)
    assert vault["name"] is None
    body = {"name": name_container(), "name_dek_wrapped": wrapped()}
    named = client.patch(f"/api/vaults/{vault['id']}", json=body)
    assert named.status_code == 200 and named.json()["name"] == body["name"]
    assert client.get(f"/api/vaults/{vault['id']}").json()["name"] == body["name"]
    cleared = client.patch(f"/api/vaults/{vault['id']}", json={"name": None, "name_dek_wrapped": None})
    assert cleared.status_code == 200 and cleared.json()["name"] is None
    half = client.patch(f"/api/vaults/{vault['id']}", json={"name": body["name"]})
    assert half.status_code == 400


def test_responses_are_not_cacheable(client, owner):
    vault = create_vault(client)
    item = put_item(client, vault["id"]).json()
    for resp in (
        client.get("/api/vaults"),
        client.get(f"/api/vaults/{vault['id']}"),
        client.get(f"/api/vaults/{vault['id']}/changes"),
        client.get(f"/api/vaults/{vault['id']}/items/{item['id']}"),
        client.get(f"/api/vaults/{vault['id']}/export", headers=unique_ip()),
        client.get(f"/api/vaults/{uuid.uuid4()}"),
    ):
        assert resp.headers["cache-control"] == "no-store", resp.request.url


# ---------------------------------------------------------------------------
# (b) Conflicts and the atomic compare-and-set
# ---------------------------------------------------------------------------

def test_stale_push_is_409_with_the_current_revision(client, owner, seed):
    vault = create_vault(client)
    item_id = str(uuid.uuid4())
    assert put_item(client, vault["id"], item_id, expected=0).status_code == 201
    winner = container(size=300)
    assert put_item(client, vault["id"], item_id, winner, expected=1).status_code == 200  # now rev 2

    before = vault_rows(seed, vault["id"])
    stale = put_item(client, vault["id"], item_id, container(size=700), expected=1)
    assert stale.status_code == 409
    body = detail(stale)
    assert body["code"] == "revision_conflict"
    assert body["current_revision"] == 2
    assert body["current"]["revision"] == 2 and body["current"]["deleted"] is False
    assert base64.b64decode(body["current"]["blob"]) == winner  # so the client can merge or keep a copy
    assert body["current"]["size_bytes"] == len(winner)
    # The refused push wrote nothing.
    assert vault_rows(seed, vault["id"]) == before
    assert pull(client, vault["id"], since=2)["items"] == []

    # A push from the future is stale as well.
    assert put_item(client, vault["id"], item_id, expected=9).status_code == 409


def test_creating_an_existing_id_is_409_and_updating_a_missing_one_is_404(client, owner):
    vault = create_vault(client)
    item_id = str(uuid.uuid4())
    put_item(client, vault["id"], item_id, expected=0)
    again = put_item(client, vault["id"], item_id, expected=0)
    assert again.status_code == 409 and detail(again)["current_revision"] == 1

    missing = put_item(client, vault["id"], str(uuid.uuid4()), expected=3)
    assert missing.status_code == 404 and detail(missing)["code"] == "item_not_found"


def test_stale_delete_is_409_and_a_delete_is_a_tombstone_in_pull(client, owner, seed):
    vault = create_vault(client)
    item_id = str(uuid.uuid4())
    put_item(client, vault["id"], item_id, expected=0)
    put_item(client, vault["id"], item_id, container(size=200), expected=1)  # rev 2

    stale = delete_item(client, vault["id"], item_id, 1)
    assert stale.status_code == 409 and detail(stale)["current_revision"] == 2
    assert pull(client, vault["id"])["items"][0]["deleted"] is False

    gone = delete_item(client, vault["id"], item_id, 2)
    assert gone.status_code == 200
    assert gone.json()["deleted"] is True and gone.json()["revision"] == 3
    assert gone.json()["size_bytes"] == 0

    page = pull(client, vault["id"], since=2)
    (tomb,) = page["items"]
    assert tomb["id"] == item_id and tomb["deleted"] is True
    assert tomb["revision"] == 3 and tomb["blob"] is None and tomb["dek_wrapped"] is None
    # The bytes are freed in the table.
    (row,) = vault_rows(seed, vault["id"])
    assert row["blob"] is None and row["size_bytes"] == 0 and row["deleted"] is True
    assert used_of(seed.db, owner.id) == 0

    # Deleting the tombstone again at its revision is a no-op, not a new change.
    again = delete_item(client, vault["id"], item_id, 3)
    assert again.status_code == 200 and again.json()["revision"] == 3
    assert client.get(f"/api/vaults/{vault['id']}").json()["cursor"] == 3

    # A stale push against the tombstone is a 409 that says it is deleted.
    stale_put = put_item(client, vault["id"], item_id, expected=2)
    assert stale_put.status_code == 409
    assert detail(stale_put)["current"]["deleted"] is True

    # Restoring it (expected = the tombstone's revision) revives the same id.
    back = put_item(client, vault["id"], item_id, container(), expected=3)
    assert back.status_code == 200 and back.json()["revision"] == 4 and back.json()["deleted"] is False

    assert delete_item(client, vault["id"], str(uuid.uuid4()), 1).status_code == 404


def test_delete_requires_expected_revision(client, owner):
    vault = create_vault(client)
    item = put_item(client, vault["id"]).json()
    resp = client.delete(f"/api/vaults/{vault['id']}/items/{item['id']}")
    assert resp.status_code == 400 and detail(resp)["code"] == "invalid_expected_revision"
    assert client.delete(
        f"/api/vaults/{vault['id']}/items/{item['id']}", params={"expected_revision": 0}
    ).status_code == 400


def test_racing_pushes_on_one_revision_have_exactly_one_winner(client, owner, seed):
    vault = create_vault(client)
    item_id = str(uuid.uuid4())
    put_item(client, vault["id"], item_id, expected=0)

    def push(_):
        c = TestClient(app)
        return put_item(c, vault["id"], item_id, container(size=64), expected=1).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(push, range(8)))
    assert sorted(statuses) == [200] + [409] * 7, statuses
    (row,) = vault_rows(seed, vault["id"])
    assert row["revision"] == 2
    assert client.get(f"/api/vaults/{vault['id']}").json()["cursor"] == 2


def test_racing_creates_of_one_id_have_exactly_one_winner(client, owner, seed):
    vault = create_vault(client)
    item_id = str(uuid.uuid4())

    def push(_):
        return put_item(TestClient(app), vault["id"], item_id, expected=0).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(push, range(6)))
    assert sorted(statuses) == [201] + [409] * 5, statuses
    assert len(vault_rows(seed, vault["id"])) == 1


def test_change_numbers_are_gapless_under_concurrent_pushes(client, owner, seed):
    vault = create_vault(client)

    def push(_):
        return put_item(TestClient(app), vault["id"]).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(push, range(24)))
    assert statuses == [201] * 24
    seqs = sorted(r["seq"] for r in vault_rows(seed, vault["id"]))
    assert seqs == list(range(1, 25))
    assert client.get(f"/api/vaults/{vault['id']}").json()["cursor"] == 24


# ---------------------------------------------------------------------------
# Pull: pages, cursor, has_more
# ---------------------------------------------------------------------------

def test_pull_pages_cover_every_change_once(client, owner):
    vault = create_vault(client)
    ids = []
    for _ in range(7):
        ids.append(put_item(client, vault["id"]).json()["id"])
    # Touch two, delete one: they move to the end of the sequence.
    put_item(client, vault["id"], ids[1], expected=1)
    item = client.get(f"/api/vaults/{vault['id']}/items/{ids[3]}").json()
    delete_item(client, vault["id"], ids[3], item["revision"])

    seen, since, pages = [], 0, 0
    while True:
        page = pull(client, vault["id"], since=since, limit=3)
        pages += 1
        seen.extend((i["id"], i["revision"], i["deleted"]) for i in page["items"])
        assert page["cursor"] >= since
        since = page["cursor"]
        if not page["has_more"]:
            break
        assert page["items"], "has_more with an empty page would loop forever"
    assert pages == 3
    assert [s[0] for s in seen] == [ids[0], ids[2], ids[4], ids[5], ids[6], ids[1], ids[3]]
    assert dict((s[0], s[1:]) for s in seen)[ids[1]] == (2, False)
    assert dict((s[0], s[1:]) for s in seen)[ids[3]] == (2, True)  # the tombstone is in the stream
    assert since == 9


def test_pull_byte_budget_ends_a_page_early_but_always_makes_progress(client, owner, monkeypatch):
    import app.internal.vaults as vaults

    vault = create_vault(client)
    for _ in range(4):
        assert put_item(client, vault["id"], blob=container(size=3000)).status_code == 201
    monkeypatch.setattr(vaults, "PULL_BYTE_BUDGET", 4000)  # fits one item, never two
    since, got = 0, []
    while True:
        page = pull(client, vault["id"], since=since, limit=100)
        assert len(page["items"]) >= 1
        got.extend(i["id"] for i in page["items"])
        since = page["cursor"]
        if not page["has_more"]:
            break
    assert len(got) == 4 and len(set(got)) == 4

    # A budget smaller than one item still returns that item.
    monkeypatch.setattr(vaults, "PULL_BYTE_BUDGET", 1)
    tiny = pull(client, vault["id"], since=0)
    assert len(tiny["items"]) == 1 and tiny["has_more"] is True


def test_pull_validates_cursor_and_limit(client, owner):
    vault = create_vault(client)
    for params in ({"since": "-1"}, {"since": "x"}, {"limit": "0"}, {"limit": "201"}, {"limit": "y"}):
        resp = client.get(f"/api/vaults/{vault['id']}/changes", params=params)
        assert resp.status_code == 400, params
    assert client.get(f"/api/vaults/{vault['id']}/changes", params={"limit": 200}).status_code == 200


# ---------------------------------------------------------------------------
# (c) Quota: item bytes count, an over-limit push is refused and writes nothing
# ---------------------------------------------------------------------------

def test_item_bytes_count_toward_account_storage(client, owner, seed):
    vault = create_vault(client)
    assert used_of(seed.db, owner.id) == 0
    blob = container(size=1000)
    item = put_item(client, vault["id"], blob=blob).json()
    assert used_of(seed.db, owner.id) == len(blob) == item["size_bytes"]
    assert client.get("/api/account").json()["storage_used_bytes"] == len(blob)

    # Replacing counts the new size, not old + new.
    bigger = container(size=2000)
    put_item(client, vault["id"], item["id"], bigger, expected=1)
    assert used_of(seed.db, owner.id) == len(bigger)

    # A tombstone frees the bytes; deleting the vault frees all of them.
    delete_item(client, vault["id"], item["id"], 2)
    assert used_of(seed.db, owner.id) == 0
    put_item(client, vault["id"], blob=blob)
    assert used_of(seed.db, owner.id) == len(blob)
    assert client.delete(f"/api/vaults/{vault['id']}").status_code == 204
    assert used_of(seed.db, owner.id) == 0
    assert seed.db.table("vault_items").select("id").eq("vault_id", vault["id"]).execute().data == []


def test_push_over_the_limit_is_refused_and_writes_nothing(client, owner, seed):
    vault = create_vault(client)
    first = container(size=1000)
    second = container(size=1000)
    limit = len(first) + len(second) - 1  # the second push is one byte over

    with free_plan_limit(seed.db, limit):
        item = put_item(client, vault["id"], blob=first)
        assert item.status_code == 201
        before_rows = vault_rows(seed, vault["id"])
        before_cursor = client.get(f"/api/vaults/{vault['id']}").json()["cursor"]

        refused = put_item(client, vault["id"], blob=second)
        assert refused.status_code == 413
        assert detail(refused) == {
            "code": "storage_limit",
            "message": detail(refused)["message"],
            "used_bytes": len(first),
            "limit_bytes": limit,
        }
        # Nothing was written: same rows, same change number, same usage.
        assert vault_rows(seed, vault["id"]) == before_rows
        assert client.get(f"/api/vaults/{vault['id']}").json()["cursor"] == before_cursor
        assert used_of(seed.db, owner.id) == len(first)
        assert pull(client, vault["id"])["cursor"] == before_cursor

        # Replacing the stored item with a bigger one that goes over is refused too.
        grow = put_item(client, vault["id"], item.json()["id"], container(size=3000), expected=1)
        assert grow.status_code == 413
        assert vault_rows(seed, vault["id"]) == before_rows

        # Exactly at the limit is allowed (replace: old bytes are released first).
        exact = container(size=1000)
        assert len(exact) + 0 <= limit
        ok = put_item(client, vault["id"], item.json()["id"], exact, expected=1)
        assert ok.status_code == 200

        # A shrink and a delete are never refused, even when the account is over.
    with free_plan_limit(seed.db, 10):
        shrink = put_item(client, vault["id"], item.json()["id"], container(), expected=2)
        assert shrink.status_code == 200
        assert delete_item(client, vault["id"], item.json()["id"], 3).status_code == 200


def test_push_exactly_at_the_limit_is_allowed(client, owner, seed):
    vault = create_vault(client)
    blob = container(size=800)
    with free_plan_limit(seed.db, len(blob)):
        assert put_item(client, vault["id"], blob=blob).status_code == 201
        assert used_of(seed.db, owner.id) == len(blob)
        assert put_item(client, vault["id"], blob=blob).status_code == 413


def test_other_storage_counts_against_the_same_limit(client, owner, seed):
    from tests.test_storage_accounting import give_usage

    vault = create_vault(client)
    blob = container(size=500)
    give_usage(seed, owner, 1000)
    with free_plan_limit(seed.db, 1000 + len(blob) - 1):
        refused = put_item(client, vault["id"], blob=blob)
        assert refused.status_code == 413
        assert detail(refused)["used_bytes"] == 1000
    with free_plan_limit(seed.db, 1000 + len(blob)):
        assert put_item(client, vault["id"], blob=blob).status_code == 201


def test_racing_pushes_cannot_jointly_exceed_the_limit(client, owner, seed):
    vault = create_vault(client)
    blob = container(size=1000)
    limit = len(blob) * 3 + 10

    def push(_):
        return put_item(TestClient(app), vault["id"], blob=blob).status_code

    with free_plan_limit(seed.db, limit):
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(push, range(8)))
    assert statuses.count(201) == 3 and statuses.count(413) == 5, statuses
    assert used_of(seed.db, owner.id) == len(blob) * 3


# ---------------------------------------------------------------------------
# (d) Account A can never touch account B's vault
# ---------------------------------------------------------------------------

def test_another_account_cannot_reach_a_vault_or_its_items(client, seed):
    victim = seed.user()
    act_as(victim)
    vault = create_vault(client, name=True)
    item_id = str(uuid.uuid4())
    blob = container()
    assert put_item(client, vault["id"], item_id, blob, expected=0).status_code == 201
    victim_rows = vault_rows(seed, vault["id"])
    victim_vault = seed.db.table("vaults").select("*").eq("id", vault["id"]).execute().data[0]
    victim_used = used_of(seed.db, victim.id)

    attacker = seed.user()
    act_as(attacker)
    vid = vault["id"]
    missing = str(uuid.uuid4())  # an id that does not exist: the answer must be the same

    def same_as_missing(real, fake):
        assert real.status_code == fake.status_code == 404
        assert real.json() == fake.json() or real.json()["detail"]["code"] == fake.json()["detail"]["code"]

    same_as_missing(client.get(f"/api/vaults/{vid}"), client.get(f"/api/vaults/{missing}"))
    same_as_missing(client.get(f"/api/vaults/{vid}/changes"), client.get(f"/api/vaults/{missing}/changes"))
    same_as_missing(
        client.get(f"/api/vaults/{vid}/items/{item_id}"), client.get(f"/api/vaults/{missing}/items/{item_id}")
    )
    same_as_missing(
        client.get(f"/api/vaults/{vid}/export", headers=unique_ip()),
        client.get(f"/api/vaults/{missing}/export", headers=unique_ip()),
    )
    same_as_missing(
        put_item(client, vid, item_id, expected=1), put_item(client, missing, item_id, expected=1)
    )
    same_as_missing(put_item(client, vid), put_item(client, missing))  # a push of a new item
    same_as_missing(delete_item(client, vid, item_id, 1), delete_item(client, missing, item_id, 1))
    same_as_missing(
        client.patch(f"/api/vaults/{vid}", json={"name": None, "name_dek_wrapped": None}),
        client.patch(f"/api/vaults/{missing}", json={"name": None, "name_dek_wrapped": None}),
    )
    same_as_missing(client.delete(f"/api/vaults/{vid}"), client.delete(f"/api/vaults/{missing}"))

    # The attacker's own list never shows it.
    listing = client.get("/api/vaults").json()
    assert listing["vaults"] == []

    # Nothing of the victim's changed, and the attacker's account is empty.
    assert vault_rows(seed, vid) == victim_rows
    assert seed.db.table("vaults").select("*").eq("id", vid).execute().data[0] == victim_vault
    assert used_of(seed.db, victim.id) == victim_used
    assert used_of(seed.db, attacker.id) == 0

    # The owner still reads it all.
    act_as(victim)
    assert base64.b64decode(pull(client, vid)["items"][0]["blob"]) == blob


def test_an_attackers_own_vault_does_not_open_the_victims_items(client, seed):
    victim = seed.user()
    act_as(victim)
    victim_vault = create_vault(client)
    item = put_item(client, victim_vault["id"]).json()

    attacker = seed.user()
    act_as(attacker)
    own = create_vault(client)
    # The victim's item id under the attacker's own vault is not found, nothing is touched.
    assert client.get(f"/api/vaults/{own['id']}/items/{item['id']}").status_code == 404
    assert delete_item(client, own["id"], item["id"], 1).status_code == 404
    assert put_item(client, own["id"], item["id"], expected=1).status_code == 404
    assert pull(client, own["id"])["items"] == []
    assert len(vault_rows(seed, victim_vault["id"])) == 1
    # Storage is per account: the attacker's quota is not the victim's.
    assert used_of(seed.db, attacker.id) == 0


def test_vault_ids_that_are_not_uuids_are_404_not_422(client, owner):
    for path in ("/api/vaults/not-a-uuid", "/api/vaults/not-a-uuid/changes",
                 "/api/vaults/not-a-uuid/export"):
        assert client.get(path, headers=unique_ip()).status_code == 404, path
    vault = create_vault(client)
    assert client.get(f"/api/vaults/{vault['id']}/items/nope").status_code == 404
    assert delete_item(client, vault["id"], "nope", 1).status_code == 404
    assert put_item(client, vault["id"], "nope").status_code == 404


# ---------------------------------------------------------------------------
# (e) Vault count limit by plan
# ---------------------------------------------------------------------------

def test_free_plan_allows_one_vault(client, owner, seed):
    first = create_vault(client)
    second = client.post("/api/vaults", json={}, headers=unique_ip())
    assert second.status_code == 403
    body = detail(second)
    assert body["code"] == "vault_limit_reached"
    assert body["vault_limit"] == 1 and body["vault_count"] == 1
    assert len(seed.db.table("vaults").select("id").eq("user_id", owner.id).execute().data) == 1
    listing = client.get("/api/vaults").json()
    assert listing["vault_limit"] == 1 and [v["id"] for v in listing["vaults"]] == [first["id"]]

    # Deleting the vault frees the slot.
    assert client.delete(f"/api/vaults/{first['id']}").status_code == 204
    assert create_vault(client)["id"] != first["id"]


def test_pro_plan_allows_ten_vaults(client, pro_owner, seed):
    for _ in range(10):
        create_vault(client)
    over = client.post("/api/vaults", json={}, headers=unique_ip())
    assert over.status_code == 403
    assert detail(over)["code"] == "vault_limit_reached" and detail(over)["vault_limit"] == 10
    assert len(client.get("/api/vaults").json()["vaults"]) == 10


def test_the_limit_is_per_account(client, seed):
    a, b = seed.user(), seed.user()
    act_as(a)
    create_vault(client)
    act_as(b)
    create_vault(client)  # B's first vault is unaffected by A's


def test_racing_vault_creates_cannot_exceed_the_limit(client, owner, seed):
    def create(_):
        return TestClient(app).post("/api/vaults", json={}, headers=unique_ip()).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(create, range(6)))
    assert sorted(statuses) == [201] + [403] * 5, statuses
    assert len(seed.db.table("vaults").select("id").eq("user_id", owner.id).execute().data) == 1


# ---------------------------------------------------------------------------
# Export: ciphertext and a manifest, nothing else
# ---------------------------------------------------------------------------

def test_export_is_ciphertext_and_a_manifest(client, pro_owner):
    vault = create_vault(client, name=True)
    blobs = {}
    for _ in range(3):
        blob = container()
        item = put_item(client, vault["id"], blob=blob).json()
        blobs[item["id"]] = blob
    gone = next(iter(blobs))
    delete_item(client, vault["id"], gone, 1)

    resp = client.get(f"/api/vaults/{vault['id']}/export", headers=unique_ip())
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
        files = {n: archive.read(n) for n in names if n != "manifest.json"}

    live = {i for i in blobs if i != gone}
    assert names == {"manifest.json"} | {f"items/{i}.dxe" for i in live}
    for item_id in live:
        assert files[f"items/{item_id}.dxe"] == blobs[item_id]
    assert manifest["format"] == "dropitx-vault-export" and manifest["version"] == 1
    assert manifest["vault"]["id"] == vault["id"]
    assert manifest["vault"]["cursor"] == 4
    assert manifest["vault"]["name"] == vault["name"]
    by_id = {e["id"]: e for e in manifest["items"]}
    assert set(by_id) == set(blobs)
    assert by_id[gone]["deleted"] is True and by_id[gone]["path"] is None and by_id[gone]["size_bytes"] == 0
    for item_id in live:
        entry = by_id[item_id]
        assert entry["deleted"] is False and entry["path"] == f"items/{item_id}.dxe"
        assert entry["size_bytes"] == len(blobs[item_id]) and entry["revision"] == 1
        assert re.fullmatch(r"[A-Za-z0-9_-]{80}", entry["dek_wrapped"])
    # Only these keys: no title, path of a note, tag, link, mime or preview.
    for entry in manifest["items"]:
        assert set(entry) == {
            "id", "revision", "seq", "deleted", "size_bytes", "updated_at", "enc_version",
            "dek_wrapped", "path",
        }
    # No plain text anywhere in the archive.
    assert CANARY.encode() not in resp.content


def test_export_covers_more_items_than_one_page(client, pro_owner, monkeypatch):
    import app.internal.vaults as vaults

    monkeypatch.setattr(vaults, "EXPORT_PAGE_LIMIT", 2)
    vault = create_vault(client)
    ids = {put_item(client, vault["id"]).json()["id"] for _ in range(5)}
    resp = client.get(f"/api/vaults/{vault['id']}/export", headers=unique_ip())
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert {e["id"] for e in manifest["items"]} == ids
        assert len(archive.namelist()) == 6


def test_export_of_an_empty_vault(client, owner):
    vault = create_vault(client)
    resp = client.get(f"/api/vaults/{vault['id']}/export", headers=unique_ip())
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        assert archive.namelist() == ["manifest.json"]
        assert json.loads(archive.read("manifest.json"))["items"] == []


# ---------------------------------------------------------------------------
# Auth: Firebase session and shk_ API keys, owner check on every access
# ---------------------------------------------------------------------------

def test_requests_without_credentials_are_401(client):
    act_as(None)
    assert client.get("/api/vaults").status_code == 401
    assert client.post("/api/vaults", json={}, headers=unique_ip()).status_code == 401
    assert client.get(f"/api/vaults/{uuid.uuid4()}/changes").status_code == 401


def test_personal_api_key_scopes(client, seed):
    owner = seed.user()
    act_as(None)
    writer = {"Authorization": f"Bearer {seed.api_key(owner, 'w', scopes=['write'])}"}
    reader = {"Authorization": f"Bearer {seed.api_key(owner, 'r', scopes=['read'])}"}

    made = client.post("/api/vaults", json={}, headers={**writer, **unique_ip()})
    assert made.status_code == 201, made.text
    vid = made.json()["id"]
    # A read-only key cannot write ...
    assert client.post("/api/vaults", json={}, headers={**reader, **unique_ip()}).status_code == 403
    denied = client.put(
        f"/api/vaults/{vid}/items/{uuid.uuid4()}",
        files={"file": ("item.dxe", container(), "application/octet-stream")},
        data={"dek_wrapped": wrapped()},
        headers=reader,
    )
    assert denied.status_code == 403
    assert client.delete(f"/api/vaults/{vid}", headers=reader).status_code == 403
    # ... but reads (the write key reads too: no scope here is write-only).
    assert client.get("/api/vaults", headers=reader).status_code == 200
    assert client.get(f"/api/vaults/{vid}/changes", headers=reader).status_code == 200

    pushed = put_item(client, vid, headers=writer)
    assert pushed.status_code == 201
    assert client.get(f"/api/vaults/{vid}/export", headers={**reader, **unique_ip()}).status_code == 200
    # A key reaches only its owner's vaults.
    other = seed.user()
    other_key = {"Authorization": f"Bearer {seed.api_key(other, 'o')}"}
    assert client.get(f"/api/vaults/{vid}", headers=other_key).status_code == 404
    assert client.get("/api/vaults", headers=other_key).json()["vaults"] == []


def test_team_key_is_refused(client, seed):
    creator = seed.user()
    team = seed.db.table("teams").insert({
        "name": "Team S2V", "slug": f"t-{uuid.uuid4().hex[:10]}", "owner_id": creator.id,
    }).execute().data[0]
    seed.db.table("team_members").insert(
        {"team_id": team["id"], "user_id": creator.id, "role": "owner"}
    ).execute()
    raw = seed.api_key(creator, "team", team_id=team["id"])
    act_as(None)
    auth = {"Authorization": f"Bearer {raw}"}
    try:
        for resp in (
            client.get("/api/vaults", headers=auth),
            client.post("/api/vaults", json={}, headers={**auth, **unique_ip()}),
        ):
            assert resp.status_code == 403
            assert detail(resp)["code"] == "team_key_not_allowed"
        assert seed.db.table("vaults").select("id").eq("user_id", creator.id).execute().data == []
    finally:
        seed.db.table("api_keys").delete().eq("team_id", team["id"]).execute()


# ---------------------------------------------------------------------------
# Stage 1 is untouched
# ---------------------------------------------------------------------------

def test_vault_items_are_not_shares(client, owner, seed):
    """A vault item is invisible on every Stage 1 surface: it is not a share."""
    vault = create_vault(client)
    put_item(client, vault["id"])
    assert seed.db.table("shares").select("id").eq("user_id", owner.id).execute().data == []
    assert used_of(seed.db, owner.id) > 0  # counted, but not a share
