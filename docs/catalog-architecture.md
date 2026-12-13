# Catalog architecture

The public job catalog is an immutable generation in object storage with a
SQLite read model. PostgreSQL holds user data and the publisher's lock; it no
longer stores, stages, or serves the catalog.

Status: implemented and verified locally against the real feed. Nothing was
deployed, published to Cloudflare R2, or run against production.

## Responsibilities

| Concern | Owner |
| --- | --- |
| Source feed download, validation, normalisation, dedupe | ingestion process |
| Immutable catalog generations, pointer, retention | object store (`LocalStore`, `R2Store`) |
| Catalog reads for every endpoint | SQLite generation, opened read-only |
| Authentication, agent keys/proposals/policies/settings, For You profiles and claims, tracker (`tracked_jobs`) | Supabase / PostgreSQL |
| Serialising publishers across processes | PostgreSQL session advisory lock |

## Objects

```
catalog/generations/<generation>/catalog.sqlite.gz   # read model
catalog/generations/<generation>/dataset.json.gz    # /dataset body
catalog/generations/<generation>/sitemap.xml.gz     # /sitemap.xml body
catalog/generations/<generation>/manifest.json      # checksums + metadata
catalog/current.json                                # the only mutable pointer
catalog/status.json                                 # last attempt/success/error
```

`<generation>` is the first 16 hex characters of the feed manifest's content
hash, so re-publishing an unchanged feed is a no-op and two publishers cannot
disagree about a name.

Publication order is the correctness argument: artifacts → manifest → read-back
verification → candidate activation → pointer. A failure at any earlier step
leaves the previous pointer untouched. Every artifact object is written once;
writing different bytes under an existing generation name is refused
(`ImmutableObjectError`).

## Publication lifecycle

`backend/ingest.py::ingest(publish=True)` — the only publication path, used by
the hourly scheduler, `POST /update` and the CLI:

1. take the session advisory lock (`pg_try_advisory_lock(742032)`, one
   connection, held to the end);
2. download and validate the manifest;
3. download each shard, verify size and SHA-256 prefix, decompress, normalise;
4. stage rows into a temporary **local** SQLite file keyed by the dedupe key,
   merging duplicates with the same rules the old staging table used;
5. run the quality gates;
6. build the three artifacts from the staged rows (streamed, three passes);
7. upload artifacts and manifest, verify every stored object by size and
   SHA-256, then open the candidate database from the store and query it;
8. write `catalog/current.json`;
9. write `catalog/status.json`, ping the dead-man's switch;
10. release the lock, remove the temporary directory.

PostgreSQL writes: the lock only. No rows in `listing_feed_*`, no upserts into
`internships`, no catalog transaction.

## Reads

`backend/catalog_repo.py::CatalogRepository` is the single read interface.
`/dataset`, `/recent`, `/jobs/{id}`, `/jobs/lookup`, `/keywords`, `/location`,
`/company`, `/count`, `/sitemap.xml`, `/health`, For You and Agent search all go
through it. There is no fallback to `internships`.

A request takes a **lease** on the active generation for its whole duration, so
it cannot read job metadata from generation A and keyword data from generation B.
A refresh retires the previous generation and closes its database only when its
last lease is released; cached files are refcounted because two activations of
the same generation share one file.

Query mapping (old PostgreSQL → SQLite), preserving the response contract:

| Endpoint | Old | New |
| --- | --- | --- |
| `/recent`, `/dataset` | `SELECT ... FROM internships ORDER BY date::numeric` | generation artifact / `ORDER BY date_num, id` |
| `/jobs/{id}` | `SELECT * WHERE id` | `SELECT * FROM jobs WHERE id` |
| `/jobs/lookup` | fingerprint computed while scanning every row | indexed `fingerprint` column |
| `/keywords` | `role ILIKE %s` | `lower(role) LIKE lower(?)` |
| `/location`, `/company` | `ILIKE` | `lower(...) LIKE lower(...)` |
| `/count` | `len(rows)` | `SELECT count(*)` |
| `/sitemap.xml` | built per request | published artifact |
| For You | full row list per digest | streamed rows under one lease |
| Agent search | unbounded result lists | bounded (`LIMIT`) |

`date` is a "days ago" string, so `date_num` is stored to preserve the numeric
ordering. `has_overview` is still derived from the description. SQLite's
`lower()` folds ASCII only; a non-ASCII needle matches case-sensitively, which
can only narrow a result, never return a wrong row.

`category_source` is no longer returned by `/jobs/{id}`: no frontend or agent
code reads it, and per-feed provenance now lives in the generation manifest.

### Listing ids

Ids are derived from the content fingerprint
(`company|role|location`, normalised), not from a database sequence:

