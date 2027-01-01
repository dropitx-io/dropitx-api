"""Regression tests: a chosen slug on POST /api/publish must have a safe shape.

`PublishRequest.custom_slug` accepts up to 100 characters of any kind, and the
page is stored at `shares/<slug>.html`. Two shapes break that contract:

- A path separator turns the slug into another share's key. A multi-file share
  S keeps its members at `shares/S/<NNN>-<filename>`
  (app/internal/multi_upload.py), so the chosen slug `S/000-a` stores exactly
  onto that member — the publish overwrites a stranger's file, and the expiry
  sweep then deletes it with the share (test A).
- A character the multi-object delete's XML cannot carry stays stuck forever:
  `remove` (core/db.py) answers MalformedXML for U+0000 to U+0008, U+000B,
  U+000C, U+000E to U+001F, U+FFFE and U+FFFF, so an object stored under such
  a slug can never be removed again (test B).

Since the shape check, for a chosen slug that passes the shape check the
upload path can hold only an object that no row owns. Everything the rule does
not refuse stays accepted, unchanged: dots, underscores, upper case,
characters outside ASCII, one character, one hundred characters (test C).

Every slug carries a run-unique prefix (`tksh`, the shape family — the claim
family in test_publish_slug.py uses `tk`) so concurrent runs against the
shared html-files bucket can never touch each other's objects. The single
character case of test C cannot carry a prefix; it probes `shares/<char>.html`
first and only publishes through a character whose path is free.

Runs against the real Postgres + MinIO from CI; bytes are read back through
the storage client, and the real UNIQUE constraint is never patched.
"""

from __future__ import annotations

import uuid

import pytest

from core.supabase import get_admin_client
from tests.conftest import act_as, unique_ip

# One namespace per pytest process, own to this family (e.g. tkshb1c2d3-my-page).
RUN = uuid.uuid4().hex[:6]

SENTENCE = "Slug must not contain a path separator, a control character or a non-character"


def _slug(name: str) -> str:
    return f"tksh{RUN}-{name}"


def _publish(client, slug, content="<!doctype html><h1>shape</h1>", **extra):
    body = {"content": content}
    if slug is not None:
        body["custom_slug"] = slug
    body.update(extra)
    return client.post("/api/publish", json=body, headers=unique_ip())


def _read_back(path: str):
    """The bytes as any reader downloads them; an error marker if the object is gone."""
    try:
        return get_admin_client().storage.from_("html-files").download(path)
    except Exception as exc:
        return f"<read-back failed: {type(exc).__name__}: {exc}>"


def test_a_slash_slug_cannot_name_a_member_file_of_another_share(client, seed):
    """A, the repro of finding 1: a multi-file share S keeps member a.html at
    shares/S/000-a.html; another signed-in user publishes with the chosen slug
    S/000-a, whose page path is exactly that member's key.

    On main this answers 200 and replaces the member's bytes (the expiry sweep
    would then delete them with the share). Refused, it must answer 422, leave
    no row, and store nothing: the member's bytes must come back unchanged.
    """
    owner = seed.user()
    act_as(owner)
    member_bytes = b"<!doctype html><p>member a, keep my bytes</p>"
    created = client.post(
        "/api/upload/multi",
        files=[("files", ("a.html", member_bytes, "text/html"))],
        headers=unique_ip(),
    )
    assert created.status_code == 200, created.text
    share_slug = created.json()["slug"]
    share_row = seed.adopt(share_slug)
    member_path = share_row["storage_path"]
    assert member_path == f"shares/{share_slug}/000-a.html", member_path
    assert created.json()["files"][0]["storage_path"] == member_path
    assert _read_back(member_path) == member_bytes

    # The stranger only needs the share's link: GET /api/shares/S/files lists
    # the names, so the member's key is no secret.
    intruder = seed.user()
    act_as(intruder)
    rogue_slug = f"{share_slug}/000-a"
    response = _publish(client, rogue_slug, "<!doctype html><h1>the intruder's page</h1>")
    back = _read_back(member_path)

    # Teardown safety: whatever the old behaviour inserted must be removed by
    # the fixture, never left behind.
    rows = seed.db.table("shares").select("id").eq("slug", rogue_slug).execute().data
    for row in rows:
        seed.shares.append(row["id"])

    assert response.status_code == 422 and back == member_bytes, (
        f"publish with the member's key answered {response.status_code} "
        f"{response.text}; member bytes at {member_path}: {back!r} "
        f"(expected the original {member_bytes!r})"
    )
    assert SENTENCE in response.text
    assert rows == [], rows
    listed = get_admin_client().storage.from_("html-files").list(prefix=f"shares/{share_slug}/")
    assert listed == [member_path], listed


