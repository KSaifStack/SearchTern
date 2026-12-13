# Supabase recovery: read-only mode, storage, and WAL

Operational runbook for the incident of 2026-12-13 and the class of failure it
represents. Nothing here was executed against production as part of this work.

## What happened

`POST /update` on the production API staged 79,553 rows, then its publication
upsert was cancelled by Supabase after 2 minutes:

```
listing_feed_runs.status = 'failed'
error = 'canceling statement due to statement timeout'
```

A second attempt staged 79,565 rows and then failed on:

```
cannot execute UPDATE in a read-only transaction
```

So there were two independent failures, in this order:

1. **`statement_timeout = 2min`** — one 79k-row upsert cannot finish inside it
   against a remote database.
2. **Read-only mode** — the disk filled, and Supabase stops writes at 95%.

## The two limits people confuse

| Limit | Free plan | What it does |
| --- | --- | --- |
| Database size quota | 500 MB | fair-use billing quota, averaged over the period |
| Physical disk | 2 GB, fixed, no autoscale | **read-only at 95% of disk** |

Read-only is enforced on **disk**, not on the 500 MB quota. Disk includes the
write-ahead log. Measured at the time of the incident:

```
database size      683 MB
listing_feed_rows  532 MB   (two staged copies of the same feed)
internships        307 MB
WAL                912 MB
```

683 + 912 MB is 1.6 GB of a 2 GB disk, and the peak while staging was higher.
Two staged copies are not an accident: `ROLLBACK_RUNS_KEPT` was 2.

Read-only lifts by itself once usage drops below 95%, but WAL is
platform-managed. Application SQL cannot delete WAL files; only a checkpoint
and recycling remove them, and a large write holds its WAL until it commits.

## Verify the state

```sql
select pg_size_pretty(pg_database_size(current_database())) as db;
select pg_size_pretty(sum(size)) from pg_ls_waldir();
select relname, pg_size_pretty(pg_total_relation_size(oid))
from pg_class where relname in ('internships', 'listing_feed_rows')
order by pg_total_relation_size(oid) desc;
show default_transaction_read_only;
```

`source = 'configuration file'` with `sourcefile` ending in
`postgresql.auto.conf` means the platform, not the application, turned writes
off. That is the signature of the disk safeguard.

## Identify abandoned staging

A run that never published is safe to drop. Check before deleting:

```sql
select id, status, started_at, finished_at, rows_unique, left(coalesce(error, ''), 80)
from listing_feed_runs
order by id desc
limit 10;
```

Only `failed`, `abandoned`, and `staged/validated` runs that were never a
publication target can be discarded. **A `published` run's staged rows are a
rollback artifact** — under the old architecture, deleting them removes the
ability to `rollback()` to that generation.

## Reclaiming space

Delete does not return disk. Supabase measures physical files, so a `DELETE` of
532 MB leaves dead tuples behind and the disk stays at its high-water mark.

| Operation | Returns disk? | When appropriate |
| --- | --- | --- |
| `DELETE` | no | removing a subset (e.g. one old run) |
| `VACUUM` | no, makes space reusable | after `DELETE`, steady state |
| `TRUNCATE` | yes, immediately | removing **every** staged row, which is the case with `ROLLBACK_RUNS_KEPT = 0` |
| `VACUUM FULL` | yes | a table that must keep some rows and shrink anyway |

`VACUUM FULL` rewrites the table and needs free space roughly equal to its live
size; on a disk already at 95% it can be the thing that fills it. `TRUNCATE` is
the right tool when the table should be empty, because it drops the storage
instead of rewriting it.

## Restoring write access

Read-only is a session-settable GUC, so the account that owns the tables can
turn it off for one session to clean up:

```sql
set default_transaction_read_only = off;
truncate listing_feed_rows;
```

Then confirm:

```sql
select pg_size_pretty(pg_database_size(current_database()));
select pg_size_pretty(sum(size)) from pg_ls_waldir();
show default_transaction_read_only;   -- should be off again for new sessions
```

Do **not** assume the freed disk equals the deleted bytes. WAL and the database
file layout settle asynchronously; re-measure rather than predict.

## Do not retry the old pipeline

Retrying the same publication against the same schema reproduces both failures:

- the single 79k-row upsert still exceeds `statement_timeout`;
- the staged copy of the feed still costs ~530 MB on a 2 GB disk.

The current code lowers that risk (5,000-row batches inside one transaction,
`ROLLBACK_RUNS_KEPT = 0`, staged rows truncated after publication), but the
structural fix is publishing the catalogue outside PostgreSQL. Keep publication
disabled until the catalog path in `docs/catalog-architecture.md` is validated.

## Before re-enabling publication

1. `show default_transaction_read_only` returns `off` for a fresh session.
2. `listing_feed_rows` is empty (or holds only a run being actively published).
3. Disk usage is comfortably below 95%, measured, not estimated.
4. The ingestion path writes zero rows to `listing_feed_rows`.
5. `select relrowsecurity from pg_class` is true for every `listing_feed_%`
   table, and `has_table_privilege('anon', 'public.listing_feed_rows', 'SELECT')`
   is false.
