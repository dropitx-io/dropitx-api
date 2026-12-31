"""Live-DB test: a shared note must still open after its owner saves an edit (NEX-138).

A grant stores one wrap of the data key, made when the note was shared. Every
save seals the note with a new data key, and the recipient's read returns the
current blob with the stored wrap.

The containers are real DXE1 (docs/e2ee-dxe1.md sections 4 and 5, in the web
repository). No document says which keys make a share wrap, so a random
32-byte key stands in for whatever the two clients would agree on. The stand-in
wrap is bound to no container, so the only thing an edit changes for it is the
data key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import uuid

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from tests.conftest import act_as, unique_ip
from tests.test_share_grants import _recipient_with_key, b64url, create_vault, grant

SHARE_CONTEXT = b"test stand-in share wrap"


class SharedNoteDoesNotOpen(Exception):
    """Raised at step 4 only, so any other failure in this test is not the expected one."""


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


@pytest.mark.xfail(
    strict=True,
    raises=SharedNoteDoesNotOpen,
    reason=(
        "NEX-138: a grant keeps the data key of the version it was made on and every save "
        "uses a new one, so the recipient gets the new blob with the old wrap"
    ),
)
def test_a_shared_note_still_opens_after_the_owner_edits_it(client, seed):
    item_wrap_key, share_kek = os.urandom(32), os.urandom(32)
    data_key_1, data_key_2 = os.urandom(32), os.urandom(32)
    text_1, text_2 = b"# Note\n\nversion 1\n", b"# Note\n\nversion 2, edited\n"

    owner = seed.user()
    act_as(owner)
    vault_id = create_vault(client)["id"]
    item_id = str(uuid.uuid4())
    recipient, recipient_name = _recipient_with_key(client, seed)

    # 1. The owner stores version 1 and shares it with a wrap of data key 1.
    act_as(owner)
    version_1 = seal(data_key_1, item_id, text_1)
    stored = save(client, vault_id, item_id, version_1, data_key_1, item_wrap_key, 0)
    assert stored.status_code == 201, stored.text
    shared = grant(
        client, vault_id, item_id, recipient_name, wrap=wrap(share_kek, data_key_1, SHARE_CONTEXT)
    )
    assert shared.status_code == 201, shared.text
    grant_url = f"/api/share-grants/{shared.json()['id']}/item"

    # 2. The recipient reads the share and opens version 1.
    act_as(recipient)
    before = client.get(grant_url, headers=unique_ip())
    assert before.status_code == 200, before.text
    assert before.json()["revision"] == 1
    key = unwrap(share_kek, before.json()["wrap"], SHARE_CONTEXT)
    assert open_container(key, base64.b64decode(before.json()["blob"])) == text_1

    # 3. The owner stores version 2, sealed with data key 2.
    act_as(owner)
    version_2 = seal(data_key_2, item_id, text_2)
    edited = save(client, vault_id, item_id, version_2, data_key_2, item_wrap_key, 1)
    assert edited.status_code == 200, edited.text
    assert edited.json()["revision"] == 2

    # 4. The recipient reads the share again and must be able to open what comes back.
    act_as(recipient)
    after = client.get(grant_url, headers=unique_ip())
    assert after.status_code == 200, after.text

    # Sharing again does not replace the stored wrap.
    act_as(owner)
    again = grant(
        client, vault_id, item_id, recipient_name, wrap=wrap(share_kek, data_key_2, SHARE_CONTEXT)
    )
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == {"code": "grant_exists"}

    body = after.json()
    blob = base64.b64decode(body["blob"])
    key = unwrap(share_kek, body["wrap"], SHARE_CONTEXT)
    try:
        opened = open_container(key, blob)
    except InvalidTag:
        # Pin the cause first: version 2 came back, with the wrap of data key 1.
        assert body["revision"] == 2
        assert blob == version_2
        assert key == data_key_1
        assert open_container(data_key_2, blob) == text_2
        raise SharedNoteDoesNotOpen(
            "step 4: the share answered revision 2 with the wrap of data key 1; "
            f"a second share answered {again.status_code} {again.json()['detail']['code']}"
        ) from None
    assert opened in (text_1, text_2)
