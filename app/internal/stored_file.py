"""Serving a stored file without holding it in memory (NEX-63).

A stored file can be 500 MB and the API runs in 512 Mi, so no route that serves
one may read it whole or build a whole base64 copy of it. Two ways here:

- A response paced by its client (download, inline view) reads the object with
  short ranged GETs: see ``StorageBucket.iter_range``.
- A response that has to see the whole object before it can answer, that
  outlives the object (burn-after-reading, one-time) or that uses up a download
  allowance spools it to a temporary file first and answers from that file.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import itertools
import json
import tempfile
import uuid
from collections.abc import Iterator

from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from core.db import StorageBucket

# A client that stops reading (a paused video) keeps about two chunks in memory,
# the one being sent and the next one, so this times the number of such clients
# has to fit in 512 Mi.
CHUNK = 256 * 1024
# JSON escaping grows a text chunk up to sixfold, so text is read in smaller pieces.
_TEXT_CHUNK = 64 * 1024
# A multiple of 3, so every chunk but the last encodes without padding.
_BASE64_CHUNK = 3 * 64 * 1024


def spool(store: StorageBucket, path: str) -> tempfile.SpooledTemporaryFile:
    """The object in a temporary file (on disk past one chunk), at position 0.

    Blocking: call it in a thread.
    """
    handle = tempfile.SpooledTemporaryFile(max_size=CHUNK)
    try:
        with contextlib.closing(store.iter_chunks(path, CHUNK)) as chunks:
            for chunk in chunks:
                handle.write(chunk)
    except BaseException:
        handle.close()
        raise
    handle.seek(0)
    return handle


def primed(pieces: Iterator[bytes]) -> Iterator[bytes]:
    """`pieces` with the first one already read, so that storage which fails to
    give it raises here, before anything is counted or answered.

    Blocking: call it in a thread.
    """
    first = next(pieces, None)
    return pieces if first is None else itertools.chain((first,), pieces)


def file_size(handle: tempfile.SpooledTemporaryFile) -> int:
    """The size of a spooled file; leaves it at position 0."""
    size = handle.seek(0, 2)
    handle.seek(0)
    return size


def iter_file(handle: tempfile.SpooledTemporaryFile) -> Iterator[bytes]:
    """The rest of `handle` in chunks; closes it at the end."""
    try:
        while data := handle.read(CHUNK):
            yield data
    finally:
        handle.close()


def _content_pieces(handle: tempfile.SpooledTemporaryFile, encoding: str) -> Iterator[bytes]:
    """The inside of the JSON string that holds the file, piece by piece.

    With ``utf8`` it raises UnicodeDecodeError where the file is not UTF-8.
    """
    handle.seek(0)
    if encoding == "base64":
        while data := handle.read(_BASE64_CHUNK):
            yield base64.b64encode(data)
        return
    decoder = codecs.getincrementaldecoder("utf-8")()
    final = False
    while not final:
        data = handle.read(_TEXT_CHUNK)
        final = not data
        text = decoder.decode(data, final=final)
        if text:
            # The same escaping JSONResponse applies, which works character by character.
            yield json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8")


def content_json_response(
    payload: dict,
    handle: tempfile.SpooledTemporaryFile,
    *,
    encoding: str | None = None,
) -> StreamingResponse:
    """`payload` as JSON, its ``content`` member filled from `handle`.

    The bytes are those JSONResponse would send for the same payload holding the
    whole file: UTF-8 text as a string, anything else as base64, with ``encoding``
    saying which. The caller can fix ``encoding`` to "base64". Closes `handle`.

    Blocking (it reads the file once to size the answer): call it in a thread.
    """
    length = 0
    if encoding != "base64":
        try:
            length = sum(len(piece) for piece in _content_pieces(handle, "utf8"))
            encoding = "utf8"
        except UnicodeDecodeError:
            encoding = "base64"
    if encoding == "base64":
        length = 4 * ((file_size(handle) + 2) // 3)

    marker = uuid.uuid4().hex
    filled = {**payload, "content": marker, "encoding": encoding}
    text = json.dumps(
        jsonable_encoder(filled), ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    head, tail = (part.encode("utf-8") for part in text.split(f'"{marker}"'))
    head, tail = head + b'"', b'"' + tail

    def body() -> Iterator[bytes]:
        try:
            yield head
            yield from _content_pieces(handle, encoding)
            yield tail
        finally:
            handle.close()

    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={"Content-Length": str(len(head) + length + len(tail))},
    )
