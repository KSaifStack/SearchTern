-- 0007: versioned schema for For You digest and broadcast email tables.
--
-- All email tables are backend-only. Supabase exposes public tables through
-- PostgREST with default anon/authenticated grants, so this migration creates
-- any missing tables, adds the retry-attempt column, enables RLS with no
-- policies, and revokes direct client grants. Existing rows are preserved.
-- Forward only, idempotent, and safe to run twice.

CREATE TABLE IF NOT EXISTS public.foryou_profiles (
    user_id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    prefs JSONB NOT NULL DEFAULT '{}'::jsonb,
    opt_in BOOLEAN NOT NULL DEFAULT false,
    unsubscribe_token TEXT NOT NULL UNIQUE,
    last_sent_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.foryou_sent (
    user_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, fingerprint)
);

CREATE TABLE IF NOT EXISTS public.foryou_digest_claims (
    user_id TEXT NOT NULL,
    period_start TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'sending',
    claim_token TEXT NOT NULL,
    error TEXT,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, period_start)
);

CREATE TABLE IF NOT EXISTS public.foryou_digest_attempts (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    attempted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.email_suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.email_marketing_consents (
    email TEXT PRIMARY KEY,
    user_id TEXT,
    opted_in BOOLEAN NOT NULL DEFAULT false,
    source TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.broadcast_deliveries (
    campaign TEXT NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider TEXT,
    provider_message_id TEXT,
    delivery_status TEXT,
    delivery_detail TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (campaign, email)
);

CREATE TABLE IF NOT EXISTS public.broadcast_events (
    provider TEXT NOT NULL,
    event_key TEXT NOT NULL,
    event TEXT,
    email TEXT,
    message_id TEXT,
    payload JSONB,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, event_key)
);

ALTER TABLE public.foryou_digest_claims
    ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1;

ALTER TABLE public.broadcast_deliveries
    ADD COLUMN IF NOT EXISTS provider TEXT;
ALTER TABLE public.broadcast_deliveries
    ADD COLUMN IF NOT EXISTS provider_message_id TEXT;
ALTER TABLE public.broadcast_deliveries
    ADD COLUMN IF NOT EXISTS delivery_status TEXT;
ALTER TABLE public.broadcast_deliveries
    ADD COLUMN IF NOT EXISTS delivery_detail TEXT;
ALTER TABLE public.broadcast_deliveries
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE INDEX IF NOT EXISTS idx_broadcast_deliveries_message_id
    ON public.broadcast_deliveries (provider_message_id);
CREATE INDEX IF NOT EXISTS idx_broadcast_deliveries_status
    ON public.broadcast_deliveries (status, sent_at);
CREATE INDEX IF NOT EXISTS idx_broadcast_deliveries_sent_at
    ON public.broadcast_deliveries (sent_at);
CREATE INDEX IF NOT EXISTS idx_broadcast_events_received_at
    ON public.broadcast_events (received_at);

DO $$
DECLARE
    target text;
    grantee text;
    tables text[] := ARRAY[
        'foryou_profiles',
        'foryou_sent',
        'foryou_digest_claims',
        'foryou_digest_attempts',
        'email_suppressions',
        'email_marketing_consents',
        'broadcast_deliveries',
        'broadcast_events'
    ];
    roles text[] := ARRAY['anon', 'authenticated'];
BEGIN
    FOREACH target IN ARRAY tables LOOP
        IF to_regclass('public.' || target) IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', target);
        EXECUTE format('ALTER TABLE public.%I NO FORCE ROW LEVEL SECURITY', target);
        FOREACH grantee IN ARRAY roles LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee) THEN
                EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', target, grantee);
                IF to_regclass('public.' || target || '_id_seq') IS NOT NULL THEN
                    EXECUTE format(
                        'REVOKE ALL ON SEQUENCE public.%I FROM %I',
                        target || '_id_seq', grantee
                    );
                END IF;
            END IF;
        END LOOP;
    END LOOP;
END
$$;
