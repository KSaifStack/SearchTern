-- 0003: lock down the internal ingestion tables.
--
-- These tables are pipeline internals, not a client-facing API. They were
-- created without RLS, and Supabase's default grants gave `anon` and
-- `authenticated` SELECT and INSERT on them, so anyone holding the public anon
-- key could read the feed bookkeeping and write into it.
--
-- RLS with no policy denies every non-owner role, which is what these tables
-- need: they are written only by the backend role that owns them. Enabling RLS
-- is not enough on its own if a policy is ever added later by accident, so the
-- grants go too.
--
-- Forward only, idempotent, and safe to run twice.

DO $$
DECLARE
    target text;
    grantee text;
    tables text[] := ARRAY[
        'listing_feed_runs',
        'listing_feed_shards',
        'listing_feed_rows',
        'listing_feed_provenance'
    ];
    roles text[] := ARRAY['anon', 'authenticated'];
BEGIN
    FOREACH target IN ARRAY tables LOOP
        IF to_regclass('public.' || target) IS NULL THEN
            CONTINUE;
        END IF;

        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', target);
        -- FORCE would also apply RLS to the table owner. The owner here is the
        -- backend role, which must keep writing during publication, so RLS is
        -- enabled but not forced.
        EXECUTE format('ALTER TABLE public.%I NO FORCE ROW LEVEL SECURITY', target);

        FOREACH grantee IN ARRAY roles LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee) THEN
                EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', target, grantee);
                IF to_regclass('public.' || target || '_id_seq') IS NOT NULL THEN
                    EXECUTE format('REVOKE ALL ON SEQUENCE public.%I FROM %I',
                                   target || '_id_seq', grantee);
                END IF;
            END IF;
        END LOOP;
    END LOOP;
END
$$;
