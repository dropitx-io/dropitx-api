-- 15_share_grant_snapshots.sql
-- Stage 3 sharing: a grant pins one version of its item (NEX-138, D1). The
-- live-database twin is migrations/018_share_grant_snapshots.sql, byte-equal
-- apart from its header.

-- =========================================================================
-- Stage 3 sharing: a grant pins one version of its item (NEX-138, D1)
-- =========================================================================
-- D1: a shared note stays as it was when it was shared. The grant row now
-- stores the container copy, the revision, the wrap, recipient_key_id,
-- sender_public_key and the idempotency key (request_id) together, so the
-- read answers that fixed version no matter how often the owner saves after.
-- The read route no longer joins vault_items: a delete ends the shares (the
-- trigger below, already there since 017), and a revoked grant answers 404.
--
-- The stored copy counts against the sharer's storage (term h of
-- account_storage_used below); a revoke or a delete frees it in the same
-- statement that ends the share.
--
-- Safe to run twice: functions are replaced, the trigger is dropped and made
-- again, ALTERs are IF NOT EXISTS, indexes are IF NOT EXISTS, the constraint
-- is checked before it is added, and the legacy update finds nothing the
-- second time.
--
-- Production holds 0 shares (read-only count, 31/12/2026), so the grants this
-- migration ends are test rows only. No backfill is possible anyway: a
-- wrap-only grant never carried the version it was made on.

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

ALTER TABLE vault_item_keys
    ADD COLUMN IF NOT EXISTS revision INTEGER CHECK (revision IS NULL OR revision >= 1),
    ADD COLUMN IF NOT EXISTS blob BYTEA,
    ADD COLUMN IF NOT EXISTS recipient_key_id TEXT
        CHECK (recipient_key_id IS NULL OR recipient_key_id ~ '^[A-Za-z0-9_-]{22}$'),
    ADD COLUMN IF NOT EXISTS sender_public_key TEXT
        CHECK (sender_public_key IS NULL OR sender_public_key ~ '^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$'),
    ADD COLUMN IF NOT EXISTS request_id TEXT
        CHECK (request_id IS NULL OR length(request_id) BETWEEN 1 AND 128);

-- Grants from before the snapshot (wrap-only; the live-following read they
-- were made for is gone) end here. Owners share again under the new rules.
-- Only a row that lacks its snapshot ends: applying the file again must not
-- touch the grants made after it.
UPDATE vault_item_keys SET status = 'revoked', revoked_at = now()
WHERE status = 'active'
  AND (blob IS NULL OR revision IS NULL OR recipient_key_id IS NULL OR sender_public_key IS NULL);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'vault_item_keys_snapshot_shape') THEN
        ALTER TABLE vault_item_keys ADD CONSTRAINT vault_item_keys_snapshot_shape CHECK (
            status <> 'active'
            OR (blob IS NOT NULL
                AND revision IS NOT NULL
                AND recipient_key_id IS NOT NULL
                AND sender_public_key IS NOT NULL)
        );
    END IF;
END $$;

-- An idempotent retry replays its own first grant; nothing else matches.
CREATE UNIQUE INDEX IF NOT EXISTS vault_item_keys_request_id
    ON vault_item_keys (granter_id, request_id) WHERE request_id IS NOT NULL;

-- The old 7-argument grant function is dropped, not replaced: a CREATE OR
-- REPLACE with new arguments would leave both.
DROP FUNCTION IF EXISTS vault_grant_item(TEXT, UUID, UUID, TEXT, TEXT, INTEGER, INTEGER);

