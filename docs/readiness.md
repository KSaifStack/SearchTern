# Readiness assessment — 2026-12-12

> **Status of this document (2026-12-14):** a dated, local-only assessment. It is
> not a deployment record. Since it was written the backend has been deployed to
> Railway and serves the private feed; the CI skip gate was replaced; and the
> private API publishes independently. Read every "NOT TESTED" row below as
> "not tested *in this local exercise*", not as current production state. For
> current state see `docs/SEARCHTERN_ECOSYSTEM_STATUS.md`.
>
> States are kept distinct throughout: implemented, tested locally, tested in CI,
> tested in staging, deployed to production, authorized for production scheduling.
> This document only ever claimed the first two.

Local, isolated verification of the authenticated experience, worker memory,
migrations, categories, CI, security, dataset delivery, browser reliability and
digest email. Nothing was deployed, committed or pushed; no production Supabase,
Railway or Vercel resource was read or written; no real email was sent.

## Environment

| Piece | What ran |
| --- | --- |
| Database | disposable Postgres on `127.0.0.1:55432`, real published feed (79,565 feed rows + 3 test fixtures) |
| Supabase | local GoTrue/PostgREST stand-in (`tools/mock_supabase.py`, `:8021`) speaking the same HTTP surface |
| API | `uvicorn api:app` on `:8017` with the mock Supabase and `API_KEY=test-only` |
| Frontend | production `vite build` served on `:5503`, pointed at the local API and mock Supabase |
| Browser | headless Chrome over CDP, one isolated browser context per test run |

The mock is a test double, not a security model: it has no RLS and its JWT secret
is fixed. Production still needs its own RLS review.

## Gates

| # | Gate | Result | Evidence |
| --- | --- | --- | --- |
| 1 | Repository state | PASS | only intended local changes; nothing committed, pushed or deployed |
| 2 | Backend unit tests | PASS | `python -m unittest discover` → 173 tests, OK, no skips |
| 3 | Frontend typecheck | PASS | `npx tsc -b` exit 0 |
| 4 | Frontend build | PASS | `npm run build` exit 0 |
| 5 | CI lint job (changed files) | **FAIL** | 3 errors, all already present at `HEAD`: `react-hooks/set-state-in-effect` and two `react-refresh/only-export-components` in `TrackerContext.tsx` / `ForYouContext.tsx` |
| 6 | Auth session lifecycle | PASS | session restore after reload, multi-tab, cross-tab sign-out, refresh on expiry, rejected refresh fails closed, auth outage still renders listings |
| 7 | Agent endpoint authorization | PASS | 22/22 probe checks: app key alone gets 401, another user's session gets 403, owner session gets 200 |
| 8 | Cross-account tracker isolation | PASS | rows under `searchtern_tracker_v2::<uid>`, guest-only merge candidates, merged rows leave the guest copy |
| 9 | For You profile ownership | PASS | owner marker + claim; B sees "Set up your feed", A keeps profile and matches |
| 10 | Filter account sync | PASS | 5/5 checks, three consecutive clean runs (save, reload, second account does not inherit) |
| 11 | Worker memory | PASS | 1 worker: 75 MB idle → 312 MB after first `/recent` → 334 MB warm. 2 workers: 311 MB each, 663 MB RSS / 606 MB PSS aggregate. Cold start ~620 ms |
| 12 | Publication while serving | PASS\* | forced real publish (44.4 s) during 25 `/dataset` samples: 0 failures, exactly 2 versions, max 1.8 s (artifact rebuild), steady state 4–18 ms |
| 13 | Migration `0002_category_source` | PASS | prior schema (79,568 rows, column absent) → 0.33 s, 18,749 rows marked `source`, idempotent re-run, rollback drops the column with all rows intact; API boots and serves on the migrated schema |
| 14 | Category coverage / precision | **PARTIAL** | 18,749/79,568 (23.6%) rows carry a category; `Cybersecurity` has 183/896 (20.4%) physical-security roles such as guard/officer/patrol |
| 15 | Dataset delivery | PASS | `X-Dataset-Count: 79568`, gzip 4.48 MB, `If-None-Match` → 304, `?v=` → 304, `/recent`, `/jobs/<id>`, `/sitemap.xml` 200 |
| 16 | Local-first rendering | PASS | first visit 1 dataset request, snapshot in IndexedDB, reload with `*/dataset*` blocked still renders 79,568 listings, 0 exceptions |
| 17 | Browser desktop + mobile | PASS | 1280×800 and 390×844: listings render, 0 px horizontal overflow, 24 cards, filter panel opens, 0 exceptions |
| 18 | Digest email (mocked SMTP) | PASS | 100/500/1,000/5,000 recipients: 0 failed, 0 duplicates, ~950 msg/s mocked, plus `test_foryou` SMTP safety tests |
| 19 | Google OAuth | BLOCKED | no provider is configured locally; untested |
| 20 | Real email delivery / confirmation / reset | BLOCKED | would send real mail; mocked paths only |
| 21 | Production behaviour | NOT TESTED | out of bounds by instruction |

\* An out-of-process publication is not seen by an already-running API until
that process invalidates its in-memory cache (55-minute TTL). The app's own
scheduler and `/update` both invalidate, so this only matters if ingestion is
ever moved to a separate service.

## Defects found and fixed

- **Agent management was readable with the public app key.** `/agent/proposals`,
  `/agent/settings`, `/agent/policies` and `/agent/keys` returned another user's
  data with no session at all. `resolve_actor` now requires a verified session
  for those reads; covered by `AgentReadAuthorizationTests`.
- **Cross-account tracker leak.** Account B could absorb account A's saved jobs
  through the "Keep & Merge" prompt. Tracker rows are now stored per identity and
  merge candidates come only from the guest cache.
- **For You profile leak.** A device profile was applied to whichever account
  opened the page next. Profiles now carry an owner and are claimed once.
- **Filter preferences leaked to the next account.** Signing out re-labelled the
  device copy as a guest's, so the next account adopted and saved it as its own.
  The owner is now preserved across sign-out (verified: 5/5 filter checks, three
  consecutive runs).

## Blockers and risks

1. CI cannot pass the changed-file lint job while `TrackerContext.tsx` and
   `ForYouContext.tsx` carry pre-existing rule violations. Any PR touching those
   files fails until the effect/export structure is changed.
2. Category precision: a fifth of `Cybersecurity` listings are physical-security
   roles, and 76% of rows have no category at all.
3. Multi-worker deployments each run the scheduler and each build their own
   dataset snapshot (~311 MB per worker). The shipped `CMD` runs one process.
4. No production RLS review was possible; the mock has no RLS.
5. Google OAuth and real email remain unexercised.

## Verdict

The locally testable surface is green: auth, authorization, cross-account
isolation, filters, memory, publication atomicity, migration, dataset delivery
and desktop/mobile rendering all pass, and the four defects above are fixed.
The build should not be declared production-ready until the lint gate is
unblocked and the category precision issue is decided; OAuth and real email need
provider-backed verification.
