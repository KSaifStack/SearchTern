-- 0005: lock down the legacy catalog tables Supabase flagged in public.
--
-- `internships`, `pruned_job_ids` and the four `listing_feed_%` tables are
-- legacy pipeline internals: the live catalog no longer reads or writes them,
-- but they are still exposed to PostgREST with default anon/authenticated
-- grants. Enable RLS with no policies (deny all client roles) and revoke the
-- direct grants. The owning backend role keeps access because RLS is not
-- forced. Forward only, idempotent, and safe to run twice.

DO $$
DECLARE
    target text;
    grantee text;
    tables text[] := ARRAY[
        'internships',
        'pruned_job_ids',
        'scrape_runs',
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
