# SearchTern

The internship search platform: a public listings feed, a private additive
catalog, and the web app that serves both.

- Website: <https://searchtern.net>
- API: <https://api.searchtern.net> (health at `/health`)

## Repository map

| Repository | Responsibility |
| --- | --- |
| [`SearchTern`](https://github.com/KSaifStack/SearchTern) (this repo) | Frontend, product surfaces, and the ecosystem status documents. |
| [`SearchTern-Listings`](https://github.com/KSaifStack/SearchTern-Listings) | ATS and community-board collection, the rolling public release (`feed-latest`), README and country pages. |
| [`searchtern-api`](https://github.com/KSaifStack/searchtern-api) | Cloudflare Worker API, D1 catalog, R2 generations, and the private additive sources. |

## How data flows

```text
ATS + community boards
        │  collect (hourly, per-source due-ness)
        ▼
SearchTern-Listings  ──►  GitHub release `feed-latest` (content-addressed shards)
        │                          │
        │                          │ captured once, verified, pinned
        │                          ▼
        │                  searchtern-api baseline (own object store)
        │                          │
        └──► README, country pages └──► generation ──► api.searchtern.net ──► this frontend
```

The API does not read the public release at request time. It captures the
release into its own store as a pinned baseline, so a smaller public release
cannot silently shrink the catalog and a public-feed outage cannot take the
API down.

## Privacy boundary

Public artifacts contain only rows that pass a positive allowlist. Private
additive rows live in D1 and are never published to the release, the README, or
the country pages. See
[`docs/SEARCHTERN_ECOSYSTEM_STATUS.md`](docs/SEARCHTERN_ECOSYSTEM_STATUS.md).

## Development

Frontend:

```bash
cd frontend
npm install
npm run dev
```

The status of the deployed service, the staging environment, and the open
decisions are recorded in
[`docs/SEARCHTERN_ECOSYSTEM_STATUS.md`](docs/SEARCHTERN_ECOSYSTEM_STATUS.md) and
[`docs/readiness.md`](docs/readiness.md).
