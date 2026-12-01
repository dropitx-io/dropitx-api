-- Optimistic concurrency for /api/v1/documents (spec G5).
-- `revision` is the number of a share's current content. A snapshot saved when the
-- content moves from N to N+1 is stored as share_revisions.revision = N.
-- Idempotent: safe on a fresh database and when applied by hand to production.

ALTER TABLE shares ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1;

-- Existing shares: the current revision is the newest snapshot + 1. Only ever moves a
-- revision up, so running the file again changes nothing.
UPDATE shares s SET revision = r.max_rev + 1
FROM (SELECT share_id, max(revision) AS max_rev FROM share_revisions GROUP BY share_id) r
WHERE r.share_id = s.id AND s.revision < r.max_rev + 1;
