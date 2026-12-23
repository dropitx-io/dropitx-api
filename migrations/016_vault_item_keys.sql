-- 016_vault_item_keys.sql
-- Stage 3 sharing: read-only grants of one vault item to one recipient.
-- The same idempotent SQL as infra/init/13_vault_item_keys.sql, byte-equal
-- apart from this header: infra/init runs only on an empty data directory,
-- so a live database gets this patch applied by hand before the deploy that
-- ships it.

-- =========================================================================
-- Stage 3 sharing: read-only grants of one vault item to one recipient
-- =========================================================================
-- The sender's client wraps the item's data key for the recipient's share
-- public key (X25519 + HKDF + AEAD; 60 bytes, the same shape as every other
-- wrap) and posts that opaque blob here. The server stores it and nothing
-- else: no plaintext column exists. status is 'active' or 'revoked'; a
-- revoke stops the recipient's next pull (advisory until a DEK rotation
-- ships — a recipient may hold plaintext already read).
CREATE TABLE IF NOT EXISTS vault_item_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    vault_id UUID NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    granter_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    recipient_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    item_id UUID NOT NULL,
    wrap TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at TIMESTAMPTZ,
    CONSTRAINT vault_item_keys_item_fk FOREIGN KEY (vault_id, item_id)
        REFERENCES vault_items (vault_id, id) ON DELETE CASCADE,
    CONSTRAINT vault_item_keys_no_self_grant CHECK (granter_id <> recipient_id),
    CONSTRAINT vault_item_keys_wrap_shape CHECK (wrap ~ '^[A-Za-z0-9_-]{80}$'),
    CONSTRAINT vault_item_keys_revoked_pairing CHECK (
        (status = 'active' AND revoked_at IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS vault_item_keys_one_active_per_recipient
    ON vault_item_keys (vault_id, item_id, recipient_id) WHERE status = 'active';
