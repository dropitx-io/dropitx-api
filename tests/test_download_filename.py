"""Regression tests: the download header survives every file name.

``GET /api/shares/{slug}/download`` and ``GET /api/qr/{slug}`` built
``Content-Disposition`` with an f-string, but Starlette encodes header values
as latin-1 on the wire, so a stored name that is not latin-1-safe (every
Vietnamese name with diacritics above U+00FF, CJK, emoji) raised
``UnicodeEncodeError`` at response time and answered 500. A control character
raised ``Invalid HTTP header value`` on a real server — the test client does
not show that one, so D3's red is the real-server measurement of the PR #58
review and it passes on main by design. A latin-1 name (``báo-cáo.html``)
sent its raw non-UTF-8 bytes, which a UTF-8-reading client renders as U+FFFD.

``core.content_disposition.content_disposition`` carries both RFC 6266 forms:
an ASCII fallback (``filename=``) and the RFC 8187 percent-encoded
(``filename*=UTF-8''``).
"""

from __future__ import annotations

from urllib.parse import unquote

from tests.conftest import PUBLIC_BODY, act_as, unique_ip

NAMED_CASES = [
    "báo-cáo.html",
    "bảo-cáo.html",
    "café.html",
    "报告.html",
    "\U0001f600.html",
    "a\x01.html",
    'he"llo\\x.html',
    "tab\tx.html",
    "x" * 300,
    "",
]


def _filename_star(header: str) -> str:
    _, _, star = header.partition("filename*=UTF-8''")
    return unquote(star)


def _fallback(header: str) -> str:
    return header.split('filename="', 1)[1].split('"', 1)[0]


def test_d1_content_disposition_is_total_and_round_trips():
    from core.content_disposition import content_disposition

    for code_point in range(0x0000, 0x110000):
        if 0xD800 <= code_point <= 0xDFFF:
            continue  # surrogates are not str characters
        header = content_disposition(chr(code_point))
        assert header.isascii(), f"U+{code_point:04X}: header is not ASCII"
        assert "\r" not in header and "\n" not in header, f"U+{code_point:04X}: header holds CR/LF"
        assert _filename_star(header) == chr(code_point), f"U+{code_point:04X}: round trip failed"

    for name in NAMED_CASES:
        header = content_disposition(name)
        assert header.isascii(), f"{name!r}: header is not ASCII"
        assert "\r" not in header and "\n" not in header
        if name:
            assert _filename_star(header) == name, f"{name!r}: round trip failed"


def test_d2_download_route_sends_a_vietnamese_name(client, seed):
    from urllib.parse import unquote

    share = seed.share(seed.user(), body=PUBLIC_BODY, is_private=False, filename="bảo-cáo.html")
    act_as(None)

    resp = client.get(f"/api/shares/{share['slug']}/download", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    header = resp.headers["content-disposition"]
    assert header.isascii()
    assert _filename_star(header) == "bảo-cáo.html"
    assert _fallback(header) == "b_o-c_o.html"
    assert unquote(_filename_star(header)) == "bảo-cáo.html"


def test_d3_download_route_sends_a_control_character(client, seed):
    # Passes on main by design: the test client does not surface the
    # `Invalid HTTP header value` a real server raised; the red for this case
    # is the real-server measurement of the PR #58 review.
    share = seed.share(seed.user(), body=PUBLIC_BODY, is_private=False, filename="a\x01.html")
    act_as(None)

    resp = client.get(f"/api/shares/{share['slug']}/download", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    header = resp.headers["content-disposition"]
    assert header.isascii()
    assert "filename*=UTF-8''a%01.html" in header
    assert "\x01" not in header
    assert _fallback(header) == "a_.html"


def test_d4_download_route_latin1_accents_stay_exact(client, seed):
    share = seed.share(seed.user(), body=PUBLIC_BODY, is_private=False, filename="báo-cáo.html")
    act_as(None)

    resp = client.get(f"/api/shares/{share['slug']}/download", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    header = resp.headers["content-disposition"]
    assert header.isascii()
    assert _filename_star(header) == "báo-cáo.html"


def test_d5_qr_route_sends_a_chosen_slug_with_diacritics(client, seed):
    owner = seed.user()
    act_as(owner)
    slug = "bảo-cáo"
    resp = client.post(
        "/api/publish",
        json={"content": "<!doctype html><h1>d5</h1>", "custom_slug": slug},
        headers=unique_ip(),
    )
    assert resp.status_code in (200, 201), resp.text
    seed.adopt(slug)
    act_as(None)

    qr = client.get(f"/api/qr/{slug}", headers=unique_ip())

    assert qr.status_code == 200, qr.text
    header = qr.headers["content-disposition"]
    assert header.isascii()
    assert header.startswith("inline;")
    assert _fallback(header) == "qr-b_o-c_o.png"
