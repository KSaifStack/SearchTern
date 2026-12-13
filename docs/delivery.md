# Delivering the listing dataset

> Superseded in part. The dataset is now a prebuilt artifact inside a catalog
> generation (`docs/catalog-architecture.md`); the in-memory snapshot cache and
> the per-request `/dataset` cache described below no longer exist. The
> client-side reasoning — download once, cache in IndexedDB, do not page the
> catalog — still holds, and so do the measured request costs.

How `/jobs` gets 79,601 listings to the browser, what each request costs, and
why the dataset is downloaded once instead of paged. Numbers below are from a
local run against a disposable Postgres holding the real published feed
(`backend/bench_dataset_delivery.py`); production figures are estimates and are
labelled as such.

## The bug this fixed

`/recent` re-serialized every listing (`json.dumps`) and re-hashed it (md5 for
the ETag) on **every request**, then GZipMiddleware compressed the result per
request. At 79,601 rows that is ~34 MB of JSON and **~409 ms of CPU per
request** — including the 304 responses that exist to avoid sending the body.

The conditional request could never succeed in production either: the frontend
runs on a different origin, and `ETag` is not a CORS-safelisted response header,
so `fetch().headers.get('etag')` returned `null` and no `If-None-Match` was ever
sent. Every page load was a full download.

## Baseline (measured)

| | value |
|---|---|
| rows | 79,601 |
| `/recent` uncompressed | 34.53 MB |
| `/recent` gzip | 5.09 MB |
| server CPU per `/recent` request (serialise + hash + gzip) | 408.6 ms |
| browser JSON.parse | 119.9 ms |
| browser heap after parse | 70.4 MB |
| client search over all rows | 16.6 ms |
| client filter / sort | 1.8 / 2.3 ms |

Requests the listings page makes: one `GET /recent` on mount. Search, filters,
sorting and paging are already client-side over the full array, so no request is
made for them. Navigating to `/tracker` or `/jobs/:id` makes no listing request;
`/jobs/:id` fetches one row plus its company's roles. The module-level cache kept
the array for the current hour **in memory only**, so every reload downloaded
5.09 MB again.

## Alternatives considered

**A. Complete lightweight dataset, local search.** What the product already
does — the missing pieces were payload size and persistence.

**B. Initial slice + background sync.** Rejected: the visible first page is 24
cards (~10 KB of it), but making it usable before the rest arrives needs a
second dataset version on screen, and reconciling two snapshots risks mixing
scrape generations. It also adds a request to every cold visit, which is the
metric this work is trying to reduce.

**C. Static versioned artifact.** Adopted, on the existing host: the artifact is
built once per scrape inside the API process (same memory, no new service, no
CDN bill) and served with a strong ETag plus `s-maxage=3600`, so a CDN in front
of the API can cache it later without any code change. Publishing to a bucket
was rejected as a new dependency and a new deploy step for no measured gain at
one artifact per hour.

**D. Hybrid local-first.** This is what shipped: compact snapshot + IndexedDB +
conditional revalidation + details fetched per listing on demand
(`/jobs/<id>` already did that, and `/recent` never included descriptions).

**E. Optimised server-side pagination.** Rejected on measurements, see below.

### Why not pagination

`date` is TEXT holding days-ago, so `ORDER BY date::numeric` cannot use an index
and every page re-sorts the whole table:

| query | time |
|---|---|
| page at offset 0 | 16.1 ms |
| page at offset 600 | 14.7 ms |
| page at offset 6,000 | 22.1 ms |
| page at offset 60,000 | 35.0 ms |
| same page, cold buffers (EXPLAIN) | 60.3 ms, external merge sort, 6.4 MB temp |
| keyword page (`role ILIKE`) | 43.3 ms, seq scan of 79,601 rows |
| cursor page by `id` (indexed) | 0.3 ms — but ordered by id, not posting date |

Scrolling ten pages would cost ten round trips and ten full sorts. One snapshot
costs one request and then zero DB work for every scroll, search and filter.

## What changed

Backend:

- `dataset_payload.py` builds `/recent` and `/dataset` byte-for-byte once per
  `read_db` cache generation (~once per scrape) and keeps the bytes in memory.
  A 304 is now a string compare; a 200 is a copy.
- `GET /dataset` serves the compact snapshot: rows of arrays, no `ats` and no
  `last_seen_at` (around 3.4 MB of the payload that the listings UI never read),
  gzipped once. `X-Dataset-Version` / `X-Dataset-Count` carry the manifest, so no
  second request is needed to discover the version.
