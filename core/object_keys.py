"""Safe storage-key names for caller-supplied file names.

A second concern lives beside ``safe_object_name``: the name shown to a human
(the row's ``filename``) must not carry the 42 invisible direction and C1
control code points, which ``safe_display_name`` replaces.
"""

from __future__ import annotations

import unicodedata

_KEEP_EXTRA = frozenset({".", "-", "_"})

# The code points the XML of a multi-object delete cannot carry — the set
# safe_object_name's docstring names. An object whose key holds one of them
# can never be removed by the app's own delete.
UNSAFE_IN_XML_DELETE = frozenset(
    [chr(cp) for cp in range(0x0000, 0x0009)]
    + [chr(0x000B), chr(0x000C)]
    + [chr(cp) for cp in range(0x000E, 0x0020)]
    + [chr(0xFFFE), chr(0xFFFF)]
)


def key_has_unsafe_char(key: str) -> bool:
    """True when the key holds a code point the app's own delete cannot carry."""
    return any(ch in UNSAFE_IN_XML_DELETE for ch in key)


def key_is_deeper_than_app_shapes(key: str, prefix: str) -> bool:
    """True when the key has more than two path segments under `prefix`.

    The app writes ``shares/<name>``, ``shares/<slug>/<name>`` and
    ``requests/<id>/<name>``, so a key with three or more segments under the
    prefix was not written by the app.
    """
    rel = key[len(prefix):] if key.startswith(prefix) else key
    return len([seg for seg in rel.split("/") if seg]) > 2

# One path segment of the storage holds at most this many bytes in UTF-8
# (measured on two MinIO builds; production storage not measured).
MAX_NAME_SEGMENT_BYTES = 255


def object_name_problem(name: str, key_prefix: str) -> str | None:
    """Why a member cannot be stored under a key whose name part starts with
    ``key_prefix``: ``"a NUL character"``, ``"too long"``, or ``None``.

    A raw NUL in a key fails the row insert with SQLSTATE 22021, and one path
    segment of the storage holds at most 255 bytes in UTF-8 (measured on two
    MinIO builds). The check runs on ``key_prefix + safe_object_name(name)``
    — the exact bytes the app would write.
    """
    if "\x00" in name:
        return "a NUL character"
    if len((key_prefix + safe_object_name(name)).encode("utf-8")) > MAX_NAME_SEGMENT_BYTES:
        return "too long"
    return None

# DEL + the C1 controls (U+007F-U+009F), the bidi embedding controls
# (U+202A-U+202E) and the bidi isolates (U+2066-U+2069): 42 code points that
# change how the rest of a displayed line renders.
_HIDDEN_DISPLAY_CHARS = frozenset(
    [chr(cp) for cp in range(0x007F, 0x00A0)]
    + [chr(cp) for cp in range(0x202A, 0x202F)]
    + [chr(cp) for cp in range(0x2066, 0x206A)]
)


def safe_display_name(name: str) -> str:
    """Replace the 42 invisible direction and C1 control code points with `_`.

    A direction control in a displayed name can flip how the rest of the line
    renders, so a stranger's uploaded name cannot hide one. Replace, never
    refuse: every other character stays as sent and the length is unchanged.
    """
    return "".join("_" if ch in _HIDDEN_DISPLAY_CHARS else ch for ch in name)


def safe_object_name(name: str) -> str:
    """Sanitize a caller's file name for use inside a storage object key.

    The app removes objects only through the multi-object delete
    (``StorageBucket.remove``, boto3 ``delete_objects``), and the XML of that
    request cannot carry U+0000-U+0008, U+000B, U+000C, U+000E-U+001F, U+FFFE
    or U+FFFF, so a name holding one would store an object the app can never
    remove. A ``/`` or ``\\`` would make the key a folder of another depth,
    so every separator becomes ``_`` too. Unicode letters and digits and
    ``.``, ``-``, ``_`` are kept, every other character becomes ``_`` with the
    length unchanged, and the display name is the row's ``filename``, which
    this function does not touch.
    """
    return "".join(
        ch if ch in _KEEP_EXTRA or unicodedata.category(ch)[0] in ("L", "N") else "_"
        for ch in name
    )
