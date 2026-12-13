# Listings ingestion

The board used to be filled by one scrape of `SearchTern-Listings`'
`pages/searchtern.json`. That file was deleted on 2026-11-17, and the hardcoded
URL has returned 404 ever since, while `/health` kept reporting `Active`. The
feed is now published as GitHub Release assets, and ingestion is a separate,
staged, atomic step.

> Status: implemented and tested locally against a disposable Postgres. Not
> deployed. Production writes require an explicit go-ahead.

## Feed layout

`https://github.com/KSaifStack/SearchTern-Listings/releases/download/feed-latest/`

- `manifest.json` — `{rows, generated_at, shards: [{path, rows, bytes, sha256_16}]}`
- `searchtern-0000N.json.gz` — gzip-compressed newline-delimited JSON, one
  object per line. Assets are flat; manifest paths keep a `shards/` prefix.

A row carries: `company`, `role`, `location`, `date` (ISO), `link`, `job_type`
(`internship` | `new_grad`), `ats_type`, `ats_id`, `source`, `country_iso`,
`description`, `visa_sponsor`, salary/visa metadata. **There is no `category`
field.**

### Checksum contract

`sha256_16` is the first 16 hex characters of the SHA-256 of the **uncompressed**
payload. `bytes` is the **compressed** size. Both are verified before parsing;
hashing the `.gz` bytes would reject every shard.

## Pipeline

```
manifest → per-shard download (retry, cache) → verify → parse → normalize
        → dedupe/merge (cross-shard) → stage rows (listing_feed_rows)
        → gates → publish (one transaction) → provenance
```

Run it with `python backend/ingest.py` (validate only) or `--publish`.

- **Idempotent.** The run identity is a content hash of the manifest's shard
  paths, row counts, and hashes. Republishing the same feed is a no-op even when
  `generated_at` changes.
- **Resumable/recoverable.** Each shard is marked loaded as it commits. A run
  that dies mid-stage is marked `abandoned` by the next run and can never
  publish, because publication requires every shard to be `loaded`.
- **Bounded.** One shard is decompressed and parsed at a time; staged rows are
  written in 1,000-row batches. The feed is never fully in memory.
- **Cached.** With `SEARCHTERN_FEED_CACHE` set, verified shard bytes are reused
  by checksum, so an unchanged shard is not downloaded again. A cache hit is
  re-verified against the manifest before use.

### Publication is atomic

`publish_run` performs the upsert of staged rows, the prune of rows the feed no
longer contains, the provenance upsert, and the run marker update in a **single
transaction**. Postgres MVCC keeps the old rows visible to readers until that
commit, so there is no window where the board is half-updated. If any statement
fails, the transaction rolls back and the previous dataset stays live.

Pruning is scoped to `season = 'searchtern'`. The legacy scraper still owns the
Simplify/JHU sources, so ingesting the release feed does not delete their rows.

### Rollback

The last `ROLLBACK_RUNS_KEPT` (2) published runs keep their staged rows.
`ingest.rollback(conn, run_id)` re-publishes one of them. Listing ids are not
preserved across a swap, so `/jobs/<id>` URLs for rows that changed in between
will 404 rather than resolve to a different listing.

## Deduplication and links

Merge key: `(lower(company), lower(role), normalized(location))`. Location
normalization maps state names to abbreviations and drops `HQ`/US markers
(`backend/scraper.py::_dedupe_location`). The database key stays the exact
`(company, role, location, link)`, so the in-memory policy is stricter than the
constraint and cannot produce conflict errors.

Merging borrows what only the duplicate knows: description, visa sponsorship,
category, and a readable date. A newer duplicate does not re-date a listing.

**Links are never discarded.** Every duplicate's URL is kept:

- A direct ATS URL replaces a tracking/redirect URL as the primary link.
- The replaced URL is stored in `alternate_links` on the staged row and in
  `listing_feed_provenance`.
- Tracking detection is a heuristic (`bit.ly`, `utm_*`, `/redirect`, …). It never
  marks a link invalid, and no link is invented.