- CORS now exposes `ETag`/`X-Dataset-Version`/`X-Dataset-Count`. Without this no
  conditional request can work from the Vercel origin.
- `/recent` is unchanged in shape and still validated by `If-None-Match`.

Frontend:

- `services/datasetStore.ts` keeps the compact payload in IndexedDB.
- `services/internshipmanager.ts` loads from that store, revalidates with
  `?v=<version>` (a plain GET — `If-None-Match` is not safelisted and forced a
  CORS preflight, i.e. two requests per revalidation), de-duplicates concurrent
  loads, and falls back to `/recent` if `/dataset` 404s.
- `utils/locationFilter.ts` compiles its country regexes once instead of ~90
  per row (see below).

Flags: `VITE_DATASET_SNAPSHOT=0` disables the snapshot path entirely;
`VITE_DATASET_FRESH_MS` sets the window in which a stored copy is used without
any revalidation request (default 300000, i.e. 5 minutes).

## After (measured, same feed)

| | before | after |
|---|---|---|
| transfer per first visit (gzip) | 5.09 MB | 4.47 MB (−12%) |
| uncompressed payload | 34.53 MB | 18.36 MB (−47%) |
| server CPU per request | 408.6 ms | ~0 (artifact lookup 0.00 ms) |
| 304 response | serialise + hash + gzip | 0 bytes, ~1 ms |
| repeat visit requests | 1 full download | 1 conditional 304, or none inside the fresh window |
| browser JSON.parse | 119.9 ms | 59.9 ms |
| browser heap after load | 70.4 MB | 60.5 MB |
| client search / filter / sort | 16.6 / 1.8 / 2.3 ms | 15.0 / 1.5 / 1.9 ms |
| desktop: listings painted | 3,809 ms cold / 2,071 warm | 1,128 ms cold / 974 ms warm |
| mobile 4x CPU: listings painted | 7,527 ms | 2,837 ms |
| mobile 4x CPU: longest blocking task | 6,896 ms | 2,202 ms |

The mobile numbers moved mostly because of `parseLocation`: the listings page
parsed all 79,601 locations on mount to build the filter dropdowns, and
`detectCountries` built ~90 RegExp objects per row (~7.2M compilations).
Compiling them once is 612 ms → 167 ms over 32,324 distinct locations, with
identical output. It was the single largest blocking task on the page and is
pre-existing, not introduced here.

Rendering is already virtual in the sense that only one page of cards exists in
the DOM (24 tiles / 60 list rows); the full array stays in memory. A Web Worker
was not added: parse is 60 ms and search 15 ms on desktop, and transferring 79k
objects back from a worker would cost more than it saves.

## Data correctness

- `/dataset` decoded with the frontend's own decoder matches `/recent` on
  **875,611 field values across 79,601 rows: 0 differences**.
- The stored snapshot is keyed by version and validated by the server, so a
  client cannot mix two scrape generations; a stale or corrupt entry is
  discarded by shape checks and replaced by the next 200.
- `parseLocation` output is unchanged: 32,324 distinct locations, 0 differences
  against the previous implementation.
- A dataset with new listings changes the ETag, so the next visit gets a 200 and
  rewrites the snapshot. Removed listings disappear the same way; there is no
  incremental patching to get out of sync.

## Infrastructure impact

Railway: per first visit, one 4.47 MB response (was 5.09 MB); per repeat visit,
zero bytes and effectively zero CPU (was a full serialisation). The ~409 ms of
CPU per `/recent` request is gone for every request, 304s included. Memory grows
by the snapshot: ~18 MB raw + ~4.5 MB gzip per process, next to the ~70 MB the
listing cache already holds.

Supabase/Postgres: unchanged. The listings still come from one cached
`SELECT` per 55 minutes; `/dataset` adds no query. Server-side pagination would
have added a full sort per page view.

No new service, dependency, or paid tier. Brotli was not adopted: it needs a new
runtime dependency for an estimated ~15% over gzip (not measured here), against
a payload that is already built once per hour.

## Reproducing

```bash
# disposable Postgres with a published feed (docs/ingestion.md), then:
cd backend
DATABASE_URL=postgresql://postgres@127.0.0.1:55432/searchtern_test \
  python bench_dataset_delivery.py
```

It prints payload sizes, per-request server cost, artifact lookup cost, page
costs at several offsets, and — when node is installed — JSON.parse, heap, and
search/filter/sort timings for both payloads.

