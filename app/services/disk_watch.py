"""The disk alarm (F-2): one ERROR a minute while space runs out.

A background check runs every minute (``run_disk_watch_loop``, started with
the server). While the watched filesystem has less than
``disk_free_alarm_percent`` free, the check logs ERROR — rate-limited by
time, not by traffic: however many requests arrive, the alarm writes at
most one line per ``disk_alarm_log_interval_secs`` (one a minute at the
default). /health reads the same state, so the operator's probe shows the
free space only while the alarm holds; a healthy disk answers the plain
body it always answered.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time

from core.config import settings

logger = logging.getLogger(__name__)

# How often the background loop checks (seconds).
CHECK_INTERVAL_SECS = 60

# The alarm's state, read by /health in the same process.
_state: dict = {
    "active": False,
    "free_percent": None,
    "free_bytes": None,
    "total_bytes": None,
    "path": None,
    "_last_error_log": 0.0,
}


def alarm_state() -> dict | None:
    """The alarm's numbers while it holds, else None."""
    if not _state["active"]:
        return None
    return {k: v for k, v in _state.items() if not k.startswith("_")}


def check_disk_free() -> dict | None:
    """One check of the watched filesystem.

    Under the ceiling: update the state, log at most one ERROR per interval,
    and return the state. Healthy: clear the state and answer None.
    """
    path = settings.disk_watch_path or tempfile.gettempdir()
    usage = shutil.disk_usage(path)
    free_percent = (usage.free / usage.total) * 100.0 if usage.total else 100.0
    if free_percent >= settings.disk_free_alarm_percent:
        _state["active"] = False
        _state["free_percent"] = None
        _state["free_bytes"] = None
        _state["total_bytes"] = None
        _state["path"] = None
        return None

    now = time.monotonic()
    interval = max(settings.disk_alarm_log_interval_secs, CHECK_INTERVAL_SECS)
    if (not _state["active"]) or (now - _state["_last_error_log"]) >= interval:
        logger.error(
            "Disk alarm: %.1f%% free on %s (%d of %d bytes free)",
            free_percent, path, usage.free, usage.total,
        )
        _state["_last_error_log"] = now
    _state["active"] = True
    _state["free_percent"] = free_percent
    _state["free_bytes"] = usage.free
    _state["total_bytes"] = usage.total
    _state["path"] = path
    return alarm_state()


async def run_disk_watch_loop() -> None:
    """Background loop: one check a minute, at most one ERROR a minute."""
    logger.info(
        "Starting disk watch (every %ds, path=%s, alarm under %.1f%%)",
        CHECK_INTERVAL_SECS,
        settings.disk_watch_path or tempfile.gettempdir(),
        settings.disk_free_alarm_percent,
    )
    while True:
        try:
            check_disk_free()
        except Exception as exc:
            logger.error("Disk watch check failed: %s", exc)
        await asyncio.sleep(CHECK_INTERVAL_SECS)
