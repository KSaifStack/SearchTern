# Ingestion scheduler: what changed and how to roll it out

Operator notes for the fix that points scheduled ingestion at the validated
`backend/ingest.py` pipeline. Written before rollout; nothing here was executed
against production.

## 1. What changed

| File | Change |
| --- | --- |
| `backend/api.py` | `run_scrape()` is gone. `run_ingest()` calls `ingest.ingest(publish=True)`. `scheduled_ingest()` wraps it for APScheduler. `POST /update` calls the same function. `register_jobs()` registers `ingest` and `digest` once per process, inside `lifespan`. |
| `backend/test_scheduler.py` | New. Proves the job calls the canonical service, the scraper is unreachable from it, `/update` uses the same path, concurrent triggers cannot publish together, and the lock survives failures. |
| `backend/ingest.py` | Unchanged. It already owned the advisory lock, gates, staging and atomic publication. |

`backend/scraper.py` still exists and is still imported for `ALL_SOURCES`
(the `/sources` fallback) and for helpers `ingest.py` reuses (`sort_date`,
`is_us_only`, `MAX_AGE_DAYS`). It is no longer a publication path.

## 2. Why the old scheduler was insufficient

`scraper.py` wrote rows straight into `internships`. That produced no
`listing_feed_runs` row, no staged snapshot, no gates, and no rollback point.
A failed scrape left the API serving whatever was already there while
`/health` had nothing truthful to report — the situation that let the feed sit
at 24,539 rows from 2026-11-17 without anyone noticing.

The expanded feed the branch was built for (79.5k rows, category provenance,
publication gates) only exists through `ingest.py`. A schedule that never calls
it can never publish that feed.

## 3. How the schedule now works

```
APScheduler (CronTrigger(minute=0))
  -> scheduled_ingest()
    -> run_ingest() -> ingest.ingest(publish=True)
      -> ensure_schema -> pg_try_advisory_lock -> download -> stage -> gates
      -> publish_run (atomic) -> listing_feed_runs='published'
    -> refresh_after_publication() -> read_db.invalidate_cache()
```

`POST /update` reaches the identical `run_ingest()`. There is no other path to
publication.

## 4. How concurrent runs are prevented

`ingest.ingest()` takes a session-level `pg_try_advisory_lock(742032)` before
the download and releases it in `finally`:

- Two API workers, two Railway replicas, or a manual `/update` racing the cron
  all contend on the same database lock. A process-local lock would not do
  that, which is why none is used.
- Acquisition is bounded: `pg_try_advisory_lock` returns immediately, so the
  loser raises `IngestBusy` and does no work.
- Release is in `finally`, so an exception cannot strand the lock.
- A worker killed mid-run drops its connection, and Postgres releases the
  session lock. `abandon_stale_runs()` additionally marks a staging run older
  than 3 hours as `abandoned` on the next attempt.
- The lock is held during shard downloads; no long transaction is held open
  while network I/O happens.

`/update` surfaces a lost race as `409 {"detail": "An update is already running."}`.
The scheduler logs and skips.

## 5. What a run records

Every attempt writes a `listing_feed_runs` row: `staging` → `validated` →
`published`, or `failed`/`abandoned` with `error`. `listing_feed_rows` and
`listing_feed_shards` hold the staged data and per-shard status;
`listing_feed_provenance` holds source attribution.

Publication itself is one transaction: the new generation becomes visible by
flipping the published run, so concurrent readers see either the old snapshot
or the new one, never a mixture. A failed gate leaves the previous publication
untouched and the API keeps serving it.

## 6. First expanded publication

Pick one, after the new code is deployed:

- **Wait for the hour.** The cron fires at `:00` and publishes if the release
  manifest has moved.
- **Run it once by hand** in the Railway service shell (never in a browser
  request, and never against a database you have not identified first):

  ```bash
  cd /app && python ingest.py --json            # validate only, writes nothing
  cd /app && python ingest.py --publish --json  # stage, gate, publish
  ```

`--json` is the machine-readable report; without it the CLI prints the same
numbers. Expect roughly 45–90 s on a warm container.

