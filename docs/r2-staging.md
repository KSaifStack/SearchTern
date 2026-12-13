# R2 staging runbook

Everything needed to take the catalog from "tested against a fake S3 client" to
"served from a real Cloudflare bucket", and the gates that must pass before any
production cutover. Nothing here has been executed against a real bucket: there
are no R2 credentials and no staging deployment.

## 0. Where it actually runs (verified 2026-12-13)

| Fact | Evidence |
| --- | --- |
| Hosting platform is **Railway** for the API, **Vercel** for the frontend | `readme.md`, `CONTRIBUTING.md`, `backend/Dockerfile` comments, and the Railway CLI linked to this directory |
| Project `pleasing-peace`, one environment `production`, service `SearchTern` | `railway status` |
| Production runs `main` at `bd276424` | active deployment metadata |
| Railway CLI is authenticated | `railway whoami` |
| **No `R2_*` variable exists in the project** | `railway variables --json` (names only, values never printed) |
| No `staging` environment exists | `railway environment list` |
| No Cloudflare credentials or CLI on this machine | `wrangler` absent, no `CLOUDFLARE_*`/`R2_*` env |

So the blocking prerequisites are: a staging bucket, a write token, a read-only
token, and a `staging` Railway environment. None of them can be created from
this repository without Cloudflare account access.

### Provisioning the bucket and both credentials

`tools/provision_r2_staging.py` does the whole thing from one provisioning
token, and writes the result to a `0600` env file instead of printing it:

```bash
export CLOUDFLARE_ACCOUNT_ID=...
export CLOUDFLARE_API_TOKEN=...   # Workers R2 Storage Write + create account tokens
python tools/provision_r2_staging.py --bucket searchtern-catalog-staging --prefix staging
```

It creates the bucket (an existing one is reused), looks up the
`Workers R2 Storage Bucket Item Write` and `… Item Read` permission groups, creates
two tokens scoped to that one bucket, then proves them with the real S3 client:
the write token must put/read/delete, the read token must read and must be
refused a write. The S3 Access Key ID is the token id and the secret is
SHA-256 of the token value, per Cloudflare's documented derivation.

Tokens created this way cannot be re-read afterwards, so the env file is the only
copy of the secrets; feed it to the platform and delete it.

### Provisioning the staging service (once credentials exist)

```bash
# 1. staging environment, isolated from production
railway environment new staging

# 2. staging service from this repo (its own R2 write token)
railway up --environment staging --service searchtern-staging -d -y

# 3. secrets, read from stdin so they never enter a command line, shell
#    history, or a log
railway variable set --environment staging --service searchtern-staging --stdin R2_SECRET_ACCESS_KEY
railway variable set --environment staging --service searchtern-staging --stdin R2_ACCESS_KEY_ID
railway variable set --environment staging --service searchtern-staging CATALOG_STORE=r2
railway variable set --environment staging --service searchtern-staging R2_BUCKET=searchtern-catalog-staging
railway variable set --environment staging --service searchtern-staging R2_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
railway variable set --environment staging --service searchtern-staging R2_PREFIX=staging
railway variable set --environment staging --service searchtern-staging CATALOG_ROLE=serve
```

Use `railway variable list --json | jq -r '. | keys[]'` to prove a variable is
present without printing its value.

### Read/write split is enforced, not assumed

`CATALOG_ROLE=serve` makes the process:

- open the catalog store through `ReadOnlyStore`, where `put`/`delete` raise;
- skip the hourly publication job;
- answer `409` on `POST /update` ("use the publisher service").

A publisher (`CATALOG_ROLE=publish`, the default) runs the scheduler, `/update`
and `ingest.ingest()` with the write token. The API therefore needs only an
**Object Read** R2 token, and `tools/r2_staging.py --check --require-tokens`
proves the read token cannot write (`read_token_cannot_write`).

`internships`, `listing_feed_*` and `pruned_job_ids` are not touched by any of
this; the catalog never reads or writes PostgreSQL except for the advisory lock.

## 1. Create the bucket and token (once)

1. Cloudflare dashboard → R2 → **Create bucket**, name e.g. `searchtern-catalog`.
   Pick the region closest to the API deployment (R2 has no per-region pricing,
   but latency is real).
2. R2 → **Manage R2 API tokens** → **Create API token** → permission
   **Object Read & Write**, scope **this bucket only**.
3. Note three values:
   - **Access Key ID** and **Secret Access Key** (shown once),
   - the **S3 endpoint**: `https://<account-id>.r2.cloudflarestorage.com`.
4. Keep a second, separate token for the API service with **Object Read only**.
   The API never writes; only the publisher does.

