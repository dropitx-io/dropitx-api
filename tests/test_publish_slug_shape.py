"""Regression tests: a chosen slug on POST /api/publish must have a safe shape.

`PublishRequest.custom_slug` accepts up to 100 characters of any kind, and the
page is stored at `shares/<slug>.html`. Two shapes break that contract:

- A path separator turns the slug into another share's key. A multi-file share
  S keeps its members at `shares/S/<NNN>-<filename>`
  (app/internal/multi_upload.py), so the chosen slug `S/000-a` stores exactly
  onto that member — the publish overwrites a stranger's file, and the expiry
  sweep then deletes it with the share (test A).
- A control character (Unicode category Cc) cannot be carried by the XML of a
  multi-object delete (core/db.py `remove`), so an object stored under such a
  slug can never be removed again (test B).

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

SENTENCE = "Slug must not contain a path separator or a control character"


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


def test_b_control_character_slug_is_refused_and_stores_nothing(client, seed):
    """B, the repro of finding 2: a chosen slug holding U+0001 is accepted on
    main and its object cannot be removed again (XML 1.0 cannot carry U+0001,
    and the app's only removal path is the multi-object delete). Refused, it
    must answer 422, leave no row, and store nothing under the slug."""
    act_as(seed.user())
    # U+0001, the character the security review measured: MinIO stores it, the
    # multi-object delete cannot name it.
    slug = f"{_slug('ctrl')}\x01"

    bucket = get_admin_client().storage.from_("html-files")
    response = _publish(client, slug, "<!doctype html><h1>never stored</h1>")

    # Teardown safety: the old behaviour's row is removed by the fixture. Its
    # object cannot go through the fixture's multi-object delete — no XML can
    # carry U+0001, which is exactly finding 2 — so the red run leaves that
    # object and the run's own sweep removes it; the branch stores nothing.
    rows = seed.db.table("shares").select("id").eq("slug", slug).execute().data
    for row in rows:
        seed.shares.append(row["id"])

    assert response.status_code == 422, response.text
    assert SENTENCE in response.text
    assert rows == [], rows
    assert bucket.list(prefix=f"shares/{slug}") == [], bucket.list(prefix=f"shares/{slug}")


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
