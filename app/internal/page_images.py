"""Retire an editor page's uploaded images when its plain row becomes encrypted.

When a plain share is turned into an encrypted one (the plain → encrypted
transition of ``PUT /api/encrypted/{slug}``, or a restore of an encrypted
version onto a plain row), the page's HTML goes away with the plain object.
The editor-embedded images it referenced — objects under
``public/uploads/<user id>/<name>`` in the ``html-files`` bucket, each with a
row in ``image_uploads (user_id, storage_path, file_size)`` — would stay
behind forever: no code removed them before this module. The functions here
collect the images a page references and retire the ones nothing else still
uses, after the row update has been won, so a byte is never stored uncounted:
the object is removed first, its ``image_uploads`` row second.

The storage-capacity check of the writers is untouched: the images are
removed after the check, which is the safe side.

Accepted for Stage 1: a version snapshot of another page may still show a
removed image as broken after that page is restored.

Log rule: no function here logs page content or image bytes — only slugs,
keys, sizes and counts.
"""

from __future__ import annotations

import asyncio
import logging
import re

logger = logging.getLogger(__name__)

_IMAGE_KEY_RE = re.compile(
    r"public/uploads/(?P<uid>[A-Za-z0-9._-]+)/(?P<name>[A-Za-z0-9._-]+)"
)

_OTHER_SHARE_LIMIT = 100


def page_image_keys(text: str | None, owner_id: str | None) -> list[str]:
    """Every ``public/uploads/<user id>/<name>`` key in `text` whose user id is
    `owner_id`.

    The reference may be an absolute URL, a root-relative path or the bare
    key, inside a ``src``, a ``srcset`` candidate or plain text — the key
    shape is matched wherever it appears; quotes, whitespace, commas and
    markup end it. A key of another owner is never a candidate: another
    owner's object is not this page's to retire.
    """
    if not text:
        return []
    keys: list[str] = []
    for match in _IMAGE_KEY_RE.finditer(text):
        if match.group("uid") == owner_id:
            keys.append(match.group(0))
    return list(dict.fromkeys(keys))


async def collect_page_images(client, row: dict) -> list[str]:
    """The recorded images of `row`'s owner that the page references.

    The candidates come from the row's three text columns and from the object
    at ``row["storage_path"]`` in the row's own bucket; only candidates with a
    recorded ``image_uploads`` row of this owner come back, so only a recorded
    image is ever retired. Never raises: a failed or missing object is a
    warning and yields the column matches only (an interrupted earlier
    transition leaves a plain row whose object is gone, and its retry must
    complete), and a failed accounting query yields nothing — an unretired,
    still-counted image is the safe side.
    """
    owner_id = row.get("user_id")
    slug = row.get("slug")
    candidates: list[str] = []
    for column in ("content", "content_html", "content_text"):
        candidates.extend(page_image_keys(row.get(column), owner_id))
    path = row.get("storage_path")
    if path:
        from app.v1.document_helpers import bucket_for

        try:
            raw = await asyncio.to_thread(
                lambda: client.storage.from_(bucket_for(row)).download(path)
            )
            text = raw.decode("utf-8", errors="replace")
            candidates.extend(page_image_keys(text, owner_id))
        except Exception:
            logger.warning(
                "page images: could not read the object of slug=%s; "
                "only the column references are candidates",
                slug,
                exc_info=True,
            )
    candidates = list(dict.fromkeys(candidates))
    if not candidates:
        return []
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("image_uploads")
            .select("storage_path")
            .eq("user_id", owner_id)
            .in_("storage_path", candidates)
            .execute()
        )
    except Exception:
        logger.warning(
            "page images: the image_uploads lookup failed for slug=%s; "
            "nothing is retired",
            slug,
            exc_info=True,
        )
        return []
    recorded = {r["storage_path"] for r in resp.data or []}
    return [key for key in candidates if key in recorded]


