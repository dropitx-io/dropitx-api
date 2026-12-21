"""Regression tests: the disk alarm (F-2).

While the disk the app writes to has less than ``disk_free_alarm_percent``
free, the app logs one ERROR a minute — one, not one per request — and
/health carries the free space, only while the alarm holds. A healthy disk
answers the plain body it always answered.

Red on main: there is no disk_watch module, so nothing could alarm and
/health could not show free space.
"""

from __future__ import annotations

import logging
import shutil
from types import SimpleNamespace

import pytest

import app.services.disk_watch as disk_watch
from core.config import settings


def _usage(total: int, free: int):
    return SimpleNamespace(total=total, used=total - free, free=free)


@pytest.fixture(autouse=True)
def _fresh_alarm_state():
    disk_watch._state.update(
        active=False, free_percent=None, free_bytes=None,
        total_bytes=None, path=None, _last_error_log=0.0,
    )
    yield


def test_check_logs_one_error_per_interval_not_per_request(monkeypatch, caplog):
    monkeypatch.setattr(settings, "disk_free_alarm_percent", 15.0)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(1000, 100))  # 10% free
    with caplog.at_level(logging.ERROR, logger="app.services.disk_watch"):
        first = disk_watch.check_disk_free()
        second = disk_watch.check_disk_free()  # still under, moments later

    assert first and first["free_percent"] == pytest.approx(10.0)
    assert second and second["active"] is True
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, "the alarm must write one line per interval, not per check"


def test_a_healthy_disk_clears_the_alarm(monkeypatch):
    monkeypatch.setattr(settings, "disk_free_alarm_percent", 15.0)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(1000, 100))
    assert disk_watch.check_disk_free() is not None

    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(1000, 600))  # 60% free
    assert disk_watch.check_disk_free() is None
    assert disk_watch.alarm_state() is None


def test_health_shows_free_space_only_while_the_alarm_holds(client, monkeypatch):
    monkeypatch.setattr(settings, "disk_free_alarm_percent", 15.0)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(1000, 100))
    assert disk_watch.check_disk_free() is not None

    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["disk_free_percent"] == pytest.approx(10.0, abs=0.1)
    assert body["disk_free_bytes"] == 100
    assert body["disk_total_bytes"] == 1000
    assert "disk_path" not in body, (
        "the watched path is not public: it stays in the alarm's log line"
    )

    monkeypatch.setattr(shutil, "disk_usage", lambda path: _usage(1000, 600))
    disk_watch.check_disk_free()
    healthy = client.get("/health").json()
    assert healthy == {"status": "ok"}
