"""Taking an upload without holding it in memory (NEX-64).

A file can be 500 MB and the API runs in 512 Mi, so no route may read one whole.
Two halves:

- Before the body is read: ``UploadRoute`` refuses a body that is too large for
  the route, or for what the uploader still has room for, and counts the bytes of
  a streamed body so that it stops at the same place.
- After it: a file stays in the temporary file the parser spooled it to, and
  ``stored_body`` hands that file, not its bytes, to the storage call.

FastAPI reads a body before it solves dependencies or runs the handler, which is
why the first half is a route class and not a check in either of those.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import BinaryIO

from fastapi import HTTPException, Request, Response, UploadFile
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartParser
from starlette.requests import ClientDisconnect

from app.dependencies import get_client_ip, get_optional_user
from app.internal.storage import StorageLimitExceeded, read_account_usage
from core.anon_quota import anon_quota_exceeded, anon_quota_left
from core.db import StorageBucket
from core.supabase import get_admin_client

logger = logging.getLogger(__name__)

# The most a request body may hold on a route that sets no limit of its own
# (NEX-109). The largest one those routes are meant to take is a comment: 5,000
# characters of 12 bytes each in escaped JSON.
DEFAULT_MAX_BODY_BYTES = 64 * 1024
_OWN_LIMIT = "dropitx.own_body_limit"
# What a multipart body holds beside its files: boundaries, part headers, fields.
MULTIPART_OVERHEAD_BYTES = 2 * 1024 * 1024
# A form that is not multipart carries no file.
MAX_URLENCODED_BYTES = 8 * 1024 * 1024
# A JSON document: the longest allowed content (10M characters), escaped.
MAX_DOCUMENT_BODY_BYTES = 64 * 1024 * 1024
# A text field is held in memory, so its size and their number are bounded. No
# field is near this, bar the content of a text upload.
MAX_FIELD_BYTES = 64 * 1024
MAX_FORM_FIELDS = 32
# The content of a text upload: the form parser's own default.
MAX_TEXT_FIELD_BYTES = 1024 * 1024
# A smaller declared body is not worth a quota lookup before it arrives: the
# handler checks the exact size anyway.
EARLY_QUOTA_CHECK_BYTES = 8 * 1024 * 1024
# Files up to this size stay in memory in the parser, and go to storage as bytes.
# One form may hold 40 of them.
_SMALL_FILE_BYTES = 64 * 1024
MultiPartParser.spool_max_size = _SMALL_FILE_BYTES
# Text extraction reads the first 100,000 characters, at most 4 bytes each.
_TEXT_HEAD_BYTES = 400_004
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_FORM_TYPES = frozenset({"multipart/form-data", "application/x-www-form-urlencoded"})


# ---------------------------------------------------------------------------
# Before the body is read
# ---------------------------------------------------------------------------

async def call_dependency(request: Request, dependency):
    """Call a dependency the way FastAPI would for this app, honouring
    `app.dependency_overrides` (the test and the embedding app's hook)."""
    target = request.app.dependency_overrides.get(dependency, dependency)
    # A parameter with a default (`lambda key=key: key`) is not asking for the request.
    wants_request = any(
        p.default is p.empty for p in inspect.signature(target).parameters.values()
    )
    result = target(request) if wants_request else target()
    return await result if inspect.isawaitable(result) else result


class CappedReceive:
    """An ASGI `receive` that aborts the request once more than `limit` body
    bytes have arrived: a chunked body has no Content-Length to refuse up front."""

    def __init__(self, receive, limit: int, refusal: Callable[[], HTTPException]):
        self._receive = receive
        self._limit = limit
        self._refusal = refusal
        self.seen = 0

    async def __call__(self):
        message = await self._receive()
        if message["type"] == "http.request":
            self.seen += len(message.get("body", b""))
            if self.seen > self._limit:
                raise self._refusal()
        return message


def own_body_limit(request: Request) -> None:
    """Say that the caller bounds this request's body itself, so that
    `DefaultBodyLimit` leaves it alone."""
    request.scope[_OWN_LIMIT] = True


def _over_default_limit() -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"Request body too large. Maximum size is {DEFAULT_MAX_BODY_BYTES // 1024} KB.",
    )


