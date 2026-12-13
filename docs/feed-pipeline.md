# Feed pipeline reliability overhaul

Local implementation and verification, 2026-12-13. Nothing here was pushed,
merged, deployed, or run against the live release. Every production change in
this document is a checklist item or an explicitly labelled projection.

## 1. Verified baseline

### 1.1 Workflows and measured behaviour

`KSaifStack/SearchTern-Listings`, 30 most recent scheduled runs per workflow,
read from the Actions API on 2026-12-13:

| Workflow | Cron (before) | Timeout | Success | Cancelled | Failed | Runtime | Last success |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| `light` | `5 * * * *` | 20 min | 27 | 0 | 3 | 7–10 min | 2026-12-13 05:04Z |
| `medium` | `20 */2 * * *` | 40 min | 0 | 21 | 1 | **cancelled at 39 min** | 2026-11-30 23:26Z |
| `heavy` | `50 */2 * * *` | 45 min | 27 | 1 | 1 | 8–42 min | 2026-12-13 06:39Z |
| `all` | `35 */4 * * *` | 90 min | 0 | 21 | 0 | **cancelled at 89 min** | 2026-11-30 08:56Z |
| `priority` | `*/15 * * * *` | 20 min | 22 | 6 at 25 min | 4 | 5–9 min | 2026-12-13 08:36Z |

Step-level evidence (Actions jobs API), not inference:

- `all` run 49089406570: `Run scraper (all tiers)` started 08:53:08Z, cancelled
  10:22:12Z. `Publish feed assets` and `Commit` were never reached.
- `medium` run 49076658798: `Run scraper (freehire API)` started 06:27:49Z,
  cancelled 07:06:56Z. Publication never ran.

Scheduled events were also created late: `all` (cron 08:35Z) at 08:51Z, 16 min
late; `heavy` (cron 05:50Z) at 06:39Z, 49 min late; `medium` at 06:26Z for a
06:20Z slot. `light` and `priority` were within a few minutes. This is GitHub
scheduler delay on top of the concurrency starvation, not a cron syntax issue:
all five workflow files exist on `main` and every workflow is `active`.

### 1.2 Concurrency relationship (before)

`light`, `medium`, `heavy` and `all` shared `group: job-listings` with
`cancel-in-progress: false`. GitHub keeps at most one running and one pending
run per group and replaces the pending one, so an hourly light tick and a
2-hourly medium tick regularly queued behind a 30–40 minute heavy build and were
dropped. `priority` had its own group, but its 25-minute cancellations show it
was also hitting its budget.

### 1.3 Artifacts and transfer (measured from the live release metadata)

| Asset | Bytes |
| --- | ---: |
| `searchtern.json` | 479,403,071 |
| `listings.json` | 122,831,223 |
| 8 × `searchtern-NNNNN.json.gz` | 130,684,156 total |
| `manifest.json` | 2,235 |

As of the content-addressing change, new generations publish
`searchtern-<16 hex>.json`, `listings-<16 hex>.json` and
`searchtern-NNNNN-<16 hex>.json.gz`; the names above are the pre-change assets,
which stay readable but are no longer updated. Consumers must take asset names
from the manifest rather than constructing them: `shard_url` already flattens
`shards/<name>` to the asset basename, so no client change is needed. The live
`manifest.json` and `feed-manifest.json` remain the only mutable pointers, and
only the latter names the pair.

Release Assets API reports a `digest` (`sha256:…`) for every one of these
assets, so digest comparison is available without downloading.

The old publication step per successful run:

1. `gh release upload … --clobber` the pair, manifest and shards: **732.9 MB**.
2. `gh release download` `searchtern.json` and `listings.json` to verify:
   **602.2 MB**.
3. Total **1,335 MB per run**, regardless of whether any byte changed.

The earlier "`listings.json` is 1.2 GB" note was wrong by 10×; the pair is
602 MB. The conclusion is unchanged: the verification download alone doubles
the transfer.

### 1.4 Raw-to-published counts

The feed manifest from the last successful `heavy` run reports 145,917 raw rows
at 2026-12-13T07:16:50Z. The last catalog publication recorded 80,501 rows.
Production `/count` reported 85,028 while `/dataset` reported 80,501.

Those two numbers cannot come from one catalog snapshot: `/count` and `/dataset`
already read the same `Snapshot` object in this codebase, so an 85,028 vs 80,501
split means the serving deployment was the pre-catalog build reading
`PostgreSQL.internships`. That is a deployment fact, not a code path. The new
tests pin the invariant so it is checkable after the next deploy:

