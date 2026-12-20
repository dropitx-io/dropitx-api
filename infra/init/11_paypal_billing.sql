-- PayPal subscriptions: the Pro checkout (Stage 3).
-- A signed-in account starts a Pro subscription at PayPal (app/billing/);
-- PayPal's webhooks say when it is active, suspended, cancelled or expired, and
-- apply_paypal_event() is the one function that moves an account between Pro and
-- Free. It is the one writer of account_plans.
--
-- Stored PayPal data is the subscription id, the plan id, the period, the
-- status, event ids and times, and for each sale its amount and its time. There is no payer, card or address column, and
-- the API never sends PayPal the account's email or name.
--
-- Idempotent, like 09 and 10: only CREATE IF NOT EXISTS, DROP TRIGGER IF EXISTS
-- and CREATE OR REPLACE, safe on a fresh database and when applied again by
-- hand to a live one. infra/init/ runs only on an empty data directory, so this
-- file, infra/init/11_paypal_billing.sql, is the one a live database gets,
-- applied by hand.

-- =========================================================================
-- paypal_subscriptions — one row per subscription started at PayPal
-- =========================================================================
-- status is PayPal's own: APPROVAL_PENDING, APPROVED, ACTIVE, SUSPENDED,
-- CANCELLED, EXPIRED. A row in the first three is a live subscription: the
-- partial unique index allows one per account. last_event_at is the create_time
-- of the newest event applied, so events apply in the order PayPal created
-- them, and it never goes back. A user row takes its subscriptions with it (ON DELETE
-- CASCADE).
CREATE TABLE IF NOT EXISTS paypal_subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    period TEXT NOT NULL CHECK (period IN ('monthly', 'yearly')),
    paypal_plan_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'APPROVAL_PENDING', 'APPROVED', 'ACTIVE', 'SUSPENDED', 'CANCELLED', 'EXPIRED'
    )),
    last_event_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DROP TRIGGER IF EXISTS trigger_paypal_subscriptions_updated_at ON paypal_subscriptions;
CREATE TRIGGER trigger_paypal_subscriptions_updated_at BEFORE UPDATE ON paypal_subscriptions
    FOR EACH ROW EXECUTE FUNCTION generic_updated_at();

CREATE INDEX IF NOT EXISTS idx_paypal_subscriptions_user_id ON paypal_subscriptions(user_id);

-- One live subscription per account. The index is the guard: apply_paypal_event
-- answers blocked when making a row live would break it.
CREATE UNIQUE INDEX IF NOT EXISTS idx_paypal_subscriptions_one_live_per_user
    ON paypal_subscriptions (user_id)
    WHERE status IN ('APPROVAL_PENDING', 'APPROVED', 'ACTIVE');

