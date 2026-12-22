-- E2EE Stage 1 (DXE1): account keys and ciphertext-only encrypted items.
-- The server never decrypts: it stores the DXE1 container as an opaque object and
-- serves bytes. Every content-bearing column of an encrypted row is NULL and the
-- database refuses a row that carries text next to a ciphertext.
--
-- Idempotent, like 01–06: safe on a fresh database and when applied again by hand
-- to a live one. infra/init/ runs only on an empty data directory; a live
-- database gets migrations/010_e2ee_account_keys_encrypted_items.sql (the same
-- SQL) applied by hand, until Stage 1 PR 8 adds the migration step.
-- Existing plain rows never match the CHECK guards (they only fire when
-- enc_version IS NOT NULL), so nothing already stored is rejected or rewritten.

-- =========================================================================
-- account_keys — the wrapped master key of an account (DXE1 §1, design S5)
-- =========================================================================
-- salt / mk_wrapped_pass / mk_wrapped_recovery are canonical base64url TEXT
-- (salt decodes to 16 bytes, the wraps to 60). The server never sees the
-- passphrase, the recovery code, the master key or any data key.
CREATE TABLE IF NOT EXISTS account_keys (
    user_id TEXT PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    kdf_id TEXT NOT NULL,
    kdf_iterations INTEGER NOT NULL,
    salt TEXT NOT NULL,
    mk_wrapped_pass TEXT NOT NULL,
    mk_wrapped_recovery TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DROP TRIGGER IF EXISTS trigger_account_keys_updated_at ON account_keys;
CREATE TRIGGER trigger_account_keys_updated_at BEFORE UPDATE ON account_keys
    FOR EACH ROW EXECUTE FUNCTION generic_updated_at();

-- =========================================================================
-- Stage 3 sharing: per-user share key columns on account_keys
-- =========================================================================
-- public_key            — the user's share public key: canonical base64url of
--                         exactly 32 bytes (43 characters), NULL until the
--                         user enables sharing. Written only by
--                         PUT /api/account/key.
-- previous_public_key   — the public_key the row held before the last
--                         rotation; server-managed, NULL until the first
--                         rotation.
-- share_privkey_wrapped — the share private key wrapped under the master key:
--                         canonical base64url of exactly 60 bytes (80
--                         characters), the same shape as mk_wrapped_pass. The
--                         server never sees the private key itself.
ALTER TABLE account_keys ADD COLUMN IF NOT EXISTS public_key TEXT;
ALTER TABLE account_keys ADD COLUMN IF NOT EXISTS previous_public_key TEXT;
ALTER TABLE account_keys ADD COLUMN IF NOT EXISTS share_privkey_wrapped TEXT;

DO $$
BEGIN
    -- The first A1 round pinned lengths only; a database that already has
    -- that weaker constraint gets it replaced with the canonical shape.
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'account_keys'::regclass
          AND conname = 'account_keys_share_key_shape'
          AND pg_get_constraintdef(oid) NOT LIKE '%~%'
    ) THEN
        ALTER TABLE account_keys DROP CONSTRAINT account_keys_share_key_shape;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'account_keys'::regclass
          AND conname = 'account_keys_share_key_shape'
    ) THEN
        ALTER TABLE account_keys ADD CONSTRAINT account_keys_share_key_shape CHECK (
            (public_key IS NULL OR (length(public_key) = 43
                AND public_key ~ '^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$'))
            AND (previous_public_key IS NULL OR (length(previous_public_key) = 43
                AND previous_public_key ~ '^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$'))
            AND (share_privkey_wrapped IS NULL OR (length(share_privkey_wrapped) = 80
                AND share_privkey_wrapped ~ '^[A-Za-z0-9_-]{80}$'))
        );
    END IF;
END $$;

-- =========================================================================
-- shares / share_versions — encrypted-item columns
-- =========================================================================
-- enc_version is the DXE1 container version (1). NULL means the row is a plain
-- share (or a legacy server-side-password share: encrypted=true, enc_version NULL).
ALTER TABLE shares ADD COLUMN IF NOT EXISTS enc_version SMALLINT;
ALTER TABLE shares ADD COLUMN IF NOT EXISTS dek_wrapped_owner TEXT;
ALTER TABLE share_versions ADD COLUMN IF NOT EXISTS enc_version SMALLINT;
ALTER TABLE share_versions ADD COLUMN IF NOT EXISTS dek_wrapped_owner TEXT;
ALTER TABLE share_versions ADD COLUMN IF NOT EXISTS file_size BIGINT;