@pytest.mark.parametrize(
    "bad", ["\x01", "\ufffe", "\uffff", "\x00"], ids=["U+0001", "U+FFFE", "U+FFFF", "U+0000"]
)
def test_b_a_character_the_delete_cannot_carry_is_refused_and_stores_nothing(
    client, seed, bad
):
    """B, the repro of finding 2: a chosen slug holding one of the characters
    the delete request cannot carry is accepted on main, and its object
    cannot be removed again — the multi-object delete (the app's only removal
    path, core/db.py `remove`) answers MalformedXML with the illegal
    character code. Measured on the app's own StorageBucket.remove: U+0001,
    and the two non-characters U+FFFE and U+FFFF exactly like it; U+0000
    falls in the same XML-illegal range. Refused, each must answer 422 with
    the sentence, leave no row, and store nothing under the slug."""
    act_as(seed.user())
    slug = f"{_slug('ctrl')}{bad}"

    bucket = get_admin_client().storage.from_("html-files")
    response = _publish(client, slug, "<!doctype html><h1>never stored</h1>")

    # Teardown safety: the old behaviour's row is removed by the fixture. Its
    # object cannot go through the fixture's multi-object delete — the delete
    # cannot carry this character, which is exactly finding 2 — so the old
    # code stores the object and it stays in the bucket until a single-object
    # delete removes it (there the key travels in a URL path, so one can).
    # The branch stores nothing.
    # The probes themselves cannot carry U+0000: Postgres refuses 0x00 in a
    # text value (a row with it could never exist, so the row probe runs on
    # the prefix before the character), and boto3 refuses it in a list
    # prefix (the object key is compared locally instead).
    probe = slug[:-1] if bad == "\x00" else slug
    rows = (
        seed.db.table("shares")
        .select("id")
        .like("slug", f"{_slug('ctrl')}%")
        .execute()
        .data
    )
    for row in rows:
        seed.shares.append(row["id"])

    assert response.status_code == 422, response.text
    assert SENTENCE in response.text
    assert rows == [], rows
    listed = bucket.list(prefix=f"shares/{probe}")
    if bad == "\x00":
        assert f"shares/{slug}.html" not in listed, listed
    else:
        assert listed == [], listed


def test_b_a_backslash_slug_is_refused_and_stores_nothing(client, seed):
    """B, the second separator pinned on its own: a chosen slug holding a
    backslash is refused — the rule has refused `\\` beside `/` since commit
    1, and test A pins only `/`. Must answer 422 with the sentence, leave no
    row, and store nothing under the slug."""
    act_as(seed.user())
    slug = f"{_slug('back')}\\slash"

    bucket = get_admin_client().storage.from_("html-files")
    response = _publish(client, slug, "<!doctype html><h1>never stored</h1>")

    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    for row in rows:
        seed.shares.append(row["id"])

    assert response.status_code == 422, response.text
    assert SENTENCE in response.text
    assert rows == [], rows
    listed = bucket.list(prefix=f"shares/{slug}")
    assert listed == [], listed


@pytest.mark.parametrize("name", ["my-page", "My_Page", "page.2026", "caf\xc3\xa9"])
def test_c_name_shapes_outside_the_rule_stay_accepted(client, seed, name):
    """C, what stays accepted: a dot, an underscore, an upper-case letter and
    a character outside ASCII are accepted today and must stay accepted."""
    act_as(seed.user())
    slug = _slug(name)
    content = f"<!doctype html><h1>kept: {name}</h1>"

    response = _publish(client, slug, content)

    assert response.status_code == 200, response.text
    seed.adopt(slug)
    assert response.json()["slug"] == slug
    assert _read_back(f"shares/{slug}.html") == content.encode("utf-8")


def test_c_a_one_character_slug_stays_accepted(client, seed):
    """C: a slug of exactly one character is accepted today (the 100 cap only
    bounds the top) and must stay accepted. The case cannot carry the run
    prefix, so it probes the shared bucket first and only uses a character
    whose path is free."""
    act_as(seed.user())
    bucket = get_admin_client().storage.from_("html-files")
    char = next(
        (c for c in "akqz" if bucket.list(prefix=f"shares/{c}.html") == []),
        None,
    )
    assert char is not None, "every candidate single character is taken in the bucket"
    slug = char
    content = f"<!doctype html><h1>kept: {slug}</h1>"

    response = _publish(client, slug, content)

    assert response.status_code == 200, response.text
    seed.adopt(slug)
    assert response.json()["slug"] == slug
    assert _read_back(f"shares/{slug}.html") == content.encode("utf-8")