- `/count` and `/dataset` return the same number;
- both carry the same `X-Catalog-Generation` header;
- that header equals the repository's active generation.

Until the publisher build is deployed, production still serves the old path;
this document does not claim otherwise.

## 2. Root causes

1. **ECR was implicit in the medium tier.** `generate_listings.py` had
   `if ARGS.ecr or TIER_MEDIUM in RUN_TIERS:`. Every 2-hourly medium run crawled
   the ~30-minute Early Career Radar sitemap, and `all` (which includes medium)
   crawled it too. That is why medium died at 39 of 40 minutes and `all` at 89 of
   90, in the scraper step, not in publication.
2. **`all` is serial by design.** It rebuilds light + medium + heavy + priority
   in one job. With the ECR crawl folded in, the total exceeded 90 minutes.
3. **One concurrency group for every tier.** Long builds blocked short ones; the
   pending-run replacement rule silently dropped ticks.
4. **Publication was not atomic or diff-aware.** `--clobber` rewrote every asset,
   then the workflow downloaded the pair again to verify. The manifest was
   uploaded in the same batch as the data, not last, and no run compared itself
   with the currently published generation, so a late, older run could win.
5. **The publisher lived inside the web process.** `CATALOG_ROLE` already
   separated serve from publish, but the default deployment still ran APScheduler
   in the API container, and `IngestBusy` was logged at INFO and forgotten.
6. **Freshness was one number.** `/health` reported catalog publication age, not
   upstream feed age, so a fresh rebuild of an old manifest looked healthy.
7. **A stale static source stayed wired.** `pages/searchtern.json` was last
   committed 2026-11-17 but remained in `scraper.ALL_SOURCES` and in
   `_update_database()`.

## 3. Architecture after this change

```mermaid
flowchart LR
  subgraph U[SearchTern-Listings]
    L["light :07 hourly"] --> GL[generate light]
    M["medium :23 / 2h"] --> GM[generate medium]
    H["heavy :41 / 2h"] --> GH[generate heavy]
    A["all :11 / 4h"] --> GA[generate all]
    E["ECR :27 / 4h"] --> GE[generate light + --ecr]
    P["priority :04,19,34,49"] --> GP[priority commit only]
    GL & GM & GH & GA & GE --> UP["digest-aware upload<br/>skip identical bytes"]
    UP --> CAND["publish-candidate.json<br/>+ 2 manifests (small artifact)"]
    CAND --> PROM{"serialized promote<br/>group: feed-publish"}
    PROM -->|"candidate newer"| REL[("feed-latest release<br/>manifest.json written last")]
    PROM -->|"older / incomplete"| NO["refused, nothing written"]
  end

  REL --> ING["ingest: advisory lock, verify shards,<br/>local staging, gates, lineage"]
  ING --> BUILD["build dataset / sqlite / sitemap"]
  BUILD --> R2[("R2 immutable generation")]
  R2 --> PTR["pointer last"]
  PTR --> SERVE["serve role:<br/>/dataset /count /health"]
  PUB["publisher role:<br/>python publisher.py"] --> ING
```

Generation is per-tier and isolated. Promotion is seconds long, serialized, and
writes `feed-manifest.json` then `manifest.json` last. The serving process never
publishes; the publisher process never serves HTTP.

## 4. Implemented changes

### 4.1 `SearchTern-Listings`

| File | Change |
| --- | --- |
| `Listings/generate_listings.py` | ECR crawl only when `--ecr` is passed and the tier supports it. Fixes medium/all timeouts at the source. |
| `.github/workflows/update-light.yml` | cron `7 * * * *`; timeout 20; job concurrency `feed-gen-light`; digest-aware upload; candidate artifact; serialized publish job. |
| `.github/workflows/update-medium.yml` | cron `23 */2 * * *`; timeout 30 (was 40); `feed-gen-medium`; no ECR. |
| `.github/workflows/update-heavy.yml` | cron `41 */2 * * *`; timeout 45; `feed-gen-heavy`. |
| `.github/workflows/update-all.yml` | cron `11 */4 * * *`; timeout 75 (was 90); `feed-gen-all`; no inline ECR. |
| `.github/workflows/update-ecr.yml` **new** | cron `27 */4 * * *`; timeout 55; `--tier light --ecr`; owns the ~30-minute crawl and commits the cache. |
| `.github/workflows/update-priority.yml` | cron `4,19,34,49 * * * *`; job concurrency `feed-gen-priority`; still commits only `pages/priority.json`. |
| `Listings/release_assets.py` **new** | Content-addressed asset names; digest comparison via the Releases API; upload only changed assets; download-hash fallback when the API has no digest; verify after upload; stale-candidate rejection re-checked after verification; manifest-last promotion; candidate file for the publish job; refuses a candidate whose manifests name unpublished assets. |
| `Listings/shards.py` | Shard parts are named after the digest of their compressed bytes, so a new generation writes new names instead of replacing published ones. |
| `Listings/feed_manifest.py` | `asset_url(name, digest)` emits content-addressed URLs; release verification accepts `name.json` or `name-<digest>.json` and requires the digest segment to match the entry's `sha256`. |
| `Listings/test_release_assets.py` **new** | 38 tests: skip identical, changed upload, missing asset, missing digest, digest mismatch, failed verification, interrupted upload and resume, immutable names, old-manifest usability during a publication, concurrent publishers, superseded/equal/unorderable candidates, torn promotion, recovery, incomplete asset sets, candidate integrity. |
| `Listings/test_workflows.py` | Rewritten to pin crons, per-tier generation groups, the shared serialized publish group, manifest-last, the candidate-only artifact, and the ECR regression. |
| `Listings/requirements-dev.txt` | `pyyaml>=6.0` for workflow validation in tests. |

