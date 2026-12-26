"""A team key stops working on the CLI upload routes when its holder leaves the team (NEX-112).

The v1 routes and the vaults refuse such a key. The CLI upload routes looked an
`X-API-Key` up on their own and skipped the membership check. A key they do not
accept, like a revoked one, uploads as anonymous.
"""

from __future__ import annotations

import pytest

from tests.conftest import unique_ip


def _upload_form(client, headers):
    return client.post("/api/cli/upload", files={"file": ("a.txt", b"hello", "text/plain")}, headers=headers)


def _upload_raw(client, headers):
    return client.post("/api/cli/upload", content=b"hello", headers=headers)


def _upload_text(client, headers):
    return client.post("/api/cli/upload/text", data={"content": "hello"}, headers=headers)


UPLOADS = pytest.mark.parametrize("upload", [_upload_form, _upload_raw, _upload_text])


@pytest.fixture
def team(seed):
    """A team, one viewer in it and that viewer's team key."""
    owner, member = seed.user(), seed.user()
    slug = seed.team_with_share(member, seed.share(owner))
    team_id = seed.db.table("teams").select("id").eq("slug", slug).execute().data[0]["id"]
    return member, team_id, seed.api_key(member, "team agent", team_id=team_id)


def _leave(seed, member, team_id):
    seed.db.table("team_members").delete().eq("team_id", team_id).eq("user_id", member.id).execute()


def _team_shares(seed, team_id) -> int:
    return len(seed.db.table("team_shares").select("share_id").eq("team_id", team_id).execute().data)


@UPLOADS
def test_a_removed_members_key_does_not_act_as_them(client, seed, team, upload):
    member, team_id, key = team
    _leave(seed, member, team_id)

    resp = upload(client, {"X-API-Key": key, **unique_ip()})

    assert resp.status_code == 200, resp.text
    assert seed.adopt(resp.json()["slug"])["user_id"] is None


@UPLOADS
def test_a_members_key_uploads_to_their_own_account_not_the_team(client, seed, team, upload):
    member, team_id, key = team
    before = _team_shares(seed, team_id)

    resp = upload(client, {"X-API-Key": key, **unique_ip()})

    assert resp.status_code == 200, resp.text
    assert seed.adopt(resp.json()["slug"])["user_id"] == member.id
    assert _team_shares(seed, team_id) == before
