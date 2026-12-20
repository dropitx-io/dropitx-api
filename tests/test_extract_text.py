"""Timing and parity tests for core.extract_text.

Written for the code scanning alerts 4 and 9 to 15 of dropitx-api:

- Timing: crafted inputs of 100,000 characters (the module's own
  _MAX_CHARS cap) must finish both public functions in under one second.
  On main dfdbd19 the worst of these took 21.7 s, because the old regexes
  retry their pattern at every position of the text.
- Alert 4: an end tag with spaces or a new line before ">"
  ("</script >") closes the script/style block, as the docstring of
  extract_text_from_html already promises. On main such an end tag did
  not close the block and the script source stayed in the plain text.
- Parity: the new implementation returns the same text as the previous
  regex implementation on hand-written documents, on generated documents
  and, sink by sink, on every short string over a small alphabet plus
  seeded random token strings.

The oracle in this file is a copy of the previous implementation
(main dfdbd19) kept under the old name; its script/style end tag is the
new loose end tag, which is the one intended difference.
"""

from __future__ import annotations

import itertools
import random
import re
import time

import pytest

import core.extract_text as et
from core.extract_text import extract_text_from_html, extract_text_from_markdown

# ---------------------------------------------------------------------------
# Oracle: the previous implementation (main dfdbd19). The script/style end
# tag is widened to the loose form, the one intended behavior change.
# ---------------------------------------------------------------------------

_OLD_RE_FENCED_CODE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_OLD_RE_INLINE_CODE = re.compile(r"`[^`]+`")
_OLD_RE_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_OLD_RE_BOLD = re.compile(r"\*{1,2}([^*]+)\*{1,2}")
_OLD_RE_ITALIC = re.compile(r"_([^_]+)_")
_OLD_RE_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_OLD_RE_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_OLD_RE_HTML_TAG = re.compile(r"<[^>]+>")
_OLD_RE_SCRIPT = re.compile(r"<script[\s\S]*?</script\s*>", re.IGNORECASE)
_OLD_RE_STYLE = re.compile(r"<style[\s\S]*?</style\s*>", re.IGNORECASE)
_OLD_RE_BLOCK = re.compile(
    r"</?(?:p|div|br|h[1-6]|li|tr|blockquote|section|article)[^>]*>", re.IGNORECASE
)
_OLD_RE_TAG = re.compile(r"<[^>]+>")

_OLD_HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">",
    "&quot;": '"', "&#39;": "'", "&apos;": "'",
    "&nbsp;": " ",
}


def _old_decode_entities(text: str) -> str:
    for entity, char in _OLD_HTML_ENTITIES.items():
        text = text.replace(entity, char)
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), text)
    return text


def _old_collapse_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _old_extract_text_from_markdown(md: str) -> str:
    text = md[:100_000]
    text = _OLD_RE_FENCED_CODE.sub("", text)
    text = _OLD_RE_INLINE_CODE.sub("", text)
    text = _OLD_RE_HEADING.sub("", text)
    text = _OLD_RE_IMAGE.sub("", text)
    text = _OLD_RE_LINK.sub(r"\1", text)
    text = _OLD_RE_BOLD.sub(r"\1", text)
    text = _OLD_RE_ITALIC.sub(r"\1", text)
    text = _OLD_RE_HTML_TAG.sub("", text)
    return _old_collapse_whitespace(text)


def _old_extract_text_from_html(html: str) -> str:
    text = html[:100_000]
    text = _OLD_RE_SCRIPT.sub("", text)
    text = _OLD_RE_STYLE.sub("", text)
    text = _OLD_RE_BLOCK.sub("\n", text)
    text = _OLD_RE_TAG.sub("", text)
    text = _old_decode_entities(text)
    return _old_collapse_whitespace(text)


# Sink oracles: the pattern of main, except the script/style end tag,
# which uses the new loose end tag.
def _old_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


def _old_image(text: str) -> str:
    return re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)


def _old_link(text: str) -> str:
    return re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)


def _old_script_block(text: str) -> str:
    return re.sub(r"<script[\s\S]*?</script\s*>", "", text, flags=re.IGNORECASE)