-- One new share, counted and written in one transaction. The account lock is
-- the one vault_put_item and vault_delete_item take, so a save cannot slip
-- between the revision check and the copy, and two grants of one sharer
-- cannot both take the last place. The sender's and the recipient's key rows
-- are read under a lock, so a rotation cannot slip between the check and the
-- insert. Statuses: created | replayed (id, grant_status: the first grant
-- with its real status, revoked included) | request_id_conflict |
-- sender_key_missing | sender_key_changed | recipient_key_changed |
-- revision_conflict (revision: the live one) | not_found | exists |
-- limit_total | limit_per_recipient | storage_limit (used_bytes,
-- limit_bytes). A refusal writes nothing.
CREATE OR REPLACE FUNCTION vault_grant_item(
    p_user_id TEXT,
    p_vault_id UUID,
    p_item_id UUID,
    p_recipient_id TEXT,
    p_revision INTEGER,
    p_sender_public_key TEXT,
    p_recipient_key_id TEXT,
    p_wrap TEXT,
    p_request_id TEXT,
    p_max_total INTEGER,
    p_max_per_recipient INTEGER
) RETURNS JSONB AS $$
DECLARE
    v_total INTEGER;
    v_to_recipient INTEGER;
    v_id UUID;
    v_live_revision INTEGER;
    v_blob BYTEA;
    v_sender_key TEXT;
    v_recipient_key TEXT;
    v_grow BIGINT;
    v_used BIGINT;
    v_limit BIGINT;
    v_first vault_item_keys%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    PERFORM 1 FROM vaults WHERE id = p_vault_id AND user_id = p_user_id FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
    END IF;
    SELECT revision, blob INTO v_live_revision, v_blob
    FROM vault_items WHERE vault_id = p_vault_id AND id = p_item_id AND NOT deleted;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
    END IF;

    -- A repeated request_id returns the first grant with its real status
    -- (revoked included); anything different about the repeat is a conflict.
    SELECT * INTO v_first FROM vault_item_keys
    WHERE granter_id = p_user_id AND request_id = p_request_id
    LIMIT 1;
    IF FOUND THEN
        IF v_first.item_id = p_item_id AND v_first.recipient_id = p_recipient_id
           AND v_first.revision = p_revision AND v_first.wrap = p_wrap THEN
            RETURN jsonb_build_object('status', 'replayed', 'id', v_first.id,
                'grant_status', v_first.status);
        END IF;
        RETURN jsonb_build_object('status', 'request_id_conflict');
    END IF;

    -- The sender's current key, locked: the stored sender_public_key is the
    -- key that holds when the share is made, so the recipient never has to
    -- look it up later.
    SELECT public_key INTO v_sender_key FROM account_keys
    WHERE user_id = p_user_id FOR SHARE;
    IF v_sender_key IS NULL THEN
        RETURN jsonb_build_object('status', 'sender_key_missing');
    END IF;
    IF v_sender_key <> p_sender_public_key THEN
        RETURN jsonb_build_object('status', 'sender_key_changed');
    END IF;

    -- The recipient's current key, locked, by fingerprint: a wrap made for
    -- the key the sender saw is refused when a rotation slipped in before
    -- the insert, so no share is ever stored under a key the recipient no
    -- longer holds. (A NULL key cannot happen here — the route resolved the
    -- recipient first — but refuse anyway, the same answer.)
    SELECT public_key INTO v_recipient_key FROM account_keys
    WHERE user_id = p_recipient_id FOR SHARE;
    IF v_recipient_key IS NULL
       OR share_key_fingerprint(v_recipient_key) <> p_recipient_key_id THEN
        RETURN jsonb_build_object('status', 'recipient_key_changed');
    END IF;

    PERFORM 1 FROM vault_item_keys
    WHERE vault_id = p_vault_id AND item_id = p_item_id
      AND recipient_id = p_recipient_id AND status = 'active';
    IF FOUND THEN
        RETURN jsonb_build_object('status', 'exists');
    END IF;

    SELECT count(*), count(*) FILTER (WHERE recipient_id = p_recipient_id)
    INTO v_total, v_to_recipient
    FROM vault_item_keys WHERE granter_id = p_user_id AND status = 'active';
    IF v_to_recipient >= p_max_per_recipient THEN
        RETURN jsonb_build_object('status', 'limit_per_recipient');
    END IF;
    IF v_total >= p_max_total THEN
        RETURN jsonb_build_object('status', 'limit_total');
    END IF;

    -- The claimed revision must be the live one: those are the bytes the
    -- grant stores.
    IF p_revision IS DISTINCT FROM v_live_revision THEN
        RETURN jsonb_build_object('status', 'revision_conflict', 'revision', v_live_revision);
    END IF;

    -- Quota: the snapshot is the sharer's stored byte; at the limit exactly
    -- is allowed (the same rule as vault_put_item).
    v_grow := octet_length(v_blob) + vault_row_overhead_bytes();
    v_used := account_storage_used(p_user_id);
    v_limit := account_storage_limit(p_user_id);
    IF v_used + v_grow > v_limit THEN
        RETURN jsonb_build_object(
            'status', 'storage_limit', 'used_bytes', v_used, 'limit_bytes', v_limit
        );
    END IF;

    INSERT INTO vault_item_keys
        (vault_id, item_id, granter_id, recipient_id, wrap, blob, revision,
         recipient_key_id, sender_public_key, request_id)
    VALUES
        (p_vault_id, p_item_id, p_user_id, p_recipient_id, p_wrap, v_blob, v_live_revision,
         p_recipient_key_id, p_sender_public_key, p_request_id)
    RETURNING id INTO v_id;
    RETURN jsonb_build_object('status', 'created', 'id', v_id);
