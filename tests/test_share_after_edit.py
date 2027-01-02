"""Live-DB test: a shared note keeps opening after its owner saves edits (NEX-138).

A grant pins one version (D1): the create stores the wrap and a copy of the
container's bytes together, so the recipient's read answers the shared
version with its own data key however often the owner saves after. Sharing
the same item again while the grant stands is refused. The containers are
real DXE1 (docs/e2ee-dxe1.md sections 4 and 5, in the web repository); the
wrap here is a stand-in KEK wrap bound to no container — what the two
clients really build is the DXE1 share wrap (docs/e2ee-share-wrap.md,
committed in this PR).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tests.conftest import act_as, unique_ip
from tests.test_share_grants import _recipient_with_key, b64url, create_vault, grant

SHARE_CONTEXT = b"test stand-in share wrap"


def seal(data_key: bytes, item_id: str, content: bytes) -> bytes:
    """A one-chunk DXE1 container."""
    meta = json.dumps(
        {"v": 1, "id": item_id, "name": "note.md", "mime": "text/markdown", "kind": "text"}
    ).encode()
    plain = struct.pack(">I", len(meta)) + meta + content
    header = b"DXE1" + struct.pack(">IQ", 1_048_576, len(plain))
    iv = os.urandom(12)
    sealed = iv + AESGCM(data_key).encrypt(iv, plain, header + struct.pack(">IB", 0, 1))
    return header + struct.pack(">I", len(sealed)) + sealed


def open_container(data_key: bytes, container: bytes) -> bytes:
    """The content of a one-chunk DXE1 container; InvalidTag under another data key."""
    header, iv, sealed = container[:16], container[20:32], container[32:]
    plain = AESGCM(data_key).decrypt(iv, sealed, header + struct.pack(">IB", 0, 1))
    (meta_len,) = struct.unpack(">I", plain[:4])
    return plain[4 + meta_len :]


def wrap(kek: bytes, data_key: bytes, context: bytes) -> str:
    iv = os.urandom(12)
    return b64url(iv + AESGCM(kek).encrypt(iv, data_key, context))


def unwrap(kek: bytes, wrapped: str, context: bytes) -> bytes:
    raw = base64.urlsafe_b64decode(wrapped + "=" * (-len(wrapped) % 4))
    return AESGCM(kek).decrypt(raw[:12], raw[12:], context)


def save(client, vault_id, item_id, container, data_key, item_wrap_key, expected_revision):
    context = b"DXE1 wrap item" + hashlib.sha256(container).digest()
    return client.put(
        f"/api/vaults/{vault_id}/items/{item_id}",
        files={"file": ("item.dxe", container, "application/octet-stream")},
        data={
            "dek_wrapped": wrap(item_wrap_key, data_key, context),
            "expected_revision": str(expected_revision),
        },
        headers=unique_ip(),
    )


def test_a_shared_note_still_opens_after_the_owner_edits_it(client, seed):
    item_wrap_key, share_kek = os.urandom(32), os.urandom(32)
    data_keys = [os.urandom(32) for _ in range(4)]
    texts = [
        b"# Note\n\nversion 1\n",
        b"# Note\n\nversion 2, edited\n",
        b"# Note\n\nversion 3, edited again\n",
        b"# Note\n\nversion 4\n",
    ]

    owner = seed.user()
    act_as(owner)
    vault_id = create_vault(client)["id"]
    item_id = str(uuid.uuid4())
    recipient, recipient_name = _recipient_with_key(client, seed)

    # 1. The owner stores version 1 and shares it with a wrap of data key 1.
    act_as(owner)
    version_1 = seal(data_keys[0], item_id, texts[0])
    stored = save(client, vault_id, item_id, version_1, data_keys[0], item_wrap_key, 0)
    assert stored.status_code == 201, stored.text
    shared = grant(
        client, vault_id, item_id, recipient_name, wrap=wrap(share_kek, data_keys[0], SHARE_CONTEXT)
    )
    assert shared.status_code == 201, shared.text
    grant_url = f"/api/share-grants/{shared.json()['id']}/item"

    # 2. The recipient reads the share and opens version 1.
    act_as(recipient)
    before = client.get(grant_url, headers=unique_ip())
    assert before.status_code == 200, before.text
    assert before.json()["revision"] == 1
    key = unwrap(share_kek, before.json()["wrap"], SHARE_CONTEXT)
    assert open_container(key, base64.b64decode(before.json()["blob"])) == texts[0]

    # 3. The owner saves three more versions, each sealed with a new data key.
    act_as(owner)
    for revision, (dk, text) in enumerate(zip(data_keys[1:], texts[1:]), start=2):
        edited = save(client, vault_id, item_id, seal(dk, item_id, text), dk, item_wrap_key, revision - 1)
        assert edited.status_code == 200, edited.text
        assert edited.json()["revision"] == revision

    # 4. The recipient still opens the shared version, and only that one.
    act_as(recipient)
    after = client.get(grant_url, headers=unique_ip())
    assert after.status_code == 200, after.text
    body = after.json()
    assert body["revision"] == 1
    assert body["item_id"] == item_id
    blob = base64.b64decode(body["blob"])
    assert blob == version_1
    assert unwrap(share_kek, body["wrap"], SHARE_CONTEXT) == data_keys[0]

    # 5. Sharing again while the grant stands is refused.
    act_as(owner)
    again = grant(
        client, vault_id, item_id, recipient_name, wrap=wrap(share_kek, data_keys[1], SHARE_CONTEXT)
    )
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == {"code": "grant_exists"}