def _old_style_block(text: str) -> str:
    return re.sub(r"<style[\s\S]*?</style\s*>", "", text, flags=re.IGNORECASE)


def _old_block_tags(text: str) -> str:
    return re.sub(
        r"</?(?:p|div|br|h[1-6]|li|tr|blockquote|section|article)[^>]*>",
        "\n",
        text,
        flags=re.IGNORECASE,
    )


# ---------------------------------------------------------------------------
# Test inputs
# ---------------------------------------------------------------------------

# One crafted input per ReDoS shape measured on main (input is capped at
# _MAX_CHARS = 100,000 characters, so every string here is at that cap).
CRAFTED_INPUTS = [
    ("left-bracket", "[" * 100_000),
    ("image-bang", "![" * 50_000),
    ("less-than", "<" * 100_000),
    ("script-open", "<script" * 14_285),
    ("style-open", "<style" * 16_666),
    ("p-tag", "<p" * 50_000),
    ("image-no-paren", "![a](x" * 16_666),
    ("bracket-paren", "](" * 50_000),
    ("empty-tags", "<>" * 50_000),
]

MARKDOWN_NOTE = """# Release notes

Some **bold** and _italic_ text with a [link](https://example.com/a?b=1)
and an ![image](https://example.com/i.png).

- item one
- item two

```python
print("hello <world>")
```

Inline `code_here` and one <span>inline tag</span>.

Trailing line with &amp; kept as it is."""

# Expected output captured by running main's extract_text_from_markdown
# once (dfdbd19), not the new code.
MARKDOWN_NOTE_EXPECTED = (
    "Release notes Some bold and italic text with a link and an . "
    "- item one - item two Inline and one inline tag. "
    "Trailing line with &amp; kept as it is."
)

HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
    <title>My &amp; Page</title>
    <script type="text/javascript">
        var a = 1 < 2;
        if (a && true) { console.log("<b>not a tag</b>"); }
    </script>
    <STYLE>
        .p { color: red; }
    </STYLE>
</head>
<body>
    <div class="content" data-x="1">
        <h1>Title &lt;here&gt;</h1>
        <p>First &#65; &quot;quoted&quot; and &#x42;.</p>
        <!-- a comment with <tags> inside -->
        <a href="https://example.com">a link</a>
        <ul><li>one</li><li>two</li></ul>
    </div>
