"""Live-DB tests: v1 documents store a bare media type (G3).

`shares.mime_type` used to be "text/markdown; charset=utf-8", which the web app's
strict `=== "text/markdown"` checks did not recognise, so agent-written markdown
rendered as raw text. The column now holds the bare type; the storage object and
the download response keep the charset.
"""

from __future__ import annotations

import pytest

from app.dependencies import ApiKeyAuth, get_api_key
from app.main import app
from tests.conftest import unique_ip


@pytest.fixture
def owner(client, seed):
    user = seed.user()
    app.dependency_overrides[get_api_key] = lambda: ApiKeyAuth(user_id=user.id, key_id="k")
    return user


def _create(client, seed, **body) -> dict:
    resp = client.post("/api/v1/documents", json={"content": "# Title\n\ntext", **body})
    assert resp.status_code == 201, resp.text
    return seed.adopt(resp.json()["slug"])


def _object_type(seed, row: dict) -> str:
    bucket = seed.db.storage.from_("shares")
    return bucket._client().head_object(Bucket="shares", Key=row["storage_path"])["ContentType"]


@pytest.mark.parametrize(
    ("filename", "mime"),
    [
        ("notes.md", "text/markdown"),
        ("NOTES.MARKDOWN", "text/markdown"),
        ("page.html", "text/html"),
        ("page.htm", "text/html"),
        ("data.txt", "text/plain"),
        (None, "text/plain"),
    ],
)
def test_created_document_stores_the_bare_media_type(client, seed, owner, filename, mime):
    row = _create(client, seed, filename=filename)

    assert row["mime_type"] == mime


def test_storage_object_keeps_the_charset(client, seed, owner):
    row = _create(client, seed, filename="notes.md")

    assert _object_type(seed, row) == "text/markdown; charset=utf-8"


def test_renaming_to_markdown_updates_the_media_type(client, seed, owner):
    row = _create(client, seed, filename="notes.txt")

    resp = client.patch(f"/api/v1/documents/{row['slug']}", json={"filename": "notes.md"})

    assert resp.status_code == 200, resp.text
    stored = seed.db.table("shares").select("mime_type").eq("id", row["id"]).execute().data[0]
    assert stored["mime_type"] == "text/markdown"


def test_download_sends_one_charset(client, seed, owner):
    row = _create(client, seed, filename="notes.md", is_private=False)
    app.dependency_overrides.clear()

    resp = client.get(f"/api/shares/{row['slug']}/download", headers=unique_ip())

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "text/markdown; charset=utf-8"


def test_restoring_a_revision_with_another_filename_restores_its_media_type(client, seed, owner):
    row = _create(client, seed, filename="notes.md")
    client.patch(f"/api/v1/documents/{row['slug']}", json={"content": "plain", "filename": "notes.txt"})

    resp = client.post(f"/api/v1/documents/{row['slug']}/revisions/1/restore")

    assert resp.status_code == 200, resp.text
    stored = seed.db.table("shares").select("filename, mime_type").eq("id", row["id"]).execute().data[0]
    assert (stored["filename"], stored["mime_type"]) == ("notes.md", "text/markdown")
    assert _object_type(seed, stored | {"storage_path": row["storage_path"]}) == "text/markdown; charset=utf-8"
