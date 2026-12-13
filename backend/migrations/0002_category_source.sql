-- Distinguish a category that came from a source from one we inferred.
--
-- Prepared only. Not executed against production. Run during a maintenance
-- window after the ingestion writer (backend/ingest.py) is deployed, because
-- ingestion already writes this column.
--
-- Backward compatible: the column is nullable and every existing reader ignores
-- it. Backfill marks any non-empty existing category as source-provided: those
-- labels came from the old feed, not from categories.py.

BEGIN;

ALTER TABLE internships ADD COLUMN IF NOT EXISTS category_source TEXT;

UPDATE internships
SET category_source = 'source'
WHERE category_source IS NULL
  AND category IS NOT NULL
  AND btrim(category) <> '';

COMMIT;

-- Expected afterwards, verify before declaring success:
--   SELECT category_source, count(*) FROM internships GROUP BY 1;
--
-- Rollback (no data loss; only the provenance column goes away):
--   ALTER TABLE internships DROP COLUMN IF EXISTS category_source;