</body>
</html>"""

# Expected output captured by running main's extract_text_from_html once.
HTML_PAGE_EXPECTED = (
    'My & Page Title <here> First A "quoted" and B. inside --> a link one two'
)

_WORDS = ["alpha", "beta", "gamma", "delta", "note", "test", "value"]


def _gen_markdown_docs(count: int, seed: int) -> list[str]:
    """Seeded well-formed Markdown documents."""
    rng = random.Random(seed)

    def words() -> str:
        return " ".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 4)))

    docs = []
    for _ in range(count):
        lines = []
        for _ in range(rng.randint(3, 12)):
            kind = rng.choice(
                ["h1", "h2", "text", "bold", "italic", "link", "image",
                 "list", "inline_code", "fence"]
            )
            if kind == "h1":
                lines.append("# " + words())
            elif kind == "h2":
                lines.append("## " + words())
            elif kind == "text":
                lines.append(words())
            elif kind == "bold":
                lines.append("**" + words() + "**")
            elif kind == "italic":
                lines.append("_" + words() + "_")
            elif kind == "link":
                lines.append(
                    "[" + words() + "](https://example.com/" + rng.choice(_WORDS) + ")"
                )
            elif kind == "image":
                lines.append(
                    "![" + words()
                    + "](https://example.com/" + rng.choice(_WORDS) + ".png)"
                )
            elif kind == "list":
                lines.append("- " + words())
            elif kind == "inline_code":
                lines.append("`" + rng.choice(_WORDS) + "`")
            else:
                lines.extend(["```js", words() + " <tag>;", "```"])
        docs.append("\n\n".join(lines))
    return docs


def _gen_html_docs(count: int, seed: int) -> list[str]:
    """Seeded well-formed HTML documents."""
    rng = random.Random(seed)
    extras = [
        '<a href="https://example.com/x">a link</a>',
        "<ul><li>one</li><li>two</li></ul>",
        "<!-- a comment -->",
        "<b>bold text</b> and <br>",
    ]
    attrs = ['', ' class="c"', ' id="i1"', ' class="c" data-n="2"']
    docs = []
    for _ in range(count):
        title = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 3)))
        paras = []
        for _ in range(rng.randint(1, 5)):
            text = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 6)))
            paras.append("<p%s>%s</p>" % (rng.choice(attrs), text))
        doc = (
            "<!DOCTYPE html>\n<html>\n<head>\n<title>" + title + "</title>\n"
            "<script>\nvar n = 1;\nif (n < 2) { n = n + 1; }\n</script>\n"
            "<style>\n.p { color: red; }\n</style>\n</head>\n<body>\n"
            '<div class="wrap">\n' + "\n".join(paras) + "\n"
            + rng.choice(extras) + "\n</div>\n</body>\n</html>"
        )
        docs.append(doc)
    return docs


def _every_string(alphabet: str, max_len: int):
    for length in range(max_len + 1):
        for chars in itertools.product(alphabet, repeat=length):
            yield "".join(chars)


def _token_strings(tokens: list[str], count: int, seed: int, max_parts: int = 14):
    rng = random.Random(seed)
    return [
        "".join(rng.choice(tokens) for _ in range(rng.randint(1, max_parts)))
        for _ in range(count)
    ]


TAG_TOKENS = ["<", ">", "<>", "x", "<a", "<a ", "b>", "\n", " ", "<<", ">>",
              "<div class='a'>"]
SCRIPT_TOKENS = ["<script", "</script>", "<SCRIPT", "</ScRiPt>", "</script >",
                 "<script ", "<", ">", "/", "a", " ", "\n", "ſ", "<s", "cript"]
STYLE_TOKENS = ["<style", "</style>", "<STYLE", "</StYlE", "</style >", "<", ">",
                "/", "a", " ", "\n", "ſ", "<st", "yle"]
BLOCK_TOKENS = ["<p", "</p", "<div", "<br", "<h1", "<h7", "<li", "<tr",
                "<blockquote", "<section", "<article", "<P", "</DIV", "<Br ",
                ">", "<", "x", " ", "\n", "ſ"]
IMAGE_TOKENS = ["![", "[", "]", "(", ")", "x", "![](", "]((", "![a](b)", "![]()",
                "![a]()", "\n", " "]
LINK_TOKENS = ["[", "]", "(", ")", "x", "[](", "]((", "[a](b)", "[]()", "[a]()",
               "[[a]](b)", "\n", " "]


# ---------------------------------------------------------------------------
# a. Timing: every crafted input finishes both functions under one second.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("name", "text"), CRAFTED_INPUTS, ids=[n for n, _ in CRAFTED_INPUTS])
def test_crafted_input_finishes_under_a_second(name: str, text: str):
    start = time.perf_counter()
    extract_text_from_markdown(text)
    extract_text_from_html(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0, f"{name} took {elapsed:.3f} s"


# ---------------------------------------------------------------------------
# b. Hand-written documents return the exact text of main.
# ---------------------------------------------------------------------------

def test_markdown_note_matches_main_output():
    assert extract_text_from_markdown(MARKDOWN_NOTE) == MARKDOWN_NOTE_EXPECTED


def test_html_page_matches_main_output():
    assert extract_text_from_html(HTML_PAGE) == HTML_PAGE_EXPECTED


# ---------------------------------------------------------------------------
# c. Generated well-formed documents match the previous implementation.
# ---------------------------------------------------------------------------

def test_generated_markdown_documents_match_the_previous_implementation():
    for doc in _gen_markdown_docs(200, 20261220):
        want = _old_extract_text_from_markdown(doc)
        got = extract_text_from_markdown(doc)
        assert got == want, f"input {doc!r}: old {want!r}, new {got!r}"


def test_generated_html_documents_match_the_previous_implementation():
    for doc in _gen_html_docs(200, 20261221):
        want = _old_extract_text_from_html(doc)
        got = extract_text_from_html(doc)
        assert got == want, f"input {doc!r}: old {want!r}, new {got!r}"


# ---------------------------------------------------------------------------
# d. Same result as the old regex, sink by sink.
# ---------------------------------------------------------------------------

def test_tag_sink_matches_the_previous_regex():
    inputs = list(_every_string("<>x", 10)) + _token_strings(TAG_TOKENS, 6_000, 20261201)
    for text in inputs:
        want = _old_tags(text)
        got = et._strip_tags(text)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_image_sink_matches_the_previous_regex():
    inputs = list(_every_string("![]()x", 6)) + _token_strings(IMAGE_TOKENS, 6_000, 20261202)
    for text in inputs:
        want = _old_image(text)
        got = et._sub_bracket_links(text, "![", allow_empty=True, keep_inner=False)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_link_sink_matches_the_previous_regex():
    inputs = list(_every_string("![]()x", 6)) + _token_strings(LINK_TOKENS, 6_000, 20261203)
    for text in inputs:
        want = _old_link(text)
        got = et._sub_bracket_links(text, "[", allow_empty=False, keep_inner=True)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_script_sink_matches_the_previous_regex():
    inputs = _token_strings(SCRIPT_TOKENS, 6_000, 20261204)
    for text in inputs:
        want = _old_script_block(text)
        got = et._strip_open_close(text, et._RE_SCRIPT_OPEN, et._RE_SCRIPT_CLOSE)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_style_sink_matches_the_previous_regex():
    inputs = _token_strings(STYLE_TOKENS, 6_000, 20261205)
    for text in inputs:
        want = _old_style_block(text)
        got = et._strip_open_close(text, et._RE_STYLE_OPEN, et._RE_STYLE_CLOSE)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_block_tag_sink_matches_the_previous_regex():
    inputs = _token_strings(BLOCK_TOKENS, 6_000, 20261206)
    for text in inputs:
        want = _old_block_tags(text)
        got = et._block_tags_to_newlines(text)
        assert got == want, f"input {text!r}: old {want!r}, new {got!r}"


def test_public_functions_match_the_previous_implementation_on_token_strings():
    strings = (
        _token_strings(TAG_TOKENS, 6_000, 20261201)
        + _token_strings(IMAGE_TOKENS, 6_000, 20261202)
        + _token_strings(LINK_TOKENS, 6_000, 20261203)
        + _token_strings(SCRIPT_TOKENS, 6_000, 20261204)
        + _token_strings(STYLE_TOKENS, 6_000, 20261205)
        + _token_strings(BLOCK_TOKENS, 6_000, 20261206)
    )
    for text in strings:
        want_md = _old_extract_text_from_markdown(text)
        got_md = extract_text_from_markdown(text)
        assert got_md == want_md, f"markdown input {text!r}: old {want_md!r}, new {got_md!r}"
        want_html = _old_extract_text_from_html(text)
        got_html = extract_text_from_html(text)
        assert got_html == want_html, f"html input {text!r}: old {want_html!r}, new {got_html!r}"


# ---------------------------------------------------------------------------
# e. Alert 4: a loose end tag closes the script/style block.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<script>a</script >b", "b"),
        ("<script>a</script\n>b", "b"),
        ("<STYLE>x</STYLE >y", "y"),
        ("<script>a</script>b", "b"),
    ],
)
def test_loose_end_tag_closes_the_block(html: str, expected: str):
    assert extract_text_from_html(html) == expected


# ---------------------------------------------------------------------------
# f. Edge cases, with the outputs of main.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("kind", "text", "expected"),
    [
        ("markdown", "<>", "<>"),
        ("markdown", "abc<", "abc<"),
        ("markdown", "[]()", "[]()"),
        ("markdown", "![a]()", "![a]()"),
        ("markdown", "a<b<c>", "a"),
        ("html", "<script>alert(1)", "alert(1)"),
        ("html", "<script>a<SCRIPT>b</script>c", "c"),
    ],
)
def test_edge_cases_keep_main_outputs(kind: str, text: str, expected: str):
    if kind == "markdown":
        assert extract_text_from_markdown(text) == expected
    else:
        assert extract_text_from_html(text) == expected
