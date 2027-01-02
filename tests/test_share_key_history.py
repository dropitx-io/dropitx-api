"""Live-DB tests: the account's share key history (NEX-138 §3).

A rotation of PUT /api/account/key moves the old pair (public key and
wrapped private key) into the account's history in the same transaction,
keeps every old pair (no limit of one step back), and refuses a rotation
that carries no new wrapped private key: a public key without a private
half would be unreadable on every device. Only the account itself reads
the history, found by recipient_key_id — the same 22-character value a
sharer pins when wrapping for that key.
"""

from __future__ import annotations

import hashlib

from tests.conftest import act_as, unique_ip
from tests.test_share_grants import _put_key, b64url, key_body


def fingerprint(public_key: str) -> str:
    """What the database's share_key_fingerprint computes."""
    return b64url(hashlib.sha256(public_key.encode("ascii")).digest()[:16])


def _w(seed: int) -> str:
    """A deterministic 60-byte wrap, distinct per seed."""
    return b64url(bytes((seed + i) % 256 for i in range(60)))


def _key(client) -> dict:
    resp = client.get("/api/account/key", headers=unique_ip())
    assert resp.status_code == 200, resp.text
    return resp.json()


def _history(client) -> list[dict]:
    resp = client.get("/api/account/share-key/history", headers=unique_ip())
    assert resp.status_code == 200, resp.text
    return resp.json()["history"]


def _put(client, **overrides):
    """PUT /api/account/key with prev_updated_at of the row the caller saw."""
    body = overrides.pop("body")
    prev = overrides.pop("prev_updated_at")
    return _put_key(client, {**body, "prev_updated_at": prev}, **overrides)


def _setup(client, seed) -> tuple[str, str, str]:
    """(pk1, w1, updated_at) for a fresh account that holds one share key."""
    pk1, w1 = b64url(bytes(range(32))), _w(0)
    act_as(seed.user())
    assert _put_key(client, key_body(public_key=pk1, share_privkey_wrapped=w1)).status_code == 201
    return pk1, w1, _key(client)["updated_at"]


