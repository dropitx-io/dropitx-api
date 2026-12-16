-- Encrypted vaults and sync (Stage 2): the vaults table, ciphertext-only vault
-- items with tombstones and a per-vault change number, the vault limit of a plan,
-- the vault bytes (plus a fixed per-row overhead) in account_storage_used(), and
-- the sync functions the API calls (vault_create, vault_put_item,
-- vault_delete_item, vault_changes).
-- The server stores and returns ciphertext only: a vault name is a DXE1
-- container or absent, and an item row has no plain-text column at all.
--
-- Additive and idempotent, like 01-09: only CREATE / ALTER ... ADD /
-- CREATE OR REPLACE, safe on a fresh database and when applied again by hand to
-- a live one. infra/init/ runs only on an empty data directory; a live database
-- gets migrations/012_vaults_sync.sql (the same SQL) applied by hand, after 011.

-- =========================================================================
-- plans.vault_limit — how many vaults an account may own (Free 1, Pro 10)
-- =========================================================================
-- Additive column; every existing row takes the default (1). Seeding is the
-- same deliberate upsert as 09: applying the file again re-states the limit.
ALTER TABLE plans ADD COLUMN IF NOT EXISTS vault_limit INTEGER NOT NULL DEFAULT 1
    CHECK (vault_limit >= 0);

INSERT INTO plans (id, name, storage_limit_bytes, vault_limit) VALUES
    ('free', 'Free', 1000000000, 1),
    ('pro', 'Pro', 5000000000, 10)
ON CONFLICT (id) DO UPDATE SET
    vault_limit = EXCLUDED.vault_limit;

-- =========================================================================
-- vaults — an encrypted second brain. The server never learns its name.
-- =========================================================================
-- name_ciphertext is a DXE1 container (or NULL: an unnamed vault) with the
-- data key wrapped to the owner in name_dek_wrapped (canonical base64url of 60
-- bytes = 80 characters). There is no plain-text name column. A vault is
-- deleted for real (ON DELETE CASCADE removes its items and frees their bytes).
-- change_seq is the vault's monotonic change counter: every change to an item
-- takes the next number, under this row's lock (see vault_put_item), so the
-- numbers are committed in order and a pull by cursor is exact.
CREATE TABLE IF NOT EXISTS vaults (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    name_ciphertext BYTEA,
    name_dek_wrapped TEXT,
    change_seq BIGINT NOT NULL DEFAULT 0 CHECK (change_seq >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT vaults_e2ee_ciphertext_only CHECK (
        (name_ciphertext IS NULL AND name_dek_wrapped IS NULL)
        OR (
            name_ciphertext IS NOT NULL
            AND name_dek_wrapped IS NOT NULL
            AND name_dek_wrapped ~ '^[A-Za-z0-9_-]{80}$'
            AND octet_length(name_ciphertext) BETWEEN 16 AND 4096
            AND substring(name_ciphertext FROM 1 FOR 4) = decode('44584531', 'hex')
        )
    )
);

CREATE INDEX IF NOT EXISTS idx_vaults_user_id ON vaults(user_id);

-- =========================================================================
-- vault_items — one encrypted record per row; ciphertext and counters only
-- =========================================================================
-- The row has no title, path, tag, link, mime type, language, preview or
-- extracted-text column and never will: everything the client knows about a
-- note lives inside the DXE1 container in `blob`. `id` is a client-made UUID
-- (opaque; a client must never derive it from a title or a path).
-- The blob lives in the row (bytea), not in the object store: one transaction
-- then holds the revision claim, the change number and the bytes, so a refused
-- or conflicting push leaves nothing behind and a delete frees the bytes in
-- the same statement. An item is capped at 10 MiB by the API.
-- deleted = true is a tombstone: the bytes are freed (blob and wrapped key
-- NULL, size 0), the revision and change number stay so other devices learn of
-- the delete. A tombstone is kept; its id can be written again from its
-- revision.
CREATE TABLE IF NOT EXISTS vault_items (
    vault_id UUID NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    id UUID NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    seq BIGINT NOT NULL CHECK (seq >= 1),
    deleted BOOLEAN NOT NULL DEFAULT false,
    enc_version SMALLINT NOT NULL DEFAULT 1 CHECK (enc_version = 1),
    dek_wrapped TEXT,
    blob BYTEA,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (vault_id, id),
    CONSTRAINT vault_items_e2ee_ciphertext_only CHECK (
        (
            deleted IS TRUE
            AND blob IS NULL
            AND dek_wrapped IS NULL
            AND size_bytes = 0
        ) OR (
            deleted IS FALSE
            AND blob IS NOT NULL
            AND dek_wrapped IS NOT NULL
            AND dek_wrapped ~ '^[A-Za-z0-9_-]{80}$'
            AND octet_length(blob) >= 16
            AND substring(blob FROM 1 FOR 4) = decode('44584531', 'hex')
            AND size_bytes = octet_length(blob)
        )
    )
);

-- One change number per item per vault: the pull cursor is exact.
CREATE UNIQUE INDEX IF NOT EXISTS idx_vault_items_vault_seq ON vault_items(vault_id, seq);

-- =========================================================================
-- Plan helpers
-- =========================================================================
CREATE OR REPLACE FUNCTION account_plan_id(p_user_id TEXT)
RETURNS TEXT AS $$
    SELECT COALESCE((SELECT ap.plan_id FROM account_plans ap WHERE ap.user_id = p_user_id), 'free');
$$ LANGUAGE sql STABLE;

-- A missing plan row falls back to the documented limits, as app/internal/storage.py does.
CREATE OR REPLACE FUNCTION account_vault_limit(p_user_id TEXT)
RETURNS INTEGER AS $$
    SELECT COALESCE(
        (SELECT p.vault_limit FROM plans p WHERE p.id = account_plan_id(p_user_id)),
        CASE account_plan_id(p_user_id) WHEN 'pro' THEN 10 ELSE 1 END
    );
$$ LANGUAGE sql STABLE;

CREATE OR REPLACE FUNCTION account_storage_limit(p_user_id TEXT)
RETURNS BIGINT AS $$
    SELECT COALESCE(
        (SELECT p.storage_limit_bytes FROM plans p WHERE p.id = account_plan_id(p_user_id)),
        CASE account_plan_id(p_user_id) WHEN 'pro' THEN 5000000000 ELSE 1000000000 END
    );
$$ LANGUAGE sql STABLE;

-- =========================================================================
-- account_storage_used — 09's definition plus the account's vault items (g)
-- =========================================================================
-- Rules a–f are 09's, unchanged. g: for every vault item row of the account's
-- vaults, its live bytes (a tombstone is 0) PLUS a fixed per-row overhead
-- (vault_row_overhead_bytes(), 512), tombstones included: a row costs the
-- database something even when its blob is gone, so a million tiny items or
-- tombstones cannot ride for free. NULL sizes count as 0. STABLE.
-- This replaces 09's function: applying 09 again after this file would drop
-- rule g, so a live database applies the files in order, once.
CREATE OR REPLACE FUNCTION vault_row_overhead_bytes()
RETURNS BIGINT AS $$
    SELECT 512::BIGINT;
$$ LANGUAGE sql IMMUTABLE;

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
    ), 0);
