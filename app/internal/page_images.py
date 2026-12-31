"""Retire an editor page's uploaded images when its plain row becomes encrypted.

When a plain share is turned into an encrypted one (the plain → encrypted
transition of ``PUT /api/encrypted/{slug}``, or a restore of an encrypted
version onto a plain row), the page's HTML goes away with the plain object.
The editor-embedded images it referenced — objects under
``public/uploads/<user id>/<name>`` in the ``html-files`` bucket, each with a
row in ``image_uploads (user_id, storage_path, file_size)`` — would stay
behind forever: no code removed them before this module. The functions here
collect the images a page references and retire the ones nothing else still
uses, after the plain page can no longer be read, so a byte is never stored
uncounted: the object is removed first, its ``image_uploads`` row second.

The storage-capacity check of the writers is untouched: the images are
removed after the check, which is the safe side.

Accepted for Stage 1: a version snapshot of another page may still show a
removed image as broken after that page is restored.

Log rule: no function here logs page content or image bytes — only slugs,
keys, sizes and counts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_IMAGE_KEY_RE = re.compile(
    r"public/uploads/(?P<uid>[A-Za-z0-9._-]+)/(?P<name>[A-Za-z0-9._-]+)"
)
# The same pattern over bytes: the stored object is scanned as raw byte
# windows, not as one decoded string, so its size never lands in memory.
# The pattern is pure ASCII and decode(errors="replace") keeps every ASCII
# run intact, so the byte scan finds exactly the keys the old whole-read
# text scan found.
_IMAGE_KEY_RE_B = re.compile(_IMAGE_KEY_RE.pattern.encode("ascii"))

# Live plain shares are read in pages of this size until one comes back short.
_OTHER_SHARE_PAGE = 100

# Another share's stored object is read only within these bounds per request:
# at most this many objects, and at most this many bytes per object. A larger
# object counts as referencing every key still undecided, and past the object
# budget every undecided key is kept — when in doubt, keep.
_MAX_OTHER_OBJECTS = 50
_MAX_OTHER_OBJECT_BYTES = 4 * 1024 * 1024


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


# The stored object is streamed in windows: _SCAN_CHUNK bytes at a time, with
# the last _SCAN_CARRY bytes of one chunk kept in front of the next, so one
# regex scan never sees more than _SCAN_CHUNK + _SCAN_CARRY bytes whatever
# the object's size. The carry lets a key that straddles a chunk boundary be
# found whole in the next window: every key of up to _MAX_KEY_BYTES bytes is
# found wherever the boundary falls, and a longer run is never a candidate.
# Real keys are about 80 bytes ("public/uploads/" + user id + "/" + 22
# url-safe characters + extension, built at app/internal/images.py
# upload_image; 171 for a 128-character user id). One object may name at
# most _MAX_CANDIDATES distinct keys of its owner: the windows, the key
# length and this cap together bound the scan's memory whatever the object
# holds.
_SCAN_CHUNK = 1024 * 1024
_SCAN_CARRY = 512
_MAX_CANDIDATES = 10000
_MAX_KEY_BYTES = _SCAN_CARRY


class _TooManyCandidateKeys(Exception):
    """One object named more than _MAX_CANDIDATES distinct keys of its
    owner; the scan stopped at the cap and pulled nothing more."""


# The key charset of the pattern above, as bytes: the scan decides with it
# whether a match that ends at a window's end goes on in the next chunk.
_KEY_CHARSET = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
)


def _keys_from_chunks(chunks: Iterable[bytes], owner_id: str | None) -> list[str]:
    """The ordered, de-duplicated keys of `owner_id` in an object handed over
    as byte chunks — the streaming form of page_image_keys, bounded three
    ways: one regex scan never sees more than _SCAN_CHUNK + _SCAN_CARRY
    bytes whatever the object's size, no candidate is longer than
    _MAX_KEY_BYTES bytes, and an object naming more than _MAX_CANDIDATES
    distinct keys of the owner stops the scan at once with
    _TooManyCandidateKeys — nothing more is pulled from the stream.

    A match that ends exactly at a non-final window's end is not taken
    there, because the key may go on in the next chunk. If the object's
    next byte continues the run, the next window finds the whole key
    through the carry (a whole run longer than _MAX_KEY_BYTES gives no
    candidate); if it does not, the held match was a complete key and is
    recorded. Only a match ending at the end of the object is complete
    right away.
    """
    # utf-8, not ascii: a non-ASCII id can never equal the pattern's ASCII-only uid group, so it finds nothing, as before — ascii would raise
    owner = owner_id.encode("utf-8") if owner_id is not None else None
    found: dict[str, None] = {}

    def _add(raw: bytes) -> None:
        key = raw.decode("ascii")
        if key not in found:
            if len(found) >= _MAX_CANDIDATES:
                raise _TooManyCandidateKeys(
                    f"more than {_MAX_CANDIDATES} distinct keys of one owner"
                )
            found[key] = None

    pending: bytes | None = None  # a match that ended at a non-final window end
    carry = b""
    for chunk in chunks:
        chunk = bytes(chunk)
        if not chunk:
            continue
        if pending is not None:
            if chunk[0] in _KEY_CHARSET:
                # the key goes on into this chunk: the window below finds
                # the whole key through the carry; a run longer than
                # _MAX_KEY_BYTES gives nothing
                pending = None
            else:
                # nothing follows: the held match was a complete key
                _add(pending)
                pending = None
        window = carry + chunk
        for match in _IMAGE_KEY_RE_B.finditer(window):
            if match.end() - match.start() > _MAX_KEY_BYTES:
                continue  # longer than any real key: never a candidate
            if match.group("uid") != owner:
                continue
            if match.end() == len(window):
                # ends at the window's end: hold it until the next byte is
                # seen (or the object ends — then it is complete)
                pending = match.group(0)
            else:
                _add(match.group(0))
        carry = chunk[-_SCAN_CARRY:]
    if pending is not None:
        # the object ended right after the held match: a complete key
        _add(pending)
    return list(found)


def _stream_object_keys(
    client, bucket: str, path: str, owner_id: str | None
) -> list[str]:
    """The keys of one stored object, read in bounded windows — never the
    whole object in memory. Raises what the storage read raises. Also
    raises _TooManyCandidateKeys when the object names more than
    _MAX_CANDIDATES distinct keys of the owner."""
    gen = client.storage.from_(bucket).iter_chunks(path, _SCAN_CHUNK)
    with contextlib.closing(gen):
        return _keys_from_chunks(gen, owner_id)


def _bounded_object_keys(
    client, bucket: str, path: str, owner_id: str | None
) -> tuple[bool, list[str]]:
    """(oversized, keys) for a capped object read: at most
    _MAX_OTHER_OBJECT_BYTES plus one chunk ever leaves the stream — the
    chunk that passes the cap is the last one pulled. An object past the
    cap reports oversized with no keys (the caller keeps every undecided
    key, as before); one of the cap or below is scanned in bounded windows.
    Raises what the storage read raises, including a mid-stream failure.
    Also raises _TooManyCandidateKeys when the object names more than
    _MAX_CANDIDATES distinct keys of the owner — such an object is not
    oversized."""
    gen = client.storage.from_(bucket).iter_chunks(path, _SCAN_CHUNK)
    with contextlib.closing(gen):
        total = 0
        kept: list[bytes] = []
        for chunk in gen:
            chunk = bytes(chunk)
            total += len(chunk)
            if total > _MAX_OTHER_OBJECT_BYTES:
                return True, []
            kept.append(chunk)
        return False, _keys_from_chunks(kept, owner_id)


def _is_missing_object(exc: BaseException) -> bool:
    """True when a storage read failed because the key is not stored."""
    try:
        from botocore.exceptions import ClientError
    except ImportError:  # pragma: no cover - botocore ships with the app
        return False
    if not isinstance(exc, ClientError):
        return False
    code = (exc.response.get("Error") or {}).get("Code", "")
    return code in ("NoSuchKey", "404")


def _bucket_for_path(row: dict, path: str) -> str:
    """The bucket a plain content key lives in: version snapshots always land
    in html-files; the page's own object in the bucket its readers used."""
    from app.v1.document_helpers import bucket_for

    if path.startswith("versions/"):
        return "html-files"
    return bucket_for(row)