Why not `queue: max` on the generation groups? With per-tier groups, a pending
run of the same tier already coalesces to the newest request, which is the right
semantics for a rolling feed. Allowing 100 pending builds would queue obsolete
work that can only publish if it is newer than what is live. The serialized
publish queue is short (seconds per job) and does not need it either.

### 4.2 `SearchTern`

| File | Change |
| --- | --- |
| `backend/release_feed.py` | Validates `generated_at` (present, ISO-8601, not more than 1 h in the future) before any shard is downloaded. |
| `backend/catalog_repo.py` | `/health` now reports `feed_generated_at`, `feed_age_hours`, `feed_state`, `upstream_stale`, `publisher_success_at`, `publisher_age_hours`, `serving_generation`, `serving_age_hours`, `last_contention_at`. A stale upstream feed marks an otherwise fresh catalog `degraded`. Added `count_and_generation()` and generation-tagged `dataset()`. |
| `backend/api.py` | `X-Catalog-Generation` on `/count` and `/dataset`; count and generation read under one lease; busy scheduler ticks call `ingest.note_contention()`. |
| `backend/ingest.py` | `reconcile_stats()` proves raw = valid + rejected and valid = exclusions + unique + duplicates, or fails the run; lineage recorded in the report and in `catalog/status.json`; `note_contention()`. |
| `backend/publisher.py` **new** | One-shot publisher entrypoint. No web server, no scheduler. Transient feed errors retried; contention retried a bounded number of times and recorded; exit 0 published/unchanged, 1 failed, 2 still busy. |
| `backend/scraper.py` | Retired `pages/searchtern.json` from `ALL_SOURCES` and `_update_database()`. The parser stays for explicit historical/backfill URLs. |
| `backend/test_*.py` | 24 new tests covering timestamps, freshness separation, count/dataset identity, lineage, contention, publisher retry/exit codes, and the retired source. |

### 4.3 Count lineage

A publication now records:

| Field | Meaning |
| --- | --- |
| `raw_rows` | rows read from every upstream shard |
| `invalid_rows` | missing company/role/link or non-http link |
| `non_us_rows` | excluded by the US-only rule |
| `undated_rows` | date could not be parsed |
| `expired_rows` | older than `SCRAPER_MAX_AGE_DAYS` |
| `duplicate_rows` | merged into an earlier identical listing |
| `publishable_rows` | staged unique rows (what the artifacts contain) |
| `catalog_rows` | rows in the active SQLite generation |

Invariants, enforced before publication:

```
raw_rows       = valid + invalid_rows
valid          = non_us + undated + expired + duplicate_rows + publishable_rows
publishable    = rows in the dataset artifact = catalog_rows of the generation
```

`/count` returns the catalog row count of the same generation `/dataset` serves,
and both endpoints are labelled with `X-Catalog-Generation`.

### 4.4 Freshness contract

| Field | Event |
| --- | --- |
| `feed_generated_at` | upstream feed generation (manifest `generated_at`) |
| `last_publication` / `data_age_hours` | catalog generation published |
| `publisher_success_at` / `publisher_age_hours` | last successful publish attempt |
| `serving_generation` / `serving_age_hours` | generation this replica activated |
| `catalog_state` | local activation state (`ready` / `degraded` / …) |
| `feed_state` | `fresh` / `stale` / `unknown`, judged by `SCRAPER_MAX_AGE_HOURS` |

