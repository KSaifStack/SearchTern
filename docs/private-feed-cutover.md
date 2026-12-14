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
