# SearchTern ecosystem status

Evidence-based snapshot. Every number below was read from the live system or the
repository at the time shown; nothing is carried over from an earlier report.
Measured 2026-12-14 (UTC).

## Repositories

| Repository | Default branch | Head | Notes |
| --- | --- | --- | --- |
| `KSaifStack/SearchTern` | `main` | `a7f2622` | `dev` integrated (PR #114), status docs (PR #115–#118), root `README.md` added (PR #118). Branch protection kept; no force-push. |
| `KSaifStack/SearchTern-Listings` | `main` | `e8c9837` | Public-eligibility boundary (PR #1), then the publication outage fix (PR #2–#4). Generated commits continue on top. |
| `KSaifStack/searchtern-api` | `main` | `7ea13df` | Scheduler and fingerprint work (PR #1–#3), independent baseline (PR #4), hourly collection (PR #5). |

## Publication outage and recovery (2026-12-14)

From **2026-12-13T19:06Z** until **2026-12-14T23:04Z** nothing published. Every
tier workflow failed at `Upload changed release assets` with
`<asset>: missing from the release after upload`, and because that step precedes
`Commit and push updates`, no `Update job listings` commit landed: the README,
the country pages and `manifest.json` stayed at the 2026-12-13 generation while
collection itself kept succeeding. The `priority` lane stayed green because it
has no upload step, so the workflow list never showed a total outage.

Three separate defects were needed to publish again:

| Defect | Effect | Fix |
| --- | --- | --- |
| `gh release upload --clobber` on content-addressed names | Four tiers writing one release deleted each other's assets; the loser saw them as missing. Reproduced on a draft release (`HTTP 404` in the loser). | Never clobber a content-addressed name; treat `already_exists` as success. |
| One immediate read after upload | The asset list is eventually consistent, so a just-written asset read as absent. | Re-read with backoff (2 s, 5 s, 15 s). |
| `run: ... \` folding in YAML | Folded to `\ candidate`; argparse got the single word `" candidate"` and every tier died at `Record publication candidate`. | Single-line command. |
| Blanket removal of `--clobber` | The manifests are the pointer and must be replaced, so `manifest.json` could not advance. | Clobber only `feed-manifest.json` and `manifest.json`. |

Verified end to end: run `49413685507` completed **success**, both pointers
written at **2026-12-14T23:04Z**, `manifest.json` `generated_at
2026-12-14T23:02:24Z` with 8 shards, and `d2c93d1 Update job listings [skip ci]`
committed README, countries and caches. The README now reports the real count
(**18,277**, previously a hardcoded 18,250), links `SearchTern-Listings` instead
of the retired `jobscraper` repository, and country pages link back correctly.

## Hourly operation (2026-12-14)

`collect` and `publish-listings` were `disabled_manually` and had **zero runs
ever**, so the API had never updated itself; production re-ingested one
immutable generation hourly and reported `data_age_hours` from ingest time
while `feed_generated_at` aged separately. Both are enabled now, and `collect`
runs hourly (`15 * * * *`) instead of six-hourly — due-ness is decided per source
from D1 `sources.last_success_at`, so the shorter trigger spends no extra rate
budget.

Two further defects blocked the hourly publisher and are fixed:

- `recordedFingerprint` threw `no such table: publication_inputs` because
  migration `0004` was never applied to production D1, so the publisher died
  before it could publish. The table is change-detection bookkeeping, so it is
  now optional in code: absent reads as "nothing recorded", which the existing
  decision already treats as publish-once. Any other D1 error still fails.
- `publish-listings` was scheduled at `0 * * * *`, the minute GitHub most often
  delays or drops, and before the light feed is generated at `:07`. It moved to
  `40 * * * *`.

First successful automated publication: `gen1-1ec12216…`, 2026-12-14T23:24:53Z,
**132,495 rows**, 7 shards, 175,049,579 bytes, `problems: []`, composition
132,486 public-unique / 12 private-unique / 3 overlap / **9 private-exclusive**,
captured from the release generation of 2026-12-14T23:02:24Z. `collect` was
also proven live: 21 rows from three sources (Samsara 14, Figma 7, Stripe 0 with
703 filtered out of scope and 31 shared links dropped).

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

## Independent baseline (2026-12-14, second pass)

`searchtern-api` read its public baseline straight out of this release
(`discoverRelease` → `manifest_url` → shards), so the release asset was the API's
source of truth. That is the blocker that stopped any shrink of the public
artifacts: shrinking would have shrunk the API catalog.

The baseline is now captured into the API's **own object store**
(`baseline/<baseline_id>/…` plus a `current.json` pointer) and published from
there. The release is a capture input, not a runtime dependency.

| Check | Result |
| --- | --- |
| Direct import of the release | 145,917 manifest rows → 135,590 accepted, 10,327 rejected |
| Captured baseline | `base1-d3a0e3e6…`, 135,590 rows, 7 shards, 138,415,601 bytes |
| Independent verification | `ok: true`, `problems: []`, 135,590 rows, 7 shards |
| Coverage vs direct import | 135,581 identities each side; **0 rows only in the import, 0 rows only in the baseline**; identical identity digest |
| Anti-shrink | `high_water_rows` 135,590; a capture below 95% of it is refused unless explicitly allowed |
| Re-capture of identical rows | same `baseline_id`, 0 shards written |

The point for this repository: the public release can now be resized on its own
merits. A smaller release would be **refused** by the capture guard rather than
silently adopted, so the decision stays explicit and reversible.

## Privacy audit and bundle scan (2026-12-14, second pass)

The public-eligibility boundary is unchanged and still fail-closed. New this pass:
the built frontend bundle was scanned. `SearchTern/frontend/dist` (13 MB, a real
build) contains no `sk-`/`ghp_`/JWT/`SUPABASE_`/`service_role` strings, no private
feed token, and no `provenance` field. The only private host in the bundle is
`api.searchtern.net` in the internships client — the intended authenticated
surface — plus `127.0.0.1:8000` / `localhost:8000` dev fallbacks. Publication paths
re-audited: `publish_generation` writes public snapshots only, `feed_manifest`
the public feed only, the release uploader public assets only. No private→public
path was found.

## Release uploader exercised (2026-12-14, second pass)

Unit tests are not an end-to-end exercise, so the uploader was driven against a
controlled **draft** release (`uploader-canary-20261214`, deleted afterwards;
nothing reads a draft, and `discoverRelease` refuses drafts by design).

Real `gh` upload and download, real Releases API digests: 5 content-addressed
assets plus 2 manifests uploaded; every uploaded asset read back with a matching
digest and size; 3 shards all reconciling under both digests (asset digest over
the compressed object, `sha256_16` over the inflated payload); promotion writing
`feed-manifest.json` then `manifest.json`; an incomplete asset set refused with
the pointer byte-identical before and after; successful recovery; a second
identical upload writing nothing. The draft was deleted and the release list is
back to `feed-latest` only.

Still true: `feed-latest` itself has not been republished, so the fix is proven
by exercise, not yet by a real public generation.

## Privacy boundary (2026-12-14)

`Listings/api_showcase.py` rendered README and country pages from the private API
generation with only a 60-day lookback as a filter. No workflow invokes it, so no
leak occurred, but the capability was unsafe. It now requires a positive
allowlist: a row is eligible only when its `id` or canonical apply URL appears in
the published baseline (`pages/searchtern.json`). A missing, empty or
identity-less baseline refuses the run. `Listings/test_public_boundary.py` plants
a private-only sentinel and asserts it is absent from the README, country pages
and every file the stage writes.

## Fingerprint contract (2026-12-14)

A publication is warranted when the public manifest is newer than the served
generation, or when the **effective private inputs** differ from what the served
generation was built from. Effective inputs are the collected file unioned with
the private rows the served generation still carries under TTL. Only `id` and
`url_key` are hashed, sorted, so normalization timestamps cannot churn a
generation. Sources that are not due keep their rows (`retained_not_due`); a
failed source keeps its last-known-good rows; an empty successful board replaces
only its own.

## Staging evidence (2026-12-14, run 49397005243)

`deploy-staging` with `publish=true`: every step succeeded — migrations applied to
staging D1 (including `0004_publication_inputs`), staging Worker deployed,
collection ran, a generation published, and `reconcile --shallow` reported
`problems: []`.

| Measure | Value |
| --- | --- |
| Staging generation | `gen1-81ed8153cc7673c5885769676220b46cedabcf1f2332e5602661d462f06c1881` |
| Published rows | 133,203 over 7 shards, 175,566,256 bytes |
| Composition | 133,194 public-unique, 9 private-unique, 0 overlap, 9 private-exclusive |
| Source release | `feed-latest` release 442357383, `generated_at 2026-12-13T07:16:50Z` |
| Import | 145,917 source rows → 135,590 accepted, 10,327 rejected |
| Collection pass | `sources: []`, `jobs: 0` — no source was due, so the pass was a no-op |
| Reconcile | `status: ok`, `problems: []` |

That run used `force_publish`, so it proves the pipeline but not the no-change
decision. Two further runs without it were dispatched:

| Run | Result | Why |
| --- | --- | --- |
| 49397622009 | `published` | The previous generation recorded the old fingerprint semantics (`absent`); the first run under the new contract republishes once to record the effective inputs. |
| 49398273973 | `up-to-date` | Same release, same no-due collection pass (`sources: []`, `jobs: 0`), same effective private inputs. No publication. |

That pair is the no-change evidence: a fresh runner with no collected file and
no due sources reconstructs the same effective inputs and does not publish.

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
2. ~~`searchtern-api` `README.md` / `PRODUCTION_READINESS.md` describe an
   undeployed, Stripe-only implementation.~~ **Addressed 2026-12-14**: the README
   records the measured production state and the baseline contract, and
   `PRODUCTION_READINESS.md` distinguishes verified production, verified
   staging, local implementation, and work that was only exercised in a draft.
3. ~~`SearchTern` `docs/readiness.md` still reads as pre-deployment.~~
   **Addressed 2026-12-14**: it carries a dated local-assessment banner and keeps
   deployment, staging and local states distinct.
4. Public/private artifact boundary: **the dependency is now removed**, so a
   resize is a product decision rather than an API-breaking one. Still not
   decided, and nothing was shrunk.
5. Rotated feed token `SEARCHTERN_FEED_TOKEN_SHA256_NEXT` stays unpromoted until
   the 24–48 h observation completes.
6. `SEARCHTERN_FEED_SOURCE` rollback is still "remove the variable and redeploy";
   the public baseline remains the fallback product.
7. Additivity gate still unmet — Samsara 9 private-exclusive, Figma 0, Stripe 0
   (31 dropped as shared links). Seven days of collection history do not exist
   until 2026-12-21, so the gate cannot be evaluated earlier.
