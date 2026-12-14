# SearchTern ecosystem status

Evidence-based snapshot. Every number below was read from the live system or the
repository at the time shown; nothing is carried over from an earlier report.
Measured 2026-12-14 (UTC).

## Repositories

| Repository | Default branch | Head | Notes |
| --- | --- | --- | --- |
| `KSaifStack/SearchTern` | `main` | `3311d8b` | `dev` integrated via PR #114 (merge commit). Branch protection kept; no force-push. |
| `KSaifStack/SearchTern-Listings` | `main` | `a6cd532` | Content-addressed upload fix. |
| `KSaifStack/searchtern-api` | `main` | `a6d5052` | Scheduler work on `fix/independent-scheduling` (`0fd1f2a`), PR #1. |

`SearchTern` before/after: `bfd162f` → `3311d8b` (`dev` `ca0e234` merged in). The
merge was conflict-free (`git merge-tree --write-tree` exit 0). Main-only work
survived: `backend/api.py:182` still reads
`ingest.ingest(publish=True, source=feed_source.open_source())`.

## SearchTern (website + Railway backend)

Live: `https://api.searchtern.net/health` → `status: healthy`, `catalog_state: ready`,
`feed.source: private`, `feed_state: fresh`, `feed_age_hours: 1.9`,
`catalog_rows: 87,842`, `catalog_generation: a1bd56c619069bb7`,
`serving_generation: a1bd56c619069bb7`, `publisher_age_hours: 0.0`.

- R2 bucket `searchtern-catalog` holds `catalog/current.json` pointing at
  `a1bd56c619069bb7`; the previous generation `1e465a93d2e1c891` is retained for
  rollback. `CATALOG_STORE=r2`.
- `/recent` 200 (39 MB), `/dataset` 200 (20 MB), both anonymous and intentional:
  they are the website's own surfaces, separate from the authenticated upstream
  Worker API. There is no `/search` route; the real routes are `/health`,
  `/recent`, `/dataset`, `/keywords`, `/location`, `/company`, `/agent/search`.
- Upstream reconciliation: private feed 133,203 rows / 7 shards → published
  catalog 87,842 rows. The reduction is the product's own gates (US scope,
  age window, normalization/dedupe), not a loss during transport. No claim is
  made about the exact split beyond that: per-gate counts are in the ingest
  report, not in `/health`.

## SearchTern-Listings (public curated feed)

Release `feed-latest`: `manifest.json` `generated_at 2026-12-13T07:16:50Z`,
145,917 rows, 8 shards. All 8 referenced shards exist in the release and their
byte sizes match the manifest (verified against the release asset list).

- `feed-manifest.json` is **absent**. This is the documented legacy state
  (`release_assets.manifest_consistency` returns `legacy release`), not a torn
  promotion.
- The release still carries mutable-basename leftovers from the upload bug:
  `searchtern.json` (473 MB), `listings.json`, `manifest.json`, and
  `searchtern-0000N.json.gz`. They are not referenced by the manifest and are
  what verification tripped over.
- The uploader now stages a copy under the requested content-addressed name
  (`release_uploader()`), covered by 3 new tests; 41 tests pass in
  `Listings/test_release_assets.py`.
- **Not yet republished.** No all-tier run was triggered: the fix must ship
  first, so the next run is the first that can promote a coherent candidate
  including `feed-manifest.json`.

Artifact inventory (distinct surfaces, not one dataset): README projection
(≈18,000-curated target), `pages/listings.json`, `pages/searchtern.json`,
`manifest.json` + shards, country pages, RSS/priority feed. Their intended
boundary is **unresolved** and is the open product decision: the README target is
~18,000 while `searchtern.json` and the release manifest carry far more rows.
Nothing was shrunk or deleted to force a number.

## searchtern-api (private data platform)

- Production Worker + D1 + R2 catalog deployed; generation served and rollback
  exercised before this session.
- Workflows: `collect` and `publish-listings` are `disabled_manually`; `publish.yml`
  remains manual. **Production schedules stay disabled** — enabling them requires
  a staging run proving the new scheduler behaviour.
- Fixed on `fix/independent-scheduling`: private-only change detection (each
  generation records a fingerprint of its collected rows, migration
  `0004_publication_inputs.sql`) and per-source due scheduling derived from D1
  `sources.last_success_at`, not the runner-local checkpoint.
- Measured coverage, unchanged and not overstated: Stripe 31 in-scope rows all
  dropped (shared non-posting URL), Figma 7 rows all overlapping the public
  baseline, Samsara 15 in scope with 9 private-exclusive. Additivity gate stays
  at ≥10 private-exclusive postings over 7 rolling days.

## Workflow state

| Repo | Workflow | State |
| --- | --- | --- |
| SearchTern | `CI` | Green on PR #114 (backend, frontend, Vercel, Railway preview). |
| searchtern-api | `collect`, `publish-listings` | `disabled_manually` (unchanged). |
| searchtern-api | `publish`, `deploy-*`, `reconcile`, `rollback`, `gc`, `validate` | Active. |
| SearchTern-Listings | scheduled publication | Was failing at release upload verification; fix merged, no run since. |

## Known stale documentation / remaining risks

1. `SearchTern-Listings` generated README and country pages are stale
   (`searchtern.ksaif.dev`, `jobscraper` links, hardcoded counts/dates). The
   generator, not the generated file, is the source of truth; not regenerated
   yet.
2. `searchtern-api` `README.md` / `PRODUCTION_READINESS.md` still describe an
   undeployed, Stripe-only implementation.
3. `SearchTern` `docs/readiness.md` still reads as pre-deployment.
4. Public/private artifact boundary (point 3 above) needs a product decision
   before any scope change.
5. Rotated feed token `SEARCHTERN_FEED_TOKEN_SHA256_NEXT` stays unpromoted until
   the 24–48 h observation completes.
6. `SEARCHTERN_FEED_SOURCE` rollback is still "remove the variable and redeploy";
   the public baseline remains the fallback product.
