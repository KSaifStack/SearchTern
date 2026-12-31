# pr.md — change log

Every change made by an agent or contributor gets one entry here, newest first.
This is the readable summary, not a diff or a design doc.

Rules:
- One entry per change, added at the top, before finishing.
- Three lines max: what changed, why (only if not obvious), the files touched.
- No pasted code, no step-by-step narration, no "as discussed above".
- If a change is reverted, add a new entry saying so — don't delete the old one.

---
## 2026-12-29 — Onboarding modal no longer clips and keeps its buttons visible

The "Set up your feed" modal overflowed and cut off fields and buttons at some widths or text sizes, and its action row sat below the fold. It now uses a wider layout, lets the old stepper wrap instead of clip, adds compact spacing, and pins the action row to the bottom. AI-assisted; verified with a local component harness at desktop, tablet, and mobile sizes in light and dark themes.
Files: `frontend/src/components/ForYouOnboarding.tsx`, `frontend/src/styles/ForYou.css`, `pr.md`

## 2026-12-29 — Removed the "SearchTern has expanded" notice

The one-time "has expanded" modal still appeared for returning accounts. Removed the notice component, its styles and its mount in App.
Files: `frontend/src/components/ChangesNotice.tsx` (deleted), `frontend/src/styles/ChangesNotice.css` (deleted), `frontend/src/App.tsx`, `pr.md`

## 2026-12-29 — Job overview descriptions render cleanly

Scraped descriptions arrive as one flattened line with inline bullets, markdown emphasis and section labels. The job detail page now rebuilds headings, bullet lists and short paragraphs from that text without dropping content.
Files: `frontend/src/utils/jobDescription.ts`, `frontend/src/pages/JobDetail.tsx`, `frontend/src/styles/Home.css`, `pr.md`

## 2026-12-24 — /for-you email links open the For You drawer

Match-email and unsubscribe-page links hit a Vercel 404 because `/for-you` had no rewrite, and the client redirect never opened the drawer. Added the rewrite, redirected to `/jobs?forYou=1`, and made Jobs open the drawer from that param and clear it on close. AI-assisted; verified with lint, tsc, build, backend tests, and local browser checks (signed in and out); not checked on a Vercel deployment.
Files: `frontend/vercel.json`, `frontend/src/App.tsx`, `frontend/src/pages/Jobs.tsx`, `backend/test_foryou.py`, `pr.md`

## 2026-12-24 — Tracker columns no longer overlap on mid-width windows

Between 641px and about 1240px the board's column wrappers shrank below the columns' 220px minimum, so columns drew over each other. Wrappers now share that minimum and the board scrolls sideways instead. AI-assisted; verified at 320–1440px and with the Agent hub open.
Files: `frontend/src/styles/Tracker.css`, `pr.md`

## 2026-12-24 — Frontend lint passes repo-wide

Cleared the 8 remaining eslint errors and the `Jobs.tsx` memo dependency warning without suppressions: hooks, contexts and status constants moved out of component files, and three effects no longer set state synchronously. AI-assisted; verified with lint, tsc, build, and a before/after browser run of auth, theme, settings, tracker modals and category filters.
Files: `frontend/src/main.tsx`, `frontend/src/components/{Root,AuthContext,ThemeContext,JobCard,JobModal}.tsx`, `frontend/src/components/{useAuth,useTheme}.ts`, `frontend/src/utils/jobStatus.ts`, `frontend/src/pages/{Settings,Jobs}.tsx`, import updates in their consumers, `pr.md`

## 2026-12-24 — New green bird logo across brand assets

Replaced the old magnifier-bird mark with the new green flying-bird logo in the main logo, favicons, ICO, and apple-touch icon.
AI-assisted; verified with a frontend build and image checks.
Files: `frontend/src/assets/Logo.png`, `frontend/public/favicon.png`, `frontend/public/favicon-96x96.png`, `frontend/public/favicon-144x144.png`, `frontend/public/favicon.ico`, `pr.md`

## 2026-12-24 — Landing feature copy stays clear of the sticky preview on mobile

At 980px and below, feature copy scrolled under the pinned product window, so the active title/description was hidden or sliced at its edge. The window is now smaller on short screens, each feature's copy docks just below the window's measured height, the active state and tracker stages follow the docked copy, and passed copies fade out; desktop is unchanged. AI-assisted; checked with tsc, eslint on `Landing.tsx`, build, a 10px-step scroll audit at 390×844 and 375×667 (active copy never under the window, no horizontal overflow), and before/after desktop screenshots at 1440×900.
Files: `frontend/src/pages/Landing.tsx`, `frontend/src/styles/landing.css`, `pr.md`

## 2026-12-23 — Auth signup tab displays the correct page title