async def collect_page_images(
    client,
    row: dict,
    *,
    strict: bool = False,
    extra_paths: tuple[str, ...] | list[str] = (),
) -> list[str]:
    """The recorded images of `row`'s owner that the page references.

    The candidates come from the row's three text columns, from the object at
    ``row["storage_path"]`` in the row's own bucket, and from the object at
    each key of `extra_paths` (a plain publish racing a transition re-creates
    that object with new references); only candidates with a recorded
    ``image_uploads`` row of this owner come back, so only a recorded image is
    ever retired. An encrypted row (``enc_version`` set) reads no object: its
    content columns are NULL by the schema, and its object is an opaque
    container — deleting or burning it must not download and decode the whole
    container for nothing.

    Objects are read in bounded windows — _SCAN_CHUNK bytes at a time plus a
    _SCAN_CARRY-byte carry across each boundary — one object at a time, in
    whatever number the caller hands over; no read ever holds the whole
    object in memory, no candidate is longer than _MAX_KEY_BYTES bytes, and
    an object naming more than _MAX_CANDIDATES distinct keys of the owner
    adds no candidate: one warning with the slug and the cap (never page
    content or keys), and the collect goes on — strict or not, this is not
    a read failure. A missing object is a warning (one line naming the
    slug and
    the keys, without a traceback) and the collect goes on with the column
    matches (an interrupted earlier transition leaves a plain row whose object
    is gone, and its retry must complete). Any other read failure raises with
    `strict` on — the caller fails the request before anything is removed —
    and is a warning without it. A failed accounting query yields nothing: an
    unretired, still-counted image is the safe side.

    One info line per collect: the slug, how many candidates came from the
    columns, from the objects, and how many recorded rows matched.
    """
    owner_id = row.get("user_id")
    slug = row.get("slug")
    column_candidates: list[str] = []
    for column in ("content", "content_html", "content_text"):
        column_candidates.extend(page_image_keys(row.get(column), owner_id))
    object_candidates: list[str] = []
    paths: list[str] = []
    if row.get("enc_version") is None:
        # An encrypted row's object is its DXE1 container: reading it can
        # only cost the download of ciphertext no image key ever names.
        if row.get("storage_path"):
            paths.append(row["storage_path"])
        paths.extend(extra_paths)
    paths = list(dict.fromkeys(paths))
    missing_paths: list[str] = []
    for path in paths:
        bucket = _bucket_for_path(row, path)
        try:
            object_candidates.extend(
                await asyncio.to_thread(
                    _stream_object_keys, client, bucket, path, owner_id
                )
            )
        except _TooManyCandidateKeys:
            logger.warning(
                "page images: the object of slug=%s names more than %d "
                "distinct keys; it adds no candidate",
                slug, _MAX_CANDIDATES,
            )
            continue
        except Exception as exc:
            if _is_missing_object(exc):
                missing_paths.append(path)
                continue
            if strict:
                logger.warning(
                    "page images: could not read the object %s of slug=%s "
                    "with strict on; failing the write before anything is "
                    "removed",
                    path, slug,
                )
                raise
            logger.warning(
                "page images: could not read the object of slug=%s; "
                "only the column references are candidates",
                slug,
                exc_info=True,
            )
    if missing_paths:
        logger.warning(
            "page images: %d of the %d objects of slug=%s are missing (%s); "
            "the column references are the candidates",
            len(missing_paths), len(paths), slug, ", ".join(missing_paths),
        )
    candidates = list(dict.fromkeys(column_candidates + object_candidates))
    recorded: set[str] = set()
    if candidates:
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
            recorded = set()
        else:
            recorded = {r["storage_path"] for r in resp.data or []}
    matched = [key for key in candidates if key in recorded]
    logger.info(
        "page images collect slug=%s columns=%d object=%d recorded=%d",
        slug, len(column_candidates), len(object_candidates), len(matched),
    )
    return matched


