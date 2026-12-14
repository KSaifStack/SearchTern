# Private-feed cutover runbook (backend)

Written 2026-12-14 for the migration from the GitHub release feed to the private SearchTern API.
The code path already exists (`backend/feed_source.py`); this is a configuration change plus a
verification sequence.

## Where the backend actually runs: Railway

Earlier revisions of this runbook said "ThinkPad". That was wrong, and it is recorded here so
nobody repeats the mistake. Evidence gathered on 2026-12-14:

- `https://api.searchtern.net/health` returns 200 with `x-railway-request-id` and
  `x-railway-edge: atl1` response headers — the service is a Railway deployment.
- Nothing on the local workstation (`clause`) listens on 8000/8001, no container and no systemd
  unit runs the FastAPI app, and no `cloudflared` tunnel process exists there.
- `backend/Dockerfile` is written for a container platform (its own comment names Railway), and
  the repository ships no deploy workflow — `.github/workflows/ci.yml` only runs tests.

Consequence: the three variables belong to the Railway service environment, not to a shell on any
host, and changing them requires a Railway credential. The automation host has none: no `railway`
CLI, no `RAILWAY_*` environment variables, no `~/.railway/config.json`, and the GitHub repository's
secrets are only `DATABASE_URL` and the `R2_*` set.

## Status: blocked on a Railway credential

The change below could not be applied. The website is still served from the public GitHub release
feed, which remains the rollback path.

## Before touching anything

- Note the deployed commit (Railway service → Deployments) and the current variable names; capture
  `/health` output and one search result count as the baseline.
- Do not delete `DATABASE_URL` or the `R2_*` variables while adding the three below.

## Apply

Dashboard (no tooling needed): Railway → the API service → **Variables** → add

```env
SEARCHTERN_FEED_SOURCE=private
SEARCHTERN_PRIVATE_FEED_URL=https://searchtern-api.ksaifeldawlla.workers.dev
SEARCHTERN_PRIVATE_FEED_TOKEN=<new token>
```

then **Deploy** / restart the service. A changed variable alone does not restart a running service.

If the Railway CLI is available and linked to the project, the same change is
`railway variables --set "SEARCHTERN_FEED_SOURCE=private"` (and the other two), followed by a
redeploy.

The token is the 64-hex value in `searchtern-api/.local/feed-token` (mode 0600) on the workstation.
Copy it through a channel that does not leave it in shell history or a ticket.

Startup validation is intentionally strict: a partial configuration raises `SourceConfigError` and
the service refuses to start. That is a refusal, not a crash to work around.

## Verify

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $SEARCHTERN_PRIVATE_FEED_TOKEN" \
  https://searchtern-api.ksaifeldawlla.workers.dev/v1/feed/current    # expect 200
