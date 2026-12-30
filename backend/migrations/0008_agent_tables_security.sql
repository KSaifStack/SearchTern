-- 0008: tighten remaining Supabase client grants on agent tables and tracked_jobs.
--
-- Supabase's default grants leave anon/authenticated sequence USAGE on the
-- serial agent tables and TRUNCATE/REFERENCES/TRIGGER on tracked_jobs. RLS does
-- not cover TRUNCATE, and client roles have no reason to hold either. Keep the
-- normal SELECT/INSERT/UPDATE/DELETE grants on tracked_jobs (RLS still limits
-- them to the signed-in owner). Forward only, idempotent, safe to run twice.

DO $$
DECLARE
    target text;
    grantee text;
    seqs text[] := ARRAY[
        'agent_proposals_id_seq',
        'agent_keys_id_seq',
        'agent_policies_id_seq'
    ];
    tables text[] := ARRAY[
        'agent_health',
        'agent_keys',
        'agent_policies',
        'agent_proposals',
        'agent_settings'
    ];
    roles text[] := ARRAY['anon', 'authenticated'];
BEGIN
    FOREACH target IN ARRAY seqs LOOP
        IF to_regclass('public.' || target) IS NOT NULL THEN
            FOREACH grantee IN ARRAY roles LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee) THEN
                    EXECUTE format('REVOKE ALL ON SEQUENCE public.%I FROM %I', target, grantee);
                END IF;
            END LOOP;
        END IF;
    END LOOP;

    FOREACH target IN ARRAY tables LOOP
        IF to_regclass('public.' || target) IS NOT NULL THEN
            FOREACH grantee IN ARRAY roles LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee) THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', target, grantee);
                END IF;
            END LOOP;
        END IF;
    END LOOP;

    IF to_regclass('public.tracked_jobs') IS NOT NULL THEN
        FOREACH grantee IN ARRAY roles LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = grantee) THEN
                EXECUTE format(
                    'REVOKE TRUNCATE, REFERENCES, TRIGGER ON TABLE public.tracked_jobs FROM %I',
                    grantee
                );
            END IF;
        END LOOP;
    END IF;
END
$$;
