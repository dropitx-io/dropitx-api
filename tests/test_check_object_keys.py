"""Tests for scripts/check_object_keys.py: the pure counters and one real
listing run against storage with a page size of 2.

The script itself writes nothing; this test does the five writes and the
five single-object deletes around its main() so nothing is left.
"""

from __future__ import annotations

import uuid

import pytest

from core.object_keys import (
    key_has_unsafe_char,
    key_is_deeper_than_app_shapes,
)


def test_pure_unsafe_and_deeper_on_named_keys():
    assert key_has_unsafe_char("shares/a.html") is False
    assert key_has_unsafe_char("shares/k/000-a.html") is False
    assert key_has_unsafe_char("shares/k/000-a\x01.html") is True
    assert key_has_unsafe_char("requests/<id>/tok-a\ufffe.html") is True
    assert key_has_unsafe_char("shares/k/x/y.html") is False
    assert key_has_unsafe_char("public/x") is False

    assert key_is_deeper_than_app_shapes("shares/a.html", "shares/") is False
    assert key_is_deeper_than_app_shapes("shares/k/000-a.html", "shares/") is False
    assert key_is_deeper_than_app_shapes("shares/k/000-a\x01.html", "shares/") is False
    assert key_is_deeper_than_app_shapes("requests/<id>/tok-a\ufffe.html", "requests/") is False
    assert key_is_deeper_than_app_shapes("shares/k/x/y.html", "shares/") is True
    assert key_is_deeper_than_app_shapes("public/x", "shares/") is False


@pytest.fixture()
def storage_client():
    from scripts.check_object_keys import build_client

    return build_client()


def test_main_counts_a_mixed_prefix(capsys, storage_client):
    prefix = f"zzz-takumi-check-{uuid.uuid4().hex[:10]}/"
    keys = [
        prefix + "clean-1.html",
        prefix + "clean-2.html",
        prefix + "bad-\x01.html",
        prefix + "bad-\ufffe.html",
        prefix + "x/y/z.html",  # one level too many
    ]
    try:
        for key in keys:
            storage_client.put_object(Bucket="html-files", Key=key, Body=b"<p>x</p>")

        from scripts.check_object_keys import main

        exit_code = main(["--bucket", "html-files", "--prefix", prefix, "--page-size", "2"])
        out = capsys.readouterr().out
        assert exit_code == 1
        assert f"{prefix}: objects=5 unsafe=2 deeper=1" in out
    finally:
        for key in keys:
            storage_client.delete_object(Bucket="html-files", Key=key)

    listed = storage_client.list_objects_v2(Bucket="html-files", Prefix=prefix)
    assert listed.get("KeyCount", 0) == 0 and "Contents" not in listed