- Live-link validation is **not** performed here; crawling every ATS is out of
  scope and would trigger application flows. Sample validation is a separate,
  manual step.

## Categories

`backend/categories.py` labels only when exactly one role family matches **and**
the title names that discipline; ambiguous titles stay blank. `ML Security
Intern`, `Analytics Intern`, and `Business Analyst Intern` are deliberately
unlabelled.

Inferred labels are written with `category_source = 'inferred'`; unclassified
rows get `'none'`. A row whose `category_source = 'source'` is never overwritten
by an inference (`publish_run` preserves it). The provenance column is prepared
in `backend/migrations/0002_category_source.sql`, which also backfills existing
non-empty categories as `source` because they came from the old feed.

## Gates

A staged feed is rejected — and the board left untouched — when any of these
fail (`ingest.Gates`):

- unique rows below `min_unique` (default 1,000)
- valid rows below `min_valid_share` of raw rows (default 50%)
- missing application links above `max_missing_link_share` (default 50%)
- more than half of the valid rows duplicating each other

`quality_report.py --strict` applies the same idea to a local file before
ingestion: minimum unique/publishable rows, maximum missing-link and expired
percentages, plus `--compare` for new/removed/retained counts.

## Health

`/health` reports the pipeline, not just the API:

```
status: healthy | running | degraded | stale | failed | never
last_attempt, last_success, last_publication, last_run_status,
last_manifest_id, last_row_count, last_error,
data_age_hours, max_age_hours
```

`SCRAPER_MAX_AGE_HOURS` (default 6) is the freshness limit. A failed run with
data still inside that window is `degraded`; outside it, `failed`. Errors are
redacted and truncated, never a DSN or a secret.

## Measured resource use

Full feed (144,460 rows, 8 shards, warm shard cache), same machine:

| | before | after |
| --- | --- | --- |
| peak RSS | 1,268,620 KB (1.21 GiB) | 260,376 KB (254 MiB) |
| wall time | 35.8 s | 35.9 s |
| unique rows | 79,601 | 79,601 |
| duplicates merged | 3,111 | 3,111 |
| alternate links | 3,111 | 3,111 |

Where the memory went: the old accumulator kept every publishable row, including
its multi-KB description, for the whole run — roughly 15 KB × 79,601 rows. The
new path streams one shard, parses line by line, and stages rows in 1,000-row
batches; deduplication and metadata merging happen in the staging upsert. The
process now holds one decompressed shard plus a set of dedupe keys, not the feed.

Budget: ingestion should run as its own process, not inside the API container.
With 254 MiB measured, a 512 MiB limit leaves ~2× headroom for a shard growing
in size; do not run it in a 256 MiB container. Railway plan limits were not
verified against the account (no production access), so confirm the service
limit before scheduling ingestion on the API process.

## Deployment prerequisites

1. Apply `backend/migrations/0002_category_source.sql` (additive, reversible).
2. Deploy the backend code with the migration in place.
3. Run `python backend/ingest.py` once **without** `--publish` and review the
   counts.
4. Decide the run window and whether the legacy multi-source scraper or this
   ingestion owns publication; running both writes the same rows under different
   `season` values.
5. `python backend/ingest.py --publish`.

## Known limitations

- No automatic recovery of the ~10.3k feed rows with an empty `link`; the feed
  exposes no alternate URL field (`ats_type` is empty, `description` holds a URL
  in only a handful of rows).
- Publication covers only the release feed. Cross-source merging with the
  Simplify/JHU scrapers is still the legacy scraper's job.
- Live application-link validation and category accuracy on a large reviewed
  sample are manual, not automated. `backend/category_review.py` produces the
  stratified sheet and scores verdicts; it cannot supply an independent reviewer.
- Ingestion memory scales with the number of listings (dedupe keys), not with
  description size, but a much larger feed still grows linearly.

## Related operational docs

- `docs/monitoring.md` — external checks, dead-man's switch, thresholds.
- `backend/migrations/0002_category_source.sql` — apply before deploying
  `ingest.py`; `backend/test_migration.py` is the rehearsal.
- `backend/bench_digest_load.py` — mocked email load harness (100–5,000 users).
