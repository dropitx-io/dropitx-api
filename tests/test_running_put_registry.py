"""NEX-65 3B-3 C: the running-put registry keeps the sweep off live claims.

The file key of a row-first share is the slug's alone and the put overwrites
its key, so the row is the claim that keeps the key unwritable. PR #82's
objectless sweep deletes a row once its object has not appeared for 30
minutes — but a put has no upper bound (the boto timeouts bound silence on
the line, not total time), so a put still running past that grace can lose
its row: the slug frees, and if another claimant takes it, the late file
lands under their link. The registry is a process-local set of row ids
whose put is in flight — entered before the put thread starts, left only
when the put has settled, on the cancel road when the undo that holds the
claim has ended. The sweep skips registered ids at collection and checks
again right before each delete.

Red on main 50b1461, behaviourally: the registry shim below makes the name
exist there as an empty set nothing ever adds to, so T1/T2/T3 fail on the
sweep deleting a live claim and T4 on the registration that never happens.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
from fastapi import HTTPException

from app.internal import cancelled_upload
from app.internal.cancelled_upload import (
    SLUG_TAKEN_DETAIL,
    upload_with_cancel_rollback,
)
from app.internal.publish import PublishResponse
from core.db import StorageBucket
from tests.conftest import seed  # noqa: F401 — fixtures come from conftest
from tests.test_cancelled_upload import (
    LOG_NAME,
    _cli_file_call,
    _gate_upload,
    _ip,
    _key_empty,
    _publish_call,
    _read_back,
    _row_at_gate,
    _row_for,
    _wait_row_gone,
)
from tests.test_objectless_share_sweep import (
    _bucket_witness,
    _objectless_row,
    _row_exists,
    _sweep,
)


def _registry(monkeypatch) -> set:
    """A fresh registry per test. On pre-C heads the name does not exist;
    the shim (raising=False) lets the behavioural red run instead of dying
    on the import."""
    registry: set = set()
    monkeypatch.setattr(cancelled_upload, "RUNNING_PUT_ROW_IDS", registry, raising=False)
    return registry


def _age_row(seed, row_id: str, minutes: float = 31.0) -> None:
    from datetime import datetime, timedelta, timezone

    old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    seed.db.table("shares").update({"created_at": old}).eq("id", row_id).execute()


async def _wait_until(predicate, what: str, timeout: float = 10.0) -> None:
    waited = 0.0
    while waited < timeout:
        if predicate():
            return
        await asyncio.sleep(0.2)
        waited += 0.2
    raise AssertionError(what)


# ---------------------------------------------------------------------------
# T1 — cancelled put held past the sweep's grace: the row stays claimed
# ---------------------------------------------------------------------------

async def test_t1_sweep_spares_a_cancelled_put_running_past_the_grace(client, seed, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOG_NAME)
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    real_upload = StorageBucket.upload
    registry = _registry(monkeypatch)
    _bucket_witness(seed)  # before the gate patch: the witness uploads for real
    gate = _gate_upload(monkeypatch)

    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task = asyncio.create_task(_publish_call(seed.user(), slug, _ip())())
    row = await _row_at_gate(gate, slug)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _row_for(slug) is not None, "the cap deleted the row while the put ran"
    assert row["id"] in registry, "a put in flight is not registered"

    _age_row(seed, row["id"])
    await _sweep()
    assert _row_exists(slug), "the sweep deleted the row of a put still in flight"

    # The 409 probe must not queue behind the gated patch: restore the real
    # upload, so a wrongly freed slug answers with a real claim.
    monkeypatch.setattr(StorageBucket, "upload", real_upload)
    with pytest.raises(HTTPException) as taken_slug:
        await _publish_call(seed.user(), slug, _ip())()
    assert taken_slug.value.status_code == 409, taken_slug.value.detail
    assert taken_slug.value.detail == SLUG_TAKEN_DETAIL, taken_slug.value.detail

    gate.set()
    await _wait_row_gone(slug)
    assert _key_empty(row["storage_path"]), "the settled put's object stayed behind with no row"
    assert row["id"] not in registry, "the undo's end left the id registered"


# ---------------------------------------------------------------------------
# T2 — the same with no cancel: a normal slow upload keeps its row, and the
# file is then served under its own link (publish and cli-file roads)
# ---------------------------------------------------------------------------

async def test_t2a_a_normal_slow_publish_is_not_swept(client, seed, monkeypatch):
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    registry = _registry(monkeypatch)
    _bucket_witness(seed)  # before the gate patch: the witness uploads for real
    gate = _gate_upload(monkeypatch)

    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task = asyncio.create_task(_publish_call(seed.user(), slug, _ip())())
    row = await _row_at_gate(gate, slug)
    assert row["id"] in registry, "a put in flight is not registered"

    _age_row(seed, row["id"])
    await _sweep()
    assert _row_exists(slug), "the sweep deleted the row of a normal slow upload"

    gate.set()
    response = await task
    assert isinstance(response, PublishResponse), response
    assert _row_for(slug) is not None, "the settled share lost its row"
    assert not _key_empty(row["storage_path"]), "the settled put's object never landed"
    assert _read_back(row["storage_path"]) == b"<h1>cancelled</h1>"
    assert row["id"] not in registry, "a settled success left its id registered"


async def test_t2b_a_normal_slow_cli_file_upload_is_not_swept(client, seed, monkeypatch):
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    registry = _registry(monkeypatch)
    _bucket_witness(seed)  # before the gate patch: the witness uploads for real
    gate = _gate_upload(monkeypatch)

    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task = asyncio.create_task(_cli_file_call(slug, _ip())())
    row = await _row_at_gate(gate, slug)
    assert row["id"] in registry, "a put in flight is not registered"

    _age_row(seed, row["id"])
    await _sweep()
    assert _row_exists(slug), "the sweep deleted the row of a normal slow upload"

    gate.set()
    await task
    assert _row_for(slug) is not None, "the settled share lost its row"
    assert not _key_empty(row["storage_path"]), "the settled put's object never landed"
    assert row["id"] not in registry, "a settled success left its id registered"


# ---------------------------------------------------------------------------
# T3 — a put that starts between the listing and the delete: the re-check
# keeps the row
# ---------------------------------------------------------------------------

async def test_t3_a_put_starting_between_listing_and_delete_keeps_the_row(seed, monkeypatch):
    registry = _registry(monkeypatch)
    _bucket_witness(seed)
    row = _objectless_row(seed, age_minutes=31)

    real_list = StorageBucket.list

    def list_while_a_put_starts(self, *args, **kwargs):
        result = real_list(self, *args, **kwargs)
        # The liveness probe (prefix="") runs after the candidates are
        # collected: a put for this row starts exactly then.
        if kwargs.get("prefix") == "" and _row_exists(row["slug"]):
            registry.add(row["id"])
        return result

    monkeypatch.setattr(StorageBucket, "list", list_while_a_put_starts)
    try:
        await _sweep()
        assert _row_exists(row["slug"]), "the sweep ignored a put that started mid-sweep"
        assert row["id"] in registry
    finally:
        registry.discard(row["id"])


# ---------------------------------------------------------------------------
# T4 — the set is empty again after every settled road, and a row with no
# running put is still swept
# ---------------------------------------------------------------------------

async def test_t4_the_set_empties_after_every_settled_road_and_plain_rows_are_still_swept(
    client, seed, monkeypatch
):
    monkeypatch.setattr(cancelled_upload, "UPLOAD_UNDO_WAIT", 0.5, raising=False)
    registry = _registry(monkeypatch)
    _bucket_witness(seed)  # before any gate patch: the witness uploads for real

    # Success road: a no-op put succeeds, the id leaves at the settle.
    row_ok = _objectless_row(seed, age_minutes=1)
    await upload_with_cancel_rollback(
        lambda: None,
        bucket="html-files",
        key=row_ok["storage_path"],
        row_id=row_ok["id"],
        slug=row_ok["slug"],
    )
    assert row_ok["id"] not in registry, "a settled success left its id behind"

    # Failure road: the put raises, the id leaves when the exception moves on.
    row_bad = _objectless_row(seed, age_minutes=1)
    with pytest.raises(OSError):
        await upload_with_cancel_rollback(
            lambda: (_ for _ in ()).throw(OSError("simulated storage failure")),
            bucket="html-files",
            key=row_bad["storage_path"],
            row_id=row_bad["id"],
            slug=row_bad["slug"],
        )
    assert row_bad["id"] not in registry, "a settled failure left its id behind"

    # Cancel road: the caller stops at the cap, the undo finishes in the
    # background (object first, then row), and only then the id leaves.
    gate = _gate_upload(monkeypatch)
    slug = f"cx-{uuid.uuid4().hex[:10]}"
    task = asyncio.create_task(_publish_call(seed.user(), slug, _ip())())
    row = await _row_at_gate(gate, slug)
    assert row["id"] in registry
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    await _wait_row_gone(slug)
    await _wait_until(
        lambda: row["id"] not in registry,
        "the undo's end left the id registered",
    )

    # A row with no object and no running put is still swept.
    plain = _objectless_row(seed, age_minutes=31)
    deleted = await _sweep()
    assert deleted >= 1
    assert not _row_exists(plain["slug"]), "a plain objectless row stopped being swept"