class DefaultBodyLimit:
    """Middleware: every request body is bounded while it is read, unless its
    route says it has a limit of its own (`own_body_limit`). A new route is
    therefore bounded without doing anything."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length", b"")
        capped = CappedReceive(receive, DEFAULT_MAX_BODY_BYTES, _over_default_limit)

        async def bounded():
            # Asked at read time: by then the route has been chosen.
            if scope.get(_OWN_LIMIT):
                return await receive()
            if declared.isdigit() and int(declared) > DEFAULT_MAX_BODY_BYTES:
                raise _over_default_limit()
            return await capped()

        await self.app(scope, bounded, send)


def file_too_large(limit: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"File too large. Maximum size is {limit // (1024 * 1024)} MB.",
    )


def body_too_large(limit: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=f"Request body too large. Maximum size is {limit // (1024 * 1024)} MB.",
    )


def _body_cut_off() -> HTTPException:
    """The answer the framework gives a body it could not finish reading."""
    return HTTPException(status_code=400, detail="There was an error parsing the body")


@dataclass(frozen=True)
class Room:
    """What is learned about one uploader before the body is read."""

    free_bytes: int | None = None  # None: no quota applies
    refusal: Callable[[], HTTPException] | None = None  # the answer past free_bytes
    max_file_bytes: int | None = None  # a tighter size limit than the route's


@dataclass(frozen=True)
class BodyRule:
    # The most file or document bytes one request may carry. Read per request.
    max_bytes: Callable[[], int]
    too_large: Callable[[int], HTTPException] = file_too_large
    # Files in one multipart form; 0 for a route whose body is not a form.
    max_files: int = 10
    room: Callable[[Request], Awaitable[Room | None]] | None = None
    # The endpoint also takes an unlabelled body as the file itself.
    raw_body: bool = False
    # The most one text field of the form may hold.
    max_field_bytes: int = MAX_FIELD_BYTES
    # Raises for a caller whose body is not to be read at all.
    before_read: Callable[[Request], Awaitable[None]] | None = None


def bounded_body(rule: BodyRule):
    """Mark an endpoint of an `UploadRoute` router with the rule for its body."""

    def mark(endpoint):
        endpoint.body_rule = rule
        return endpoint

    return mark


# A JSON route's content is validated only after its whole body is in memory.
DOCUMENT_BODY = BodyRule(
    max_bytes=lambda: MAX_DOCUMENT_BODY_BYTES, too_large=body_too_large, max_files=0
)


async def account_room(user_id: str) -> Room:
    """What is left of an account's storage."""
    usage = await read_account_usage(get_admin_client(), user_id)
    used, limit = usage["storage_used_bytes"], usage["storage_limit_bytes"]
    return Room(
        free_bytes=max(limit - used, 0),
        refusal=lambda: StorageLimitExceeded(used, limit),
    )


async def web_upload_room(request: Request) -> Room | None:
    """The room of a web upload: the account's, or the address's for today."""
    user = await call_dependency(request, get_optional_user)
    if user is not None:
        return await account_room(user.id)
    ip = get_client_ip(request)
    left = await asyncio.to_thread(anon_quota_left, ip)
    if left is None:
        return None
    return Room(free_bytes=left, refusal=lambda: anon_quota_exceeded(ip))


async def _bounded(request: Request, rule: BodyRule) -> Request:
    """`request` with its body bounded by `rule`; raises when it declares more."""
    declared_header = request.headers.get("content-length")
    if declared_header is not None and not re.fullmatch(r"[0-9]{1,18}", declared_header):
        raise HTTPException(status_code=400, detail="Content-Length must be a number")
    declared = None if declared_header is None else int(declared_header)

    scope = request.scope
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if rule.raw_body and content_type != "multipart/form-data":
        # curl --data-binary labels a piped file as a urlencoded form, which the
        # framework would parse into memory. It is the file: leave it unread.
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"content-type"]
        scope = {**scope, "headers": [*headers, (b"content-type", b"application/octet-stream")]}
        content_type = "application/octet-stream"

    def limit_for(file_bytes: int) -> tuple[int, Callable[[], HTTPException]]:
        overhead = MULTIPART_OVERHEAD_BYTES if rule.max_files else 0
        limit = file_bytes + overhead
        if content_type == "application/x-www-form-urlencoded" and rule.max_files:
            limit = min(limit, MAX_URLENCODED_BYTES)
        return limit, lambda: rule.too_large(file_bytes)

    def refuse_declared(limit: int, refusal: Callable[[], HTTPException]) -> None:
        if declared is not None and declared > limit:
            raise refusal()

    max_bytes = rule.max_bytes()
    limit, refusal = limit_for(max_bytes)
    refuse_declared(limit, refusal)
    if rule.before_read is not None:
        await rule.before_read(request)

    if rule.room is not None and (declared is None or declared > EARLY_QUOTA_CHECK_BYTES):
        room = await rule.room(request)
        if room is not None:
            if room.max_file_bytes is not None and room.max_file_bytes < max_bytes:
                limit, refusal = limit_for(room.max_file_bytes)
                refuse_declared(limit, refusal)
            if room.free_bytes is not None and room.free_bytes + MULTIPART_OVERHEAD_BYTES < limit:
                limit, refusal = room.free_bytes + MULTIPART_OVERHEAD_BYTES, room.refusal
                refuse_declared(limit, refusal)

    bounded = Request(scope, CappedReceive(request.receive, limit, refusal))
    if rule.max_files and content_type in _FORM_TYPES:
        # Parsed here to set the limits; FastAPI reads the same parsed form.
        try:
            await bounded.form(
                max_files=rule.max_files,
                max_fields=MAX_FORM_FIELDS,
                max_part_size=rule.max_field_bytes,
            )
        except ClientDisconnect as exc:
            raise _body_cut_off() from exc
    return bounded


