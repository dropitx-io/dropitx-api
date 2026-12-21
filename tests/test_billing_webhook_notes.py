"""Regression tests: the four notes of the PR #59 security review.

- Item 9 (N-1): an `up` href `urlparse` refuses (an unmatched `[`, or a
  character that NFKC-normalises to one of ``/#?@:[``) raised ``ValueError``
  out of `_up_link_id` and the verified event answered 500. It now counts as
  no `up` link, so the event is ignored with the usual one warning.
- Item 10 (N-2): an id with a NUL (SQLSTATE 22021) or a lone surrogate
  (DataError) raised out of `_sale` — a 500 from the database client. It is
  now no sale on record, and the event is ignored with one warning.
- Item 11 (N-3): an id from a verified body was logged whole (a 200,000-letter
  id gave a 200,076-character line). Log lines now carry at most the first 64
  characters of an id (`_log_id`).
- Item 12 (N-7): ``PAYPAL_WEBHOOK_POSTS_PER_MINUTE`` had no upper bound; past
  the signed 32-bit ceiling the rate-limit RPC fails on every post and the
  setting fails open. A value above 2147483647 is now refused at start-up.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.billing.router import _log_id, _sale, _up_link_id


def test_item9_an_href_urlparse_refuses_is_no_up_link():
    resource = {"links": [{"rel": "up", "href": "http://[v1.example"}]}
    assert _up_link_id(resource) is None  # on main this raised ValueError: Invalid IPv6 URL
    resource = {"links": [{"rel": "up", "href": "https://ex\uff03ample.com/x/SALE-1"}]}
    assert _up_link_id(resource) is None  # a fullwidth # (U+FF03), NFKC to "#"


def test_item9_a_well_formed_up_link_still_names_the_sale():
    resource = {"links": [{"rel": "up", "href": "https://www.sandbox.paypal.com/v1/payments/captures/SALE-ABC123"}]}
    assert _up_link_id(resource) == "SALE-ABC123"
    assert _up_link_id({"links": []}) is None
    assert _up_link_id({}) is None


async def test_item10_an_id_the_database_client_cannot_carry_is_no_sale(client, seed):
    assert await _sale("SALE\x00with-a-nul") is None
    assert await _sale("SALE-\ud800lone-surrogate") is None
    # A real id still finds its row.
    get_admin = None
    from core.supabase import get_admin_client

    admin = get_admin_client()
    admin.table("paypal_sales").insert({
        "id": "SALE-ITEM10-KNOWN",
        "subscription_id": "I-ITEM10-SUB",
        "amount_value": "9.00",
        "currency": "USD",
    }).execute()
    try:
        assert (await _sale("SALE-ITEM10-KNOWN"))["id"] == "SALE-ITEM10-KNOWN"
    finally:
        admin.table("paypal_sales").delete().eq("id", "SALE-ITEM10-KNOWN").execute()


def test_item11_a_log_line_carries_at_most_64_characters_of_an_id():
    assert _log_id("A" * 200_000) == "A" * 64
    assert len(_log_id("A" * 200_000)) == 64
    assert _log_id("SALE-1") == "SALE-1"
    assert _log_id(None) is None


def test_item12_the_ceiling_has_an_upper_bound():
    from core.config import Settings

    with pytest.raises(ValidationError):
        Settings(paypal_webhook_posts_per_minute=2147483648)
    with pytest.raises(ValidationError):
        Settings(paypal_webhook_posts_per_minute=3_000_000_000)
    assert Settings(paypal_webhook_posts_per_minute=2147483647).paypal_webhook_posts_per_minute == 2147483647
    with pytest.raises(ValidationError):
        Settings(paypal_webhook_posts_per_minute=0)