```python
stable_id(fingerprint) = int(sha256(fingerprint)[:15], 16) % 2_000_000_000 + 1
```

They are stable across republishes, so `/jobs/<id>` links for a listing that is
still in the feed keep working. A listing that left the feed is simply absent, so
`/jobs/<id>` answers 404 (the old `pruned_job_ids` tombstone and its 410 are
gone). Collisions are resolved deterministically by rehashing with a counter.

## Activation and cross-worker refresh

`backend/catalog.py::ActiveCatalog` per worker:

1. read the pointer (cached for `CATALOG_POINTER_TTL_SECONDS`, default 30s; one
   ~150-byte GET per worker per window);
2. if the generation changed, fetch every artifact once and verify size and
   SHA-256 against the manifest;
3. check `schema_version` (currently 2);
4. stream `catalog.sqlite.gz` through SHA-256 and gzip into
   `catalog-<generation>.sqlite` — no 143 MB compressed or 450 MB inflated
   bytes object in memory, and one download instead of download-then-verify;
5. `PRAGMA integrity_check`, row count against the manifest, one probe query;
6. swap the in-memory reference, retire the previous generation.

The API opens the database read-only (`mode=ro`). A failed candidate never
replaces a working catalog.

Refresh cadence: the background loop in `api.py` polls every
`CATALOG_REFRESH_SECONDS` (default 60s) and the pointer cache TTL is 30s, so a
healthy worker sees a new generation within **~60–90 seconds** without a
restart. Requests keep serving the loaded generation during that window.

## Failure behaviour

| Condition | Behaviour |
| --- | --- |
| storage unreachable, valid local generation | keep serving, `catalog_state: degraded`, `poll()` returns `failed` |
| missing/invalid pointer | previous generation stays active |
| missing artifact, corrupt gzip, checksum mismatch, bad SQLite, schema mismatch, row-count mismatch | candidate rejected, previous generation stays active |
| worker starts with no cache | downloads and activates, or answers 503 for catalog endpoints |
| worker starts with a valid cache file | reuses the file (size check), still verifies artifacts |
| artifact stream truncated or altered | digest check rejects it, temp file removed, previous generation stays active |
| no catalog loaded at all | `/health` says so; catalog endpoints answer **503**, never an empty 200 |

`/health` reads the pointer and `catalog/status.json`, so a broken publication is
visible without querying PostgreSQL. `status` is `healthy | running | degraded |
stale | failed | never`, plus `catalog_generation`, `catalog_state`,
`catalog_rows`, `catalog_loaded`.

## Rollback

`catalog_store.rollback(store, generation)` re-verifies an older generation and
moves the pointer. It is a pointer move, not a database write. Retention keeps
`CATALOG_KEEP_GENERATIONS` (default 3) generations, including the current one.

## Configuration

`CATALOG_STORE` is **mandatory**. It selects where the catalog lives, so it has no
default and no fallback: unset, empty, or an unknown value raises
`CatalogConfigError` and the process **fails at startup**. That is deliberate. It
used to default to `local`, so a deployment that forgot the variable booted
against an empty `backend/.catalog`, answered 503 from every catalog endpoint, and
reported `/health` 200 with `status: never` -- an outage that looked configured.

| `CATALOG_STORE` | Use |
| --- | --- |
| `r2` | Any deployed environment. Requires all four `R2_*` variables; a missing one fails startup and names it. |
| `local` | Tests and an explicit local run only. Never a fallback, never a production value. |

Serving and publishing read the same variable but need different credentials:
serving instances get a **read-only** token, publishers a write token. Neither
falls back to PostgreSQL: the catalog has no database read path any more.

Configuration errors and availability are separate. A valid configuration that
cannot reach R2 for a while keeps serving the generation it already activated
(`catalog_state: degraded`, `/health` 200). An instance that has never activated a
generation answers **503** on catalog endpoints and on `/health`, so a load
balancer does not treat it as ready.

`CATALOG_STORE=local` is refused when the process looks hosted: any of
`RAILWAY_ENVIRONMENT_ID`, `RAILWAY_ENVIRONMENT`, `RENDER`, `RENDER_SERVICE_ID`,
`FLY_APP_NAME`, `K_SERVICE`, `KUBERNETES_SERVICE_HOST`, `DYNO`,
`ECS_CONTAINER_METADATA_URI_V4`, `WEBSITE_INSTANCE_ID` set to a non-empty value
fails startup, naming the variable. A container's filesystem is replaced on every
deploy, so a local catalog there is a catalog that disappears. A local checkout
that genuinely runs inside a container (compose, devcontainer, CI image) opts in
with `CATALOG_ALLOW_LOCAL=1`.

### Probes