$$ LANGUAGE sql STABLE;


-- The same number, read under the account's vault lock: the quota gate of every
-- other storing path calls this one, so a check waits for a vault push that is
-- in flight for the same account and then sees its committed bytes. The lock is
-- the one vault_create / vault_put_item / vault_delete_item take. It lasts for
-- this call's transaction only: it orders the check after a running push, it
-- does not hold the account still until the caller's own write.
CREATE OR REPLACE FUNCTION account_storage_used_locked(p_user_id TEXT)
RETURNS BIGINT AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    RETURN account_storage_used(p_user_id);
END;
$$ LANGUAGE plpgsql;

-- =========================================================================
-- Sync functions. Every one takes the caller (p_user_id) and finds the vault
-- only through its owner: another account's vault answers exactly like one
-- that does not exist. The status they return is data, not an exception: a
-- refused write raises nothing and writes nothing.
-- =========================================================================

-- The metadata of one item (no blob, no wrapped key).
CREATE OR REPLACE FUNCTION vault_item_meta(p_item vault_items)
RETURNS JSONB AS $$
    SELECT jsonb_build_object(
        'id', p_item.id,
        'revision', p_item.revision,
        'seq', p_item.seq,
        'deleted', p_item.deleted,
        'enc_version', p_item.enc_version,
        'size_bytes', p_item.size_bytes,
        'created_at', p_item.created_at,
        'updated_at', p_item.updated_at
    );
$$ LANGUAGE sql IMMUTABLE;

