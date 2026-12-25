"""Live-DB tests: a multi-file or batch upload that fails partway leaves no
share without its file.

The rows go first and the files after them. A row that cannot be removed keeps
its file: a share nobody asked for is better than a share that is broken.
"""

from __future__ import annotations

import logging

import pytest

from core.db import QueryBuilder, StorageBucket
from tests.conftest import act_as, unique_ip

LOG_NAME = "app.internal.cancelled_upload"
FILES = [("files", (f"{n}.md", f"# {n}".encode(), "text/markdown")) for n in ("one", "two", "three")]
FLOWS = {
    "multi": ("/api/upload/multi", "app.internal.multi_upload"),
    "batch": ("/api/upload/batch", "app.internal.upload"),
}


def _object_exists(seed, path: str) -> bool:
    try:
        seed.db.storage.from_("html-files").download(path)
    except Exception:
        return False
    return True


class _Faults:
    """Records what the flow stores, and breaks the calls a test names."""

    def __init__(self, monkeypatch):
        self.slugs: list[str] = []
        self.paths: list[str] = []
        self.groups: list[str] = []
        self.fail_insert: tuple[str, int] | None = None  # (table, which insert)
        self.committed = False  # the broken insert commits and loses its answer
        self.fail_upload: int | None = None
        self.fail_delete = False
        inserts: dict[str, int] = {}
        real_execute, real_upload = QueryBuilder.execute, StorageBucket.upload
        faults = self

        def execute(qb):
            if qb._op == "delete" and qb._table == "shares" and faults.fail_delete:
                raise ConnectionError("simulated: no delete")
            if qb._op != "insert" or qb._table not in ("shares", "share_files", "share_groups"):
                return real_execute(qb)
            inserts[qb._table] = inserts.get(qb._table, 0) + 1
            if qb._table == "shares":
                faults.slugs.append(qb._payload["slug"])
            if qb._table == "share_groups":
                faults.groups.append(qb._payload["slug"])
            if faults.fail_insert == (qb._table, inserts[qb._table]):
                if faults.committed:
                    real_execute(qb)
                raise ConnectionError("simulated: insert failed")
            return real_execute(qb)

        def upload(bucket, path, *args, **kwargs):
            faults.paths.append(path)
            if faults.fail_upload == len(faults.paths):
                raise OSError("simulated: storage failed")
            return real_upload(bucket, path, *args, **kwargs)

        monkeypatch.setattr(QueryBuilder, "execute", execute)
        monkeypatch.setattr(StorageBucket, "upload", upload)


def _rows(seed, table: str, column: str, values: list[str]) -> list[dict]:
    found = []
    for value in values:
        found += seed.db.table(table).select("*").eq(column, value).execute().data
    return found


@pytest.fixture
def refunds(monkeypatch):
    """The bytes given back to the anonymous quota, per call."""
    given: list[int | None] = []
    for _, module in FLOWS.values():
        monkeypatch.setattr(f"{module}.refund_anon_quota", lambda ip, total: given.append(total))
    return given


def _claimed() -> int:
    return sum(len(body) for _, (_, body, _) in FILES)


@pytest.mark.parametrize("committed", [False, True], ids=["not_committed", "committed"])
@pytest.mark.parametrize(
    "flow,table,nth",
    [("multi", "shares", 1), ("multi", "share_files", 1), ("batch", "shares", 1), ("batch", "shares", 3)],
)
def test_p1_a_failed_insert_leaves_nothing(client, seed, monkeypatch, refunds, flow, table, nth, committed):
    faults = _Faults(monkeypatch)
    faults.fail_insert, faults.committed = (table, nth), committed
    act_as(None)
    resp = client.post(FLOWS[flow][0], files=FILES, headers=unique_ip())
    assert resp.status_code == 500, resp.text
    assert faults.slugs and faults.paths
    assert _rows(seed, "shares", "slug", faults.slugs) == [], "a share row was left behind"
    assert _rows(seed, "share_groups", "slug", faults.groups) == []
    assert [p for p in faults.paths if _object_exists(seed, p)] == []
    assert refunds == [_claimed()]


@pytest.mark.parametrize("flow", FLOWS)
def test_p2_a_failed_file_leaves_nothing(client, seed, monkeypatch, refunds, flow):
    faults = _Faults(monkeypatch)
    faults.fail_upload = 3
    act_as(None)
    resp = client.post(FLOWS[flow][0], files=FILES, headers=unique_ip())
    assert resp.status_code == 500, resp.text
    assert len(faults.paths) == 3
    assert _rows(seed, "shares", "slug", faults.slugs) == [], "a share row was left behind"
    assert _rows(seed, "share_groups", "slug", faults.groups) == []
    assert [p for p in faults.paths if _object_exists(seed, p)] == []
    assert refunds == [_claimed()]


@pytest.mark.parametrize("flow,table,nth", [("multi", "share_files", 1), ("batch", "shares", 3)])
def test_p3_a_row_that_cannot_be_removed_keeps_its_file(
    client, seed, monkeypatch, refunds, caplog, flow, table, nth
):
    faults = _Faults(monkeypatch)
    faults.fail_insert, faults.fail_delete = (table, nth), True
    caplog.set_level(logging.ERROR, logger=LOG_NAME)
    act_as(None)
    resp = client.post(FLOWS[flow][0], files=FILES, headers=unique_ip())
    assert resp.status_code == 500, resp.text
    kept = [seed.adopt(slug) for slug in faults.slugs if _rows(seed, "shares", "slug", [slug])]
    seed.objects.extend(faults.paths)
    assert len(kept) == (1 if flow == "multi" else 2)
    assert [r["slug"] for r in kept if not _object_exists(seed, r["storage_path"])] == []
    assert all(r["slug"] in caplog.text for r in kept)
    assert len(_rows(seed, "share_groups", "slug", faults.groups)) == len(faults.groups)
    # What stays stored stays counted.
    assert sum(refunds) == 0
    faults.fail_delete = False
    for slug in faults.groups:
        seed.db.table("share_groups").delete().eq("slug", slug).execute()


@pytest.mark.parametrize("flow", FLOWS)
def test_p4_a_good_upload_is_unchanged(client, seed, refunds, flow):
    act_as(None)
    resp = client.post(FLOWS[flow][0], files=FILES, headers=unique_ip())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    slugs = [body["slug"]] if flow == "multi" else [f["slug"] for f in body["files"]]
    rows = [seed.adopt(slug) for slug in slugs]
    paths = [f["storage_path"] for f in body["files"]] if flow == "multi" else [r["storage_path"] for r in rows]
    seed.objects.extend(paths)
    assert len(paths) == 3 and all(_object_exists(seed, p) for p in paths)
    assert refunds == []
    if flow == "batch":
        seed.db.table("share_groups").delete().eq("slug", body["group_slug"]).execute()