def test_c_a_slug_of_exactly_100_characters_stays_accepted(client, seed):
    """C: the cap itself stays. tksh (4) + RUN (6) + '-' (1) + 89 letters = 100."""
    act_as(seed.user())
    slug = _slug("") + "x" * 89
    assert len(slug) == 100, len(slug)
    content = "<!doctype html><h1>kept: one hundred characters</h1>"

    response = _publish(client, slug, content)

    assert response.status_code == 200, response.text
    seed.adopt(slug)
    assert response.json()["slug"] == slug
    assert _read_back(f"shares/{slug}.html") == content.encode("utf-8")


def _b64url(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_d_encrypted_flow_with_a_taken_slug_while_its_check_fails_answers_409(
    client, seed, monkeypatch
):
    """D: the encrypted flow's slug check is made to raise, so the publish
    proceeds onto a taken slug and the claim insert fails with SQLSTATE 23505.
    The publish path answers 409 "Slug already taken — pick another; slugs free up when shares expire." there; the encrypted flow
    answered 500 "Failed to save share" for the same failure. The stub records
    that it replaced the check and that the check raised, so a refactor that
    silences the stub cannot turn this into a duplicate of the healthy check."""
    from app.internal.e2ee import DXE1_MAGIC, WRAP_LEN

    act_as(seed.user())
    slug = _slug("e2ee409")
    first = _publish(client, slug, "<!doctype html><h1>the original page</h1>")
    assert first.status_code == 200, first.text
    seed.adopt(slug)

    admin = get_admin_client()
    real_table = admin.table
    replaced: list[str] = []
    raised: list[str] = []

    def table_with_failing_slug_check(name):
        builder = real_table(name)
        if name != "shares":
            return builder
        real_select = builder.select

        def select(*args, **kwargs):
            b = real_select(*args, **kwargs)
            # The slug check is this flow's only select("slug") on the shares
            # table (seed.adopt selects "*", the assertions select "id").
            if args == ("slug",) and not kwargs:
                replaced.append("select('slug') on shares")

                def boom():
                    raised.append("slug-check execute")
                    raise RuntimeError("simulated slug-check failure")

                b.execute = boom
            return b

        builder.select = select
        return builder

    monkeypatch.setattr(admin, "table", table_with_failing_slug_check)

    # The server stores the container as opaque bytes; this attempt never gets
    # as far as an upload, so the body only needs the magic the reader checks.
    container = DXE1_MAGIC + b"\x00" * 48
    resp = client.post(
        "/api/encrypted",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={"dek_wrapped_owner": _b64url(b"\x01" * WRAP_LEN), "custom_slug": slug},
        headers=unique_ip(),
    )

    assert replaced == ["select('slug') on shares"], replaced
    assert raised == ["slug-check execute"], raised
    assert (resp.status_code, resp.json()["detail"]) == (409, "Slug already taken — pick another; slugs free up when shares expire."), (
        f"encrypted publish with a taken slug answered {resp.status_code} {resp.text}"
    )
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    assert len(rows) == 1, rows
    # The container uploads only after the claim row exists, so the failed
    # attempt must have stored nothing.
    listed = get_admin_client().storage.from_("html-files").list(prefix=f"shares/{slug}/")
    assert listed == [], listed


def test_e_the_rule_refuses_every_character_the_delete_cannot_carry():
    """E, pure — no client, no storage, no database. Over every code point
    that exists (the surrogates U+D800 to U+DFFF name no character), the rule
    must refuse each character the delete request cannot carry: U+0000 to
    U+0008, U+000B, U+000C, U+000E to U+001F, U+FFFE and U+FFFF. Written in
    code points, not with unicodedata.category: what the rule exists for is
    the delete's set, not the category table."""
    # Imported here so this module still collects against a tree that has no
    # shape check at all (main): the red runs must reach the assertions.
    from app.internal.publish import _slug_has_unsafe_shape

    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue  # no character lives on a surrogate code point
        cannot_carry = (
            cp <= 0x08
            or cp in (0x0B, 0x0C)
            or 0x0E <= cp <= 0x1F
            or cp in (0xFFFE, 0xFFFF)
        )
        if cannot_carry:
            assert _slug_has_unsafe_shape("a" + chr(cp) + "b"), (
                f"U+{cp:04X} is accepted, but the delete cannot carry it"
            )