| Path | Meaning | Answers |
| --- | --- | --- |
| `/livez` | the process serves requests | 200 always, no dependencies |
| `/readyz` | a generation is activated locally | 200/503, no network |
| `/health` | detailed pipeline state | 200 when a generation is loaded, 503 when none is, even if the body says `never` |

The split matters during a storage outage: `/readyz` and `/health` stay 200
because the instance keeps serving, while `/livez` only fails if the process is
actually broken. Point restart-and-routing decisions at the matching probe.

| Variable | Meaning |
| --- | --- |
| `CATALOG_STORE` | **required**: `r2` or `local` (explicit only) |
| `CATALOG_LOCAL_ROOT` | root for the filesystem backend (default `backend/.catalog`); only read when `CATALOG_STORE=local` |
| `R2_BUCKET`, `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | R2 backend; `R2_ENDPOINT` is account-specific (`https://<account-id>.r2.cloudflarestorage.com`) |
| `R2_PREFIX` | optional key prefix |
| `CATALOG_CACHE_DIR` | where activated databases are cached |
| `CATALOG_KEEP_GENERATIONS` | retained generations (3) |
| `CATALOG_REFRESH_SECONDS` | worker poll interval (60) |
| `CATALOG_POINTER_TTL_SECONDS` | pointer cache (30) |
| `SCRAPER_MAX_AGE_HOURS` | freshness threshold for `/health` (6) |

No secret is read by the frontend; only the publisher and the backend read
`R2_*`.

## Free tier

Measured on the real 79,551-row feed (`tools/catalog_parity.py`, 2026-12-13):

| | value |
| --- | --- |
| `catalog.sqlite.gz` | 143.7 MB (450.7 MB uncompressed) |
| `dataset.json.gz` | 3.66 MB (18.7 MB uncompressed) |
| `sitemap.xml.gz` | 0.49 MB (6.9 MB uncompressed) |
| objects per publication | 5 (3 artifacts + manifest + pointer) + 1 status write |
| operations per publication | ~10 (5 PUT, ~3 GET read-back, 2 pointer/status) |
| hourly publication, 30 days | ~7,200 operations |
| storage with 3 generations | ~443 MB |

R2 free tier (10 GB storage, 1M Class A, 10M Class B per month) is not close to
being a constraint at these numbers, and the operation count is per *publication*,
not per job.

The local disk footprint is the real cost: on disk one generation is ~450 MB and
a refresh briefly holds two. A worker peaks at **30 MB RSS** during activation
(the artifact streams to disk, it is never a bytes object) and 1.7 s cold / 0.8 s
warm. Ingestion peaks at **608 MB RSS**. A 512 MB container is not enough for
ingestion; run it as its own process/job with ≥1 GB and ≥1.5 GB of disk.

## R2 backend

The adapter is complete: SigV4, explicit connect/read timeouts (a hung socket must
not hold the advisory lock), a bounded 3-attempt retry with backoff, retries
skipped for missing keys, `Content-Encoding: gzip` and `Content-Type` on every
artifact, and `stream()` so a 143 MB artifact is never a bytes object.

`tools/r2_staging.py` is the only thing that talks to a real bucket:

```bash
python tools/r2_staging.py --check     # credentials, immutability, encodings
python tools/r2_staging.py --publish   # live feed → staging bucket
python tools/r2_staging.py --verify    # activate from R2, assert endpoints
```

It refuses to run unless `CATALOG_STORE=r2`, and refuses a prefix that does not
name a staging namespace without `--allow-prefix`. The full procedure and the
cutover gates are in `docs/r2-staging.md`.

Verified without credentials: the whole publish → activate → query path over the
adapter's real key mapping, with a fake S3 client (`backend/test_catalog.py`).
**Unverified:** the Cloudflare service itself — signed requests, retry
behaviour, ETags, header storage, and a 143 MB streamed GET.

## Production cutover (not executed)

Prerequisites: R2 bucket + credentials, staging publication verified, one
scheduler, `/health` green on the staging service.

1. Deploy the backend with `CATALOG_STORE=r2` and the R2 variables.
2. Run the publisher once; it writes a generation and moves the pointer.
3. Confirm `/health`, `/dataset` (`X-Dataset-Version`, count), `/recent`,
   `/jobs/<id>`, `/keywords`, `/location`, `/company`, `/sitemap.xml`, For You
   and Agent search against the new model.
4. Leave `internships` untouched. Retiring it is a separate, reviewed plan:
   `docs/postgres-cutover.md`.

Rollback during cutover: roll the pointer to the previous generation
(`catalog_store.rollback`). `CATALOG_STORE` is not a switch to flip back -- the
old PostgreSQL read path is gone, and an unset value now refuses to boot rather
than quietly serving an empty local directory.
