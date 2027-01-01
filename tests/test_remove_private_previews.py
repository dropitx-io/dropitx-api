"""The one-off private-preview removal command (NEX-157).

Dry run is the default and removes nothing, --apply removes exactly the
planned keys, and the first storage error stops the run. The script is
loaded by path: it is wired into nothing and imports no app/ module.
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "remove_private_previews.py"

SLUG = "acl-nex157example"
KEY = f"public/thumbnails/shares/{SLUG}_thumb.jpg"


def _load():
    spec = importlib.util.spec_from_file_location("remove_private_previews", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *_):
        return self

    def eq(self, field, value):
        self._rows = [row for row in self._rows if row.get(field) == value]
        return self

    def execute(self):
        return type("Result", (), {"data": self._rows})()


class _FakeStorage:
    def __init__(self, fail_on=None):
        self.removed: list[str] = []
        self._fail_on = fail_on

    def remove(self, keys):
        if self._fail_on in keys:
            raise ConnectionError("simulated: storage failed")
        self.removed.extend(keys)


class _FakeNamespace:
    def __init__(self, storage):
        self._storage = storage

    def from_(self, _bucket):
        return self._storage


class _FakeClient:
    def __init__(self, rows, storage):
        self._rows = rows
        self.storage = _FakeNamespace(storage)

    def table(self, _name):
        return _FakeQuery(self._rows)


def _rows():
    return [
        {"id": "1", "is_private": True, "storage_path": f"shares/{SLUG}.png"},   # has a preview
        {"id": "2", "is_private": True, "storage_path": None},                    # nothing stored
        {"id": "3", "is_private": False, "storage_path": "shares/other.html"},    # not private
    ]


def _private_rows():
    return [
        {"id": "1", "is_private": True, "storage_path": f"shares/{SLUG}.png"},
        {"id": "4", "is_private": True, "storage_path": f"shares/{SLUG}.png"},    # the same path twice
    ]


def test_plan_covers_private_rows_with_a_path_only():
    module = _load()
    keys = module.plan_removals(_FakeQuery(_rows()))
    assert keys == [KEY]


def test_plan_dedupes_one_key_per_distinct_path():
    module = _load()
    keys = module.plan_removals(_FakeQuery(_private_rows()))
    assert keys == [KEY]


def test_main_defaults_to_dry_run_and_removes_nothing(monkeypatch, capsys):
    module = _load()
    storage = _FakeStorage()
    monkeypatch.setattr(
        module, "get_admin_client", lambda: _FakeClient(_rows(), storage),
    )
    assert module.main([]) == 0
    assert storage.removed == []
    assert "--apply" in capsys.readouterr().out


def test_main_apply_removes_exactly_the_planned_keys(monkeypatch, capsys):
    module = _load()
    storage = _FakeStorage()
    monkeypatch.setattr(
        module, "get_admin_client", lambda: _FakeClient(_rows(), storage),
    )
    assert module.main(["--apply"]) == 0
    assert storage.removed == [KEY]
    assert "removed 1 preview(s)" in capsys.readouterr().out


def test_a_storage_error_stops_the_run(monkeypatch):
    module = _load()
    doomed = _FakeStorage(fail_on=KEY)
    with pytest.raises(SystemExit) as exc:
        module.apply_removals(_FakeQuery(_private_rows()), doomed)
    assert exc.value.code == 2
    assert doomed.removed == []  # the failing key's own removal did not count as done