-- =========================================================================
-- paypal_webhook_events — the event ids the API has handled
-- =========================================================================
-- Recorded by apply_paypal_event, before anything else: an event id that is
-- already here is a replay. subscription_id has no foreign key on purpose: an
-- event about a subscription this API does not know is recorded too (it answers
-- unknown) and is not processed again.
CREATE TABLE IF NOT EXISTS paypal_webhook_events (
    id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    subscription_id TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================================================================
-- paypal_sales — the sales PayPal reported with PAYMENT.SALE.COMPLETED
-- =========================================================================
-- One row per sale: its id, the subscription it paid for, its amount and
-- its time. A refund or a reversal names the sale by id, and a full refund
-- or a reversal of a subscription's newest sale ends Pro while that
-- subscription is live (app/billing/). The amount is money as PayPal writes
-- it, never a float. There is no payer column, and no refund is stored here.
CREATE TABLE IF NOT EXISTS paypal_sales (
    id TEXT PRIMARY KEY,
    subscription_id TEXT NOT NULL,
    amount_value NUMERIC(12,2) NOT NULL,
    currency TEXT NOT NULL,
    sale_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_paypal_sales_subscription_id ON paypal_sales(subscription_id);

-- =========================================================================
-- apply_paypal_event — one verified event, one transaction, one word back
-- =========================================================================
-- duplicate  the event id is already recorded: a replay, nothing changes
-- unknown    no subscription row has that id: nothing changes
-- stale      p_event_time is earlier than last_event_at: acknowledged, not applied
--            (equal times apply). Never for PAYMENT.SALE.REFUNDED and
--            PAYMENT.SALE.REVERSED, nor for PAYMENT.CAPTURE.REFUNDED and
--            PAYMENT.CAPTURE.REVERSED: those close the subscription whatever
--            event was applied before, and the row's clock does not go back for them
-- blocked    making this row live would give the account two live subscriptions
-- applied    the status is set. For ACTIVE, SUSPENDED, CANCELLED and EXPIRED
--            the account's plan is written again from the account's rows: pro
--            while one of its subscriptions is ACTIVE, free otherwise. So a
--            late event for an old subscription never puts an account back on
--            Free while a newer subscription is still ACTIVE. APPROVAL_PENDING
--            and APPROVED change no plan
-- The whole change runs in the caller's transaction. The row is locked for it,
-- so two events on one subscription apply one after the other. The account is
-- locked too, from the moment its id is known: two events on two
-- subscriptions of one account apply one after the other as well.
CREATE OR REPLACE FUNCTION apply_paypal_event(
    p_event_id TEXT,
    p_event_type TEXT,
    p_subscription_id TEXT,
    p_status TEXT,
    p_event_time TIMESTAMPTZ
) RETURNS TEXT AS $$
DECLARE
    v_user_id TEXT;
    v_inserted INTEGER;
BEGIN
    INSERT INTO paypal_webhook_events (id, event_type, subscription_id)
    VALUES (p_event_id, p_event_type, p_subscription_id)
    ON CONFLICT (id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;
    IF v_inserted = 0 THEN
        RETURN 'duplicate';
    END IF;

    SELECT user_id INTO v_user_id
    FROM paypal_subscriptions
    WHERE id = p_subscription_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'unknown';
    END IF;

    -- One event at a time for an account, whatever subscription it is about. The plan
    -- below is written from the account's rows. Without this lock a second event for
    -- another subscription of the same account read those rows before the first event
    -- committed, decided on what it read, and wrote the plan after it.
    PERFORM pg_advisory_xact_lock(hashtext(v_user_id));

    -- A full refund or a reversal closes the subscription whatever event was applied
    -- before it: the caller read the sale (the newest of a live subscription), so the
    -- order of events does not decide for those two.
    IF p_event_type NOT IN ('PAYMENT.SALE.REFUNDED', 'PAYMENT.SALE.REVERSED',
                            'PAYMENT.CAPTURE.REFUNDED', 'PAYMENT.CAPTURE.REVERSED')
       AND p_event_time IS NOT NULL AND (
        SELECT last_event_at FROM paypal_subscriptions WHERE id = p_subscription_id
    ) > p_event_time THEN
        RETURN 'stale';
    END IF;

    BEGIN
        UPDATE paypal_subscriptions
        SET status = p_status,
            -- The row's clock never goes back: a refund applied after a newer event
            -- leaves last_event_at where that event put it.
            last_event_at = CASE
                WHEN p_event_time IS NULL THEN last_event_at
                WHEN last_event_at IS NULL THEN p_event_time
                ELSE GREATEST(last_event_at, p_event_time)
            END
        WHERE id = p_subscription_id;
    EXCEPTION WHEN unique_violation THEN
        RETURN 'blocked';
    END;

    -- The plan follows the account's rows, not this one event: the account is
    -- on Pro exactly while it has one ACTIVE subscription. A late SUSPENDED,
    -- CANCELLED or EXPIRED event for an old subscription then leaves a newer
    -- ACTIVE one as it is. APPROVAL_PENDING and APPROVED still write no plan.
    INSERT INTO account_plans (user_id, plan_id)
    SELECT v_user_id,
           CASE WHEN EXISTS (SELECT 1 FROM paypal_subscriptions s
                             WHERE s.user_id = v_user_id AND s.status = 'ACTIVE')
                THEN 'pro' ELSE 'free' END
    WHERE p_status IN ('ACTIVE', 'SUSPENDED', 'CANCELLED', 'EXPIRED')
    ON CONFLICT (user_id) DO UPDATE SET plan_id = EXCLUDED.plan_id;

    RETURN 'applied';
END;
$$ LANGUAGE plpgsql;

-- Only the owner may call it, and a role the owner grants it to. By default every
-- function can be executed by PUBLIC; the tables give PUBLIC nothing, so the function
-- failed at its first statement for such a role, but that is one wall, not two.
REVOKE ALL ON FUNCTION apply_paypal_event(TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ) FROM PUBLIC;