-- Create a vault unless the plan's vault count is reached. The count and the
-- insert run under one per-account lock, so two racing creates cannot both
-- take the last slot.
CREATE OR REPLACE FUNCTION vault_create(
    p_user_id TEXT,
    p_name BYTEA DEFAULT NULL,
    p_name_dek_wrapped TEXT DEFAULT NULL
) RETURNS JSONB AS $$
DECLARE
    v_limit INTEGER;
    v_count INTEGER;
    v_id UUID;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    v_limit := account_vault_limit(p_user_id);
    SELECT count(*) INTO v_count FROM vaults WHERE user_id = p_user_id;
    IF v_count >= v_limit THEN
        RETURN jsonb_build_object(
            'status', 'vault_limit', 'vault_limit', v_limit, 'vault_count', v_count
        );
    END IF;
    INSERT INTO vaults (user_id, name_ciphertext, name_dek_wrapped)
    VALUES (p_user_id, p_name, p_name_dek_wrapped)
    RETURNING id INTO v_id;
    RETURN jsonb_build_object('status', 'ok', 'id', v_id);
END;
$$ LANGUAGE plpgsql;

-- Create or replace an item, compare-and-set on its revision.
--   p_expected_revision 0  = create (the id must not exist)
--   p_expected_revision N  = replace revision N (also a tombstone's: restores it)
-- Statuses: created | updated | conflict (item = the current metadata) |
-- item_not_found (expected > 0 but the id does not exist) | vault_not_found |
-- item_limit (item_limit, item_count: the vault already holds p_item_limit rows,
-- tombstones included) | storage_limit (used_bytes, limit_bytes). A refusal
-- writes nothing.
-- Lock order: the account's advisory lock, then the vault row. The vault row's
-- lock is what serialises the change numbers of one vault.
CREATE OR REPLACE FUNCTION vault_put_item(
    p_user_id TEXT,
    p_vault_id UUID,
    p_item_id UUID,
    p_expected_revision INTEGER,
    p_dek_wrapped TEXT,
    p_blob BYTEA,
    p_item_limit INTEGER DEFAULT 50000
) RETURNS JSONB AS $$
DECLARE
    v_vault vaults%ROWTYPE;
    v_cur vault_items%ROWTYPE;
    v_found BOOLEAN;
    v_old BIGINT := 0;
    v_new BIGINT := octet_length(p_blob);
    v_grow BIGINT;
    v_count INTEGER;
    v_used BIGINT;
    v_limit BIGINT;
    v_seq BIGINT;
    v_row vault_items%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    SELECT * INTO v_vault FROM vaults WHERE id = p_vault_id AND user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'vault_not_found');
    END IF;

    SELECT * INTO v_cur FROM vault_items WHERE vault_id = p_vault_id AND id = p_item_id;
    v_found := FOUND;
    IF v_found THEN
        IF p_expected_revision IS DISTINCT FROM v_cur.revision THEN
            RETURN jsonb_build_object('status', 'conflict', 'item', vault_item_meta(v_cur));
        END IF;
        v_old := v_cur.size_bytes;
    ELSIF p_expected_revision <> 0 THEN
        RETURN jsonb_build_object('status', 'item_not_found');
    END IF;

    -- Row cap: a new row (live or tombstone, they are rows all the same) is
    -- refused once the vault holds p_item_limit rows. Replacing or deleting an
    -- existing row never adds one. Nothing is written, not even a change number.
    IF NOT v_found THEN
        SELECT count(*) INTO v_count FROM vault_items WHERE vault_id = p_vault_id;
        IF v_count >= p_item_limit THEN
            RETURN jsonb_build_object(
                'status', 'item_limit', 'item_limit', p_item_limit, 'item_count', v_count
            );
        END IF;
    END IF;

    -- Quota: only a write that grows the account is checked (a shrink never
    -- fails). A new row also costs the fixed row overhead; a replace keeps its
    -- row. At the limit exactly is allowed.
    v_grow := v_new - v_old + CASE WHEN v_found THEN 0 ELSE vault_row_overhead_bytes() END;
    IF v_grow > 0 THEN
        v_used := account_storage_used(p_user_id);
        v_limit := account_storage_limit(p_user_id);
        IF v_used + v_grow > v_limit THEN
            RETURN jsonb_build_object(
                'status', 'storage_limit', 'used_bytes', v_used, 'limit_bytes', v_limit
            );
        END IF;
    END IF;

    v_seq := v_vault.change_seq + 1;
    UPDATE vaults SET change_seq = v_seq, updated_at = now() WHERE id = p_vault_id;
    IF v_found THEN
        UPDATE vault_items SET
            revision = v_cur.revision + 1, seq = v_seq, deleted = false,
            dek_wrapped = p_dek_wrapped, blob = p_blob, size_bytes = v_new,
            updated_at = now()
        WHERE vault_id = p_vault_id AND id = p_item_id
        RETURNING * INTO v_row;
    ELSE
        INSERT INTO vault_items (vault_id, id, revision, seq, dek_wrapped, blob, size_bytes)
        VALUES (p_vault_id, p_item_id, 1, v_seq, p_dek_wrapped, p_blob, v_new)
        RETURNING * INTO v_row;
    END IF;
    RETURN jsonb_build_object(
        'status', CASE WHEN v_found THEN 'updated' ELSE 'created' END,
        'item', vault_item_meta(v_row)
    );
