---
name: searchtern
description: Use when the user works with SearchTern — browsing listings and new-grad roles, checking their application tracker or synced resume, or asking an agent to save a listing to their account. Triggers on "searchtern", "internships", "my tracker", "save this job", "agent key".
---

# SearchTern agent skill

SearchTern lets an agent **read** the board and the user's account, and **propose** a change the user approves. Nothing is written silently, and the agent never fills out or submits a job application.

What this skill can do:

1. **Read** — search live listings, read the user's tracker, read their synced resume.
2. **Propose** — ask to save a listing to the tracker (`add_to_tracker`) or move a tracked job to a new status (`update_status`). The user approves or rejects each proposal.

What it cannot do: submit applications, drive a browser, or change anything without approval. There is no companion repo, no form-filling engine, and no direct write endpoint.

## Install this skill

Save this file as `SKILL.md` in a skill directory for the agent you use:

- **opencode (project):** `.opencode/skills/searchtern/SKILL.md`
- **opencode (global):** `~/.config/opencode/skills/searchtern/SKILL.md`
- **Claude Code / any agent:** `~/.claude/skills/searchtern/SKILL.md`

Restart the agent after installing. The key itself is still generated in SearchTern → Settings → AI Agents.

## 1. Authentication

The user generates a per-user agent key in SearchTern → **Settings → AI Agents**. It starts with `st_` and is shown exactly once at creation.

- API base URL: `https://api.searchtern.net`
- Auth header on every request: `Authorization: Bearer st_...`
- Local dev backend: `http://localhost:8000`

## 2. SearchTern API

### Health

```
GET /agent/health
```

### Search listings

```
GET /agent/search?q=<query>&location=<location>&limit=<n>
```

Returns live listings and new-grad roles from the board. Read-only, and the only source of listings the agent should surface — do not scrape job boards yourself.

### Read the tracker

```
GET /agent/tracker
```

Returns the user's saved jobs with their current status (`Saved`, `Applied`, `OA`, `Interview`, `Offer`, `Rejected`, `Ghosted`, `Withdrawn`), plus links.

### Read the synced resume

```
GET /agent/resume            # list resumes; use the one marked "active"
GET /agent/resume?name=<n>   # raw file bytes of one resume
```

The response to the bare `GET /agent/resume` includes `"active": "<name>"` — that is the resume the user selected for agents to use. Fetch it with `?name=<active>` whenever you need the resume.

### Propose a change (human-approved, never direct)

```
POST /agent/propose
Content-Type: application/json
Authorization: Bearer st_...
{
  "tool": "add_to_tracker" | "update_status",
  "payload": { ... },
  "note": "optional human-readable note"
}
```

`propose` **never mutates the tracker directly**. It creates a proposal the user approves in the Agent hub or the tracker overlay. Per-user policies (`allow` / `ask` / `block`) are evaluated at propose time:

- `allow` → proposal is auto-approved and the tracker updates immediately.
- `ask` → proposal stays `pending` for the user.
- `block` → request is rejected (`403`).

Save a listing the user is interested in — this is the same place a "Save" click from the For You list puts it (the Tracker's `Saved` column):

```json
{
  "tool": "add_to_tracker",
  "payload": { "company": "Acme", "role": "SWE Intern", "location": "Remote", "link": "https://..." }
}
```

Move a job the user has already tracked:

```json
{ "tool": "update_status", "payload": { "company": "Acme", "role": "SWE Intern", "status": "Applied" } }
```

Use the exact `company`, `role`, and `location` from `/agent/tracker` when proposing `update_status`; the server matches on those three fields.

## 3. Safety rules (do not skip)

- The only mutation path is `propose`; there is no direct update endpoint. Never claim an action is done before the user approves it.
- Saving is not applying. Never tell the user a job was applied to, and never imply SearchTern submits applications.
- Surface listings exactly as `/agent/search` returns them. No scraping, no invented postings, no guessed deadlines or eligibility.
- The agent key is private and per-user; never log it, commit it, or share it.
