# Ingestion scheduler

Operator notes for the scheduled publication. Written from local work; nothing
here was executed against production.

## 1. Wiring

| File | Role |
| --- | --- |
| `backend/api.py` | `register_jobs()` adds the hourly `ingest` job inside `lifespan`; `scheduled_ingest()` calls `run_ingest()`; `POST /update` calls the same function. `refresh_after_publication()` reloads this worker's catalog. A background thread polls the pointer every `CATALOG_REFRESH_SECONDS`. |
| `backend/ingest.py` | The only publisher: lock → download → local staging → lineage + gates → build → upload → verify → pointer. |
| `backend/publisher.py` | One-shot publisher for a separate process/service. No web server, no scheduler; bounded retries; exit 0 published, 1 failed, 2 lock held. |
| `backend/catalog.py`, `backend/catalog_repo.py` | Activation and reads. |
| `backend/test_scheduler.py`, `backend/test_publication.py` | The scheduler and `/update` reach the same publisher; concurrent triggers cannot publish together; the lock is released on failure and on a pointer-write failure; three independent processes are involved in the lock tests. |

`backend/scraper.py` still exists for `ALL_SOURCES` (the `/sources` fallback)
and the helpers ingestion reuses (`sort_date`, `is_us_only`, `MAX_AGE_DAYS`).
It is not a publication path, and nothing schedules it.

## 2. Why the old scheduler was insufficient

`scraper.py` wrote rows straight into `internships`: no gates, no verified
artifacts, no rollback point, and no truthful `/health`. That is how the feed sat
at 24,539 rows from 2026-11-17 without anyone noticing.

## 3. What a run does

```
APScheduler (CronTrigger(minute=0))
  -> scheduled_ingest() -> run_ingest() -> ingest.ingest(publish=True)
       acquire pg_try_advisory_lock(742032)
       download manifest + shards, verify, stage locally, gates
       build artifacts, upload, verify, activate candidate, move pointer
       write catalog/status.json
       release lock
  -> refresh_after_publication() -> this worker loads the new generation
```

Other workers pick the generation up from the pointer within ~60–90 s without a
restart.

## 4. Concurrency

`pg_try_advisory_lock(742032)` is session-scoped: it survives the publisher's
commits, works in a read-only database, and disappears when the connection does.

- Two workers, two replicas, or a manual `/update` racing the cron contend on the
  same database lock. A process-local lock would not do that, so none is used.
- Acquisition is immediate (`pg_try_advisory_lock`), so the loser raises
  `IngestBusy` and does no work. `/update` answers `409`. A scheduled loser is
  no longer silent: it records `last_contention_at` in `catalog/status.json`
  (best effort) and logs at WARNING. `publisher.py` retries contention a bounded
  number of times before exiting 2.
- Release is in `finally`; a crashed process drops its connection and PostgreSQL
  releases the lock. Both cases are tested with real processes.
- The lock connection is held until after the pointer is written. It is never
  closed before publication finishes.
- Readers never take the lock.

## 5. What a run records

`catalog/status.json` in the object store: `last_attempt_at`,
`last_attempt_status` (`running` → `published` / `failed`), `last_success_at`,
`last_manifest_id`, `last_generation`, `last_row_count`, `last_error`,
`last_duration_seconds`, `last_timings`. `/health` reads it, so a failed
publication is visible without a database query. No run rows are written to
PostgreSQL.

## 6. First publication

After the code is deployed with `CATALOG_STORE` configured:

```bash
cd /app && python ingest.py --json            # validate only, writes nothing
cd /app && python ingest.py --publish --json  # stage, gate, build, publish
```

Expect ~45 s on a warm container. The scheduler will also publish at the next
`:00` if the manifest changed.

## 7. Confirm the target before anything else

1. Read `DATABASE_URL` on the service; note the Supabase `<project-ref>`.
2. Read `CATALOG_STORE` / `R2_BUCKET`; confirm they are the bucket you mean.
3. In Supabase, confirm the ref contains the data you expect:

   ```sql
   select count(*) as rows, max(last_seen_at) as newest_seen from internships;
   ```

The catalog no longer reads `internships`; this only tells you whether you are
looking at the database you thought.

## 8. Verify the publication

```bash
curl -s https://api.searchtern.net/health | jq '{
  status, catalog_generation, catalog_state, catalog_rows,
  last_attempt, last_success, data_age_hours, last_error
}'
curl -s -o /dev/null -D - https://api.searchtern.net/dataset \
  | grep -iE 'x-dataset-count|x-dataset-version|etag'
```

Expected: `status: healthy`, `catalog_state: ready`, `catalog_rows` near the feed
size, `x-dataset-count` equal to it.

Then spot-check `/recent`, `/jobs/<id>`, `/keywords?searchterm=software`,
`/location?searchterm=austin`, `/company?name=Acme`, `/sitemap.xml`.

## 9. Reading a bad run

| Symptom | Meaning | Action |
| --- | --- | --- |
| `last_attempt_status: running` for hours | publisher died mid-run | next run proceeds (the lock died with the connection); check the process |
| `failed`, error mentions a gate | feed shrank below a gate | inspect the release manifest; do not bypass the gate |
| `failed`, `HTTP 404 for shard` / `checksum` | bad or partial release | wait for the next manifest |
| `/health` `degraded`, `catalog_state: degraded` | this worker could not load the pointer's generation | check storage access; it keeps serving its loaded generation |
| catalog endpoints answer 503 | no generation loaded at all | check `CATALOG_STORE` and that a publication exists |
| `/update` returns 409 | a run is in flight | wait; the scheduler and `/update` share the lock |

A failed run never needs manual cleanup: the lock is released, the pointer is
unchanged, the previous generation keeps serving.

## 10. Rollback

Pointer:

```bash
python -c "import catalog_store, ingest; s=catalog_store.open_store(); \
print(ingest.rollback(s, '<previous-generation>'))"
```

then restart or wait one refresh interval. `catalog_store.generations(store)`
lists what is retained (three by default).

Application code: revert the deploy. The pre-migration code reads PostgreSQL, so
only revert if `internships` still holds a feed you are willing to serve.

## 11. Worker topology

Preferred: a dedicated publisher service (`CATALOG_ROLE=publish`, start command
`python backend/publisher.py`, scheduled by Railway Cron) and serve-only API
workers (`CATALOG_ROLE=serve`). The serving process registers no ingest job and
cannot publish; it serves its activated generation during a publisher outage.

With the default single-service deployment the scheduler still runs inside each
API process. With N workers you get N cron firings per hour; the advisory lock
makes one publish and the rest record contention and skip. Each worker also
caches one SQLite generation (~450 MB on disk, ~30 MB RSS during activation), so
size disk per worker, not per service.
