"""Safe storage-key names for caller-supplied file names.

A second concern lives beside ``safe_object_name``: the name shown to a human
(the row's ``filename``) must not carry the 42 invisible direction and C1
control code points, which ``safe_display_name`` replaces.
"""

from __future__ import annotations

import unicodedata

_KEEP_EXTRA = frozenset({".", "-", "_"})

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
