"""The Content-Disposition header for a stored file name.

Header values are latin-1 on the wire (Starlette encodes them so), so a name
that is not latin-1-safe would raise at response time. RFC 6266 carries two
forms: ``filename=`` with an ASCII fallback, and ``filename*=UTF-8''...`` with
the RFC 8187 percent-encoded name — the fallback exists for clients without
``filename*`` support, and both forms together serve every name.
"""

from __future__ import annotations

from urllib.parse import quote

# RFC 8187 attr-char: what stays unescaped inside the filename* value.
_SAFE_ATTR_CHARS = "!#$&+-.^_`|~"


def _ascii_fallback(name: str) -> str:
    """Every character outside printable ASCII, plus quote and backslash, becomes `_`.

    Stricter than escaping: the quoted form then holds no quote, no backslash
    and no control character, so nothing inside it needs escaping.
    """
    return "".join(ch if 0x20 <= ord(ch) <= 0x7E and ch not in ('"', "\\") else "_" for ch in name)


def content_disposition(name: str, kind: str = "attachment") -> str:
    """Build the header value for `name` (never raises, for any `str`).

    ``quote`` with ``errors="replace"`` turns a lone surrogate into ``?``
    instead of raising; every non-ASCII character and the unsafe ones are
    percent-encoded, so the value is ASCII on the wire.
    """
    quoted = quote(name, safe=_SAFE_ATTR_CHARS, encoding="utf-8", errors="replace")
    return f'{kind}; filename="{_ascii_fallback(name)}"; filename*=UTF-8\'\'{quoted}'
