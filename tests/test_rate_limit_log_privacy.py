"""The rate limiter's failed-RPC log line prints no raw address.

``_check_rpc`` logs the whole key on a database error, and the upload and
read keys carry the visitor's address in the clear (``upload:<ip>``). The
key is hashed first, like the quota hashes the address it stores.

Red on main: the raw address reached the WARNING line.
"""

from __future__ import annotations

import logging

from core import rate_limit


def test_the_failed_rpc_log_line_prints_no_raw_address(monkeypatch, caplog):
    def broken_client():
        raise RuntimeError("database down")

    monkeypatch.setattr(rate_limit, "get_admin_client", broken_client)
    with caplog.at_level(logging.WARNING, logger="core.rate_limit"):
        result = rate_limit.check_upload_rate_limit("203.0.113.77")

    # The limit still fails open exactly as before.
    assert result.success is True
    assert "203.0.113.77" not in caplog.text, "the raw address reached the log line"
    # The line still says something about which key failed: its hash.
    assert "Rate limit RPC failed for key=" in caplog.text
