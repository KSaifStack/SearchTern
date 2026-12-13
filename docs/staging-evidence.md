# Staging evidence: R2 catalog backend

Run on 2026-12-13 against the real Cloudflare R2 service. Staging bucket only;
production resources were not read or written. This is evidence for the R2
storage phase. It is **not** evidence that the whole catalog is production ready:
the staging API service was not deployed, so no HTTP endpoint, multi-instance or
restart evidence exists.

## Target

| | |
| --- | --- |
| Bucket | `searchtern-catalog-staging` (created 2026-12-13T08:34:25Z, WEUR, Standard, jurisdiction `default`) |
| Endpoint | `https://f5901b03687cf76c09dfdd2ceee091f2.r2.cloudflarestorage.com` |
| Prefix | `staging` |
| Write credential | account-owned R2 token `237177ccd2ce50e852e55233a04a419d`, scoped to this bucket, `Workers R2 Storage Bucket Item Write` |
| Read credential | account-owned R2 token `2b33db3e78c3f3888325dff8bde39c1c`, scoped to this bucket, `Workers R2 Storage Bucket Item Read` |
| Credentials live in | `~/.config/searchtern/r2-staging.env` (mode 0600). Not printed, not committed. |

Two orphan tokens from the first attempt (`0ba1d383…`, `8e304e82…`) were deleted
with `--force` after the verification step failed for a missing local `boto3`;
they never carried a working secret into any file.

## Publication

| | |
| --- | --- |
| Command | `tools/r2_staging.py --publish --database-url <local disposable Postgres>` |
| Generation | `1e465a93d2e1c891` |
| Rows published | 80,501 (feed grew from 79,551 at the parity run) |
| Wall time | 69.8 s total: download 7.6, stage 24.8, build 14.0, **publish (upload + read-back + candidate activation) 21.4** |
| `catalog.sqlite.gz` | 143,880,628 B, sha256 `b450d6ec6b75…` |
| `dataset.json.gz` | 3,696,198 B, sha256 `22926e03301b…` |
| `sitemap.xml.gz` | 494,882 B, sha256 `0eb67749e7f5…` |
| Lock | PostgreSQL session advisory lock on the local disposable database, held across the upload |
| Pointer | `catalog/current.json` → `1e465a93d2e1c891` |
| Status | `catalog/status.json` `last_attempt_status: published` |

## Object-store semantics (`--check --require-tokens`, 15/15 pass)

PUT → GET → HEAD → LIST → DELETE round-trip; identical rewrite is a no-op;
different bytes are refused (`ImmutableObjectError`); missing key raises on the
**first** attempt instead of retrying (173–238 ms observed); `Content-Encoding:
gzip` and `Content-Type` survive the round-trip; probe object and probe
generation cleaned up.

Latency on this link: PUT 800–853 ms, GET 331–457 ms, HEAD/LIST included above.

Credential isolation: `read_token_can_read` passes against the published
pointer, and `read_token_cannot_write` passes — a PUT with the read credential is
refused by Cloudflare (1.59 s round trip).

## Activation from R2 (`--verify`, 14/14 pass)

Cold activation (empty cache, real 143.9 MB streamed download, inflate to
450 MB, integrity check, row-count check, probe query): **4.75 s in the tool**,
4.47 s in a second run, **peak RSS 68.4 MB** — the artifact streams through the
hasher and the inflater, so neither the compressed nor the inflated form is held
in memory.

Assertions against the activated generation: generation equals the pointer,
`recent` count equals `count`, `/jobs/<id>`, `/dataset` field list and count,
`/sitemap.xml` URL count, keyword search, empty-query refusal, case-insensitive
location search, For You selection.

## Failure injection

| Injection | Result |
| --- | --- |
| Corrupted artifact (dataset truncated, manifest unchanged) | `CatalogUnavailable: dataset.json.gz is 198 bytes, manifest says 206`; live generation untouched, still activates with 80,501 rows |
| Storage outage (adapter raising on every read, pointer cache busted) | `poll()` → `failed`, `catalog_state: degraded`, `last_error` recorded, **80,501 rows still served**, `/jobs/<id>` still answers |
| Synthetic broken generation | written under `catalog/generations/zz-r2-fault-test/`, rejected on activation, then every object deleted; pointer unchanged |

