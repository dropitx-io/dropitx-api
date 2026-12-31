"""Bulk download endpoint — ZIP streaming for file groups."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import time
import zipfile
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.dependencies import User, get_client_ip, get_optional_user
from app.internal.stored_file import CHUNK, file_size, iter_file
from app.public._share_auth import can_view_share
from core.db import StorageBucket
from core.rate_limit import check_bulk_download_rate_limit, rate_limit_exceeded
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

router = APIRouter()


async def _fetch_group(slug: str) -> dict:
    """Fetch a share_group by slug. Raises 404 if not found."""
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("share_groups")
        .select("*")
        .eq("slug", slug)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Group not found")
    return rows[0]


async def _fetch_group_shares(group_slug: str, user: User | None) -> list[dict]:
    """Fetch the non-expired shares of a group that `user` may take.

    Private shares need their owner. For everyone but their owner, password-protected
    and encrypted shares are left out because this endpoint has no way to take a
    password, and so are shares that count or limit access (burn-after-reading,
    one-time, max downloads) or are already burned, because a ZIP would take them
    without counting.
    """
    client = get_admin_client()
    resp = await asyncio.to_thread(
        lambda: client.table("shares")
        .select("*")
        .eq("group_id", group_slug)
        .execute()
    )
    rows = resp.data or []
    now = datetime.now(timezone.utc)

    valid = []
    for row in rows:
        # Skip expired shares
        expires_at = row.get("expires_at")
        if expires_at:
            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if now > expires_at:
                continue
        if not can_view_share(row, user):
            continue
        is_owner = user is not None and user.id == row.get("user_id")
        if not is_owner and (
            row.get("password_hash")
            or row.get("encrypted")
            or row.get("burn_after_reading")
            or row.get("one_time_download")
            or row.get("burned")
            or row.get("max_downloads") is not None
        ):
            continue
        valid.append(row)
    return valid


class _MemberReadError(Exception):
    """A file of the group could not be read into the ZIP."""

    def __init__(self, filename: str, storage_path: str):
        self.filename = filename
        self.storage_path = storage_path
        super().__init__(filename)


def _build_zip(files: list[tuple[str, StorageBucket, str]]) -> tempfile.SpooledTemporaryFile:
    """A ZIP of (filename, bucket, storage path) entries in a temporary file.

    One chunk of one file is in memory at a time; the archive goes to disk. Blocking.
    """
    out = tempfile.SpooledTemporaryFile(max_size=CHUNK)
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for filename, store, storage_path in files:
                info = zipfile.ZipInfo(filename, date_time=time.localtime()[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                try:
                    with contextlib.closing(store.iter_chunks(storage_path, CHUNK)) as chunks, \
                            zf.open(info, "w") as member:
                        for chunk in chunks:
                            member.write(chunk)
                except Exception as exc:
                    raise _MemberReadError(filename, storage_path) from exc
    except BaseException:
        out.close()
        raise
    out.seek(0)
    return out


async def _group_archive(slug: str, user: User | None) -> tempfile.SpooledTemporaryFile:
    """The ZIP of the group's files as their rows name them now."""
    # Fetch shares in group
    shares = await _fetch_group_shares(slug, user)
    if not shares:
        raise HTTPException(status_code=404, detail="No files found in this group")

    client = get_admin_client()

    entries: list[tuple[str, StorageBucket, str]] = []
    for share in shares:
        storage_path = share["storage_path"]
        filename = share.get("filename") or storage_path.split("/")[-1]
        source = share.get("source", "")
        bucket = "html-files" if source in ("upload", "editor") else "shares"
        entries.append((filename, client.storage.from_(bucket), storage_path))

    return await asyncio.to_thread(_build_zip, entries)


@router.get("/download/group/{slug}", tags=["Download"], summary="Bulk download group as ZIP")
async def bulk_download_group(
    slug: str,
    request: Request,
    user: User | None = Depends(get_optional_user),
):
    """Download all files in a share group as a single ZIP archive.

    The ZIP is built in a temporary file, so neither the files nor the archive
    are held in memory.
    Rate-limited 10/min per IP (fail-open), checked before any storage fetch.
    """
    ip = get_client_ip(request)
    rate = check_bulk_download_rate_limit(ip)
    if not rate.success:
        raise rate_limit_exceeded(rate)

    # Verify group exists
    group = await _fetch_group(slug)

    # A member a rewrite moved under the archive is read again, once.
    try:
        archive = await _group_archive(slug, user)
    except _MemberReadError:
        try:
            archive = await _group_archive(slug, user)
        except _MemberReadError as exc:
            logger.error("Failed to download %s: %s", exc.storage_path, exc.__cause__)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to download file: {exc.filename}",
            ) from exc

    zip_filename = f"{slug}.zip"

    return StreamingResponse(
        iter_file(archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_filename}"',
            "Content-Length": str(file_size(archive)),
            # The bytes must arrive as stored: no CDN rewriting (e.g. injected scripts).
            "Cache-Control": "no-transform",
        },
    )
