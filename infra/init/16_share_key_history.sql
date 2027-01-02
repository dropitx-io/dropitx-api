-- 16_share_key_history.sql
-- Stage 3 sharing: the account's past share key pairs. The live-database twin is
-- migrations/019_share_key_history.sql, byte-equal apart from its header.

-- =========================================================================
-- Stage 3 sharing: the account's past share key pairs (NEX-138 §3)
-- =========================================================================
-- When PUT /api/account/key rotates the share public key, the old pair
-- (public key and wrapped private key) moves here in the same transaction,
-- so every share ever received stays openable on every device: the master
-- key never changes, so the old wraps keep opening. No limit of one step
-- back; a rotation back to a known key updates its row. Only the account
-- itself reads this table (GET /api/account/share-key/history).
--
-- recipient_key_id is share_key_fingerprint(public_key): the same 22-char
-- base64url value a sharer pins when wrapping for that key.
--
-- Safe to run twice: the table is IF NOT EXISTS and both functions are
-- replaced.

CREATE TABLE IF NOT EXISTS account_share_key_history (
    user_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    recipient_key_id TEXT NOT NULL CHECK (recipient_key_id ~ '^[A-Za-z0-9_-]{22}$'),
    public_key TEXT NOT NULL CHECK (public_key ~ '^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$'),
    share_privkey_wrapped TEXT NOT NULL CHECK (share_privkey_wrapped ~ '^[A-Za-z0-9_-]{80}$'),
    rotated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, recipient_key_id)
);

-- The 22-char base64url id of a canonical 43-char share public key:
-- base64url of the first 16 bytes of SHA-256 over the key string. The
-- digest is cut to 16 bytes BEFORE it is encoded, so the last character
-- carries only padding bits (base64 of a bytea is not a prefix code). Both
-- the rotation below and vault_grant_item compute the same value; the
-- snapshot file defines it too, so either file can apply first.
CREATE OR REPLACE FUNCTION share_key_fingerprint(p_public_key TEXT)
RETURNS TEXT AS $$
    SELECT left(
        translate(
            encode(substring(sha256(convert_to(p_public_key, 'UTF8')) FROM 1 FOR 16), 'base64'),
            '+/', '-_'
        ),
        22
    );
$$ LANGUAGE sql IMMUTABLE;

-- One rotation of the account's share key: the CAS guard on updated_at, the
-- history insert and the row update in one transaction, under the row lock.
-- The route (app/internal/e2ee.py) refuses a rotation that carries no new
-- wrapped private key before this runs. Statuses: rotated | conflict |
-- not_found. A stored pair with a NULL half (never written by this file's
-- route) has nothing to keep and moves nothing.
CREATE OR REPLACE FUNCTION account_share_key_rotate(
    p_user_id TEXT,
    p_prev_updated_at TIMESTAMPTZ,
    p_new_public_key TEXT,
    p_new_share_privkey_wrapped TEXT
) RETURNS JSONB AS $$
DECLARE
    v_row account_keys%ROWTYPE;
    v_updated_at TIMESTAMPTZ;
BEGIN
    SELECT * INTO v_row FROM account_keys WHERE user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
    END IF;
    IF v_row.updated_at <> p_prev_updated_at THEN
        RETURN jsonb_build_object('status', 'conflict');
    END IF;

    IF v_row.public_key IS NOT NULL AND v_row.share_privkey_wrapped IS NOT NULL THEN
        INSERT INTO account_share_key_history
            (user_id, recipient_key_id, public_key, share_privkey_wrapped, rotated_at)
        VALUES (
            p_user_id,
            share_key_fingerprint(v_row.public_key),
            v_row.public_key,
            v_row.share_privkey_wrapped,
            now()
        )
        ON CONFLICT (user_id, recipient_key_id) DO UPDATE
            SET share_privkey_wrapped = EXCLUDED.share_privkey_wrapped,
                rotated_at = now();
    END IF;

    v_updated_at := now();
    UPDATE account_keys SET
        public_key = p_new_public_key,
        previous_public_key = v_row.public_key,
        share_privkey_wrapped = p_new_share_privkey_wrapped,
        updated_at = v_updated_at
    WHERE user_id = p_user_id;

    RETURN jsonb_build_object('status', 'rotated', 'updated_at', v_updated_at);
END;
$$ LANGUAGE plpgsql;