async def _keys_other_plain_shares_use(client, row: dict, keys: list[str]) -> set[str]:
    """The keys of `keys` that another live plain share of the row's owner
    still references.

    Live plain shares: ``user_id`` = the owner, ``id`` ≠ this row,
    ``enc_version`` NULL, not burned, not a consumed one-time download. Every
    live plain share is read, in pages of 100 ordered by ``updated_at``
    descending then ``id``; the cursor is the last row of the page, so a
    share can be re-read but never skipped. When a full page brings no share
    that was not read already (more live plain shares share one
    ``updated_at`` than a page holds), the scan stops and keeps every
    undecided key — it never cuts past the shared timestamp.

    Bounded per request: a share's text columns are checked first, and its
    stored object is read only while at least one key is still undecided.
    Objects are streamed in bounded windows, one at a time, at most 50 per
    request, with at most 4 MiB plus one chunk read of each; an object
    larger than 4 MiB counts as referencing every undecided key, an object
    naming more than _MAX_CANDIDATES candidate keys keeps every undecided
    key like it, and past the object budget every undecided key is kept.
    Every such keep logs one line with its reason. A share not readable
    counts as referencing too: every undecided key is kept (when in doubt,
    keep).
    """
    owner_id = row["user_id"]
    undecided: set[str] = set(keys)
    referenced: set[str] = set()
    read_shares: set[str] = set()
    objects_read = 0
    keep_all = False  # every undecided key is kept from here on

    def keep_everything(reason: str) -> None:
        nonlocal keep_all
        keep_all = True
        referenced.update(undecided)
        undecided.clear()
        logger.info("page image retire slug=%s: %s", row.get("slug"), reason)

    cursor_updated: str | None = None
    while not keep_all:
        try:
            query = (
                client.table("shares")
                .select(
                    "id, slug, updated_at, mime_type, content, content_html, "
                    "content_text, storage_path, source, one_time_download, "
                    "download_count"
                )
                .eq("user_id", owner_id)
                .neq("id", row["id"])
                .is_("enc_version", "null")
                .eq("burned", False)
                .order("updated_at", desc=True)
                .order("id", desc=True)
                .limit(_OTHER_SHARE_PAGE)
            )
            if cursor_updated is not None:
                # From the last row of the previous page on: rows of the same
                # timestamp come again and are skipped by id, so nothing is
                # ever skipped. A full page with no new share means more live
                # plain shares share one timestamp than a page holds — the
                # scan keeps every undecided key instead of cutting past the
                # shared timestamp (which would skip those shares).
                query = query.lte("updated_at", cursor_updated)
            resp = await asyncio.to_thread(query.execute)
        except Exception:
            logger.warning(
                "page image retire: the other-shares query failed for slug=%s; "
                "every key is kept",
                row.get("slug"),
                exc_info=True,
            )
            return set(keys)

        rows = resp.data or []
        saw_new = False
        for other in rows:
            if other.get("id") in read_shares:
                continue  # re-read at a page boundary: nothing new to learn
            saw_new = True
            read_shares.add(other.get("id"))
            if other.get("one_time_download") and (other.get("download_count") or 0) >= 1:
                continue  # consumed: its content was retired with the share
            for column in ("content", "content_html", "content_text"):
                for key in page_image_keys(other.get(column), owner_id):
                    if key in undecided:
                        referenced.add(key)
                        undecided.discard(key)
            if not undecided:
                break
            if keep_all:
                break
            mime_type = other.get("mime_type") or ""
            if not mime_type.startswith("text/"):
                continue
            path = other.get("storage_path")
            if not path:
                continue
            if objects_read >= _MAX_OTHER_OBJECTS:
                keep_everything(
                    f"more than {_MAX_OTHER_OBJECTS} objects to read; "
                    "the remaining keys are kept"
                )
                break
            bucket = _bucket_for_path(other, path)
            try:
                oversized, found_keys = await asyncio.to_thread(
                    _bounded_object_keys, client, bucket, path, owner_id
                )
            except _TooManyCandidateKeys:
                keep_everything(
                    f"another share's object names more than "
                    f"{_MAX_CANDIDATES} candidate keys; every undecided "
                    "key is kept"
                )
                break
            except Exception:
                logger.warning(
                    "page image retire: could not read the object of another "
                    "share of slug=%s; every key is kept",
                    row.get("slug"),
                    exc_info=True,
                )
                keep_everything("another share's object could not be read")
                break
            objects_read += 1
            if oversized:
                keep_everything(
                    f"another share's object is larger than "
                    f"{_MAX_OTHER_OBJECT_BYTES} bytes; every undecided key "
                    "is kept"
                )
                break
            for key in found_keys:
                if key in undecided:
                    referenced.add(key)
                    undecided.discard(key)
            if not undecided:
                break

        if keep_all or not undecided or len(rows) < _OTHER_SHARE_PAGE:
            break
        if not saw_new:
            # A full page of already-read shares: more live plain shares share
            # one updated_at than a page holds. Cutting past the timestamp
            # would skip them, so every undecided key is kept instead.
            keep_everything(
                f"more than {_OTHER_SHARE_PAGE} live plain shares share one "
                "updated_at; every undecided key is kept"
            )
            break
        cursor_updated = rows[-1].get("updated_at")
        if cursor_updated is None:
            break

    return referenced


async def retire_page_images(client, row: dict, keys: list[str]) -> bool:
    """Remove the page's retired images, best effort, after the row update won.

    A key another live plain share of the same owner still references is kept.
    A key to retire: the object comes out of ``html-files`` first, its
    ``image_uploads`` row second — so a byte still stored is still counted. A
    failure on one key is a warning; the next key goes on. One info line at
    the end: slug, removed count, kept count. No page content and no image
    bytes are logged.
    
    False when a key that had to go is still stored or counted.
    """
    slug = row.get("slug")
    owner_id = row.get("user_id")
    if not keys:
        logger.info("page image retire slug=%s removed=0 kept=0", slug)
        return True
    try:
        still_used = await _keys_other_plain_shares_use(client, row, keys)
    except Exception:  # unreachable: the helper keeps its own try
        still_used = set(keys)
    removed = 0
    kept = 0
    failed = 0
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
            failed += 1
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
            failed += 1
            continue
        removed += 1
    logger.info(
        "page image retire slug=%s removed=%d kept=%d", slug, removed, kept
    )
    return not failed
