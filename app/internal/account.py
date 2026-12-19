"""Account plan, storage usage and billing (Stage 1 PR 3, Stage 3).

GET /api/account: the caller's plan, its storage limit and what the account
stores, plus the per-request size caps the API enforces today and the
account's PayPal subscription. A session or a personal API key with the
`read` scope; a team key is refused, as on /api/account/key. A plan changes
only through PayPal's webhooks: `apply_paypal_event`
(infra/init/11_paypal_billing.sql) is the one writer of `account_plans`.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.billing.router import account_billing
from app.internal.e2ee import AccountIdentity, identity_reader
from app.internal.images import _MAX_SIZE as IMAGE_BYTES_MAX
from app.internal.multi_upload import _MAX_SIZE_PER_FILE
from app.internal.publish import PUBLISH_BYTES_MAX
from app.internal.storage import read_account_usage
from app.internal.upload import (
    _MAX_SIZE_BINARY as UPLOAD_BINARY_BYTES_MAX,
    _MAX_SIZE_TEXT as UPLOAD_TEXT_BYTES_MAX,
)
from app.internal.e2ee import MAX_CONTAINER_BYTES
from core.supabase import get_admin_client

router = APIRouter()


@router.get("/account", tags=["Account"])
async def get_account(
    identity: AccountIdentity = Depends(identity_reader),
):
    """The account's plan, storage limit, usage, the per-request caps and its billing."""
    client = get_admin_client()
    usage = await read_account_usage(client, identity.user_id)
    billing = await account_billing(client, identity.user_id)
    # The numbers are the account's own billing surface: no cache may hold them.
    return JSONResponse(
        content={
            "plan": usage["plan"],
            "plan_name": usage["plan_name"],
            "storage_limit_bytes": usage["storage_limit_bytes"],
            "storage_used_bytes": usage["storage_used_bytes"],
            "billing": billing,
            "caps": {
                "publish_bytes_max": PUBLISH_BYTES_MAX,
                "upload_text_bytes_max": UPLOAD_TEXT_BYTES_MAX,
                "upload_binary_bytes_max": UPLOAD_BINARY_BYTES_MAX,
                "multi_file_member_bytes_max": _MAX_SIZE_PER_FILE,
                "encrypted_container_bytes_max": MAX_CONTAINER_BYTES,
                "image_bytes_max": IMAGE_BYTES_MAX,
            },
        },
        headers={"Cache-Control": "no-store"},
    )