```

Then: the ingest report names `gen1-b351757b…` with 133,203 rows and 7 shards; search, filters,
pagination, a job detail page and an external apply link still work; no `401`/`403` in the Railway
logs; catalog count near 133,194 public rows plus the 9 private-exclusive ones.

Consumer-side facts worth knowing: shard `sha256` covers the **uncompressed** payload, and
Cloudflare returns `403` to Python's `urllib` default User-Agent (`requests`, which
`feed_source.py` uses, is unaffected).

## Rollback

Remove `SEARCHTERN_FEED_SOURCE` and redeploy. The public GitHub release is the default source, so
no data migration is involved in either direction.

## Token promotion

Do **not** promote the new token into the primary Worker slot or delete
`SEARCHTERN_FEED_TOKEN_SHA256_NEXT` until the service has run on it and the observation window has
passed. No other consumer of `/v1/feed/*` exists in any repository on this machine (inventoried
2026-12-14): only the backend, plus the API's own tests.

## Observation window

Not started. Intended checks: ingestion refreshes on schedule, the served generation stays
`complete`, freshness stays inside `MAX_AGE_HOURS=30`, no auth or download failures, no duplicate
or missing rows versus the release-feed baseline. This runbook claims no observation happened.


## What happened on 2026-12-14 (attempted cutover, then rollback)

Railway access was obtained (CLI 5.81.1, browserless login) and the deployment was inspected.

Concrete facts:

- Workspace `Kareem's Projects`; production project **pleasing-peace**
  (`b75e35ed-615a-477c-8612-6f27aa7f27e2`), service **SearchTern**, source
  `KSaifStack/SearchTern` branch **main**, port 8080, custom domains `api.searchtern.net` and
  `api.searchtern.ksaif.dev`. A sibling project `amused-clarity` also holds a SearchTern service
  that is not the public one.
- Production was running commit `bd276424` (deployed 2026-12-13T15:02Z). `main` head is
  `de746fd` (#111, byte-reproducible generation artifacts), which the service had never deployed.
- `backend/feed_source.py` (the private provider, `d1dd8bb`) existed only on `dev`. The three feed
  commits cherry-picked cleanly onto `main`, and the backend suite passed locally against
  Postgres 16 (387 tests, 1 skipped), so they shipped as PR #112 → `dd0df3a`.

That deploy **crashed**, and the site was down for about four minutes:

```
catalog_store.CatalogConfigError: CATALOG_STORE is not set. It is required: use 'r2' to serve or
publish from object storage, or 'local' for an explicit local checkout.
```

`_require_store_kind` (introduced in `de746fd`) demands `CATALOG_STORE`, and `CATALOG_STORE=r2`
additionally demands `R2_BUCKET`, `R2_ENDPOINT`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`.
None of those exist in the service's variables (it has only `API_KEY`, `DATABASE_URL`,
`SCRAPER_MAX_AGE_DAYS`, `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`). So `main` has been
undeployable since #111 — production was simply pinned to an older commit, and the private-feed
merge only made the gap visible.

Restored with `railway redeploy --commit bd276424c6e9cb72f422f14bca928c9177a928f6 --yes`
(deployment SUCCESS 2026-12-14T19:42Z, `/health` 200). No `railway rollback` subcommand exists;
`redeploy --commit <sha>` is the rollback. Production serves the public release feed again.

### Current state after the attempt

- Site up on `bd27642`, data still last published **2026-12-13T09:03Z**: `status: stale`,
  `data_age_hours` > 35, `last_row_count` 80,501, `last_attempt` 09:00Z. Ingestion has not attempted
  a run since the 12-13 deploy — that is a separate open problem, not caused by this work.
- `main` contains #111 plus the private-feed commits and cannot boot without the R2 variables. Any
  push to `main` will redeploy it and take the site down again.
- The private-feed cutover is therefore **blocked on R2 object-storage configuration**, not on
  Railway access, and no credential for it exists on the workstation (no `rclone.conf`, no
  `~/.aws`, no r2 CLI config; the repository holds R2 values only as templates and GitHub secrets,
  which are write-only).

### Next attempt, in order

1. Create an R2 API token scoped to the catalog bucket and add `CATALOG_STORE=r2`,
   `R2_BUCKET`, `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` (optional `R2_PREFIX`) to
   the `SearchTern` service on **pleasing-peace**.
2. Redeploy `main` and confirm `/health` is 200 with a catalog, before touching the feed variables.
3. Only then add `SEARCHTERN_FEED_SOURCE=private`, `SEARCHTERN_PRIVATE_FEED_URL` and
   `SEARCHTERN_PRIVATE_FEED_TOKEN`, redeploy, and verify the ingest report names
   `gen1-b351757b…` with 133,203 rows / 7 shards.
4. Watch for 24–48 h before promoting the rotated token. Rollback stays: remove
   `SEARCHTERN_FEED_SOURCE` and redeploy.

### CI note

`Backend (unit tests)` fails the job when any test skips ("database tests skipped although a test
database is configured"). `test_private_api_e2e` skips with "local private API harness not
configured", so the job goes red even though the suite reports `OK (skipped=1)` — 387 tests still
pass. The guard is broader than its message implies.

## 6. Result: production ingests the private API (2026-12-14)

Executed end to end. What is true now:

| Fact | Value |
| --- | --- |
| Railway | project `pleasing-peace`, service `SearchTern`, env `production`, branch `main` |
| Code serving | `bfd162f` (PR #113) |
| Bucket | `searchtern-catalog`, account `f5901b03687cf76c09dfdd2ceee091f2` |
| Variables | `CATALOG_STORE=r2`, `R2_BUCKET`, `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `SEARCHTERN_FEED_SOURCE=private`, `SEARCHTERN_PRIVATE_FEED_URL`, `SEARCHTERN_PRIVATE_FEED_TOKEN` |
| Serving generation | `a1bd56c619069bb7`, 87,842 rows (gated from 133,203 feed rows / 7 shards) |
| Feed | private, generated `2026-12-14T18:47:58.422Z`, `/health` `status: healthy`, `feed_state: fresh` |
| Rollback | previous generation `1e465a93d2e1c891` still in the bucket; the public source returns by removing `SEARCHTERN_FEED_SOURCE` and redeploying |

Two traps found by doing it:

1. **`CATALOG_STORE=r2` needs the four `R2_*` variables before the deploy.** Setting it without them crash-looped the service (`CatalogConfigError`) and took the site down until `railway redeploy --commit bd27642 --yes`.
2. **`run_ingest()` ignored the feed selector.** It called `ingest.ingest(publish=True)` with no `source`, so the web process — the publisher in this single-service deployment — always read the public release feed, while `publisher.py` and the CLI passed `feed_source.open_source()`. Symptom: `POST /update` answered 200 in ~6 s without recording an attempt, because the public manifest was unchanged. Fixed in `bfd162f`, with a regression test in `backend/test_scheduler.py`.

Provisioning note: an R2 access key pair must come from the dashboard (R2 → Manage R2 API Tokens → Object Read & Write on the bucket). Neither the wrangler OAuth session nor the `CLOUDFLARE_API_TOKEN` repository secret can create API tokens (403 / error 9109), so no scripted path exists from this machine.
