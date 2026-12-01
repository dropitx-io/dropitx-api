-- Per-page sharing with another account (G6, agent-collaboration spec §5).
-- Apply by hand to production before rolling out the image that reads this table.
-- Idempotent: every statement can run again; nothing is backfilled.
CREATE TABLE IF NOT EXISTS share_access (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    share_id UUID NOT NULL REFERENCES shares(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('viewer', 'commenter', 'editor')),
    granted_by TEXT REFERENCES auth.users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (share_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_share_access_user ON share_access(user_id);
