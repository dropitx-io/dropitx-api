"""The DXE1 share wrap vectors, replayed (NEX-138).

docs/e2ee-share-wrap-vectors.json carries one wrap that must open and five
that must fail: keys swapped in the HKDF info, another container, another
item, another revision, and an all-zero dh. The server stores the wrap
opaque — this test is the reference side: what the two clients build must
give exactly these answers. Python `cryptography` refuses a low-order point
at the X25519 exchange itself; a Web Crypto client derives the all-zero
secret and must refuse it before deriving the key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VECTORS = json.loads((Path(__file__).resolve().parent.parent / "docs" / "e2ee-share-wrap-vectors.json").read_text())

INFO_LABEL = b"DXE1 share wrap"
AAD_LABEL = b"DXE1 wrap share"


def _b64url(raw: str) -> bytes:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def _kek(dh: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"\x00" * 32, info=info).derive(dh)


def _dh(sk: bytes, pk: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(sk).exchange(X25519PublicKey.from_public_bytes(pk))


def _aad(vectors: dict, container: bytes, item_id: str, revision: int) -> bytes:
    return (
        AAD_LABEL
        + hashlib.sha256(container).digest()
        + bytes.fromhex(item_id.replace("-", ""))
        + struct.pack(">I", revision)
    )


def _open(kek: bytes, wrap: bytes, aad: bytes) -> bytes:
    return AESGCM(kek).decrypt(wrap[:12], wrap[12:], aad)


def test_the_wrap_opens_to_the_data_key_on_both_sides():
    inputs = VECTORS["inputs"]
    pks = VECTORS["public_keys"]
    container = base64.b64decode(VECTORS["container"]["b64"])
    assert hashlib.sha256(container).hexdigest() == VECTORS["container"]["sha256_hex"]

    item_id, revision = inputs["item_id"], inputs["revision"]
    aad = _aad(VECTORS, container, item_id, revision)
    wrap = _b64url(VECTORS["must_open"]["wrap"])

    dh_sender = _dh(_b64url(inputs["sk_sender_share"]), _b64url(pks["recipient"]))
    dh_recipient = _dh(_b64url(inputs["sk_recipient_share"]), _b64url(pks["sender"]))
    assert dh_sender == dh_recipient
    info = INFO_LABEL + _b64url(pks["sender"]) + _b64url(pks["recipient"])
    kek = _kek(dh_sender, info)

    assert _open(kek, wrap, aad) == _b64url(VECTORS["must_open"]["opened_key"])
    assert _open(kek, wrap, aad) == _b64url(inputs["data_key"])

    # The server's stored recipient_key_id is the fingerprint of the key string.
    assert pks["recipient_key_id"] == base64.urlsafe_b64encode(
        hashlib.sha256(pks["recipient"].encode("ascii")).digest()[:16]
    ).rstrip(b"=").decode("ascii")


def _open_with(vectors: dict, override: dict) -> bytes:
    """Build the opening context the fail vector names, and open."""
    inputs = vectors["inputs"]
    pks = vectors["public_keys"]
    container = base64.b64decode(vectors["container"]["b64"])
    if "container_b64" in override:
        container = base64.b64decode(override["container_b64"])
    item_id = override.get("item_id", inputs["item_id"])
    revision = override.get("revision", inputs["revision"])
    info_pks = override.get("hkdf_info_pks", ["sender", "recipient"])
    order = {"sender": _b64url(pks["sender"]), "recipient": _b64url(pks["recipient"])}
    info = INFO_LABEL + order[info_pks[0]] + order[info_pks[1]]

    dh = _dh(_b64url(inputs["sk_recipient_share"]), _b64url(pks["sender"]))
    return _open(_kek(dh, info), _b64url(vectors["must_open"]["wrap"]), _aad(vectors, container, item_id, revision))


def test_the_fail_vectors_fail():
    for vector in VECTORS["must_fail"]:
        override = vector["open_with"]
        if "recipient_public_key" in override:
            # A low-order point: refused before any key is derived.
            with pytest.raises(ValueError):
                _dh(
                    _b64url(VECTORS["inputs"]["sk_recipient_share"]),
                    _b64url(override["recipient_public_key"]),
                )
            continue
        with pytest.raises(InvalidTag):
            _open_with(VECTORS, override)


def test_the_container_itself_opens_with_the_data_key():
    """The committed container is a real DXE1 one-chunk container."""
    container = base64.b64decode(VECTORS["container"]["b64"])
    data_key = _b64url(VECTORS["inputs"]["data_key"])
    header, chunk_len, iv, sealed = (
        container[:16],
        struct.unpack(">I", container[16:20])[0],
        container[20:32],
        container[32:],
    )
    assert header[:4] == b"DXE1"
    assert struct.unpack(">I", header[4:8])[0] == 1_048_576
    aad = header + struct.pack(">IB", 0, 1)
    plain = AESGCM(data_key).decrypt(iv, sealed, aad)
    (meta_len,) = struct.unpack(">I", plain[:4])
    meta = json.loads(plain[4 : 4 + meta_len])
    assert meta == VECTORS["container"]["meta"]
    assert plain[4 + meta_len :] == b"# Note\n\nshared text\n"
    assert 12 + len(plain) + 16 == chunk_len