Tests: `python -m unittest test_dataset_payload` (22 tests, no database needed).

## Production requirements

- Nothing to configure for the default path. `VITE_DATASET_SNAPSHOT=0` is the
  rollback if `/dataset` misbehaves; the frontend then uses `/recent` exactly as
  before.
- The API must be redeployed for `/dataset` and the CORS `expose_headers` change.
  A frontend deployed before the API simply falls back to `/recent` (404).
- Optional: put a CDN in front of `api.searchtern.net`. `/dataset` already sends
  `s-maxage=3600`, so unchanged snapshots can be served from the edge; `/recent`
  is `max-age=300`, so it benefits less.
- `backend/tests` require `SEARCHTERN_TEST_DATABASE_URL`; CI already fails if
  the DB tests skip.

## Regression pass (isolated, local)

Checked the paths this change could break, against the real 79,601-row feed.
Three defects were found and fixed; the rest held.

| Area | Result |
|---|---|
| Reload with a stored snapshot | 0 requests, list rendered from IndexedDB |
| Snapshot deleted | one `GET /dataset` 200, snapshot rebuilt |
| **Snapshot corrupted** (`rows` replaced with junk) | **was: 0 listings and no refetch, forever** — now rejected by `isUsable()` and re-downloaded |
| **Storage write throws (quota)** | now caught and treated as a miss; page renders, no uncaught error |
| **`/dataset` returns 404 or 500** | **was: empty page on 500** — now falls back to `/recent` |
| New scrape (row inserted, API restarted) | version `f5bd…` → `3f65…`; old tab stayed on 79,601, new tab got 79,602 |
| Two tabs, different versions | no mixing: each tab rendered its own snapshot; both agree after reload |
| Auth / user state | `/dataset` request has no Authorization or Cookie header; filters, tracker and For You profile survive reload with 0 dataset requests |
| Job detail | `/jobs/<id>` renders description, company roles and count badge; 0 dataset requests during detail or on back |
| `/recent` fallback build | 79,601 from `/recent`, no `/dataset` call, no snapshot written, detail flow identical |
| Agent | `/agent/search` still reads the DB directly; 3,254 matches for "software", all correct |
| For You | ranking over the full array works (button reported 200+ matches); the drawer body needs a signed-in account, which needs Supabase |

Remaining full-cache work (unchanged by this pass, measured on the same feed):

| endpoint | response | time |
|---|---|---|
| `/keywords?searchterm=software` | 1.34 MB | 136.5 ms |
| `/location?searchterm=Raleigh` | 122 KB | 44.1 ms |
| `/company?name=…` | 2.2 KB | 28.4 ms |
| `/sitemap.xml` | 6.5 MB | 18.1 ms |
| `/count` | 16 B | 0.4 ms |

`/keywords` is the worst: it serializes every matching row (3,254 for "software") on each call. It is agent/legacy surface — the UI searches locally — so it is listed here rather than changed.

Memory, per API process: 72 MB idle, **311 MB after the first listing read** (the 79,601-dict cache dominates), 345 MB once both `/recent` and `/dataset` artifacts exist. The snapshot's own share is ~23 MB (18.36 MB raw + 4.47 MB gzip). With `--workers 2` both workers build their own copy: measured 311 MB and 312 MB after warm-up each. Browser: ~57–65 MB of JS heap per open listings tab; four tabs ≈ 252 MB.

## Remaining risks

- Two API processes (or a restart) each build their own snapshot: ~23 MB per
  worker, once per scrape. Acceptable at the current single-worker deployment;
  at N workers it is N×23 MB.
- The snapshot is rebuilt inside the first request after a scrape, adding
  ~340 ms to that one request. It could be built during `publish_run` instead.
- `/recent` and `/dataset` both exist during the transition. `/recent`, `/count`,
  `/sitemap.xml` and `/jobs/lookup` still serialize or scan the full cache on
  each call; only `/recent` was fixed here.
- IndexedDB may be unavailable (private mode, quota). The code falls back to the
  network path, but that path is untested in a real quota-exceeded browser.
- Mobile timings are Chrome headless with 4x CPU throttling, not a real handset.
- The For You drawer body and the signed-in tracker sync could not be exercised
  without Supabase; only the local (guest) paths were tested.
- `/dataset` availability is now covered by a `/recent` fallback, but a *newer*
  frontend against a much older API (no `/dataset`, no exposed ETag) still gets
  the old non-cached `/recent` behaviour, i.e. full downloads per visit.
