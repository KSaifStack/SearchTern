# Catalog migration: state and parity

Status on 2026-12-13. Everything below was run locally against a disposable
PostgreSQL (`127.0.0.1:55432/searchtern_test`), a local filesystem object store
and the real feed. Nothing was deployed or published to Cloudflare R2.

## What is done

| Piece | Where | Evidence |
| --- | --- | --- |
| Storage interface, local + R2 backends | `backend/catalog_store.py` | `test_catalog.py` (fake S3: prefix mapping, pagination, config refusal) |
| Immutable publish, verification, pointer, rollback, retention, status | `backend/catalog_store.py` | `test_catalog.py`, `test_ingest.py::PublicationTests` |
| Artifact builder (SQLite, dataset, sitemap) with stable ids and fingerprints | `backend/catalog_build.py` | `test_catalog.py::BuildTests` |
| Activation, leases, refcounted cache, pointer polling | `backend/catalog.py` | `test_catalog.py`, `test_catalog_repo.py` |
| Shared read interface | `backend/catalog_repo.py` | `test_catalog_repo.py` |
| Every catalog endpoint migrated | `backend/api.py` | `test_dataset_payload.py`, `test_memory_fix.py` |
| For You reads the catalog | `backend/foryou.py` | `tools/catalog_parity.py` |
| Agent search reads the catalog | `backend/api.py` | `tools/catalog_parity.py` |
| `/health` from pointer + status | `backend/catalog_repo.py` | `test_health.py` |
| Ingestion publishes generations, writes no catalog rows | `backend/ingest.py` | `test_ingest.py`, `test_scheduler.py`, `test_publication.py` |
| Cross-process advisory lock | `backend/ingest.py` | `test_publication.py::CrossProcessLockTests` (real processes) |
| RLS + grants on internal tables | `backend/migrations/0003_feed_table_security.sql` | `test_publication.py::InternalTableSecurityTests` (real `anon`/`authenticated` roles) |
| Parity harness on the real feed | `tools/catalog_parity.py` | 0 differences, 79,551 rows |

Removed from the canonical path: `publish_run`, the 5,000-row upsert loop,
`ROLLBACK_RUNS_KEPT`, staging truncation, `prune_staged_rows`, `prune_old_runs`,
`abandon_stale_runs`, the `listing_feed_*` DDL in `ensure_schema`, the
`read_db` catalog cache (`recent_internships`, `invalidate_cache`,
`pipeline_health`, `get_internship`, `job_pruned`, `search_*`), and the
`dataset_payload` cache that depended on them.

## Parity result

`python tools/catalog_parity.py --cache-dir /tmp/st-cache --database-url <disposable>`

| Check | Result |
| --- | --- |
| feed rows / shards | 144,460 / 8 |
| published rows | 79,551 (catalog and PostgreSQL mirror) |
| `/count` | equal |
| `/recent` | same row set; same date ordering; ids inside a date equal as sets |
| `/dataset` | same field list, same count, same rows as the PostgreSQL projection |
| `/jobs/<id>` | 260 sampled ids field-for-field equal (id, company, role, location, date, link, type, season, ats, category, visa_sponsor, description, last_seen_at) |
| `/jobs/lookup` | 50 fingerprints resolve |
| `/keywords`, `/location`, `/company` | 8 terms each (including `%`, `_`, unicode-ish casing, empty) — equal id sets, equal fields |
| `/sitemap.xml` | identical URL list, no duplicates |
| For You | same selected ids and same ranking reasons |
| Agent search | same rows; unfiltered search honours its limit |

Two differences are intentional and documented:

- **Tie order inside one date.** The old SQL had no tiebreak, so PostgreSQL
  ordered same-date rows arbitrarily. The catalog orders by `(date_num, id)` and
  is therefore deterministic. Comparisons use sets within a date.
- **`category_source`** is not returned by `/jobs/<id>`. Nothing in the frontend
  or the agent reads it; per-feed provenance is in the generation manifest.

## Not done

- Real R2 upload/download. The adapter is tested with a fake S3 client and a
  local filesystem only.
- Staging deployment and production cutover (not authorised).
- Frontend unit tests: the repository has no test script and no test files, so
  there is nothing to run. Typecheck, lint and production build were run.
- `docs/delivery.md` still describes the pre-catalog snapshot cache; the current
  contract is in `docs/catalog-architecture.md`.

## How to re-run everything

```bash
# backend suite (247 tests: store, activation, publication, lock, RLS, endpoints)
cd backend
DATABASE_URL=postgresql://postgres@127.0.0.1:1/nope API_KEY=test-only \
SEARCHTERN_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/searchtern_test \
python -m unittest discover -s . -p "test_*.py"

# real-feed parity + timings
python tools/catalog_parity.py --cache-dir /tmp/st-cache \
  --database-url postgresql://postgres@127.0.0.1:55432/searchtern_test
```
