-- 0006: drop the retired legacy catalog tables for good.
--
-- The live catalog is served from the R2/SQLite generation; the backend does
-- not read or write these tables. The legacy scraper and ensure_schema() helpers
-- no longer recreate them.
--
-- This runs in one DO statement, so a failure rolls back every drop. Tables are
-- dropped with RESTRICT (no CASCADE): if an unexpected view, foreign key, or
-- other dependency exists, the migration fails safely and leaves every table
-- untouched. Forward only, idempotent, and safe to run twice.

DO $$
DECLARE
    target text;
    tables text[] := ARRAY[
        'listing_feed_shards',
        'listing_feed_rows',
        'listing_feed_provenance',
        'listing_feed_runs',
        'internships',
        'pruned_job_ids',
        'scrape_runs'
    ];
BEGIN
    FOREACH target IN ARRAY tables LOOP
        IF to_regclass('public.' || target) IS NOT NULL THEN
            EXECUTE format('DROP TABLE public.%I RESTRICT', target);
        END IF;
    END LOOP;
END
$$;