async def _keys_other_plain_shares_use(client, row: dict, keys: list[str]) -> set[str]:
    """The keys of `keys` that another live plain share of the row's owner
    still references.

    Live plain shares: ``user_id`` = the owner, ``id`` ≠ this row,
    ``enc_version`` NULL, not burned, not a consumed one-time download. At
    most the 100 most recently updated are read, on their text columns and —
    for rows whose ``mime_type`` starts with ``text/`` — on their stored
    object. A share not read, or not readable, counts as referencing: every
    key is kept (when in doubt, keep).
    """
    owner_id = row["user_id"]
    try:
        resp = await asyncio.to_thread(
            lambda: client.table("shares")
            .select(
                "id, slug, mime_type, content, content_html, content_text, "
                "storage_path, source, one_time_download, download_count"
            )
            .eq("user_id", owner_id)
            .neq("id", row["id"])
            .is_("enc_version", "null")
            .eq("burned", False)
            .order("updated_at", desc=True)
            .limit(_OTHER_SHARE_LIMIT + 1)
            .execute()
        )
    except Exception:
        logger.warning(
            "page image retire: the other-shares query failed for slug=%s; "
            "every key is kept",
            row.get("slug"),
            exc_info=True,
        )
        return set(keys)
    rows = resp.data or []
    if len(rows) > _OTHER_SHARE_LIMIT:
        logger.info(
            "page image retire slug=%s: more than %d live plain shares, "
            "every key is kept",
            row.get("slug"), _OTHER_SHARE_LIMIT,
        )
        return set(keys)

    referenced: set[str] = set()
    for other in rows:
        if other.get("one_time_download") and (other.get("download_count") or 0) >= 1:
            continue  # consumed: its content was retired with the share
        for column in ("content", "content_html", "content_text"):
            referenced.update(page_image_keys(other.get(column), owner_id))
        mime_type = other.get("mime_type") or ""
        if not mime_type.startswith("text/"):
            continue
        path = other.get("storage_path")
        if not path:
            continue
        from app.v1.document_helpers import bucket_for

        try:
            raw = await asyncio.to_thread(
                lambda: client.storage.from_(bucket_for(other)).download(path)
            )
            referenced.update(page_image_keys(raw.decode("utf-8", errors="replace"), owner_id))
        except Exception:
            logger.warning(
                "page image retire: could not read the object of another "
                "share of slug=%s; every key is kept",
                row.get("slug"),
                exc_info=True,
            )
            return set(keys)
    return referenced


async def retire_page_images(client, row: dict, keys: list[str]) -> None:
    """Remove the page's retired images, best effort, after the row update won.

    A key another live plain share of the same owner still references is kept.
    A key to retire: the object comes out of ``html-files`` first, its
    ``image_uploads`` row second — so a byte still stored is still counted. A
    failure on one key is a warning; the next key goes on. One info line at
    the end: slug, removed count, kept count. No page content and no image
    bytes are logged.
    """
    slug = row.get("slug")
    owner_id = row.get("user_id")
    if not keys:
        logger.info("page image retire slug=%s removed=0 kept=0", slug)
        return
    try:
        still_used = await _keys_other_plain_shares_use(client, row, keys)
    except Exception:  # unreachable: the helper keeps its own try
        still_used = set(keys)
    removed = 0
    kept = 0
    for key in keys:
        if key in still_used:
            kept += 1
            continue
        try:
            await asyncio.to_thread(
                lambda k=key: client.storage.from_("html-files").remove([k])
            )
        except Exception:
            logger.warning(
                "page image retire: failed to remove the object %s of slug=%s",
                key, slug, exc_info=True,
            )
            kept += 1
            continue
        try:
            await asyncio.to_thread(
                lambda k=key: client.table("image_uploads")
                .delete()
                .eq("user_id", owner_id)
                .eq("storage_path", k)
                .execute()
            )
        except Exception:
            logger.warning(
                "page image retire: failed to remove the row of %s of slug=%s",
                key, slug, exc_info=True,
            )
            kept += 1
            continue
        removed += 1
    logger.info(
        "page image retire slug=%s removed=%d kept=%d", slug, removed, kept
    )