The six-hour default threshold was reviewed, not changed. It remains the
catalog freshness SLO (the feed tiers publish several times an hour, and a
priority tick is minutes); lowering it to 15 minutes would page on one missed
scheduler slot, which GitHub cron cannot promise. `feed_state` now makes a
stalled upstream visible independently of that threshold.

### 4.5 Feed source providers

The contract is versioned in the producer repository at
`docs/feed-contract.md`. SearchTern consumes it through one of two providers in
`backend/feed_source.py`; both feed the same parser, shard verification and
staging path.

| Provider | Selected by | Default | Bytes from |
| --- | --- | --- | --- |
| public GitHub release | `SEARCHTERN_FEED_SOURCE` unset or `public` | yes | release assets |
| private SearchTern Data API | `SEARCHTERN_FEED_SOURCE=private` | no | short-lived signed R2 URLs |

The private provider (`docs/private-feed-api.md`) is fail-closed: it requires
`SEARCHTERN_PRIVATE_FEED_URL` and `SEARCHTERN_PRIVATE_FEED_TOKEN`, accepts only
HTTPS, refuses a download host that is not the API host or listed in
`SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS`, and refuses a generation envelope
whose `generation_id` disagrees with its manifest or whose `complete` flag is
not `true`. It sends the bearer token to the API only; signed URLs are fetched
without it, and neither the token nor a signed URL is ever put in an error
message. An expired signed URL is refreshed up to twice; if the generation
changed during the refresh, ingestion aborts instead of mixing shards.

The public release path is unchanged and remains the rollback option. No
private API is required for search, `/dataset`, `/count`, For You or any other
application request: the application ingests complete generations and serves
its own catalog.

## 5. Publication protocol and failure behaviour

1. Generation writes `pages/{searchtern,listings}.json`, shards and manifests.
2. `release_assets.py upload` hashes locally, compares with the API `digest` and
   `size`, uploads only differing assets, then re-reads the API and requires the
   published digest to equal the local one.
3. `release_assets.py candidate` writes a small artifact containing the two
   manifests and per-asset digests.
4. The serialized `publish` job downloads only that artifact and calls
   `promote`. It refuses when:
   - the candidate has no usable `generated_at`;
   - the published manifest has no usable `generated_at`;
   - the candidate is older than, or equal to, the published one;
   - any referenced asset is missing, has no digest, or has a different digest.
5. Only after all checks does it upload `feed-manifest.json`, then
   `manifest.json`, then verify both.

Consequences:

| Failure | Result |
| --- | --- |
| identical bytes | no upload, no download |
| changed bytes | only changed assets upload; no verification download |
| interrupted upload | asset is missing/wrong → promotion refused |
| old run finishes late | refused as superseded; newer feed stays |
| two promotions race | `feed-publish` serializes them |
| promotion cancelled | `cancel-in-progress: false`; either manifest pair is complete or the previous one is |
| generation times out | publication never starts; previous feed stays |

Residual risk: the large pair and shards use stable asset names, so a changed
asset is replaced before the manifest is promoted. A consumer that fetched the
previous manifest seconds earlier can see a checksum mismatch for that asset and
fail one ingestion attempt; the next attempt reads the new manifest. Eliminating
that window requires content-addressed large assets or uploading them from the
serialized publisher, which would move 602 MB through an Actions artifact; it is
listed as unfinished below rather than hidden.

## 6. Transfer and runtime comparison

Baseline is measured (§1.3, §1.1). "After" figures are byte arithmetic and
step-time arithmetic, not a live workflow run: this task forbids triggering one.

| Scenario | Before | After |
| --- | ---: | ---: |
| Unchanged feed, per run | 1,335 MB transferred | 0 B for data assets; 2 manifests (≈ KB) |
| Pair changed, shards same | 1,335 MB | 602 MB uploaded, 0 downloaded |
| One shard changed | 1,335 MB | 130.7 MB split: only that shard + manifests |
| Medium wall clock | 39 min, cancelled | ~9 min projected (removes ~30 min ECR) |
| All wall clock | 89 min, cancelled | ~59 min projected (removes ECR; budget 75) |
| ECR cadence | implicit, every medium/all run | every 4 h, own job, 55 min budget |

At the intended 60 feed-publisher runs/day, the old design would move ≈80 GB/day
if every run succeeded. With digest comparison, unchanged assets move 0 bytes;
the real saving depends on how often the pair changes, which cannot be measured
without running the workflow. That dependency is stated instead of claimed.

## 7. Runbook

### 7.1 Feed is stale (`feed_state: stale`)

1. `gh run list --repo KSaifStack/SearchTern-Listings --limit 20`.
2. If the newest generation workflow is queued: check the per-tier group is not
   stuck on a dead run; cancel it if it exceeded its timeout.