Injected at the adapter boundary, not as a real network partition.

## Staging service

Railway environment `staging` (id `5122d6a2-ff85-43f1-a4ab-35f56d5d7f83`), service
`searchtern-staging`, public domain `searchtern-staging-staging.up.railway.app`.

Variables: `CATALOG_STORE=r2`, `R2_BUCKET`, `R2_ENDPOINT`, `R2_PREFIX=staging`,
**`CATALOG_ROLE=serve`**, `R2_ACCESS_KEY_ID`/`R2_SECRET_ACCESS_KEY` = **read token
only** (write token never set), `DATABASE_URL=postgresql://postgres@127.0.0.1:1/nope`
(closed port: the service cannot reach any database, let alone production),
`CATALOG_CACHE_DIR=/tmp/catalog-cache`, `CATALOG_REFRESH_SECONDS=60`, `API_KEY`
random. The environment was created empty, not forked from `production`, so it
inherited nothing.

Cold start: `/health` answered 200 within 30 s of the deploy (404, then 502 during
build, then 200). Warm restart reuses the cached SQLite file.

## HTTP sweep (live service, 80,501 rows, generation `1e465a93d2e1c891`)

| Endpoint | Status | Latency | Result |
| --- | --- | --- | --- |
| `/health` | 200 | 1,053 ms | `healthy`, `catalog_state: ready`, 80,501 rows |
| `/count` | 200 | 228–282 ms | 80,501 (132 ms warm) |
| `/dataset` | 200 | 636 ms | 80,501 rows, 11 fields, `X-Dataset-Count: 80501`, `X-Dataset-Version: a2e5fd3a0ec7c1f5` |
| `/recent` | 200 | 818–1,130 ms | 80,501 rows, ETag present |
| `/sitemap.xml` | 200 | 351–482 ms | served from the artifact |
| `/jobs/{id}` | 200 | 168–203 ms | correct row |
| `/jobs/lookup` | 200 | 138–201 ms | resolved |
| `/keywords?searchterm=software` | 200 | 7,730 ms cold / ~1 s warm | 3,362 rows |
| `/location?searchterm=austin` | 200 | 433 ms | 752 rows |
| `/company?name=acme` | 200 | 295 ms | 1 row |
| `/agent/search` | 401 | 181 ms | agent key required; needs the database, which staging deliberately lacks |
| `/agent/health` | 401 | 184 ms | same |
| `POST /update` | 409 | 197 ms | `This service does not publish the catalog; use the publisher service.` — serve role enforced |

For You cannot be exercised over HTTP in staging: it reads user profiles from
PostgreSQL, which this service cannot reach by design. Its catalog side is
covered by `--verify`.

## Second generation, convergence, rollback

A staging-only generation was built from the cached feed with 40 rows dropped
from one shard (`a584b996e0affde5`, 80,469 rows after dedupe).

| Check | Result |
| --- | --- |
| Publication | 76.9 s (download 2.4, stage 33.2, build 18.4, upload/verify/activate 21.6) |
| Running service converged to `a584b996e0affde5` | **67.6 s**, no restart |
| `/count` on the new generation | 80,469, 132.6 ms |
| Rollback pointer to `1e465a93d2e1c891` | service followed in **61.8 s**, 80,501 rows |
| Roll forward to `a584b996e0affde5` | followed in **61.3 s** |
| Pointer after the test | `a584b996e0affde5` (the newer generation) |

## Interrupted publication — fixed and re-run on staging R2

Original finding (2026-12-13): a publisher killed 50 s in left the pointer on the
previous generation, but the retry then failed with `ImmutableObjectError:
.../dataset.json.gz already exists with different content`. Generation ids come
from the feed manifest, while artifact bytes are stamped with the time rows were
seen, so a retry is not byte-identical to the attempt it is replacing.

Fix: `catalog_store.publish` now calls `_discard_candidate`, which deletes the
objects of the candidate generation **only when it is not the one the pointer
names**. Immutability for the live generation is unchanged, and
`_put_immutable` was not weakened.