Updated authentication metadata so the page title and description reflect the selected login or signup tab. AI-assisted; verified tab switching, metadata, browser console, and mobile layout.
Files: frontend/src/App.tsx, frontend/src/pages/Auth.tsx, pr.md

## 2026-12-24 — New green bird logo across brand assets

Replaced the old magnifier-bird mark with the new green flying-bird logo in the main logo, favicons, ICO, and apple-touch icon.
AI-assisted; verified with a frontend build and image checks.
Files: `frontend/src/assets/Logo.png`, `frontend/public/favicon.png`, `frontend/public/favicon-96x96.png`, `frontend/public/favicon-144x144.png`, `frontend/public/favicon.ico`, `pr.md`

## 2026-12-23 — Highlight landing trust phrases in green

Wrapped "thousands of students" and "top companies" in the existing trust-title emphasis style so both phrases render green.
AI-assisted; verified with tsc, eslint on `Landing.tsx`, and build.
Files: `frontend/src/pages/Landing.tsx`, `pr.md`

## 2026-12-23 — Landing trust claim states no unverifiable user count

Replaced the "20,000+ students" claim with "Join thousands of students using SearchTern to manage their search and land roles at top companies" to follow the no-invented-data rule.
Files: `frontend/src/pages/Landing.tsx`, `pr.md`

## 2026-12-22 — Listings page loads without a multi-second freeze

Replaced the per-country regex scan in `parseLocation` with one prebuilt keyword trie and reused parsed locations within each render, preserving exact country and state output. Verified parity on all 29,474 unique production locations, plus tsc, build, eslint and browser timings.
Files: `frontend/src/utils/locationFilter.ts`, `frontend/src/pages/Jobs.tsx`, `pr.md`

## 2026-12-21 — Settings link in the mobile menu

Signed-in users at 640px and below had no way to open Settings, because the link only existed in the desktop account dropdown. Added it above Log Out in the mobile menu and reset letter spacing so the link matches the button. AI-assisted; checked with tsc, eslint on `Navbar.tsx`, build, and the menu at 390px.
Files: `frontend/src/components/Navbar.tsx`, `frontend/src/styles/navbar.css`

## 2026-12-16 — Keep job search on back; cache FAANG+ matching

Search text now persists in `?q=` through job detail and back, and `matchCompanyMeta` caches/pre-splits entries so FAANG+ and size filters stop rescanning all metadata per listing. Verified with build/lint and browser checks.
Files: `frontend/src/pages/Jobs.tsx`, `frontend/src/pages/JobDetail.tsx`, `frontend/src/utils/companyMeta.ts`

## 2026-12-15 — Mobile UI responsiveness and accessibility

Fixed mobile Jobs toolbar overflow and off-canvas controls, restored 44px interactive targets and accessible health-button labeling, improved mobile job title/company/location/badge readability, and fixed JobDetail padding, header wrapping, and related-role layout.
Verified with tsc/build/lint and local browser audits at 320px, 390px, 1280px, and 1440px: no overflow, clipped elements, off-canvas controls, undersized targets, or sub-12px text on the mobile pages.
Files: `frontend/src/pages/Jobs.tsx`, `frontend/src/pages/JobDetail.tsx`, `frontend/src/styles/Home.css`, `frontend/src/styles/SiteFooter.css`, `frontend/src/styles/Table.css`, `frontend/src/styles/landing.css`

## 2026-12-12 — Filter preferences stop following the wrong account

Signing out re-labelled the device copy of the listings filters as a guest's, so the next account to sign in adopted them and saved them into its own metadata. The recorded owner is now preserved across sign-out, and the next account starts from defaults unless it has its own saved copy. Verified with a 5-check browser run, three consecutive clean passes.
Files: `frontend/src/utils/jobFilterPrefs.ts`, `docs/readiness.md`

## 2026-12-12 — Authenticated surface: authorization, isolation, readiness evidence