3. If no run was created: this is GitHub scheduler delay; dispatch the tier with
   `gh workflow run update-light.yml` (or `update-ecr.yml` for ECR).
4. If runs are cancelled at the timeout: inspect the step timings; a regression
   is almost always a source crawl that moved into a tier it should not be in
   (the ECR bug) or a new slow source.
5. Confirm recovery with `/health.feed_generated_at` and `feed_state: fresh`.

### 7.2 Workflow appears stuck

- Generation: one run per tier may be active; a same-tier pending run replaces
  an older pending one, so "missing" ticks are expected under load.
- Publication: `feed-publish` runs seconds; if it is queued for more than a
  couple of minutes, a previous promotion is hung. Cancel that job, not the
  generation job.
- Never set `cancel-in-progress: true` on `feed-publish`.

### 7.3 Publication failed

- Check `release_assets.py upload` output: a failed post-upload verification
  means the API digest does not match the local bytes; do not promote.
- Check `promote` output: `superseded`, `already published`, `incomplete asset
  set` are refusals, not crashes. A newer generation will promote.
- The previous release stays current in every refusal path.

### 7.4 Stale or superseded candidate

No action. The candidate's run is green with `"promoted": false`; the newer feed
is already live. Do not re-run the older workflow to "make it publish".

### 7.5 Catalog publisher failure

```bash
# one publication, bounded retries, no web server
CATALOG_ROLE=publish python backend/publisher.py --json
# exit 0 published/unchanged, 1 failed, 2 lock still held
```

Read `catalog/status.json` (`last_attempt_status`, `last_error`, `last_lineage`,
`last_contention_at`) or `/health`. A failed run never moves the pointer; the
previous generation keeps serving.

### 7.6 Rollback

```bash
python -c "import catalog_store, ingest; s=catalog_store.open_store(); \
print(ingest.rollback(s, '<generation>'))"
```

`catalog_store.generations(store)` lists retained generations (3 by default).
Rollback is a pointer move; artifacts were never deleted inside retention.

## 8. Production configuration matrix

Every name below is read from `backend/*.py`. Nothing is invented, and no value
is a real credential. `CATALOG_STORE` has no default in code: a deployment that
lacks it fails at startup instead of silently using local disk.

### 8.1 Publisher service (Railway, separate service)

| Variable | Required | Secret | If missing |
| --- | --- | --- | --- |
| `CATALOG_ROLE=publish` | yes | no | Default is `publish`; set it explicitly so a copy-paste cannot serve |
| `CATALOG_STORE=r2` | yes | no | Startup error; no LocalStore fallback in a deployment |
| `R2_ENDPOINT` | yes with `r2` | no | `CATALOG_STORE=r2 requires R2_ENDPOINT` |
| `R2_BUCKET` | yes with `r2` | no | same startup error |
| `R2_ACCESS_KEY_ID` | yes with `r2` | yes | same startup error; must be write-scoped |
| `R2_SECRET_ACCESS_KEY` | yes with `r2` | yes | same startup error |
| `R2_PREFIX` | optional | no | empty prefix |
| `DATABASE_URL` | yes | yes | advisory lock fails; publication cannot start |
| `SEARCHTERN_FEED_CACHE` | optional | no | temp workspace |
| `CATALOG_CACHE_DIR` | optional | no | `backend/.catalog-cache` |
| `CATALOG_KEEP_GENERATIONS` | optional | no | implementation default retention |
| `SCRAPER_MAX_AGE_DAYS` | optional | no | 90-day listing window |
| `SCRAPER_MAX_AGE_HOURS` | optional | no | 6h catalog-age threshold used by `/health` |
| `CATALOG_REFRESH_SECONDS` | optional | no | 60s pointer poll |
| `CATALOG_POINTER_TTL_SECONDS` | optional | no | 30s pointer cache |
| `INGEST_PING_URL` | optional | no | no dead-man's-switch ping |
| `API_KEY` | only if `/update` is kept | yes | `POST /update` header check |

Start command: `python backend/publisher.py --json`. Railway Cron, one-shot.
Overlapping executions are safe: the second exits `2` (busy) without touching
the pointer.

### 8.2 Serving service