A staging bucket and a production bucket should be different buckets, not
different prefixes in one bucket. The prefix guard in the tool is a second line
of defence, not the first: `--cleanup` refuses any prefix that does not contain
`staging`, `stage` or `test`, whatever flags are passed.

## 2. Environment

`CATALOG_STORE` is mandatory everywhere: the backend refuses to start when it is
unset, empty, or not `r2`/`local`. `local` is for tests and explicit local runs
only, never a fallback, and it is **refused outright on a hosted instance** (any
Railway/Render/Fly/Kubernetes marker set). `CATALOG_ALLOW_LOCAL=1` overrides that
for a local checkout running in a container; never set it on a deployed service.

Probes: `/livez` is process liveness, `/readyz` is "a generation is activated"
(no network), `/health` is the detailed readiness body.

| Variable | Publisher | API | Example |
| --- | --- | --- | --- |
| `CATALOG_STORE` | `r2` | `r2` | |
| `R2_BUCKET` | staging bucket | staging bucket | `searchtern-catalog-staging` |
| `R2_ENDPOINT` | required | required | `https://<account>.r2.cloudflarestorage.com` |
| `R2_ACCESS_KEY_ID` | write token | read token | |
| `R2_SECRET_ACCESS_KEY` | write token | read token | |
| `R2_PREFIX` | `staging` | `staging` | omit for production |
| `CATALOG_CACHE_DIR` | — | disk path, ~1 GB free | `/var/cache/searchtern` |
| `CATALOG_REFRESH_SECONDS` | — | `60` | |
| `CATALOG_KEEP_GENERATIONS` | `3` | — | |
| `DATABASE_URL` | required (lock) | required (user data) | |

`boto3` is already pinned in `backend/requirements.txt`; the image needs no
change.

## 3. Run the staging verification

```bash
export CATALOG_STORE=r2 R2_BUCKET=... R2_ENDPOINT=... \
       R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=... R2_PREFIX=staging

python tools/r2_staging.py --check      # credentials, semantics, no feed
python tools/r2_staging.py --publish    # live feed → staging bucket
python tools/r2_staging.py --verify     # activate from R2, assert endpoints
```

`--check` proves, against the real service, that:

- PUT → GET → HEAD → LIST → DELETE round-trip;
- writing **identical bytes twice** is a no-op and **different bytes are
  refused** (immutability, without which a republish could corrupt a live
  generation);
- a missing key raises immediately instead of retrying (a 3× retry on every
  miss is 1.5 s added to each activation);
- `Content-Encoding: gzip` and `Content-Type` survive the round-trip.

`--publish` runs the real pipeline: advisory lock, shard download, verification,
local staging, gates, artifact build, upload, read-back verification, candidate
activation from the bucket, pointer write, status write. It prints the
generation, row count and the timing breakdown.

`--verify` is the independent check and the one to run after a cutover. It
downloads the generation from R2 into a throwaway cache, activates it, and
asserts `/count`, `/jobs/{id}`, `/dataset` (field list + count), `/sitemap.xml`,
keyword search, case-insensitive location search, empty-query behaviour and For
You selection.

Expected: `staging: ok`, exit 0.

## 4. Register the staging API

Deploy the backend with the staging environment from §2. Then:

```bash
curl -s https://<staging-host>/health | jq '{status, catalog_generation, catalog_state, catalog_rows}'
curl -s -o /dev/null -D - https://<staging-host>/dataset | grep -i x-dataset
curl -s https://<staging-host>/jobs/<known-id> | jq '.company, .role'
```

- `catalog_state` must be `ready` and `catalog_rows` must equal the published
  row count.
- Restart the service with the same `CATALOG_CACHE_DIR` and confirm the second
  start reuses the cached database (startup should be under a second, no
  re-download of the 143 MB artifact).
- Point a browser at the staging frontend and confirm `/jobs` renders the feed
  from IndexedDB after one `/dataset` download.

## 5. Staging gates (all must pass)

| Gate | Evidence |
| --- | --- |
| `python tools/r2_staging.py --check` exits 0 | tool output |
| `--publish` publishes > 70,000 rows in one generation | tool output |
| `--verify` exits 0 | tool output |
| `/health` reports `healthy`, `catalog_state: ready` | curl |
| `/dataset` `X-Dataset-Count` equals `/count` | curl |
| A second worker sees the new generation within 90 s, no restart | publish while two workers run, then `catalog_generation` on both |
| Killing the publisher mid-run leaves the pointer and the served generation intact | kill during `--publish`, then `/health` |
| Two publishers at once: one wins, one gets 409 / skips | run `--publish` twice concurrently |
| Rollback moves the pointer and readers follow | `catalog_store.rollback` to the previous generation, then `/health` |
| `/jobs/{id}`, `/recent`, `/keywords`, `/location`, `/company`, `/sitemap.xml` match the PostgreSQL numbers from `tools/catalog_parity.py` | curl + parity report |
| Frontend `npm run build`, `npx tsc -b` clean | CI |

