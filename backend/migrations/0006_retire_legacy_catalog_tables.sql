-- 0006: drop the retired legacy catalog tables for good.
--
-- The live catalog is served from the R2/SQLite generation; the backend does
-- not read or write these tables. They were dropped on 2026-12-22, then came
-- back empty because an older ensure_schema() path still has
-- `CREATE TABLE IF NOT EXISTS` for `internships` and `pruned_job_ids` (and the
-- old full-feed staging path created the `listing_feed_%` tables).
--
-- Dropping them again removes the stale empty tables and keeps the Security
-- Advisor clean. Forward only, idempotent, and safe to run twice.

DROP TABLE IF EXISTS public.listing_feed_shards CASCADE;
DROP TABLE IF EXISTS public.listing_feed_rows CASCADE;
DROP TABLE IF EXISTS public.listing_feed_provenance CASCADE;
DROP TABLE IF EXISTS public.listing_feed_runs CASCADE;
DROP TABLE IF EXISTS public.internships CASCADE;
DROP TABLE IF EXISTS public.pruned_job_ids CASCADE;
DROP TABLE IF EXISTS public.scrape_runs CASCADE;