| Variable | Required | Secret | If missing |
| --- | --- | --- | --- |
| `CATALOG_ROLE=serve` | yes | no | Default `publish` would register the scheduler |
| `CATALOG_STORE=r2` | yes | no | startup error |
| `R2_ENDPOINT`, `R2_BUCKET` | yes | no | startup error |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | yes | yes | startup error; must be **read-only** |
| `CATALOG_READ_ONLY=1` | recommended | no | store still read-only via role, but set it for defence in depth |
| `DATABASE_URL` | yes for auth/For You | yes | auth and tracker endpoints fail; catalog reads still work |
| `API_KEY` | yes | yes | protected endpoints reject |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | yes for auth/For You | yes | those endpoints fail |
| `PUBLIC_API_URL`, `PUBLIC_SITE_URL` | optional | no | default links |
| `SMTP_*`, `DIGEST_*` | only on the digest service | mixed | digest endpoint unavailable |
| `CATALOG_REFRESH_SECONDS`, `CATALOG_POINTER_TTL_SECONDS` | optional | no | 60s / 30s |

A serving replica with no activated generation answers `503` on catalog
endpoints; after activation it keeps serving through an R2 outage and reports
`catalog_state: degraded` rather than returning an empty board.

### 8.3 Feed source selection (publisher)

| Variable | Required | Secret | If missing |
| --- | --- | --- | --- |
| `SEARCHTERN_FEED_SOURCE` | optional | no | defaults to `public`; any value other than `public`/`private` fails loudly |
| `SEARCHTERN_FEED_MANIFEST_URL` | optional | no | public manifest URL |
| `SEARCHTERN_PRIVATE_FEED_URL` | with `private` | no | `SourceConfigError` before ingestion starts |
| `SEARCHTERN_PRIVATE_FEED_TOKEN` | with `private` | yes | `SourceConfigError`; read-only feed scope |
| `SEARCHTERN_PRIVATE_FEED_GENERATION` | optional | no | uses `/v1/feed/current` |
| `SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS` | recommended with `private` | no | only the API host is trusted; signed R2 URLs are refused |

### 8.4 Upstream workflows

| Item | Required | Notes |
| --- | --- | --- |
| `GITHUB_TOKEN` | yes | `permissions: contents: write` (release + cache commit) |
| Repository release `feed-latest` | yes | created by the first successful publish |
| `SEARCHTERN_REPO`, `SEARCHTERN_RELEASE_TAG`, `SEARCHTERN_FEED_DELIVERY=release`, `SEARCHTERN_SHARDS=1` | set in the workflow | not repository secrets |
| `--ecr` | only `update-ecr.yml` | never add it to another workflow |
| Watchdog GitHub App | optional/not created | Actions:write on this repository only, not a PAT |

## 9. Cutover runbook

Do not deploy from `main` until the service has catalog storage: without
`CATALOG_STORE`/`R2_*` the publisher build fails at startup, and the serving
build has no catalog to read.

### Step 1 — upstream release activation (operator)

1. Merge the pipeline branch to the default branch. **GitHub schedules only run
   from the default branch**; merging to `dev` changes nothing.
2. After merge, dispatch `update-light.yml` manually once. Verify: generation
   step green, upload summary `uploaded: []` or only changed assets, publish
   step promotes, `manifest.json` `generated_at` advances.
3. Dispatch `update-medium.yml`, then `heavy`, then `all`, watching the runtime
   against each timeout. `update-all.yml` has a 75-minute budget now that ECR is
   not inline.
4. Dispatch `update-ecr.yml` alone, in an isolated fork or with publication
   disabled, to measure the first full crawl against 55 minutes. If it does not
   fit, split the crawl into bounded shards; do not raise the timeout blindly.
5. Confirm `release_assets.py status` reports `consistent: true`.
6. Abort: disable the new workflows in the Actions UI (or revert the merge
   commit). The old stable assets are still present, but they are frozen at the
   pre-change generation, so reverting means downstream must also be pointed
   back at the legacy source (see Step 5).

### Step 2 — first R2 generation

1. Create the bucket and two credentials: one write-scoped (publisher), one
   read-only (serving). Keep them out of upstream workflows.
2. Set publisher variables from 8.1, run `python backend/publisher.py --json`
   once by hand. Expect exit 0 and `status: published`.
3. Verify the pointer and generation objects with `catalog_store.generations()`;
   read back a dataset artifact and compare its row count with the report.
4. Abort/rollback: nothing in production reads R2 yet, so deleting the test
   bucket is safe. Do not delete a bucket that already serves traffic.

### Step 3 — publisher service

1. Create the Railway service with the 8.1 variables and the one-shot start
   command; no HTTP port, no public domain.
2. Confirm one scheduled run publishes; a second overlapping run exits 2 and
   records `last_contention_at`.
3. Restart the service mid-run and confirm the next run rediscovers the pending
   manifest (the generation id is content-derived, so a repeated publication is
   idempotent).
4. Abort: stop the service. The active catalog is untouched.

