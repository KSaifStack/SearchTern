# External monitoring

`/health` is useful, but it is self-reported: when the process is dead, nothing
answers. Monitoring must be external and must not depend on the API describing
its own failure.

## Two signals, two jobs

| Signal | Watches | Fails when |
| --- | --- | --- |
| HTTP check on `/health` | the API and its database read | process down, DB unreachable, `status` not `healthy` |
| Dead-man's-switch ping after publication | the ingestion pipeline | no successful publication within the window |

Neither replaces the other. A dead-man's switch catches "the job never ran",
which an HTTP check cannot see if the API is happily serving old data.

## Recommended setup (free tier, no production access needed to prepare)

Researched on 2026-12-12 from the providers' own pages:

- **UptimeRobot Free** — 50 monitors, 5-minute checks, keyword monitors,
  email/mobile alerts, REST API 10 req/min
  (<https://uptimerobot.com/free-uptime-monitoring>).
- **Healthchecks.io Hobbyist** — $0, 20 checks, cron/heartbeat pings, email and
  chat alerts (<https://healthchecks.io/pricing>).

### 1. `/health` keyword monitor

- URL: `https://api.searchtern.net/health`
- Type: keyword monitor
- Keyword: `"status":"healthy"` (the response is JSON; match the compact form)
- Interval: 5 minutes (free plan)
- Alert after: 2 consecutive failures (10 minutes), so a single cold start or
  deploy does not page anyone
- Channels: email plus one chat webhook

A degraded pipeline intentionally fails this check: `degraded`, `stale`,
`failed`, and `never` all mean the board is not being refreshed normally, and
the JSON body contains `"status": "degraded"` instead of `"healthy"`.

### 2. Ingestion dead-man's switch

Ingestion sends one HTTP GET to `INGEST_PING_URL` after a successful
publication (`backend/ingest.py::_ping_monitor`, best effort, never blocks a
publish). Set it to a Healthchecks.io ping URL:

- Period: **8 hours** (the scheduler runs hourly; 8h allows several missed runs
  before alerting)
- Grace: **1 hour**
- Alert: email

If ingestion crashes, the feed is unreachable, or publication is gated off, the
ping stops and the check alerts — even though `/health` may still answer.

## Thresholds and escalation

| Condition | Signal | Meaning | First action |
| --- | --- | --- | --- |
| `/health` fails 2 checks (10 min) | HTTP | API or DB down | Check Railway service status and DB health |
| `status` is `stale` (catalog older than `SCRAPER_MAX_AGE_HOURS`, default 6) | HTTP | publication stopped | Run ingestion manually in validate mode; read `last_error` |
| `feed_state` is `stale` while `status` is `degraded` | HTTP | upstream feed stopped, catalog was rebuilt from an old manifest | Check the `SearchTern-Listings` workflows; dispatch the stalled tier |
| `last_contention_at` keeps advancing | HTTP | scheduled ticks keep losing the publication lock | Move publication to the dedicated publisher; check for a hung run |
| `status` is `failed` | HTTP | last run failed and data is old | Read `/health.last_error`; fix feed/shard; re-run |
| no ping for 9 hours | heartbeat | ingestion never completed | Check cron/scheduler logs, then run ingestion |
| shard checksum error | ingestion log | publisher changed bytes | Do not publish; compare manifest and retry |

Escalation: alert → owner checks `/health` and Railway logs → if the feed itself
is broken, leave the previous dataset live (publication is atomic) and fix the
feed. Recovery is a normal ingestion run; no manual data repair is expected
unless a migration is involved.

## What this does not cover

- Email delivery (a separate provider; its failures must not page the board).
- Category quality drift.
- Slow queries under load.

## Setup steps (owner, outside production code)

1. Create a free UptimeRobot account and add the keyword monitor above.
2. Create a Healthchecks.io check (period 8h, grace 1h), copy its ping URL.
3. Set `INGEST_PING_URL` in the backend environment.
4. Send one test alert from each provider.
5. Record the alert recipient and the on-call expectation.

No account, credential, or alert is created by this repository.
