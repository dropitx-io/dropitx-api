-- Plans and per-account storage accounting (Stage 1 PR 3).
-- Every byte an account stores is counted once by account_storage_used(); the
-- account's plan gives the limit (Free 1,000,000,000 bytes, Pro 5,000,000,000 —
-- decimal units, as the FAQ's "1 GB"). No endpoint changes a plan: a plan is
-- set by SQL until checkout exists (Stage 3).
--
-- Idempotent, like 01–08: safe on a fresh database and when applied again by
-- hand to a live one. infra/init/ runs only on an empty data directory; a live
-- database gets migrations/011_plans_storage_accounting.sql (the same SQL)
-- applied by hand, until Stage 1 PR 8 adds the migration step.

-- =========================================================================
-- plans — the account plans and their storage limits
-- =========================================================================
-- Limits are decimal bytes (the FAQ's "1 GB"), not binary. Seeding is a
-- deliberate upsert: applying the file again re-states the limits.
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY CHECK (id IN ('free', 'pro')),
    name TEXT NOT NULL,
    storage_limit_bytes BIGINT NOT NULL CHECK (storage_limit_bytes >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO plans (id, name, storage_limit_bytes) VALUES
    ('free', 'Free', 1000000000),
    ('pro', 'Pro', 5000000000)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    storage_limit_bytes = EXCLUDED.storage_limit_bytes;

-- =========================================================================
-- account_plans — the plan of an account. No row means Free.
-- =========================================================================
-- teams.plan (01_schema.sql) is the team's domain limit, another concept; an
-- account's storage plan lives only here.
CREATE TABLE IF NOT EXISTS account_plans (
    user_id TEXT PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES plans(id) DEFAULT 'free',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DROP TRIGGER IF EXISTS trigger_account_plans_updated_at ON account_plans;
CREATE TRIGGER trigger_account_plans_updated_at BEFORE UPDATE ON account_plans
    FOR EACH ROW EXECUTE FUNCTION generic_updated_at();

-- =========================================================================
-- image_uploads — the editor's embedded images, recorded so they count
-- =========================================================================
-- Images were uploaded without any row, so they could not be counted. The
-- storage_path is unique: an object is one row even if two requests collide.
CREATE TABLE IF NOT EXISTS image_uploads (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    storage_path TEXT NOT NULL UNIQUE,
    file_size BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_image_uploads_user_id ON image_uploads(user_id);

-- The accounting joins file_request_uploads through its request; no-op where
-- 01_schema.sql already made this index.
CREATE INDEX IF NOT EXISTS idx_file_request_uploads_request_id
    ON file_request_uploads(file_request_id);

-- =========================================================================
-- account_storage_used — every byte the account stores, each counted once
-- =========================================================================
-- a. shares.file_size of the owned shares that stand for themselves; a share
--    with member rows in share_files is skipped because its row's file_size
--    is already the sum of the members, and a share whose content Python has
--    retired (burned, or a consumed one-time download —
--    app/public/shares.py `_retire_share_content`) is skipped because its
--    bytes are gone;
-- b. plus the member files of the owned multi-file shares;
-- c. plus the version snapshots of the owned shares (through share_slug);
--    a legacy row without file_size counts its content_text bytes;
-- d. plus the revision snapshots of the owned shares (through share_id);
-- e. plus the account's editor images;
-- f. plus the files strangers uploaded to the owned requests (through
--    file_request_id): the uploader is anonymous, the owner stores the bytes.
-- NULL sizes count as 0. STABLE: it writes nothing.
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
    ), 0);
$$ LANGUAGE sql STABLE;