### Step 4 — serving services

1. Set `CATALOG_ROLE=serve`, read-only R2 credentials, `CATALOG_READ_ONLY=1`.
2. Deploy one replica. Confirm `/livez` 200, `/readyz` 200 with
   `catalog_generation`, `/health` 200 with `catalog_loaded: true`.
3. Confirm no ingestion scheduler is registered (`next_scrape` is `unknown` on a
   serve replica).
4. Scale to the remaining replicas; each activates the same pointer within
   `CATALOG_REFRESH_SECONDS`.
5. Only after a publisher success and a verified serving generation, disable the
   old in-API ingestion scheduler. Never disable it first.
6. Abort: point traffic back at the previous deployment; the old PostgreSQL path
   is still intact until that scheduler is removed.

### Step 5 — controlled traffic validation

Compare, with the same query window:

- `/count` vs `/dataset` row count and `X-Catalog-Generation`;
- a fixed sample of stable listing ids from the old catalog in `/jobs/{id}`;
- `/recent`, search, filters, `/dataset`, `/sitemap.xml`;
- For You and agent endpoints if they are enabled;
- one rollback: `ingest.rollback(store, '<previous-generation>')`, verify
  `/health.serving_generation` changes on every replica, then roll forward.

Abort if: counts differ between `/count` and `/dataset`; the generation header is
missing or differs between replicas; more than a small, explained set of ids is
missing; or a rollback does not converge within two poll intervals.

### Step 6 — post-cutover monitoring

Watch `/health` (`status`, `feed_state`, `publisher_age_hours`,
`serving_age_hours`, `last_contention_at`), the dead-man's switch from
`docs/monitoring.md`, Actions cancellation counts per tier, and R2 operation and
storage growth. Alert thresholds are in `docs/monitoring.md`.

Actions that need explicit operator approval: any production deploy or restart,
any variable change, running `retention.py --delete`, rolling back a
generation, and disabling the legacy scheduler.

### Step 7 — private data platform provider (separate approval)

This is a feed-source change, not part of the catalog migration. Do not start it
until `searchtern-api` is deployed and has published at least one complete
generation. Passing the mocked provider tests proves the client contract only.

1. Validate the API in isolation: `/v1/health`, `/v1/feed/current`,
   `schema_version: 1`, `complete: true`, and `generation_id` equal to
   `manifest.generated_at`.
2. Confirm every download URL is HTTPS on the expected R2 host, carries a
   short expiry, and does not require the bearer token.
3. Set `SEARCHTERN_FEED_SOURCE=private`, `SEARCHTERN_PRIVATE_FEED_URL`,
   `SEARCHTERN_PRIVATE_FEED_TOKEN`, and
   `SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS` in isolated staging only. Run
   `python backend/publisher.py --json` once.
4. Compare counts, a fixed sample of ids, artifact checksums and freshness with
a public-provider ingestion of the same generation. They must match; the
provider must not change the catalog contract.
5. Re-run with the selector unset and confirm the public path still publishes.
6. Do not make private the default and do not retire the public release until
an agreed observation period has passed.

Rollback: set `SEARCHTERN_FEED_SOURCE=public` (or unset it) and restart the
publisher. No data migration is involved; catalogs are content-derived from the
manifest, and the previous generation stays live until the next successful
publication. Abort conditions: any envelope/manifest generation mismatch, a
single untrusted download host, `complete: false`, or a catalog count differing
from the public provider's for the same generation.

## 10. Production-readiness checklist

- [ ] `CATALOG_STORE` and `R2_*` present on the production service (currently absent)
- [ ] Publisher service deployed and running one successful generation
- [ ] Serving service switched to `CATALOG_ROLE=serve` with read-only credentials
- [ ] `/count` and `/dataset` agree and carry the same generation header
- [ ] `feed_state`, `publisher_age_hours`, `serving_age_hours` visible in `/health`
- [ ] `INGEST_PING_URL` dead-man's switch configured
- [ ] Uptime check updated to accept `degraded` only during known maintenance
- [ ] Leaked Password Protection enabled (Supabase dashboard — still open)
- [ ] Upstream workflows reviewed and merged; first ECR run observed
- [ ] No legacy source remains in `/sources`
- [ ] Rollback generation retained and tested in staging
- [ ] Retention dry-run reviewed and a storage budget approved before `--delete`
- [ ] `searchtern-api` implemented and publishing complete generations
- [ ] Private provider validated against the public provider, then left opt-in

## 10. Watchdog and R2 evaluation (not implemented)

