-- Authorship of document content and comments (G7, agent-collaboration spec §5).
-- Apply by hand to production before rolling out the image that reads these columns.
-- Idempotent: every statement can run again. Content written before this change keeps NULLs.
-- The key name is copied as text so history survives the key being deleted.
ALTER TABLE shares ADD COLUMN IF NOT EXISTS updated_by_user_id TEXT REFERENCES auth.users(id) ON DELETE SET NULL;
ALTER TABLE shares ADD COLUMN IF NOT EXISTS updated_by_key_id UUID REFERENCES api_keys(id) ON DELETE SET NULL;
ALTER TABLE shares ADD COLUMN IF NOT EXISTS updated_by_key_name TEXT;
ALTER TABLE share_revisions ADD COLUMN IF NOT EXISTS author_user_id TEXT REFERENCES auth.users(id) ON DELETE SET NULL;
ALTER TABLE share_revisions ADD COLUMN IF NOT EXISTS author_key_id UUID REFERENCES api_keys(id) ON DELETE SET NULL;
ALTER TABLE share_revisions ADD COLUMN IF NOT EXISTS author_key_name TEXT;
ALTER TABLE share_comments ADD COLUMN IF NOT EXISTS api_key_id UUID REFERENCES api_keys(id) ON DELETE SET NULL;