class UploadRoute(APIRoute):
    """A route that bounds the body of its `bounded_body` endpoints before the
    framework reads it. Other endpoints of the router are untouched."""

    def get_route_handler(self):
        downstream = super().get_route_handler()
        rule: BodyRule | None = getattr(self.endpoint, "body_rule", None)
        if rule is None:
            return downstream

        async def handler(request: Request) -> Response:
            if request.method not in _BODY_METHODS:
                return await downstream(request)
            own_body_limit(request)
            bounded = await _bounded(request, rule)
            try:
                return await downstream(bounded)
            finally:
                spooled = getattr(bounded.state, "spooled_body", None)
                if spooled is not None:
                    await spooled.close()

        return handler


async def spool_body(request: Request) -> UploadFile:
    """A body that is the file itself, written to a temporary file as it
    arrives. `UploadRoute` closes it when the request ends."""
    upload = UploadFile(file=tempfile.SpooledTemporaryFile(max_size=_SMALL_FILE_BYTES), size=0)
    request.state.spooled_body = upload
    try:
        async for chunk in request.stream():
            await upload.write(chunk)
    except ClientDisconnect as exc:
        raise _body_cut_off() from exc
    return upload


# ---------------------------------------------------------------------------
# After it
# ---------------------------------------------------------------------------

class _FileReader(io.RawIOBase):
    """A reader over a file descriptor with a position of its own (pread), so
    two readers of one temporary file never move each other."""

    def __init__(self, fd: int):
        super().__init__()
        self._fd = fd
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        data = os.pread(self._fd, len(buffer), self._position)
        buffer[: len(data)] = data
        self._position += len(data)
        return len(data)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_CUR:
            offset += self._position
        elif whence == os.SEEK_END:
            offset += os.fstat(self._fd).st_size
        if offset < 0:
            raise ValueError("negative seek position")
        self._position = offset
        return offset

    def tell(self) -> int:
        return self._position

    def close(self) -> None:
        if not self.closed:
            try:
                os.close(self._fd)
            finally:
                super().close()


def stored_body(handle: BinaryIO, size: int) -> bytes | BinaryIO:
    """What to give a storage or thumbnail call for the file in `handle`.

    A small file is its bytes. A larger one is a second reader of the same
    temporary file: the call may outlive a cancelled request, whose cleanup
    closes `handle`, and the reader stays good until it is closed itself.
    """
    if size <= _SMALL_FILE_BYTES:
        handle.seek(0)
        return handle.read()
    fd = handle.fileno()  # moves a spooled file to disk, so flush after it
    handle.flush()
    return io.BufferedReader(_FileReader(os.dup(fd)))


def put_stored(
    bucket: StorageBucket, path: str, body: bytes | BinaryIO, file_options: dict
) -> dict:
    """`bucket.upload`, then close `body` if it is a reader. Blocking."""
    try:
        return bucket.upload(path, body, file_options=file_options)
    finally:
        if not isinstance(body, bytes):
            body.close()


def text_head(upload: UploadFile) -> str:
    """The start of a text upload, enough for search text extraction."""
    upload.file.seek(0)
    head = upload.file.read(_TEXT_HEAD_BYTES)
    upload.file.seek(0)
    return head.decode("utf-8", errors="replace")