-- =========================================================================
-- S3 (security review, design §12): ciphertext-only CHECK constraints
-- =========================================================================
-- When enc_version IS NOT NULL the row is ciphertext-only: encrypted, wrapped to
-- the owner, and every content or identity column is NULL. mime_type and
-- filename carry the generic values only. Columns of shares 01–06 covered here
-- (everything else stays unconstrained because it may legitimately be set on an
-- encrypted row — password_hash, delete_token, storage_path, file_size — or is
-- operational, e.g. source, group_id, timestamps, counters):
--   encrypted, dek_wrapped_owner, title, content, content_html, content_text,
--   language, encryption_iv, encryption_salt, file_name, file_path, file_type,
--   mime_type, filename, tags
-- share_versions has no content-bearing column besides content_text; an
-- encrypted version must point at its own stored container.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'shares_e2ee_ciphertext_only') THEN
        ALTER TABLE shares ADD CONSTRAINT shares_e2ee_ciphertext_only CHECK (
            enc_version IS NULL OR (
                encrypted IS TRUE
                AND dek_wrapped_owner IS NOT NULL
                AND title IS NULL
                AND content IS NULL
                AND content_html IS NULL
                AND content_text IS NULL
                AND language IS NULL
                AND encryption_iv IS NULL
                AND encryption_salt IS NULL
                AND file_name IS NULL
                AND file_path IS NULL
                AND file_type IS NULL
                AND mime_type = 'application/octet-stream'
                AND filename = slug || '.dxe'
                AND (tags IS NULL OR cardinality(tags) = 0)
            )
        );
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'share_versions_e2ee_ciphertext_only') THEN
        ALTER TABLE share_versions ADD CONSTRAINT share_versions_e2ee_ciphertext_only CHECK (
            enc_version IS NULL OR (
                dek_wrapped_owner IS NOT NULL
                AND content_text IS NULL
                AND storage_path IS NOT NULL
            )
        );
    END IF;
END $$;

-- =========================================================================
-- Ciphertext-only public surface (design §4): encrypted rows leave every
-- public listing. The definitions are 01/02's with one added guard line.
-- =========================================================================
CREATE OR REPLACE VIEW public_shares AS
SELECT
    s.id, s.slug, s.filename, s.title, s.tags, s.view_count,
    s.download_count, s.created_at, s.user_id, s.mime_type, s.source,
    COALESCE(star_counts.star_count, 0) AS star_count
FROM shares s
LEFT JOIN (
    SELECT share_id, COUNT(*) AS star_count FROM share_stars GROUP BY share_id
) star_counts ON star_counts.share_id = s.id
WHERE s.is_private = false AND s.burned = false
  AND (s.expires_at IS NULL OR s.expires_at > now())
  AND s.enc_version IS NULL;

CREATE OR REPLACE VIEW trending_shares AS
SELECT
    s.id, s.slug, s.filename, s.title, s.tags, s.view_count,
    s.download_count, s.created_at, s.user_id, s.mime_type, s.source,
    COALESCE(star_counts.star_count, 0) AS star_count,
    (ln(GREATEST(s.view_count, 0) + 1) *
     (1.0 / (1.0 + EXTRACT(EPOCH FROM (now() - s.created_at)) / 86400.0)))
    + (ln(GREATEST(COALESCE(star_counts.star_count, 0), 0) + 1) * 2.0)
    AS trending_score
FROM shares s
LEFT JOIN (
    SELECT share_id, COUNT(*) AS star_count FROM share_stars GROUP BY share_id
) star_counts ON star_counts.share_id = s.id
WHERE s.is_private = false AND s.burned = false
  AND (s.expires_at IS NULL OR s.expires_at > now())
  AND s.enc_version IS NULL;

CREATE OR REPLACE FUNCTION search_shares(
    query_term TEXT,
    result_limit INTEGER DEFAULT 20,
    result_offset INTEGER DEFAULT 0
)
RETURNS TABLE (
    id UUID,
    slug TEXT,
    filename TEXT,
    title TEXT,
    mime_type TEXT,
    source TEXT,
    view_count INTEGER,
    download_count INTEGER,
    created_at TIMESTAMPTZ,
    user_id TEXT
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        s.id, s.slug, s.filename, s.title, s.mime_type, s.source,
        s.view_count, s.download_count, s.created_at, s.user_id
    FROM shares s
    WHERE s.is_private = false
      AND s.password_hash IS NULL
      AND s.burned = false
      AND (s.expires_at IS NULL OR s.expires_at > now())
      AND s.enc_version IS NULL
      AND (
        s.content_text ILIKE '%' || query_term || '%'
        OR s.filename ILIKE '%' || query_term || '%'
        OR s.title ILIKE '%' || query_term || '%'
      )
    ORDER BY s.created_at DESC
    LIMIT result_limit OFFSET result_offset;
END;
$$ LANGUAGE plpgsql;
