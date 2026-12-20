"""Text extraction from HTML and Markdown content.

The result is stored text for search. This module is not an HTML sanitizer:
nothing that renders markup may rely on it.
"""

from __future__ import annotations

import re

# Safety limit — prevent processing absurdly large payloads
_MAX_CHARS = 100_000

# ---------------------------------------------------------------------------
# Markdown helpers
# ---------------------------------------------------------------------------

_RE_FENCED_CODE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_RE_INLINE_CODE = re.compile(r"`[^`]+`")
_RE_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_RE_BOLD = re.compile(r"\*{1,2}([^*]+)\*{1,2}")
_RE_ITALIC = re.compile(r"_([^_]+)_")


def _sub_bracket_links(text: str, opener: str, allow_empty: bool, keep_inner: bool) -> str:
    """One image or link pattern, by literal searches.

    Matches the same spans as the old regex: the opener, alt text without
    "]", then "](", then an address of one or more characters without
    ")", then ")". The match is removed (image) or replaced by the alt
    text (link). Every search starts where the last one stopped, so the
    time grows with the length of the text instead of its square.
    """
    out: list[str] = []
    pos = 0        # start of the part not yet copied to out
    search = 0     # where the next opener is looked for
    width = len(opener)
    while True:
        start = text.find(opener, search)
        if start == -1:
            break
        bracket = text.find("]", start + width)
        if bracket == -1:
            break  # no "]" after this opener, so none after a later one either
        if not allow_empty and bracket == start + width:
            search = bracket  # "[]": no later opener can end at this "]" with text inside
            continue
        if text[bracket + 1 : bracket + 2] != "(":
            # No "(" right after "]": no opener before this "]" can match.
            # The next one that could starts at or right after the "]".
            search = max(start + 1, bracket - width + 1)
            continue
        paren = text.find(")", bracket + 2)
        if paren == -1:
            break  # no ")" left, so no later opener can match either
        if paren == bracket + 2:
            search = max(start + 1, bracket - width + 1)  # "()": the address is empty
            continue
        out.append(text[pos:start])
        if keep_inner:
            out.append(text[start + width : bracket])
        pos = paren + 1
        search = pos
    out.append(text[pos:])
    return "".join(out)


def extract_text_from_markdown(md: str) -> str:
    """Strip Markdown formatting and return plain text.

    Removes code blocks, heading markers, bold/italic, links (keeps text),
    images. Collapses whitespace. Limited to 100 KB.
    """
    text = md[:_MAX_CHARS]
    text = _RE_FENCED_CODE.sub("", text)
    text = _RE_INLINE_CODE.sub("", text)
    text = _RE_HEADING.sub("", text)
    text = _sub_bracket_links(text, "![", allow_empty=True, keep_inner=False)
    text = _sub_bracket_links(text, "[", allow_empty=False, keep_inner=True)
    text = _RE_BOLD.sub(r"\1", text)
    text = _RE_ITALIC.sub(r"\1", text)
    text = _strip_tags(text)
    return _collapse_whitespace(text)


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

_RE_SCRIPT_OPEN = re.compile(r"<script", re.IGNORECASE)
_RE_SCRIPT_CLOSE = re.compile(r"</script\s*>", re.IGNORECASE)
_RE_STYLE_OPEN = re.compile(r"<style", re.IGNORECASE)
_RE_STYLE_CLOSE = re.compile(r"</style\s*>", re.IGNORECASE)
# The name part of the block-tag pattern; it has no unbounded repeat.
_RE_BLOCK_OPEN = re.compile(r"</?(?:p|div|br|h[1-6]|li|tr|blockquote|section|article)", re.IGNORECASE)

# HTML entities
_HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">",
    "&quot;": '"', "&#39;": "'", "&apos;": "'",
    "&nbsp;": " ",
}


def _decode_entities(text: str) -> str:
    """Decode common HTML entities."""
    for entity, char in _HTML_ENTITIES.items():
        text = text.replace(entity, char)
    # Numeric entities like &#123;
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), text)
    return text


def _strip_open_close(text: str, open_re: re.Pattern[str], close_re: re.Pattern[str]) -> str:
    """Remove from an opening name up to and including the first closing tag after it.

    The closing tag is the same name with a slash, optional whitespace,
    and ">". Same result as re.sub with the empty string on the old block
    pattern with re.IGNORECASE: an opening name, any characters, then the
    closing name.
    """
    out: list[str] = []
    pos = 0
    while True:
        opened = open_re.search(text, pos)
        if opened is None:
            break
        closed = close_re.search(text, opened.end())
        if closed is None:
            break  # never closed: a later opening tag would not be closed either
        out.append(text[pos : opened.start()])
        pos = closed.end()
    out.append(text[pos:])
    return "".join(out)


def _block_tags_to_newlines(text: str) -> str:
    """Replace each block tag by a newline.

    Same result as re.sub with a newline on the old block pattern: an
    optional slash, one of the block names, characters that are not ">",
    then ">".
    """
    out: list[str] = []
    pos = 0
    while True:
        opened = _RE_BLOCK_OPEN.search(text, pos)
        if opened is None:
            break
        end = text.find(">", opened.end())
        if end == -1:
            break  # no ">" after this tag, so none after a later one either
        out.append(text[pos : opened.start()])
        out.append("\n")
        pos = end + 1
    out.append(text[pos:])
    return "".join(out)


def _strip_tags(text: str) -> str:
    """Remove every tag: "<", one or more characters that are not ">", ">".

    Same result as re.sub(r"<[^>]+>", "", text). The empty tag "<>" is
    not a tag and stays, as before.
    """
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("<", pos)
        if start == -1:
            break
        if text[start + 1 : start + 2] == ">":
            out.append(text[pos : start + 1])  # "<>" is not a tag: keep the "<"
            pos = start + 1
            continue
        end = text.find(">", start + 2)
        if end == -1:
            break  # no ">" after this "<", so none after a later one either
        out.append(text[pos:start])
        pos = end + 1
    out.append(text[pos:])
    return "".join(out)


def extract_text_from_html(html: str) -> str:
    """Strip HTML tags and return plain text.

    Removes script/style, replaces block elements with newlines,
    strips tags, decodes entities. Limited to 100 KB.
    """
    text = html[:_MAX_CHARS]
    text = _strip_open_close(text, _RE_SCRIPT_OPEN, _RE_SCRIPT_CLOSE)
    text = _strip_open_close(text, _RE_STYLE_OPEN, _RE_STYLE_CLOSE)
    text = _block_tags_to_newlines(text)
    text = _strip_tags(text)
    text = _decode_entities(text)
    return _collapse_whitespace(text)


# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------

def _collapse_whitespace(text: str) -> str:
    """Collapse runs of whitespace into single spaces, strip edges."""
    return re.sub(r"\s+", " ", text).strip()