**GitHub cron cannot be made reliable from inside the repository.** The measured
delay (up to 49 minutes) and dropped slots need a second scheduler. Recommended:
a Cloudflare Worker Cron Trigger that reads `manifest.json`, compares
`generated_at` with the freshness target, checks for an active run of the target
workflow, and only then dispatches `workflow_dispatch`. Authenticate with a
GitHub App installation token limited to Actions:write on this one repository;
never a broad PAT. Back off on 403/429 and record the scheduled slot so a
duplicate firing is a no-op. Do not run the Python generator in the Worker.
Railway Cron is not recommended for the long generation jobs: an overlapping
execution causes the next one to be skipped.

**R2 for feed artifacts.** At 602 MB per generation, 48 retained generations is
28.9 GB, ≈$0.43/month at $0.015/GB-month, above the 10 GB free tier. Internet
egress is free; Class A/B operations are well under the free allowances at this
volume. Compare with GitHub Releases: free, but the release API rate limits and
the stable-name overwrite window remain. Recommended later step: hybrid — keep
the small manifest on GitHub, put content-addressed large objects in R2 behind
immutable keys, with a separate writer token and read-only consumer token. Not
built in this task because it requires credentials, a bucket, and a provisioning
decision.

## 11. Verification status (local, 2026-12-13)

| Area | Status |
| --- | --- |
| Upstream unit tests | 368 passed (`pytest -q`), including 38 publication-safety, 19 candidate-recovery, 20 asset-retention, 4 end-to-end publication/recovery tests |
| Downstream unit tests | 348 run, 0 skipped against a throwaway PostgreSQL cluster (`initdb` in `/tmp`, port 55439, removed after the run); the same suite still reports 21 skips when `SEARCHTERN_TEST_DATABASE_URL` is unset |
| PostgreSQL-dependent paths | Advisory-lock contention, cross-process lock, crash recovery, migration rehearsal, publication without PostgreSQL writes, RLS/grants: executed, not skipped |
| Feed source provider (mocked private API) | 21 tests: selection, fail-closed config, envelope/manifest consistency, HTTPS and host allowlist, incomplete generation, expired-URL refresh, generation change, token boundary |
| Local end-to-end pipeline | 7 tests: synthetic producer -> shard verification -> staging -> gates -> dataset/SQLite build -> publish -> pointer -> reader activation; public and mocked private providers; restart, corrupt shard, gate failure, rollback |
| Ruff | clean on every new file and on `publisher.py`; 9 pre-existing upstream findings remain repo-wide (unused imports/variables, import order, SIM rules) in unrelated collectors/tests, and downstream keeps its pre-existing `UP017`/`BLE001`/`RUF059` findings in `release_feed.py`/`test_release_feed.py`. Both are style/dead-code findings, not runtime defects. |
| Actionlint 1.7.12 | exit 0, all seven workflows; now run by `lint.yml` on push/PR |
| Workflow YAML contracts | PyYAML parse, tier mapping, cron offsets, concurrency, record/recover steps |
| Digest-skip / promotion / torn-pointer paths | Injected API fakes, no network |
| Candidate durability | Newest-wins, reversed completion order, interrupted upload, duplicate replay |
| Retention | Dry-run classification only; no release asset was deleted |
| Live release metadata (`digest`, `size`) | Read-only: 11 assets, 732,920,685 bytes, all with `sha256:` digests |
| Live pointer `status` | `consistent: true` (legacy release has no `feed-manifest.json` yet) |
| Live retention dry-run | 0 delete, 11 keep, 0 bytes reclaimed |
| Live workflow execution | **Not run** (forbidden); runtime/after-transfer figures are projections |
| Staging deployment | **Not done** |
| Production | **Not changed** |

## 12. Unfinished

- Cloudflare Worker/GitHub App watchdog (design in upstream
  `docs/feed-publication.md`; no infra or credential created).
- `searchtern-api` itself: the consumer provider and its mocked tests exist,
  but no server, private source registry, or private R2 feed bucket does.
- R2 feed bucket provisioning (catalog R2 exists only in staging).
- Python `all` build parallelisation (the ECR extraction buys the budget first;
  measure the next 20 runs before splitting further).
- Leaked Password Protection (requires Supabase dashboard/Management API).
- Production cannot deploy from `main` until `CATALOG_STORE` and R2 credentials
  exist on the service.
- Retention has not been run against the live release; only its dry-run logic is
  tested. The live dry-run still reports `0 delete, 11 keep`.
- Repository-wide lint debt was left untouched by scope: 9 upstream findings and
  the pre-existing downstream findings listed above. None is a pipeline defect;
  `validate_closure.py` has one dead local variable (`dropped_roles`).
