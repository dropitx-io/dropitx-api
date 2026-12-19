"""Live-DB tests: column constraints in infra/init that code relies on."""

from __future__ import annotations

import secrets
import uuid

import asyncpg
import pytest

from core.supabase import get_admin_client
from tests.test_vaults_sync import run_sql


def _new_share(**fields) -> dict:
    return {"slug": f"sd-{uuid.uuid4().hex[:12]}", "filename": "a.md", **fields}


def test_share_is_not_private_unless_said_so():
    db = get_admin_client()
    row = db.table("shares").insert(_new_share()).execute().data[0]
    try:
        assert row["is_private"] is False
    finally:
        db.table("shares").delete().eq("id", row["id"]).execute()


def test_share_privacy_cannot_be_null():
    db = get_admin_client()
    slug_row = _new_share(is_private=None)

    with pytest.raises(asyncpg.NotNullViolationError):
        db.table("shares").insert(slug_row).execute()

    assert db.table("shares").select("id").eq("slug", slug_row["slug"]).execute().data == []


# ---------------------------------------------------------------------------
# E2EE (08_e2ee.sql): the ciphertext-only CHECK constraints (design §12 S3).
# An encrypted row carries the container reference only — every content or
# identity column is NULL and mime_type/filename are the generic values.
# ---------------------------------------------------------------------------

_DEK = "A" * 80  # canonical base64url of 60 bytes


def _enc_share(**overrides) -> dict:
    row = _new_share(
        filename=f"{overrides['slug']}.dxe" if "slug" in overrides else None,
        mime_type="application/octet-stream",
        # one key per write: shares/<slug>/<32-hex-token>.dxe
        storage_path=(
            f"shares/{overrides['slug']}/{secrets.token_hex(16)}.dxe"
            if "slug" in overrides else None
        ),
        encrypted=True,
        enc_version=1,
        dek_wrapped_owner=_DEK,
        file_size=64,
    )
    row["filename"] = f"{row['slug']}.dxe"
    row["storage_path"] = f"shares/{row['slug']}/{secrets.token_hex(16)}.dxe"
    row.update(overrides)
    return row


def test_encrypted_share_row_with_only_ciphertext_metadata_is_accepted():
    db = get_admin_client()
    row = _enc_share()

    created = db.table("shares").insert(row).execute().data[0]
    try:
        assert created["enc_version"] == 1
        assert created["content_text"] is None
    finally:
        db.table("shares").delete().eq("id", created["id"]).execute()


@pytest.mark.parametrize("column,value", [
    ("title", "Secret title"),
    ("content_text", "Secret body"),
    ("language", "markdown"),
    ("encryption_iv", "legacy-iv"),
    ("filename", "report.pdf"),
    ("mime_type", "text/html"),
    ("dek_wrapped_owner", None),
    ("tags", ["secret-tag", "leak"]),
])
def test_encrypted_share_row_cannot_carry_plain_metadata(column, value):
    db = get_admin_client()
    row = _enc_share(**{column: value})

    with pytest.raises(asyncpg.CheckViolationError):
        db.table("shares").insert(row).execute()

    assert db.table("shares").select("id").eq("slug", row["slug"]).execute().data == []


def test_encrypted_share_version_cannot_carry_extracted_text():
    db = get_admin_client()
    share = db.table("shares").insert(_enc_share()).execute().data[0]
    try:
        version = {
            "share_slug": share["slug"],
            "content_text": "leaked text",
            "storage_path": f"versions/{share['slug']}/1.dxe",
            "version_num": 1,
            "enc_version": 1,
            "dek_wrapped_owner": _DEK,
            "file_size": 64,
        }
        with pytest.raises(asyncpg.CheckViolationError):
            db.table("share_versions").insert(version).execute()
        assert db.table("share_versions").select("id").eq("share_slug", share["slug"]).execute().data == []
    finally:
        db.table("shares").delete().eq("id", share["id"]).execute()


