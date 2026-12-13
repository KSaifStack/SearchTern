# Security policy

SearchTern is a small, free tool maintained by one person. There is no bug
bounty, but reports are welcome and taken seriously.

## Reporting a vulnerability

**Do not open a public issue for a security problem.**

Use GitHub's [private vulnerability reporting](https://github.com/KSaifStack/SearchTern/security/advisories/new),
or email **support@searchtern.net** with `security` in the subject.

Please include:

- what an attacker can do, and what they need to start (an account? just a URL?)
- the affected route, file, or component
- steps to reproduce, ideally with the smallest request or page that shows it

Expect an initial reply within a few days. If the report is valid I will fix it
and credit you unless you prefer otherwise.

## What is in scope

- the API (`api.searchtern.net`) and its authentication and authorization rules
- the agent endpoints — proposals, decisions, tracker writes — and their key checks
- the tracker and match data of other users, if any request can reach it
- stored or reflected XSS, open redirects, SSRF through job links or fetches
- credential or API-key exposure in the client bundle or in repository history

## What is out of scope

- scraping throughput, missing listings, or stale data — that is a bug, not a
  vulnerability; open an issue instead
- missing rate limits on public read endpoints, unless they enable a real attack
- email spoofing of the digest domain when SPF/DKIM are correctly configured
- findings from automated scanners with no demonstrated impact

## Handling secrets

The app is configured entirely from environment variables; none are committed.
`.env`, `frontend/.env`, and `backend/.env` are gitignored. If you find a key,
password, or token in the repository or in a built bundle, treat it as a
vulnerability and report it privately rather than opening an issue.

## Supported versions

The deployed `main` branch is the only supported version. Fixes land there and
are not backported to older commits.