END;
$$ LANGUAGE plpgsql;

-- Deleting an item ends its shares and frees their stored copies in the same
-- statement. A restore does not bring them back: the owner shares again.
CREATE OR REPLACE FUNCTION vault_items_end_shares()
RETURNS TRIGGER AS $$
BEGIN
    UPDATE vault_item_keys SET status = 'revoked', revoked_at = now(), blob = NULL
    WHERE vault_id = NEW.vault_id AND item_id = NEW.id AND status = 'active';
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS vault_items_end_shares ON vault_items;
CREATE TRIGGER vault_items_end_shares
    AFTER UPDATE OF deleted ON vault_items
    FOR EACH ROW WHEN (NEW.deleted AND NOT OLD.deleted)
    EXECUTE FUNCTION vault_items_end_shares();

-- Shares of items deleted before the trigger existed, now freeing the copy.
UPDATE vault_item_keys k SET status = 'revoked', revoked_at = now(), blob = NULL
FROM vault_items i
WHERE i.vault_id = k.vault_id AND i.id = k.item_id AND i.deleted AND k.status = 'active';

-- account_storage_used — 10's definition plus the sharer's grant rows (h).
-- Rules a–g are 10's, unchanged. h: every grant row costs its stored
-- snapshot plus the fixed row overhead, revoked rows included — a revoke
-- frees the copy, the row remains (the same rule that counts tombstones).
-- This replaces 10's function: applying 10 again after this file would drop
-- rules g and h, so a live database applies the files in order, once.
CREATE OR REPLACE FUNCTION account_storage_used(p_user_id TEXT)
RETURNS BIGINT AS $$
    SELECT COALESCE((
        SELECT COALESCE(SUM(s.file_size), 0)::BIGINT
        FROM shares s
        WHERE s.user_id = p_user_id
          AND NOT EXISTS (SELECT 1 FROM share_files sf WHERE sf.share_id = s.id)
          AND NOT COALESCE(s.burned, false)
          AND NOT (COALESCE(s.one_time_download, false)
                   AND COALESCE(s.download_count, 0) >= 1)
    ) + (
        SELECT COALESCE(SUM(sf.file_size), 0)::BIGINT
        FROM share_files sf
        JOIN shares s ON s.id = sf.share_id
        WHERE s.user_id = p_user_id
    ) + (
        SELECT COALESCE(SUM(COALESCE(sv.file_size, octet_length(sv.content_text), 0)), 0)::BIGINT
        FROM share_versions sv
        JOIN shares s ON s.slug = sv.share_slug
        WHERE s.user_id = p_user_id
    ) + (
        SELECT COALESCE(SUM(octet_length(sr.content)), 0)::BIGINT
        FROM share_revisions sr
        JOIN shares s ON s.id = sr.share_id
        WHERE s.user_id = p_user_id
    ) + (
        SELECT COALESCE(SUM(iu.file_size), 0)::BIGINT
        FROM image_uploads iu
        WHERE iu.user_id = p_user_id
    ) + (
        SELECT COALESCE(SUM(fru.file_size), 0)::BIGINT
        FROM file_request_uploads fru
        JOIN file_requests fr ON fr.id = fru.file_request_id
        WHERE fr.user_id = p_user_id
    ) + (
        SELECT COALESCE(SUM(COALESCE(vi.size_bytes, 0) + vault_row_overhead_bytes()), 0)::BIGINT
        FROM vault_items vi
        JOIN vaults v ON v.id = vi.vault_id
        WHERE v.user_id = p_user_id
    ) + (
        SELECT COALESCE(
            SUM(COALESCE(octet_length(vik.blob), 0) + vault_row_overhead_bytes()), 0
        )::BIGINT
        FROM vault_item_keys vik
        WHERE vik.granter_id = p_user_id
    ), 0);
$$ LANGUAGE sql STABLE;
