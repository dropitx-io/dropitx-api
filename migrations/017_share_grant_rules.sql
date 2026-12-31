-- 017_share_grant_rules.sql
-- The same SQL as infra/init/14_share_grant_rules.sql, byte-equal apart from
-- this header: infra/init runs only on an empty data directory, so a live
-- database gets this patch applied by hand:
--     psql -v ON_ERROR_STOP=1 -1 -f migrations/017_share_grant_rules.sql
-- Apply it after 016 and before the image that ships it: that image writes
-- shares through vault_grant_item, which this file makes.
--
-- Count the shares this file will revoke (active shares of deleted items).
-- Run it before (N) and after (must be 0):
--     SELECT count(*) FROM vault_item_keys k
--     JOIN vault_items i ON i.vault_id = k.vault_id AND i.id = k.item_id
--     WHERE i.deleted AND k.status = 'active';
-- To be able to undo the revoke, keep the ids before the run (the same query
-- with SELECT k.id).
--
-- Rollback: put the previous image back first, then
--     DROP TRIGGER IF EXISTS vault_items_end_shares ON vault_items;
--     DROP FUNCTION IF EXISTS vault_items_end_shares();
--     DROP FUNCTION IF EXISTS vault_grant_item(TEXT, UUID, UUID, TEXT, TEXT, INTEGER, INTEGER);
--     DROP INDEX IF EXISTS vault_item_keys_active_by_sharer,
--         vault_item_keys_incoming, vault_item_keys_by_item;
-- and run the CREATE OR REPLACE FUNCTION check_rate_limit statement of
-- infra/init/01_schema.sql again. Revoked rows stay revoked unless their ids
-- were kept:
--     UPDATE vault_item_keys SET status = 'active', revoked_at = NULL WHERE id IN (...);

-- =========================================================================
-- Stage 3 sharing: what ends a share, how many a sharer may hold, and a
-- limiter that counts calls arriving at the same moment
-- =========================================================================
-- Safe to run twice: functions are replaced, the trigger is dropped and made
-- again, indexes are IF NOT EXISTS and the revoke finds nothing the second time.

-- Deleting an item ends its shares. A restore does not bring them back: the
-- owner shares again. A vault delete removes the rows through the cascade.
CREATE OR REPLACE FUNCTION vault_items_end_shares()
RETURNS TRIGGER AS $$
BEGIN
    UPDATE vault_item_keys SET status = 'revoked', revoked_at = now()
    WHERE vault_id = NEW.vault_id AND item_id = NEW.id AND status = 'active';
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS vault_items_end_shares ON vault_items;
CREATE TRIGGER vault_items_end_shares
    AFTER UPDATE OF deleted ON vault_items
    FOR EACH ROW WHEN (NEW.deleted AND NOT OLD.deleted)
    EXECUTE FUNCTION vault_items_end_shares();

-- Shares of items deleted before the trigger existed.
UPDATE vault_item_keys k SET status = 'revoked', revoked_at = now()
FROM vault_items i
WHERE i.vault_id = k.vault_id AND i.id = k.item_id AND i.deleted AND k.status = 'active';

-- The limits count a sharer's active rows; the two lists page newest first.
CREATE INDEX IF NOT EXISTS vault_item_keys_active_by_sharer
    ON vault_item_keys (granter_id, recipient_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS vault_item_keys_incoming
    ON vault_item_keys (recipient_id, created_at DESC, id DESC) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS vault_item_keys_by_item
    ON vault_item_keys (vault_id, item_id, created_at DESC, id DESC);

-- One new share, counted and written in one transaction. The account lock is
-- the one vault_put_item and vault_delete_item take, so two grants of one
-- sharer cannot both take the last place, and a grant cannot slip past a
-- delete of its item. The limits come from the caller
-- (app/internal/share_grants.py).
CREATE OR REPLACE FUNCTION vault_grant_item(
    p_user_id TEXT,
    p_vault_id UUID,
    p_item_id UUID,
    p_recipient_id TEXT,
    p_wrap TEXT,
    p_max_total INTEGER,
    p_max_per_recipient INTEGER
) RETURNS JSONB AS $$
DECLARE
    v_total INTEGER;
    v_to_recipient INTEGER;
    v_id UUID;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('vault-account:' || p_user_id, 0));
    PERFORM 1 FROM vaults WHERE id = p_vault_id AND user_id = p_user_id FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
    END IF;
    PERFORM 1 FROM vault_items WHERE vault_id = p_vault_id AND id = p_item_id AND NOT deleted;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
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

    INSERT INTO vault_item_keys (vault_id, item_id, granter_id, recipient_id, wrap)
    VALUES (p_vault_id, p_item_id, p_user_id, p_recipient_id, p_wrap)
    RETURNING id INTO v_id;
    RETURN jsonb_build_object('status', 'created', 'id', v_id);
END;
$$ LANGUAGE plpgsql;

-- The rate limiter of every route: the same name, arguments and answers as in
-- 01_schema.sql. A call that may pass inserts or locks the row before it counts,
-- so calls that arrive together are counted one after another. A call over the
-- limit only reads: a count never goes down inside its window.
CREATE OR REPLACE FUNCTION check_rate_limit(
    p_key TEXT,
    p_max_attempts INTEGER,
    p_window_secs INTEGER
) RETURNS TABLE(success BOOLEAN, remaining INTEGER, reset_at TIMESTAMPTZ) AS $$
DECLARE
    v_count INTEGER;
    v_window_start TIMESTAMPTZ;
    v_window INTERVAL := (p_window_secs || ' seconds')::interval;
BEGIN
    SELECT r.count, r.window_start INTO v_count, v_window_start
    FROM rate_limits r WHERE r.key = p_key;
    IF FOUND AND v_count >= p_max_attempts AND now() - v_window_start <= v_window THEN
        RETURN QUERY SELECT false, 0, v_window_start + v_window;
        RETURN;
    END IF;

    LOOP
        INSERT INTO rate_limits (key, count, window_start) VALUES (p_key, 1, now())
        ON CONFLICT (key) DO NOTHING;
        IF FOUND THEN
            RETURN QUERY SELECT true, p_max_attempts - 1, now() + v_window;
            RETURN;
        END IF;
        SELECT r.count, r.window_start INTO v_count, v_window_start
        FROM rate_limits r WHERE r.key = p_key FOR UPDATE;
        -- Not found: the row was removed in between; insert it again.
        EXIT WHEN FOUND;
    END LOOP;

    IF now() - v_window_start > v_window THEN
        UPDATE rate_limits SET count = 1, window_start = now() WHERE key = p_key;
        RETURN QUERY SELECT true, p_max_attempts - 1, now() + v_window;
    ELSIF v_count >= p_max_attempts THEN
        RETURN QUERY SELECT false, 0, v_window_start + v_window;
    ELSE
        UPDATE rate_limits SET count = count + 1 WHERE key = p_key;
        RETURN QUERY SELECT true, p_max_attempts - v_count - 1, v_window_start + v_window;
    END IF;
END;
$$ LANGUAGE plpgsql;
