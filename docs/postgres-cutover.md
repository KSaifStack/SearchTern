# Retiring the PostgreSQL catalog (planned, not executed)

The catalog no longer reads from or writes to PostgreSQL. The tables below are
dead weight; deleting them is a production change and is **not** part of this
work. This is the reviewed plan for whoever is authorised to do it.

## What is left in PostgreSQL, and why

| Object | Still needed? | Reason |
| --- | --- | --- |
| `internships` | no | no reader or writer in the catalog path; the legacy scraper (`scraper.py`) still references it but is not scheduled |
| `pruned_job_ids` | no | ids are content-derived now; a removed listing is simply absent |
| `listing_feed_runs` / `_shards` / `_rows` / `_provenance` | no | the publisher stages on local disk; `ensure_schema` no longer creates them |
| `scrape_runs` | no | superseded by `catalog/status.json` |
| `agent_proposals`, `agent_keys`, `agent_settings`, `agent_policies`, `agent_health` | **yes** | user data |
| `foryou_profiles`, `foryou_sent`, `foryou_digest_claims` | **yes** | user data |
| `tracked_jobs` (Supabase) | **yes** | user data, written by the frontend and approved agent proposals |

## Preconditions

1. The backend is deployed reading the catalog (`CATALOG_STORE` configured) and
   `/health` reports the pointer's generation.
2. No deployment in the fleet still runs the pre-migration code. Check for
   `/health` responses that do not contain `catalog_generation`.
3. The generation retention window covers the rollback you want (~3 hours of
   publications). Rolling back after dropping the tables means republishing from
   the feed, which works: the feed is the source, not `internships`.

## Steps

Each step is independently reversible until the table is dropped.

1. **Stop the legacy scraper.** Remove any schedule or manual invocation of
   `scraper.update_database`. Confirm `select max(last_seen_at) from internships`
   stops moving.
2. **Measure.** `select pg_size_pretty(pg_total_relation_size('internships')),
   pg_size_pretty(pg_total_relation_size('listing_feed_rows'));` Record it; this
   is what the free tier gets back.
3. **Revoke client access** (already done by
   `migrations/0003_feed_table_security.sql` for the feed tables). For
   `internships`, if the anon key is still shipped:
   `alter table internships enable row level security;` then
   `revoke all on table internships from anon, authenticated;`
4. **Rename before dropping.** `alter table internships rename to internships_retired;`
   (same for the four feed tables). This is the cheap undo: a rename back.
5. **Observe for one full publication cycle** (two hours). `/health`, `/dataset`,
   `/jobs/<id>`, `/keywords`, `/location`, `/company`, `/sitemap.xml`, For You,
   Agent search.
6. **Drop.** `drop table internships_retired;` after taking a logical backup if
   the retention policy requires one.

## Rollback

- Before step 6: rename back.
- After step 6: nothing restores the old rows, and nothing needs them. The feed
  is the source of truth; `python backend/ingest.py --publish` rebuilds a
  generation from it.

## What this work does **not** do

- No `DROP`, `TRUNCATE`, `DELETE` or `ALTER` was executed against any database.
- No migration file that drops anything was added; the only migration touched is
  `0003_feed_table_security.sql`, which is additive (RLS + REVOKE) and
  idempotent.
- `internships` remains in place and untouched.
