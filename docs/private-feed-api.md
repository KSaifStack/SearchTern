# Private feed API contract (v1, consumer side)

The future `searchtern-api` platform publishes its own immutable feed
generations to private R2 and exposes metadata plus short-lived download URLs.
SearchTern implements the client in `backend/feed_source.py`; this document is
the contract that client enforces.

Only the client exists today. The server is a separate implementation task, and
the public GitHub release remains the default and the rollback path.

## 1. Transport and authentication

- HTTPS only. An `http://` API URL or download URL is refused.
- `Authorization: Bearer <token>` on every API request.
- The token is sent **only** to the API host. Signed download URLs are fetched
  without it, because they already carry their own authorization.
- SearchTern never holds R2 credentials for this source; it only follows signed
  URLs issued by the API.
- Configuration (all read from the environment; no defaults for secrets):

| Variable | Required | Purpose |
| --- | --- | --- |
| `SEARCHTERN_FEED_SOURCE=private` | yes | Selects this provider. Default is `public`. |
| `SEARCHTERN_PRIVATE_FEED_URL` | yes | API base, `https://…`; no trailing `/` needed. |
| `SEARCHTERN_PRIVATE_FEED_TOKEN` | yes | Bearer token, read-only feed scope. |
| `SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS` | recommended | Comma-separated signed-URL hosts. The API host is always allowed. Any other host is refused. |
| `SEARCHTERN_PRIVATE_FEED_GENERATION` | optional | Pin one generation id instead of `current`. |

Selecting `private` without a URL or token raises `SourceConfigError` before any
ingestion begins. An unknown `SEARCHTERN_FEED_SOURCE` value is also an error:
there is no silent fallback to public, because a typo must not change which feed
production ingests.

## 2. Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/health` | Liveness and last publication summary (no feed data). |
| GET | `/v1/feed/current` | Metadata for the complete current generation. |
| GET | `/v1/feed/{generation_id}` | Metadata for one retained generation. |
| GET | `/v1/feed/{generation_id}/downloads` | Fresh signed URLs for one generation. |
| GET | `/v1/sources` | Private source registry summary. |
| GET | `/v1/sources/{id}` | One source. |
| GET | `/v1/runs` | Recent collection runs. |
| GET | `/v1/runs/{id}` | One run. |

SearchTern's feed client uses `/v1/feed/current` and, when pinned, one
`/v1/feed/{generation_id}`. It does not need the source or run endpoints to
ingest. Those exist for operators and the future private scheduler UI.

## 3. Feed envelope

`GET /v1/feed/current` returns:

```json
{
  "schema_version": 1,
  "generation_id": "gen1-2d509775217d97f591465a81181e5a297c8c7a2ae7ef1b85fb37ef2de56d5fd6",
  "complete": true,
  "manifest": {
    "schema_version": 1,
    "generated_at": "2026-12-13T07:16:50Z",
    "rows": 145917,
    "shards": [
      {"path": "shards/searchtern-00000-4f2a9c1d8b7e6a50.json.gz",
       "rows": 20000, "bytes": 16334521, "sha256_16": "4f2a9c1d8b7e6a50"}
    ]
  },
  "downloads": {
    "shards/searchtern-00000-4f2a9c1d8b7e6a50.json.gz": {
      "url": "https://feed.example.r2.cloudflarestorage.com/…?X-Amz-Signature=…",
      "expires_at": "2026-12-13T07:26:50Z",
      "generation_id": "gen1-2d509775217d97f591465a81181e5a297c8c7a2ae7ef1b85fb37ef2de56d5fd6"
    }
  }
}
```

Rules the client enforces:

1. `schema_version` must equal `1`. Any other value is refused; a version bump
   requires a client release.
2. `complete` must be `true`. An incomplete generation is never consumed.
3. `generation_id` must be `gen1-` plus a full SHA-256, recomputed from the
   manifest's canonical descriptor and equal to both the envelope and
   `manifest.generation_id`. A timestamp is metadata, never the identity: two
   different generations with the same `generated_at` are different ids. The
   normative algorithm is `searchtern-api/docs/generation-identity.md`, and
   `backend/test_feed_identity.py` shares a vector with the producer.
4. `manifest` is validated by the same parser as the public release
   (`release_feed.parse_manifest`), including row sums, `sha256_16`, and the
   additive full `sha256` when present (it is verified when present).
5. `downloads` must contain an entry for **every** manifest shard path, and
   every entry must name the same `generation_id`. Extra entries are ignored.
6. Every download URL must be absolute HTTPS and its host must be the API host
   or a configured trusted host.
7. Asking for a pinned generation must return exactly that generation, not a
   newer one.

The shard bytes are still verified against the manifest (`sha256_16` over the
inflated payload, compressed `bytes`, row count). The API cannot waive a check.

## 4. Signed URLs

- Short-lived: the server should issue at least 10 minutes, and the client does
  not cache a URL beyond one shard download.
- On `401`/`403` from a download URL, the client re-reads the generation
  metadata (bounded to two refreshes) and retries the same shard with the new
  URL.
- If the generation id changed during the refresh, ingestion aborts with
  "generation changed while downloading". Mixing shards from two generations is
  never allowed; the next run starts from the new manifest.
- Signed URLs are credentials. Do not log them, put them in error messages,
  return them from public endpoints, or store them in fixtures. The client
  fetches them under a redacted label.

## 5. Errors

| Status | Meaning | Client behaviour |
| --- | --- | --- |
| 401 | Missing or invalid bearer token | Permanent for the run; configuration error. |
| 403 | Token lacks feed scope, or URL expired | For API calls: permanent. For signed URLs: refresh, then fail. |
| 404 | Unknown generation, or publication in progress | For `/feed/current`: retried as transient. For a pinned generation: permanent. |
| 409 / 425 | Generation not complete | Refused; a retry waits for the next run. |
| 429 | Rate limited | Bounded retry with backoff; respect `Retry-After`. |
| 5xx | Temporary outage | Bounded retry (`attempts=3`, exponential backoff, 120 s timeout). |

The client maps transport failures to `release_feed.FeedError`, which the
publisher retries as transient. A gate failure is never retried.

## 6. Limits

The API must never proxy feed bytes: it returns metadata and signed URLs only.
Suggested bounds (to be measured when `searchtern-api` exists):

- response body under 1 MB for metadata (a manifest is a few KB);
- signed URL TTL 10–15 minutes;
- per-token rate limit high enough for one metadata call per ingestion plus two
  refreshes, and low enough to make a runaway loop visible;
- concurrency: one publisher per catalog; the API should tolerate a burst of
  metadata reads from several serving replicas but never needs to serve shards.

## 7. Boundary

- No private token, R2 key, private source name, private job row, or private
  object URL may appear in the public SearchTern repository or its frontend.
- `/jobs`, `/dataset`, `/count` and search never call the private API. The
  application ingests a complete generation and serves its own catalog.
- The private platform must never mutate the public baseline release.
- Rolling back to the public source is `SEARCHTERN_FEED_SOURCE=public` (or
  unsetting it) on the publisher; no code change is required.