Re-run on staging R2 (`zzrecoverya2361d53`, write token, `keep=-1`, pointer held
by a `before_pointer` hook so staging's own generation never moved):

| Step | Result |
| --- | --- |
| Phase 1: publish, then exit 9 after verify | 4 objects written; pointer still `019d95424c42498a` |
| Phase 2: retry same generation id, different bytes | reached `before_pointer` (`hold-the-pointer`), i.e. upload *and* verify passed — the old code failed here |
| Stored artifact vs manifest | `catalog.sqlite.gz` sha256_16 `8d6fb5a50be3f997` on both sides |
| `verify_generation` after the retry | ok, exactly 4 objects |
| Cleanup | synthetic generation deleted, staging pointer unchanged |

Local coverage: `backend/test_publication_recovery.py` (9 tests) including a real
`SIGKILL`, the immutability guard, an interleaving of two publishers of the same
candidate, and determinism checks.

## Remaining gaps

| Gap | Why |
| --- | --- |
| Two instances in different processes | one service instance only; convergence was measured on that instance polling the pointer |
| For You and agent endpoints over HTTP | require the database, which staging deliberately does not have |
| R2 outage against the live service | injected at the adapter boundary instead (see above); revoking the read token would have destroyed the credential under test |

## Cost estimate from this run

One publication = 5 object writes (`3 artifacts + manifest + pointer`) + 3
read-backs + 1 status object ≈ 9 operations, and 147.9 MB stored per generation.
With `CATALOG_KEEP_GENERATIONS=3` that is ~444 MB in the bucket. Hourly
publication for 30 days ≈ 6,500 Class A operations — far inside the free tier.

## Next step

Deploy a `searchtern-staging` service (`CATALOG_ROLE=serve`, read token only,
`R2_PREFIX=staging`), then run the HTTP sweep, two-instance convergence and
rollback, and fill §8 of `docs/r2-staging.md`. Only after an independent
reviewer accepts that should a production cutover be considered.

## Two replicas (services `searchtern-staging` and `searchtern-staging-b`)

Same image, same read-only credential, same bucket and prefix; two independent
processes polling the same pointer.

Generation `019d95424c42498a` (80,434 rows) published while both were live:

| | A | B |
| --- | --- | --- |
| Converged to the new generation | 31–40 s | 61–67 s |
| Rollback to `1e465a93d2e1c891` | 37.4 s | 66.9 s |
| Roll forward to `019d95424c42498a` | 31.9 s | 61.4 s |

Each replica reported exactly two generations while being polled every 3 s
(`a584b996e0affde5`/80,469 → `019d95424c42498a`/80,434), and every sample agreed
on generation and row count: no mixed-generation response, no restart.

## Isolated staging database

`railway add --database postgres` created a Postgres service inside the `staging`
environment; both app services get `DATABASE_URL=${{Postgres.DATABASE_URL}}`. No
production credential or database is reachable from either service. The agent and
For You tables are created on first use (`CREATE TABLE IF NOT EXISTS`), so no
migration step was needed.

| Call | Result |
| --- | --- |
| `POST /agent/keys` | 200, key issued (`st_…`, revoked after the test) |
| `GET /agent/search` with that key | 200, results from the catalog |
| `POST /agent/keys/1/revoke` | 200, `{"key_id":1,"active":false}` |
| `GET /agent/search` after revocation | 401 (the revoked key no longer authenticates) |
| `PUT /foryou/profile` | 200 `{"ok":true,"opt_in":false,"email_configured":false}` |
| `GET /foryou/digest` (no such route) | 404 |

## Live R2 outage, reversible

The read credential was never touched. Service B's `R2_ENDPOINT` was pointed at
`https://unreachable.invalid` and the service restarted:

| | During the outage | After restoring the endpoint |
| --- | --- | --- |
| B `/count` | **503** | 200 |
| B `/health` | 200, `status: never`, no generation | 200, healthy, 80,434 rows |
| A `/count`, `/health` | 200, 80,434 rows, healthy | unchanged |

Recovery took 24 s after the variable was restored.

**Finding:** `/health` answers 200 while the replica has no catalog at all, so a
load balancer would keep sending traffic to a replica that answers 503 on every
catalog endpoint. It should report degraded or non-200 when `catalog_state` is not
ready.