## 6. Controlled production cutover

**PostgreSQL stays intact and untouched until every gate above has been
verified by someone other than the person who ran the cutover.** No table is
dropped, truncated or altered during or after the cutover; see
`docs/postgres-cutover.md` for the separate retirement plan, which is out of
scope here.

Order:

1. Publish a production generation to the production bucket (no prefix) while
   production still serves from PostgreSQL. Nothing reads the new generation,
   so this is a pure write with no user impact.
2. Verify it from the outside: `R2_PREFIX= python tools/r2_staging.py --verify
   --allow-prefix`. This reads only.
3. Deploy the API with `CATALOG_STORE=r2` (read-only token, no prefix) in one
   instance/canary if the platform supports it.
4. Compare the canary against production: same `X-Dataset-Version`, same count,
   same `/jobs/<id>` payloads, same `/recent` ordering, same keyword results,
   For You digests produce the same listings.
5. Shift traffic. Keep the old deployment warm and the old `internships` table
   populated for as long as the rollback window requires.
6. Rollback = point traffic back at the old deployment, or roll the pointer to
   the previous generation. Both are minutes, neither touches PostgreSQL.

Do not drop `internships`, `listing_feed_*` or `pruned_job_ids` in the same
change as the cutover. Independent verification comes first, retirement second,
in its own reviewed change.

## 7. Failure injection (run against staging, record the outcome)

| Injection | Expected | How |
| --- | --- | --- |
| R2 unreachable while serving | keeps serving the loaded generation, `/health` `degraded`, refresh logs an error, no 5xx on catalog reads | stop the API's egress (platform network rule) or point `R2_ENDPOINT` at a blackhole in a throwaway instance |
| Corrupt one artifact | activation rejects it, previous generation stays active | upload 8 bytes over `dataset.json.gz` in a throwaway generation |
| Kill the publisher mid-run | pointer unchanged, lock released by connection death, next run proceeds | `kill -9` during `--publish`, then `--publish` again |
| Two publishers at once | one wins, the other gets `IngestBusy` / `409` | run `--publish` twice concurrently |
| Rollback | pointer moves, all workers follow within ~90 s | `catalog_store.rollback` to the previous generation |
| Cold start with an empty cache | downloads 143 MB, activates, serves | delete `CATALOG_CACHE_DIR` and restart |
| Warm start | reuses the cached file, verifies artifacts, under 1 s | restart with the cache intact |
| Two instances | both converge on the same generation without a restart | publish while both run, compare `/health` `catalog_generation` |

## 8. Evidence report template

Fill this in from tool output, not from memory. Every row needs a command or a
URL, and no row may contain a credential.

```
Bucket:                     (name only)
Prefix:                     staging
Generation:                 <16 hex>
Rows:                       <count>
Artifacts:                  catalog.sqlite.gz  <bytes>  sha256 <first 16>
                            dataset.json.gz    <bytes>  sha256 <first 16>
                            sitemap.xml.gz     <bytes>  sha256 <first 16>
r2_staging --check:         pass/fail, timings
r2_staging --publish:       pass/fail, timings, rows
r2_staging --verify:        pass/fail, rows, activation seconds
read_token_cannot_write:    pass/fail
External endpoints:         /health /dataset /recent /jobs/<id> /jobs/lookup
                            /keywords /location /company /count /sitemap.xml
                            For You /agent/search — status + key numbers
Two instances:              generation on each after publish, seconds to converge
Failure injection:          one line per row of §7
Resources:                  cold start s, warm start s, RSS MB, cache disk MB,
                            p50/p95 latency per endpoint
Deviations from local:      anything that differed, and why it is acceptable
```

## 9. What is still unverified

- The real R2 service: signed requests, retry behaviour, ETags, `Content-Type`
  and `Content-Encoding` storage, and 143 MB multipart/streamed GET. The adapter
  is tested against a fake S3 client and now verified end-to-end through
  `tools/r2_staging.py`, but that tool has not been run against Cloudflare.
- R2 egress and operation counts are derived from the local publication
  (5 PUTs, ~3 read-backs, 2 pointer/status writes per publication), not measured
  on the account.
- A multi-worker staging deployment and the 60–90 s propagation window.
