-- 12_anon_quota.sql
-- F-2: the daily upload quota of uploads without an account.
--
-- anon_upload_quota keeps, per HMAC of the address (the address itself is
-- never stored) and per UTC calendar day, the byte total that address has
-- claimed. anon_quota_try_add claims bytes atomically: it adds and answers
-- true only when the total stays within the ceiling; past the ceiling it
-- undoes its own add and answers false, so a refused upload counts nothing.
-- anon_quota_prune removes the days the app no longer keeps (two).
--
-- The same SQL, byte-equal apart from this header, is kept beside the other
-- patches as migrations/014_anon_upload_quota.sql.

-- =========================================================================
-- anon_upload_quota — the claimed bytes of one address on one UTC day
-- =========================================================================
-- ip_hmac is HMAC-SHA256(address, ANON_QUOTA_IP_HMAC_KEY) in hex. Rows older
-- than two days are pruned by the cleanup loop, so a key rotation loses at
-- most two days of counts and no address is kept long.
CREATE TABLE IF NOT EXISTS public.anon_upload_quota (
    ip_hmac TEXT NOT NULL,
    day DATE NOT NULL,
    bytes BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ip_hmac, day)
);

-- =========================================================================
-- anon_quota_try_add — claim bytes against one address-day ceiling
-- =========================================================================
-- Adds p_bytes to the address-day total and answers true only when the new
-- total stays within p_max_bytes. Past the ceiling the add is undone in the
-- same statement's transaction and the answer is false: a refused upload
-- leaves no count. p_bytes may be negative (a refund when an upload that
-- claimed its bytes failed afterwards); with p_max_bytes at the bigint
-- ceiling a refund never refuses. The GREATEST guards keep a concurrent
-- refund from pushing a total below zero. Params are TEXT/SQL-side cast so
-- the caller binds strings, like the other RPCs.
CREATE OR REPLACE FUNCTION anon_quota_try_add(
    p_ip_hmac TEXT, p_day TEXT, p_bytes BIGINT, p_max_bytes BIGINT
) RETURNS BOOLEAN AS $$
DECLARE
    v_new_bytes BIGINT;
BEGIN
    INSERT INTO public.anon_upload_quota (ip_hmac, day, bytes, updated_at)
    VALUES (p_ip_hmac, p_day::date, GREATEST(p_bytes, 0), now())
    ON CONFLICT (ip_hmac, day)
    DO UPDATE SET bytes = GREATEST(anon_upload_quota.bytes + p_bytes, 0),
                  updated_at = now()
    RETURNING bytes INTO v_new_bytes;

    IF v_new_bytes > p_max_bytes THEN
        UPDATE public.anon_upload_quota
        SET bytes = GREATEST(bytes - GREATEST(p_bytes, 0), 0),
            updated_at = now()
        WHERE ip_hmac = p_ip_hmac AND day = p_day::date;
        RETURN false;
    END IF;
    RETURN true;
END;
$$ LANGUAGE plpgsql;

-- Only the owner may call it, and a role the owner grants it to. By default every
-- function can be executed by PUBLIC; the table gives PUBLIC nothing, so an RPC
-- open to PUBLIC was one wall where the app's other walls are two.
REVOKE ALL ON FUNCTION anon_quota_try_add(TEXT, TEXT, BIGINT, BIGINT) FROM PUBLIC;

-- =========================================================================
-- anon_quota_prune — drop the days nobody counts any more
-- =========================================================================
CREATE OR REPLACE FUNCTION anon_quota_prune(p_before TEXT) RETURNS VOID AS $$
BEGIN
    DELETE FROM public.anon_upload_quota WHERE day < p_before::date;
END;
$$ LANGUAGE plpgsql;

-- Only the owner may call it, and a role the owner grants it to.
REVOKE ALL ON FUNCTION anon_quota_prune(TEXT) FROM PUBLIC;