END;
$$ LANGUAGE plpgsql;

-- Turn an item into a tombstone, compare-and-set on its revision. The bytes
-- are freed in the same statement. Deleting a tombstone at its current
-- revision answers deleted again without a new change number.
-- Statuses: deleted | already_deleted | conflict | item_not_found | vault_not_found.
CREATE OR REPLACE FUNCTION vault_delete_item(
    p_user_id TEXT,
    p_vault_id UUID,
    p_item_id UUID,
    p_expected_revision INTEGER
) RETURNS JSONB AS $$
DECLARE
    v_vault vaults%ROWTYPE;
    v_cur vault_items%ROWTYPE;
    v_seq BIGINT;
    v_row vault_items%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    SELECT * INTO v_vault FROM vaults WHERE id = p_vault_id AND user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'vault_not_found');
    END IF;

    SELECT * INTO v_cur FROM vault_items WHERE vault_id = p_vault_id AND id = p_item_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'item_not_found');
    END IF;
    IF p_expected_revision IS DISTINCT FROM v_cur.revision THEN
        RETURN jsonb_build_object('status', 'conflict', 'item', vault_item_meta(v_cur));
    END IF;
    IF v_cur.deleted THEN
        RETURN jsonb_build_object('status', 'already_deleted', 'item', vault_item_meta(v_cur));
    END IF;

    v_seq := v_vault.change_seq + 1;
    UPDATE vaults SET change_seq = v_seq, updated_at = now() WHERE id = p_vault_id;
    UPDATE vault_items SET
        revision = v_cur.revision + 1, seq = v_seq, deleted = true,
        dek_wrapped = NULL, blob = NULL, size_bytes = 0, updated_at = now()
    WHERE vault_id = p_vault_id AND id = p_item_id
    RETURNING * INTO v_row;
    RETURN jsonb_build_object('status', 'deleted', 'item', vault_item_meta(v_row));
END;
$$ LANGUAGE plpgsql;

-- One page of changes after a cursor, tombstones included, in change order.
-- At most p_limit items and about p_byte_budget bytes of blobs (the first item
-- of a page is always returned, however large). `kept` marks the rows that
-- belong to the page; a row with kept = false only says "there is more" and
-- carries no blob. p_upto (optional) stops at a change number: the export's
-- fixed end point.
CREATE OR REPLACE FUNCTION vault_changes(
    p_user_id TEXT,
    p_vault_id UUID,
    p_since BIGINT,
    p_limit INTEGER,
    p_byte_budget BIGINT,
    p_upto BIGINT DEFAULT NULL
) RETURNS TABLE (
    id UUID,
    revision INTEGER,
    seq BIGINT,
    deleted BOOLEAN,
    enc_version SMALLINT,
    dek_wrapped TEXT,
    blob BYTEA,
    size_bytes BIGINT,
    created_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ,
    kept BOOLEAN
) AS $$
    SELECT w.id, w.revision, w.seq, w.deleted, w.enc_version, w.dek_wrapped,
           CASE WHEN w.kept THEN w.blob END,
           w.size_bytes, w.created_at, w.updated_at, w.kept
    FROM (
        SELECT t.*,
               (t.rn <= p_limit AND (t.rn = 1 OR t.running <= p_byte_budget)) AS kept
        FROM (
            SELECT s.*,
                   row_number() OVER (ORDER BY s.seq) AS rn,
                   SUM(s.size_bytes) OVER (ORDER BY s.seq) AS running
            FROM (
                SELECT vi.id, vi.revision, vi.seq, vi.deleted, vi.enc_version,
                       vi.dek_wrapped, vi.blob, vi.size_bytes, vi.created_at, vi.updated_at
                FROM vault_items vi
                JOIN vaults v ON v.id = vi.vault_id
                WHERE vi.vault_id = p_vault_id
                  AND v.user_id = p_user_id
                  AND vi.seq > p_since
                  AND (p_upto IS NULL OR vi.seq <= p_upto)
                ORDER BY vi.seq
                LIMIT p_limit + 1
            ) s
        ) t
    ) w
    ORDER BY w.seq;
$$ LANGUAGE sql STABLE;
