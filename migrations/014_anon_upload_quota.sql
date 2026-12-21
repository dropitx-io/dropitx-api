-- 014_anon_upload_quota.sql
-- F-2: the daily upload quota of uploads without an account.
-- The same idempotent SQL as infra/init/12_anon_quota.sql, byte-equal apart
-- from this header, kept beside the other patches. The file a live database
-- gets, applied by hand, is infra/init/12_anon_quota.sql.

CREATE TABLE IF NOT EXISTS anon_upload_quota (
    ip_hmac TEXT NOT NULL,
    day DATE NOT NULL,
    bytes BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ip_hmac, day)
);

CREATE OR REPLACE FUNCTION anon_quota_try_add(
    p_ip_hmac TEXT, p_day TEXT, p_bytes BIGINT, p_max_bytes BIGINT
) RETURNS BOOLEAN AS $$
DECLARE
    v_new_bytes BIGINT;
BEGIN
    INSERT INTO anon_upload_quota (ip_hmac, day, bytes, updated_at)
    VALUES (p_ip_hmac, p_day::date, GREATEST(p_bytes, 0), now())
    ON CONFLICT (ip_hmac, day)
    DO UPDATE SET bytes = GREATEST(anon_upload_quota.bytes + p_bytes, 0),
                  updated_at = now()
    RETURNING bytes INTO v_new_bytes;

    IF v_new_bytes > p_max_bytes THEN
        UPDATE anon_upload_quota
        SET bytes = GREATEST(bytes - GREATEST(p_bytes, 0), 0),
            updated_at = now()
        WHERE ip_hmac = p_ip_hmac AND day = p_day::date;
        RETURN false;
    END IF;
    RETURN true;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION anon_quota_prune(p_before TEXT) RETURNS VOID AS $$
BEGIN
    DELETE FROM anon_upload_quota WHERE day < p_before::date;
END;
$$ LANGUAGE plpgsql;