def test_a_rotation_moves_the_old_pair_into_the_history(client, seed):
    pk1, w1, updated_at = _setup(client, seed)
    pk2, w2 = b64url(bytes(range(32, 64))), _w(60)

    rotated = _put(
        client, body=key_body(public_key=pk2, share_privkey_wrapped=w2), prev_updated_at=updated_at
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["public_key"] == pk2
    assert rotated.json()["previous_public_key"] == pk1
    assert rotated.json()["share_privkey_wrapped"] == w2

    history = _history(client)
    assert history == [
        {
            "recipient_key_id": fingerprint(pk1),
            "public_key": pk1,
            "share_privkey_wrapped": w1,
            "rotated_at": history[0]["rotated_at"],
        }
    ]


def test_two_rotations_keep_both_pairs_newest_first(client, seed):
    pk1, w1, updated_at = _setup(client, seed)
    pk2, w2 = b64url(bytes(range(32, 64))), _w(60)
    pk3, w3 = b64url(bytes(range(64, 96))), _w(120)

    first = _put(
        client, body=key_body(public_key=pk2, share_privkey_wrapped=w2), prev_updated_at=updated_at
    )
    assert first.status_code == 200, first.text
    second = _put(
        client,
        body=key_body(public_key=pk3, share_privkey_wrapped=w3),
        prev_updated_at=first.json()["updated_at"],
    )
    assert second.status_code == 200, second.text

    history = _history(client)
    assert [h["recipient_key_id"] for h in history] == [fingerprint(pk2), fingerprint(pk1)]
    assert history[0]["public_key"] == pk2 and history[0]["share_privkey_wrapped"] == w2
    assert history[1]["public_key"] == pk1 and history[1]["share_privkey_wrapped"] == w1


def test_a_rotation_without_a_new_private_wrap_is_refused(client, seed):
    pk1, _w1, updated_at = _setup(client, seed)
    pk2 = b64url(bytes(range(32, 64)))

    refused = _put(client, body=key_body(public_key=pk2), prev_updated_at=updated_at)
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"] == {"code": "share_key_wrap_required"}
    assert _key(client)["public_key"] == pk1
    assert _history(client) == []


def test_the_same_key_again_is_not_a_rotation(client, seed):
    pk1, _w1, updated_at = _setup(client, seed)
    w1b = _w(180)

    again = _put(
        client,
        body=key_body(public_key=pk1, share_privkey_wrapped=w1b),
        prev_updated_at=updated_at,
    )
    assert again.status_code == 200, again.text
    assert again.json()["public_key"] == pk1
    assert again.json()["previous_public_key"] is None
    assert _key(client)["share_privkey_wrapped"] == w1b
    assert _history(client) == []


def test_a_stale_prev_updated_at_refuses_the_rotation(client, seed):
    pk1, _w1, _updated_at = _setup(client, seed)
    pk2, w2 = b64url(bytes(range(32, 64))), _w(60)

    stale = _put(
        client,
        body=key_body(public_key=pk2, share_privkey_wrapped=w2),
        prev_updated_at="2020-01-01T00:00:00+00:00",
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == {"code": "account_key_conflict"}
    assert _key(client)["public_key"] == pk1
    assert _history(client) == []


def test_the_history_is_per_account(client, seed):
    _pk1, _w1, updated_at = _setup(client, seed)
    pk2, w2 = b64url(bytes(range(32, 64))), _w(60)
    assert _put(
        client, body=key_body(public_key=pk2, share_privkey_wrapped=w2), prev_updated_at=updated_at
    ).status_code == 200

    act_as(seed.user())
    assert _history(client) == []


def test_a_rotation_back_to_a_known_key_updates_its_history_row(client, seed):
    pk1, _w1, updated_at = _setup(client, seed)
    pk2, w2 = b64url(bytes(range(32, 64))), _w(60)
    w1b, w2b = _w(180), _w(240)

    to_pk2 = _put(
        client, body=key_body(public_key=pk2, share_privkey_wrapped=w2), prev_updated_at=updated_at
    )
    assert to_pk2.status_code == 200, to_pk2.text
    back_to_pk1 = _put(
        client,
        body=key_body(public_key=pk1, share_privkey_wrapped=w1b),
        prev_updated_at=to_pk2.json()["updated_at"],
    )
    assert back_to_pk1.status_code == 200, back_to_pk1.text
    # Rotating away from pk1 a second time: the pair that leaves is (pk1, w1b),
    # so the known pk1 row of the history takes the newer wrap. The pk2 row
    # still holds (pk2, w2), the pair that left when pk1 came back.
    to_pk2_again = _put(
        client,
        body=key_body(public_key=pk2, share_privkey_wrapped=w2b),
        prev_updated_at=back_to_pk1.json()["updated_at"],
    )
    assert to_pk2_again.status_code == 200, to_pk2_again.text
    history = {h["recipient_key_id"]: h for h in _history(client)}
    assert history[fingerprint(pk1)]["share_privkey_wrapped"] == w1b
    assert history[fingerprint(pk2)]["share_privkey_wrapped"] == w2

    # Rotating away from pk2 a second time: the known pk2 row takes (pk2, w2b).
    w1c = _w(20)
    back_to_pk1_again = _put(
        client,
        body=key_body(public_key=pk1, share_privkey_wrapped=w1c),
        prev_updated_at=to_pk2_again.json()["updated_at"],
    )
    assert back_to_pk1_again.status_code == 200, back_to_pk1_again.text

    history = {h["recipient_key_id"]: h for h in _history(client)}
    assert set(history) == {fingerprint(pk1), fingerprint(pk2)}
    assert history[fingerprint(pk1)]["share_privkey_wrapped"] == w1b
    assert history[fingerprint(pk2)]["share_privkey_wrapped"] == w2b