## 7. Confirm the right database before anything else

The deployment that matters is the one carrying this code plus the
`DATABASE_URL` it reads.

1. In Railway, open the API service variables and read `DATABASE_URL`. Its host
   looks like `aws-0-<region>.pooler.supabase.com` or `db.<project-ref>.supabase.co`.
2. Note `<project-ref>`.
3. In Supabase, confirm the project whose ref matches contains the rows you
   expect:

   ```sql
   select count(*) as rows, max(last_seen_at) as newest_seen from internships;
   ```

If the refs differ, the deploy cannot fix the feed you were looking at. Stop
and correct the variable first.

## 8. Verify the publication worked

Run these in order; each depends on the previous.

```sql
-- 1. the run itself
select id, status, started_at, published_at, rows_unique,
       left(coalesce(error, ''), 120) as error
from listing_feed_runs
order by id desc
limit 5;

-- 2. exactly one published run at any time
select count(*) from listing_feed_runs where status = 'published';

-- 3. the served table
select count(*) as rows,
       max(last_seen_at) as newest_seen,
       max(last_seen_at) > now() - interval '26 hours' as fresh
from internships;

-- 4. provenance, if migrations/0002_category_source.sql was applied
select category_source, count(*) from internships group by 1 order by 2 desc;
```

Then the API:

```bash
curl -s https://api.searchtern.net/health -H "X-API-Key: $KEY" | jq '{
  status, last_publication, last_run_status, last_row_count, data_age_hours, last_error
}'
curl -s -o /dev/null -D - https://api.searchtern.net/dataset -H "X-API-Key: $KEY" \
  | grep -iE 'x-dataset-count|x-dataset-version|etag'
```

Expected after the first expanded publish: `status: healthy`, `last_run_status:
published`, `last_row_count` near 79k, `x-dataset-count` matching the table, and
a `x-dataset-version` different from the pre-deploy one.

## 9. Reading a bad run

| Symptom | Meaning | Action |
| --- | --- | --- |
| `status: staging`, started hours ago | Worker died mid-run | Next run marks it `abandoned`; nothing to do |
| `status: failed`, error mentions a gate (`unique rows … < 1000`) | The feed shrank below the gate | Inspect the release manifest; do not bypass the gate |
| `status: failed`, `HTTP 404 for shard` / `sha256 mismatch` | Bad or partially uploaded release | Wait for the next manifest, or roll back a feed release |
| `status: failed`, `column "category_source" does not exist` | Schema not initialized | Should be impossible — `ensure_schema()` adds it; report if seen |
| `/health` `status: stale` with a recent `last_publication` | Clock/DSN confusion or reads hitting another database | Recheck section 7 |
| `/update` returns 409 | A run is already in flight | Wait for it; the scheduler and `/update` share one lock |

A failed run never needs manual cleanup to unblock the next one: the lock is
released, the run recorded, and the previous publication stays live.

## 10. Rollback

Application code: revert the merge that deployed this change on `main` and let
Railway redeploy. Reverting to `scraper.py` also needs the crontab-equivalent
scheduler entry back — the revert restores it as it was.

Feed: `python ingest.py --rollback <run_id>` restores the staged rows of an
earlier published run (the last two are kept). It is a publication in its own
right, so verify with the queries in section 8 afterwards.

Schema: no down-migration is required. `category_source` is nullable and
ignored by older readers; the feed tables are additive.

## 11. Do not assume the first hourly run restores the old data

Deploying the scheduler and running the first expanded publication are separate
events, and the database you happened to query may not be the one Railway
writes to. Section 7 is the gate on both.

## 12. Worker topology

The scheduler runs inside each API process. With N workers or replicas you get
N cron firings per hour; the advisory lock makes one publish and the rest skip
with a log line. That is correct but wasteful, and every worker also carries
the ~311 MB warm dataset cache measured locally, so keep one uvicorn worker
unless the deployment has memory headroom. Verify the actual worker count in
the deploy configuration; this repository does not pin it.
