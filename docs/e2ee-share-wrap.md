# DXE1 share wrap, version 1 — how two accounts wrap one shared note's key

Status: contract for the vault item share (NEX-138), decided 2 January 2027
by the dropitx owner's lead session (with an independent format review).
Owner of changes: the dropitx maintainers. Do not change a byte layout or a
constant in a PR without a new version number and the maintainers' written
OK. Implementations: the web app (`lib/crypto/`) and the CLI (`src/crypto/`)
— the same pair that implements DXE1 (`docs/e2ee-dxe1.md` in the web
repository, the fixed Stage 1 contract this format builds on). The API
stores wraps opaque; this repository holds this document because it owns the
storage contract. Test vectors: `e2ee-share-wrap-vectors.json` beside this
file, replayed by `tests/test_share_wrap_vectors.py`.

## 1. What it is

A share grant gives one account read access to **one version** of one vault
item (D1: a shared note stays as it was when it was shared). The grant row
stores the wrap and a copy of the container's bytes together; the recipient
opens the copy with the wrap. A newer version reaches the recipient only by
revoking and sharing again.

## 2. The construction

```
dh   = X25519(sk_sender_share, pk_recipient_share)     refuse an all-zero dh
kek  = HKDF-SHA256(ikm = dh, salt = 32 zero bytes,
                   info = "DXE1 share wrap" || pk_sender(32) || pk_recipient(32), L = 32)
aad  = "DXE1 wrap share" || SHA-256(container)(32) || item_id(16 raw UUID bytes) || u32be(revision)
wrap = iv(12 random) || AES-256-GCM(kek, iv, DEK, aad)  60 bytes, 80 base64url characters
```

- Fixed keys on both sides, no one-time key: the same two people derive the
  same `dh` in both directions, and the keys in the `info` make the wrap
  answer only when opened by the right pair — without them, the server could
  hand a wrap back to its sender as if the other person had shared it.
- `SHA-256(container)` in the aad: one wrap opens exactly one container (the
  same binding DXE1 gives the owner's `dek_wrapped_owner`).
- `item_id` and `revision` in the aad: the server cannot show a right note
  under a wrong item or a wrong revision.
- The DEK is the item version's data key, one per save (DXE1 §1), so wrap
  and container copy are bound implicitly as well.
- **The salt is 32 zero bytes** — equal to HKDF's empty salt. This is the
  one written exception to `docs/e2ee-dxe1.md` §2 ("every HKDF uses the
  account salt"): the recipient has no access to the sender's account salt,
  and putting it into the A2 key lookup would grow that route's contract for
  nothing. The DH result is the input keying material; the keys are in the
  info.
- The iv is 12 random bytes (CSPRNG), one wrap per random draw, per DXE1 §2
  and §4.

## 3. Primitives

Everything of DXE1 §2 applies (AES-256-GCM, PBKDF2, HKDF, SHA-256; Web
Crypto only, no third-party library), plus:

- **X25519** (RFC 7748), the Secure Curves addition to the Web Cryptography
  API. Available in Chrome and Edge since 133, Firefox since 129, Safari
  since 17; in Node.js the `webcrypto` X25519 exists since v20 and is stable
  from v20.19.3 — the CLI's CI versions (20 and 22) both have it. The
  reference implementation that generated the committed vectors is Python
  `cryptography`, which refuses a low-order point outright.
- **Refuse an all-zero dh** (RFC 7748 §6.1): a low-order public key — the
  all-zero key is the identity point — makes every peer derive the same
  constant secret. The API refuses low-order keys at the lookup and at the
  grant; a client must still refuse an all-zero `dh` before deriving (Web
  Crypto does not raise on it; the Python reference does).
- **Key import form**: Web Crypto does not import a raw X25519 private key
  (`importKey('raw')` is public-only for X25519). The 32-byte scalar that
  `share_privkey_wrapped` stores is imported as **pkcs8** (or as a JWK with
  `kty: OKP, crv: X25519`); public keys import as raw.

## 4. Keys, ids, and what the server stores

- The **sender's share key** is the long-term pair whose private half is
  wrapped under the account's master key (`account_keys.share_privkey_wrapped`)
  and whose public half the API serves (`GET /users/{username}/share-key`).
- **`recipient_key_id`** = base64url of the first 16 bytes of SHA-256 over
  the canonical 43-character public-key string (22 characters, no padding).
  The sender pins the id of the key it wrapped for; the server compares it
  against the recipient's current key inside the grant transaction, under a
  row lock — a rotation that slipped in between answers 409
  `recipient_key_changed`, so no share is ever stored under a key the
  recipient no longer holds.
- The create request also carries **`sender_public_key`**; the server checks
  it is the sender's current key (409 `sender_key_changed`; a sender without
  a share key: 409 `sender_key_missing`) and stores it with the share, so
  the recipient never has to look the sender's key up by username later —
  each opening costs no rate-limited request, and a share keeps opening
  across any number of sender rotations.
- An idempotency key (`request_id`) rides with the create: the same item,
  recipient, revision and wrap return the first grant with its real status
  (revoked included); anything different is 409 `request_id_conflict`.
- The grant row stores: the container copy, the revision, the wrap,
  `recipient_key_id`, `sender_public_key`, `request_id`. The copy counts
  against the sharer's storage (413 `storage_limit` at the plan's edge,
  exactly-at allowed); a revoke or a delete frees it in the same statement
  that ends the share.
- `GET /share-grants/{id}/item` answers `{item_id, revision,
  sender_public_key, recipient_key_id, blob, wrap}` — the pinned version,
  never the live item — and always `no-store`.

## 5. Key changes

- **Sender rotates after sharing:** the stored `sender_public_key` still
  opens the share (the recipient's client imports it directly from the
  grant answer). New shares use the new key; a cached old one answers 409
  `sender_key_changed`.
- **Recipient rotates after receiving:** the share was wrapped for the old
  key. When the public key changes, the old pair (public key and wrapped
  private key) moves into the account's key history
  (`GET /api/account/share-key/history`, readable only by the account
  itself, found by `recipient_key_id`), in the same transaction as the
  rotation, with no limit of one step back. Every device can therefore pull
  the matching old private key (it opens under the master key, which never
  changes) and keep opening every share it ever received. A rotation that
  does not carry a new wrapped private key is refused (400) instead of
  leaving a public key no device can open.
- **Sharer's window:** a recipient that rotated twice before opening a
  share still finds both old pairs in its history — the share keeps
  opening. To send a newer version: revoke, then share again.

## 6. What this format does not give (said openly)

- **No forward secrecy.** A stolen sender or recipient share private key
  opens every share made for it, or made with it — past and future. The
  master key already reads every note of its account; a one-time key would
  add machinery (HPKE) that Web Crypto does not offer, for little gain here.
- **The server hands out the public keys.** Until people can compare keys,
  a dishonest server could put its own key in between and read a share it
  handed out. Before sharing is switched on for anyone but the owner, the
  client must remember the first key it saw for each person, warn on a
  change, and offer a short code to compare — its own task, not this
  format's.
- **A revoke cannot be taken back.** Someone who already opened a share
  holds the container and the DEK; ending the grant stops the next pull,
  not the copy already read.
