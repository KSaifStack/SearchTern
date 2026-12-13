# Reviewer brief — challenge these claims, do not approve them

This is a request for adversarial review, not sign-off. Reproduce or refute each
claim below and record what you actually saw, including disagreements. Everything
here is local or staging: production, its database, and its R2 objects are out of
bounds, and no credential is printed by any command.

The reviewer must not be the author of the change. If you cannot run these
yourself, do not mark the review done.

## 1. Publication recovery (code)

```bash
cd backend
DATABASE_URL=postgresql://postgres@127.0.0.1:1/nope API_KEY=test-only \
  SEARCHTERN_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/searchtern_test \
  python -m unittest test_publication_recovery -v
```

Claims to attack:

- `test_retry_with_different_bytes_succeeds` — child killed by `SIGKILL` after it
  wrote candidate objects; pointer still names the old generation; retry publishes
  the same generation id with different bytes and succeeds.
- `test_the_live_generation_stays_immutable` — different bytes for the generation
  the pointer names still raise `ImmutableObjectError`.
- `test_previous_generation_is_untouched_by_recovery` — recovery does not rewrite
  the live generation's objects.

Read `catalog_store._discard_candidate` and `publish`. Try to break it:

- point the pointer at the candidate mid-publish, then retry;
- call `publish` for a generation that is current but *missing* an artifact;
- call `publish` with `keep=0` while another generation is live;
- two processes publishing the same candidate with no lock, at many interleavings
  (the repo's `_HookStore` gives one deterministic interleaving, not all).

## 2. Concurrency guarantees (code)

```bash
cd backend
python -m unittest test_publication test_publication_recovery -v
```

- `CrossProcessLockTests` — real processes, advisory lock prevents a second
  publisher, and a crashed publisher's lock is recoverable.
- `InterleavedPublicationTests` — without the lock, two attempts at one candidate
  still leave a pointer that verifies and a live generation with unchanged bytes.

The honest boundary: `_discard_candidate` assumes single-writer publication. Prove
or refute that the failure modes without it are limited to "both attempts fail,
pointer unchanged", not "pointer names a mixed generation".

## 3. Staging R2 interrupted publication (wire)

Uses the staging write token in `~/.config/searchtern/r2-staging.env`, a synthetic
generation id, `keep=-1` (no pruning), and `before_pointer` hooks so the staging
pointer never moves. Objects are deleted at the end.

Phase 1 publishes a generation and exits with status 9 *after* verification, i.e.
the pointer is never written. Phase 2 retries the same generation id with different
bytes and is stopped by `before_pointer` (a `RuntimeError`) after its verify. Phase
2 reaching that hook is the claim: the old code raised `ImmutableObjectError`
instead. Then `verify_generation` must pass, the stored artifact digest must equal
the manifest's, and the pointer must still be the original one.

Expected evidence: `objects after kill: 4`, pointer unchanged, phase 2 raises only
`hold-the-pointer`, `verify` ok, `cleaned: true`. Check that the staging `/health`
still reports the same generation afterwards.

## 4. Configuration and probes

```bash
cd backend
CATALOG_STORE= python -c "import catalog_store; catalog_store.open_store()"
CATALOG_STORE=r2 python -c "import catalog_store; catalog_store.open_store()"
RAILWAY_ENVIRONMENT_ID=x CATALOG_STORE=local python -c "import catalog_store; catalog_store.open_store()"
```

All three must raise `CatalogConfigError`; the third must name `CATALOG_ALLOW_LOCAL`.
`/livez` must answer 200 with no catalog; `/readyz` and `/health` must answer 503.
With a generation activated, all three answer 200, and `/readyz` stays 200 while
storage is unreachable.

## Known open items

- `/health` returns 200 with `status: failed` during an outage while still serving
  is intentional; confirm you agree that is readiness, not a lie.
- No independent reviewer has executed this brief yet. Until one does, treat the
  evidence file as self-reported.