Closed two privacy holes and verified the signed-in experience end to end on a local Supabase-compatible stand-in: agent management no longer answers the public app key (401/403 without the owner's session), tracker rows and merge candidates are per identity so one account cannot absorb another's, and a device-wide For You profile is claimed by one owner. Added the local GoTrue/PostgREST double, authorization regression tests, worker-memory and publication-during-serving measurements, a migration rehearsal on the real prior schema, category coverage/precision numbers, and a readiness report listing what is still blocked.
Files: `backend/api.py`, `backend/test_agent_contract.py`, `frontend/src/components/TrackerContext.tsx`, `frontend/src/components/ForYouContext.tsx`, `frontend/src/utils/forYou.ts`, `frontend/src/utils/jobFilterPrefs.ts`, `frontend/src/pages/Jobs.tsx`, `tools/mock_supabase.py`, `docs/readiness.md`

## 2026-12-12 — Dataset delivery regression pass

Ran an isolated regression pass over the new delivery path and fixed what it found: a corrupted IndexedDB snapshot used to render 0 listings and never refetch (now rejected by an internal consistency check and re-downloaded), a storage write that throws on quota used to leave an unhandled rejection (now treated as a miss), and a failing `/dataset` 500 used to leave an empty page (now falls back to `/recent`). Verified reload with no requests, snapshot deletion, version change across two tabs, anonymous dataset requests, tracker/filter/For You state surviving reload, job detail with no dataset requests, the `/recent`-only build, and agent search. Documented worker and tab memory and the remaining full-cache endpoints.
Files: `frontend/src/services/datasetStore.ts`, `frontend/src/services/internshipmanager.ts`, `docs/delivery.md`

## 2026-12-12 — Dataset delivery: one cached download instead of repeated server work

`/recent` re-serialized 34 MB of JSON, re-hashed it for the ETag and re-gzipped it on every request (~409 ms of CPU, 304s included), and the cross-origin frontend could not read the ETag at all, so every reload downloaded 5.09 MB again. Bodies are now built once per scrape, `/dataset` serves a compact gzipped snapshot (34.53→18.36 MB raw, 5.09→4.47 MB gzip) that the frontend keeps in IndexedDB and revalidates with `?v=` (no CORS preflight), and the country regexes are compiled once instead of ~90× per listing (mobile first paint 7.5 s → 2.8 s at 4x CPU). Verified: 875,611 field values identical to `/recent`, 0 location-parse differences over 32,324 locations.
Files: `backend/dataset_payload.py`, `backend/api.py`, `backend/read_db.py`, `backend/test_dataset_payload.py`, `backend/bench_dataset_delivery.py`, `frontend/src/api/internships.ts`, `frontend/src/services/internshipmanager.ts`, `frontend/src/services/datasetStore.ts`, `frontend/src/utils/locationFilter.ts`, `docs/delivery.md`

## 2026-12-12 — Ingestion memory, migration rehearsal, monitoring, digest load

Cut full-feed ingestion peak RSS from 1,268,620 KB to 260,376 KB (4.9×) with identical counts and runtime: rows stream from one decompressed shard in 1,000-row batches and dedupe/merge happens in the staging upsert instead of an in-memory accumulator. Added a migration rehearsal test for `category_source`, a category review sampler/scorer, a mocked digest load harness (100–5,000 recipients, zero duplicates), a post-publication dead-man's-switch ping, and a health check that degrades instead of 500ing when the database is unreadable.
The accumulator was the whole memory problem: it held every description for the entire run, not just the index.
Files: `backend/ingest.py`, `backend/release_feed.py`, `backend/read_db.py`, `backend/api.py`, `backend/test_ingest.py`, `backend/test_health.py`, `backend/test_migration.py`, `backend/test_category_review.py`, `backend/category_review.py`, `backend/bench_digest_load.py`, `backend/migrations/0002_category_source.sql`, `docs/ingestion.md`, `docs/monitoring.md`, `.github/workflows/ci.yml`, `backend/.env.template`

## 2026-12-12 — Staged feed ingestion and honest health

Added the missing ingestion writer: per-shard verified downloads, cross-shard dedupe that keeps alternate application links, staging in `listing_feed_rows`, publication gates, and a single-transaction publish with prune, provenance, and rollback. `/health` now reports pipeline freshness (`healthy/running/degraded/stale/failed/never`) instead of a hardcoded `Active`. Categories get `category_source`, with a prepared migration that never lets an inference overwrite source data. Ran against a disposable Postgres; nothing deployed or published.
The old path could only fail by returning a dead feed or writing a partial one; this one fails before publication and leaves the previous dataset live.
Files: `backend/ingest.py`, `backend/test_ingest.py`, `backend/test_health.py`, `backend/read_db.py`, `backend/api.py`, `backend/categories.py`, `backend/release_feed.py`, `backend/quality_report.py`, `backend/migrations/0002_category_source.sql`, `docs/ingestion.md`, `.github/workflows/ci.yml`, `backend/.env.template`

## 2026-12-12 — Release-shard parser, classifier, quality report

Added read-only tooling for the feed that replaced the dead JSON URL: manifest-driven shard discovery, per-shard checksum/size/row validation, retrying download, streaming batches, a conservative category classifier, and a local quality report. No database access, nothing deployed.
Found two things the old URL hid: the release manifest hashes the *uncompressed* shard, and the new feed has no `category` column at all, so tags must be inferred.
Files: `backend/release_feed.py`, `backend/categories.py`, `backend/quality_report.py`, `backend/test_release_feed.py`, `backend/test_categories.py`

## 2026-12-12 — CI lint determinism, security policy

Dropped the `git fetch --depth=1` of the base branch in the lint step: it could destroy the merge base the triple-dot diff needs, failing PRs with "no merge base found". Checkout already fetches full history. Added `SECURITY.md` with private reporting through GitHub advisories or support@searchtern.net.
Files: `.github/workflows/ci.yml`, `SECURITY.md`

## 2026-12-12 — Repo cleanup and bird logo

Removed `agent-hub-plan.md`, `searchtern-agent-plan.md`, and `brag-output/` (28 files, 5 MB). Replaced the old person-and-magnifier `src/assets/Logo.png` with the bird mark and deleted the unreferenced purple `public/favicon.svg`. Left `worktrees/`, `screenshots/`, and `gpt-action.md` in place.
Files: `frontend/src/assets/Logo.png`, `frontend/public/favicon.svg`, deleted `brag-output/**`, plan docs

## 2026-12-12 — Duplicate listings showed no role tag

Dedupe keyed on the raw location, so `Cary, NC` and `Cary HQ, NC, States` survived as two rows; only the full feed carries `category`, so the duplicate listed with a blank tag. The key now normalizes state names, `HQ`, and US markers.
Files: `backend/scraper.py`, `backend/test_memory_fix.py`

## 2026-12-12 — Deleted merged remote branches

Removed `feat/foryou-drawer-daily-matches` (squash-merged as #104) and `fix/disk-io-change-only` (squash-merged as #99) on GitHub. Kept `main`, `dev`, and the active working branch.
Restore if needed: `git push origin <sha>:refs/heads/<name>` — foryou `7f4356e`, disk-io `2de10c0`.
Files: none (remote refs only)

## 2026-12-12 — Removed the Assistant page

Deleted `/assistant`, its nav tab, `assistant.css`, and the `ForYouFeed` split. For You is a self-contained drawer on Listings again, and `/for-you` redirects to `/jobs`.
Kept the review fixes that were not page-specific: single status line, "Add a custom rule" label, filter pills hidden when empty, legacy proposal Dismiss, `--accent-color` fix.
Files: `frontend/src/App.tsx`, `Navbar.tsx`, `ForYouDrawer.tsx`, `AgentPanel.tsx`, `AgentPanel.css`, `ForYouOnboarding.tsx`, `backend/api.py`, `backend/foryou.py`, `.github/ISSUE_TEMPLATE/*`

## 2026-12-12 — Renamed "internships" to "listings" in copy and nav

Nav tab is now **Listings**; page titles, meta tags, landing/auth/detail copy and docs say listings. Job-type labels ("Internship vs New Grad", season options) and code identifiers were left alone on purpose.
Files: `frontend/index.html`, `frontend/src/App.tsx`, `pages/*`, `components/Navbar.tsx`, `readme.md`, `frontend/public/SKILL.md`

## 2026-12-12 — Fixed digest claims and legacy proposal dismissal

`skipped` claims are now reclaimable, so a user with no matches is checked again on the next run instead of being blocked until retention. Legacy `apply` proposals are visible again and can only be Dismissed (`cancelled`).
Added `test_foryou.py` regressions for empty-window-then-match and sent-window lockout.
Files: `backend/foryou.py`, `backend/test_foryou.py`, `frontend/src/components/AgentPanel.tsx`, `AgentOverlay.tsx`

## 2026-12-12 — Agent contract, 72-hour digest, SMTP, CI

`apply` is no longer an agent action (410 on propose, 409 on decision); proposals can only be `add_to_tracker` / `update_status`. Digest interval is 72h with Postgres-backed per-window claims, 90-day retention, and `Reply-To: support@searchtern.net`. Email stays disabled until SMTP env vars exist.
Added CI, PR/issue templates, and `CONTRIBUTING.md`.
Files: `backend/{api,foryou,read_db}.py`, `backend/test_agent_contract.py`, `.github/**`, `CONTRIBUTING.md`

## 2026-12-12 — Ko-fi link enabled

`KOFI_URL` now points at `ko-fi.com/S2T72CB9TW`; all three footers show "Support on Ko-fi" again.
Files: `frontend/src/utils/support.ts`

## 2026-12-12 — Terms page removed, Privacy kept

Agreed a Terms page is optional for a free tool; the privacy notice is the one that does legal work. Deleted the page, route, and footer links.
Files: `frontend/src/App.tsx`, `pages/{Home,Landing}.tsx`, `components/SiteFooter.tsx`

## 2026-12-12 — Support email in Privacy

Privacy §6 points at `support@searchtern.net`; last-updated date is December 12, 2026.
Files: `frontend/src/pages/Privacy.tsx`
