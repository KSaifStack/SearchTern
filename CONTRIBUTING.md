# Contributing to SearchTern

Thanks for helping. SearchTern is a FastAPI + Postgres backend (hourly ATS scraper, tracker, agent bridge) and a React + TypeScript frontend, deployed to Render / Vercel / Supabase.

If you only read one thing: **keep PRs small, say how you verified them, and don't add secrets.**

## Setup

Full local setup (env vars, database, `start.sh`) lives in [dev.md](dev.md). Short version:

```bash
# backend
cd backend && pip install -r requirements.txt
# CATALOG_STORE is mandatory; there is no default.
CATALOG_STORE=local python -m uvicorn api:app --reload   # http://localhost:8000

# frontend
cd frontend && npm install
npm run dev                             # http://localhost:5173
```

You need `backend/.env` with `API_KEY`, `DATABASE_URL` and `CATALOG_STORE` (`local` for a checkout; see [docs/catalog-architecture.md](docs/catalog-architecture.md)), plus `frontend/.env.local` with `VITE_API_KEY`. Both are gitignored — never commit them, and never paste a real key into an issue or PR.

## Where things live

| Path | What |
|---|---|
| `backend/api.py` | FastAPI routes: listings, tracker, resume, agent bridge, For You |
| `backend/scraper.py` | ATS scraper + upsert |
| `backend/read_db.py` | Pooled Postgres access and cached queries |
| `backend/foryou.py` | Match scoring and the 3-day email digest |
| `frontend/src/pages` | Route-level screens (Landing, Jobs, Tracker, Settings, …) |
| `frontend/src/components` | Shared UI (Navbar, drawers, overlays, job cards) |
| `frontend/src/styles` | One CSS file per feature area |
| `frontend/src/utils` | Pure logic: filters, scoring, fingerprints, prefs |

## Branches and commits

- Branch from `main`: `feat/<thing>`, `fix/<thing>`, `chore/<thing>`. Long-lived shared work goes on `dev`.
- Commit subjects follow what is already in the log: `feat(foryou): …`, `fix(jobs): …`, `chore(seo): …`. One logical change per commit.
- Rebase or merge `main` before asking for review; don't leave conflict markers in.
- Squash on merge is fine — the history already reads that way.

## Pull requests

Fill in the PR template. The parts reviewers actually use:

- **What changed and why** — one paragraph, not a file-by-file narration.
- **How you verified it** — the exact commands you ran, and what you looked at. "Build passes" is weaker than "typecheck + build pass, checked `/jobs` at 390px and 1440px".
- **Screenshots** — required for any visual change. Say plainly if you did not look at the UI.

Keep a PR to one concern. If you notice an unrelated bug, open an issue instead of fixing it in the same branch.

## Checks before you push

```bash
cd frontend && npx tsc -b && npm run build
cd frontend && npx eslint src/path/to/changed/files.tsx
cd backend && python -m unittest test_memory_fix
```

CI runs the same. Lint is enforced on **changed files**: the repo has older lint debt, so a repo-wide `npm run lint` fails for reasons unrelated to your PR — don't fix unrelated files to make it pass, and don't add suppressions to yours.

## Data and honesty rules

These are product rules, not style preferences:

- **No invented data.** No fake listings, no placeholder counts, no unverifiable claims like "20,000+ students" in UI copy or metadata.
- **Sample data must be labelled** and must stay client-side (see `frontend/src/data/landingDemo.ts`).
- **Never submit an application or mutate a user's tracker on their behalf** without an explicit user approval step. The agent bridge is `propose` → human approves; keep it that way.
- **No third-party scraping of job boards** from the frontend, and no bypassing CAPTCHAs or bot walls anywhere.

## Security

Report a vulnerability privately to **support@searchtern.net** rather than in a public issue. Do not open a PR that "fixes" an auth check without saying so clearly in the description — those get extra review.

## AI-assisted contributions

AI-written code is welcome. You are still the author: read it, run it, and describe what you verified. If an agent produced a change, say so in the PR description — it helps reviewers calibrate.

**Every agent or AI-assisted change must add one entry to the top of [pr.md](pr.md)** before the work is reported as done. Three lines: what changed, why, files touched. Short enough for the owner to read the whole file in a minute. Reverts get their own entry — never rewrite history.
