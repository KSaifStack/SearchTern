# Private-feed cutover runbook (backend)

Written 2026-12-14 for the migration from the GitHub release feed to the private SearchTern API.
The code path already exists (`backend/feed_source.py`); this is a configuration change plus a
verification sequence.

## Status: blocked on host access

The automation host that prepared this runbook has no route to the ThinkPad: `~/.ssh/config`
contains only `github.com`, the repository has no deploy workflow (`.github/workflows/ci.yml`
only), and nothing on this host runs the FastAPI backend. The three variables below therefore
could not be applied, and the token could not be transferred. The website is still served from
the public release feed, which remains the rollback path.

## Before touching anything

Record, on the ThinkPad, the current values (names only in any ticket or commit):

- whether `SEARCHTERN_FEED_SOURCE` is set at all (unset = public release feed);
- the current commit of the deployed backend, and how it is supervised (systemd unit or
  container), so the restart command is known in advance;
- `/health` output and one search result count, as the "before" baseline.

## Apply

1. Copy the new token from the API host (`searchtern-api/.local/feed-token`, mode 0600) to the
   backend host over `scp`. Never paste it into a shell history, a ticket or a commit.
2. Set, in the service environment (not in the repository):

   ```env
   SEARCHTERN_FEED_SOURCE=private
   SEARCHTERN_PRIVATE_FEED_URL=https://searchtern-api.ksaifeldawlla.workers.dev
   SEARCHTERN_PRIVATE_FEED_TOKEN=<the token, from the file>
   ```

   Optional: `SEARCHTERN_PRIVATE_FEED_GENERATION` to pin a generation,
   `SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS` to allow additional download hosts.
3. Restart the backend, then confirm the startup validation accepted the configuration. A partial
   configuration raises `SourceConfigError` at startup by design — that is a refusal, not a crash
   to work around.

## Verify

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $SEARCHTERN_PRIVATE_FEED_TOKEN" \
  https://searchtern-api.ksaifeldawlla.workers.dev/v1/feed/current    # expect 200
```

Then on the running backend: the ingest report names generation `gen1-b351757b…` with 133,203
rows and 7 shards; search, filters, pagination, a job detail page and an external apply link all
still work; no `401`/`403` in the logs; and the catalog row count matches the release-feed
baseline it replaced (133,194 public rows plus the private additions).

Two consumer-side facts worth knowing: shard `sha256` covers the **uncompressed** payload, and
Cloudflare returns `403` to Python's `urllib` default User-Agent (`requests`, which
`feed_source.py` uses, is unaffected).

## Rollback

Unset `SEARCHTERN_FEED_SOURCE` (the public GitHub release stays the default) and restart. Verify
`/health` and one search. No data migration is involved in either direction: the catalog is
rebuilt from whichever source is selected.

## Token promotion

Do **not** promote the new token into the primary Worker slot or delete
`SEARCHTERN_FEED_TOKEN_SHA256_NEXT` until the backend has run on it and the observation window
below has passed. No other consumer of `/v1/feed/*` exists in any repository on this host
(inventoried 2026-12-14): only the backend, plus the API's own tests.

## Observation window

Not yet started. Intended checks: ingestion refreshes on schedule, the served generation stays
`complete`, freshness stays inside `MAX_AGE_HOURS=30`, no auth or download failures, and no
duplicate or missing rows versus the release-feed baseline. This runbook makes no claim that
observation happened.
