## What changed

<!-- One paragraph. What behaviour is different after this PR? -->

## Why

<!-- The bug, request, or gap this closes. Link an issue if there is one. -->

Closes #

## How I verified it

<!-- Exact commands and what you actually looked at. Delete lines that don't apply. -->

- [ ] `cd frontend && npx tsc -b`
- [ ] `cd frontend && npm run build`
- [ ] `cd frontend && npx eslint <changed files>`
- [ ] `cd backend && python -m unittest test_memory_fix`
- [ ] Ran it locally and clicked through the affected screens

## Screenshots

<!-- Required for UI changes. Write "not viewed" if you did not check the result visually. -->

## Checklist

- [ ] One concern per PR — unrelated fixes are separate branches
- [ ] No secrets, `.env` files, API keys, or tokens in the diff
- [ ] No fabricated data or unverifiable claims added to UI copy or metadata
- [ ] No application submission or tracker mutation without an explicit approval step
- [ ] Updated docs (`dev.md`, `readme.md`) if setup, env vars, or routes changed
- [ ] Added a short entry to the top of `pr.md` (required for AI-assisted changes)
