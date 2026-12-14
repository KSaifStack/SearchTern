# Listings ingestion

The board is filled from the `SearchTern-Listings` release feed by one pipeline,
which publishes an immutable catalog generation. See
`docs/catalog-architecture.md` for the catalog, activation and read paths.

> Status: implemented and tested locally against a disposable PostgreSQL, a
> local object store and the real feed. Not deployed; nothing published to R2.

## Feed layout

`https://github.com/KSaifStack/SearchTern-Listings/releases/download/feed-latest/`

The versioned producer contract is `SearchTern-Listings/docs/feed-contract.md`.
The public release is the default source; the opt-in private API provider and
its fail-closed configuration are described in `docs/private-feed-api.md`.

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
lock (PostgreSQL advisory, session level)
  → manifest download + validate
  → per-shard download (retry, cache) → verify → parse → normalize
  → dedupe/merge into a temporary local SQLite staging file
  → gates
  → build SQLite + dataset + sitemap artifacts
  → upload + read-back verification + candidate activation
  → catalog/current.json (pointer) → status.json
  → release lock, delete temporary files
```

Run it with `python backend/ingest.py` (validate only) or `--publish`.

- **One publication path.** The hourly scheduler, `POST /update` and the CLI all
  call `ingest.ingest()`. Nothing else can publish.
- **Idempotent.** The generation name is a content hash of the manifest's shard
  paths, row counts and hashes. Republishing the same feed is a no-op even when
  `generated_at` changes; shards are not re-downloaded.
- **Bounded.** One shard is decompressed and parsed at a time and staged in
  1,000-row batches. Descriptions go to disk, not to memory.
- **Cached.** With `SEARCHTERN_FEED_CACHE` set, verified shard bytes are reused
  by checksum, and a cache hit is re-verified against the manifest.
- **No database staging.** There are no `listing_feed_*` writes and no
  `internships` upserts. The only PostgreSQL interaction is the lock.

### Publication is atomic

The pointer moves last. Artifacts and the manifest are written, then every stored
object is re-read and checked against its size and SHA-256, then the candidate
database is opened from the store and queried, and only then is
`catalog/current.json` replaced. A failure at any earlier step leaves the previous
generation live. Readers keep serving the old generation throughout; each worker
switches within `CATALOG_REFRESH_SECONDS` (60s) of the pointer changing.

### Rollback

The last three generations are retained. `catalog_store.rollback(store,
generation)` re-verifies an older one and moves the pointer — no database write,
no re-download. If the generation you want has been pruned, run the publisher
again: the feed is the source of truth. Listing ids are content-derived, so
`/jobs/<id>` links survive a republish while the listing stays in the feed.

## Deduplication and links

Merge key: `(lower(company), lower(role), normalized(location))`. Location
normalization maps state names to abbreviations and drops `HQ`/US markers
(`backend/scraper.py::_dedupe_location`).

Merging borrows what only the duplicate knows: description, visa sponsorship,
category, and a readable date. A newer duplicate does not re-date a listing, and
a direct ATS URL replaces a tracking/redirect URL as the primary link. Tracking
detection (`bit.ly`, `utm_*`, `/redirect`, …) is a heuristic; it never marks a
link invalid and no link is invented.

Live-link validation is **not** performed here: crawling every ATS would trigger
application flows. It stays a manual step.

## Categories

`backend/categories.py` labels only when exactly one role family matches **and**
the title names that discipline; ambiguous titles stay blank. `ML Security
Intern`, `Analytics Intern` and `Business Analyst Intern` are deliberately
unlabelled.

## Gates

A staged feed is rejected — and the active generation left alone — when any of
these fail (`ingest.Gates`):

- unique rows below `min_unique` (default 1,000)
- valid rows below `min_valid_share` of raw rows (default 50%)
- missing application links above `max_missing_link_share` (default 50%)
- more than half of the valid rows duplicating each other

`quality_report.py --strict` applies the same idea to a local file before
ingestion.

## Health

`/health` reports the catalog, read from the pointer and `catalog/status.json`:

```
status: healthy | running | degraded | stale | failed | never
last_attempt, last_success, last_publication, last_run_status,
last_manifest_id, last_row_count, last_error,
data_age_hours, max_age_hours,
catalog_generation, catalog_state, catalog_rows, catalog_loaded
```

`SCRAPER_MAX_AGE_HOURS` (default 6) is the freshness limit. A failed run with
data still inside that window is `degraded`; outside it, `failed`. Errors are
redacted and truncated, never a DSN or a secret.

## Measured resource use

Full feed, 8 shards, warm shard cache, 2026-12-13 (79,551 published rows):

| | value |
| --- | --- |
| wall time | 42.4 s (download 2.1, stage 24.2, build 13.8, publish 2.4) |
| peak RSS | 608 MB |
| published rows | 79,551 of 144,460 raw |
| SQLite artifact | 450.7 MB raw / 143.7 MB gzipped |
| dataset artifact | 18.7 MB raw / 3.66 MB gzipped |
| sitemap artifact | 6.9 MB raw / 0.49 MB gzipped |

Memory is dominated by the artifact bytes during upload and verification, not by
the feed. The old PostgreSQL staging path measured 254 MB RSS but filled the
database; this path writes no database rows and needs ~1 GB of headroom in the
publishing process. Run ingestion as its own process or job, not inside an API
worker with a 512 MB limit.

## Known limitations

- ~10k feed rows have an empty `link`; the feed exposes no alternate URL field,
  so they cannot be recovered.
- Publication covers only the release feed. Cross-source merging with the
  Simplify/JHU scrapers is the legacy scraper's job and does not publish.
- Live application-link validation and category accuracy on a large reviewed
  sample are manual (`backend/category_review.py` produces the review sheet).
- No real Cloudflare R2 run has happened; the adapter is tested with a fake S3
  client only.

## Related

- `docs/catalog-architecture.md` — catalog, activation, endpoints, free tier.
- `docs/catalog-migration.md` — migration state and parity evidence.
- `docs/postgres-cutover.md` — planned retirement of the old tables.
- `docs/monitoring.md` — external checks and the dead-man's switch.