def test_encrypted_share_version_without_storage_or_dek_is_refused():
    db = get_admin_client()
    share = db.table("shares").insert(_enc_share()).execute().data[0]
    try:
        base = {"share_slug": share["slug"], "version_num": 1}
        for missing in ({"enc_version": 1, "file_size": 64},
                        {"enc_version": 1, "dek_wrapped_owner": _DEK}):
            with pytest.raises(asyncpg.CheckViolationError):
                db.table("share_versions").insert({**base, **missing}).execute()
    finally:
        db.table("shares").delete().eq("id", share["id"]).execute()


def test_plain_share_rows_are_not_rejected_by_the_encrypted_constraints():
    """The guards fire only when enc_version IS NOT NULL: plain rows and legacy
    server-side-password rows (encrypted=true, enc_version NULL) are untouched."""
    db = get_admin_client()
    plain = db.table("shares").insert(_new_share(title="t", content_text="body")).execute().data[0]
    legacy = db.table("shares").insert(
        _new_share(encrypted=True, encryption_iv="iv", encryption_salt="salt")
    ).execute().data[0]
    try:
        assert plain["enc_version"] is None and legacy["enc_version"] is None
    finally:
        db.table("shares").delete().eq("id", plain["id"]).execute()
        db.table("shares").delete().eq("id", legacy["id"]).execute()


# ---------------------------------------------------------------------------
# PayPal billing (11_paypal_billing.sql): the columns and the index the
# checkout relies on. period and status take PayPal's values only, and an
# account holds at most one live subscription.
# ---------------------------------------------------------------------------

def _billing_account() -> tuple:
    """(db, uid) for a fresh user the caller removes."""
    db = get_admin_client()
    uid = f"bill-{uuid.uuid4().hex[:12]}"
    db.table("auth.users").insert({"id": uid}).execute()
    return db, uid


def _subscription_row(uid: str, status: str) -> dict:
    return {
        "id": f"I-{uuid.uuid4().hex[:12].upper()}",
        "user_id": uid,
        "period": "monthly",
        "paypal_plan_id": "P-TESTPLAN",
        "status": status,
    }


@pytest.mark.parametrize("column,value", [("period", "weekly"), ("status", "PAUSED")])
def test_subscription_row_refuses_a_period_or_status_paypal_does_not_have(column, value):
    db, uid = _billing_account()
    try:
        row = {**_subscription_row(uid, "APPROVAL_PENDING"), column: value}
        with pytest.raises(asyncpg.CheckViolationError):
            db.table("paypal_subscriptions").insert(row).execute()

        assert db.table("paypal_subscriptions").select("id").eq("user_id", uid).execute().data == []
    finally:
        db.table("auth.users").delete().eq("id", uid).execute()


@pytest.mark.parametrize("second", ["APPROVAL_PENDING", "APPROVED", "ACTIVE"])
def test_an_account_cannot_hold_two_live_subscriptions(second):
    db, uid = _billing_account()
    try:
        db.table("paypal_subscriptions").insert(_subscription_row(uid, "ACTIVE")).execute()
        with pytest.raises(asyncpg.UniqueViolationError):
            db.table("paypal_subscriptions").insert(_subscription_row(uid, second)).execute()

        # An ended subscription is fine next to a live one.
        db.table("paypal_subscriptions").insert(_subscription_row(uid, "CANCELLED")).execute()
        rows = db.table("paypal_subscriptions").select("status").eq("user_id", uid).execute().data
        assert sorted(r["status"] for r in rows) == ["ACTIVE", "CANCELLED"]
    finally:
        db.table("auth.users").delete().eq("id", uid).execute()


def test_public_cannot_execute_apply_paypal_event():
    """Security review L-6. The function had the default ACL, which lets PUBLIC
    execute it. Only its owner, and a role the owner grants it to, may now."""
    function = "'apply_paypal_event(text,text,text,text,timestamptz)'"

    assert run_sql(f"SELECT has_function_privilege('public', {function}, 'EXECUTE') AS may")[0]["may"] is False
    # The owner still may: the API connects as the owner.
    assert run_sql(f"SELECT has_function_privilege(current_user, {function}, 'EXECUTE') AS may")[0]["may"] is True
