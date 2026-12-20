"""Safe storage-key names for caller-supplied file names."""

from __future__ import annotations

import unicodedata

_KEEP_EXTRA = frozenset({".", "-", "_"})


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
