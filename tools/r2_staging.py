"""Staging verification for the Cloudflare R2 catalog backend.

This is the only tool that talks to a real bucket. Run it before any cutover,
and again as the independent verification after one.

    # 1. credentials and bucket semantics only
    python tools/r2_staging.py --check

    # 2. publish the live feed to the staging prefix, then read it back
    python tools/r2_staging.py --publish --verify

    # 3. independent verification of what is published (no writes)
    python tools/r2_staging.py --verify

    # 4. remove the generations this prefix holds
    python tools/r2_staging.py --cleanup

Safety:

- Refuses to run unless ``CATALOG_STORE=r2``.
- Refuses a prefix that does not name a staging namespace (``staging``,
  ``stage``, ``test``) unless ``--allow-prefix`` is passed. The production key
  namespace is ``catalog/`` with no prefix, so the guard has to be explicit.
- Never deletes a generation the pointer names, even with ``--cleanup``.
- Never touches PostgreSQL except to take the publication lock, and never reads
  or writes ``internships``.

Exit code is 0 only if every check passed. ``--json`` prints the report.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("API_KEY", "staging-only")

import catalog  # noqa: E402
import catalog_repo  # noqa: E402
import catalog_store  # noqa: E402
import dataset_payload  # noqa: E402
import foryou  # noqa: E402
import ingest  # noqa: E402

STAGING_HINTS = ("staging", "stage", "test")
PROBE_KEY = "catalog/health/probe.json"


class Report:
    def __init__(self) -> None:
        self.data: dict = {"checks": {}, "problems": []}

    def check(self, name: str, ok: bool, detail=None) -> bool:
        # Detail only survives on failure: "ok bytes differ" is nonsense output.
        self.data["checks"][name] = {"ok": bool(ok), "detail": None if ok else detail}
        if not ok:
            self.data["problems"].append(name if detail is None else f"{name}: {detail}")
        return bool(ok)

    def timing(self, name: str, milliseconds: float) -> None:
        self.data.setdefault("timings", {})[name] = milliseconds

    @property
    def ok(self) -> bool:
        return not self.data["problems"]


def _ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 1)


def check_connectivity(store, report: Report) -> None:
    body = json.dumps({"probe": "r2-staging", "at": time.time()}).encode()
    started = time.monotonic()
    store.put(PROBE_KEY, body, content_type="application/json")
    report.timing("probe_write_ms", _ms(started))

    started = time.monotonic()
    read_back = store.get(PROBE_KEY)
    report.timing("probe_read_ms", _ms(started))
    report.check("probe_roundtrip", read_back == body, "bytes differ after read-back")
    report.check("head_object", store.exists(PROBE_KEY), "head_object did not find the probe")
    report.check("list_prefix", any(key.endswith("health/probe.json")
                                    for key in store.list("catalog/")),
                 "list did not return the probe")
    store.delete(PROBE_KEY)
    report.check("probe_deleted", not store.exists(PROBE_KEY), "probe survived delete")


def check_semantics(store, report: Report) -> None:
    """Immutability, missing-object behaviour, and encodings, on a real bucket."""
    key = catalog_store.generation_key("r2-staging-probe", "manifest.json")
    payload = json.dumps({"probe": 1}).encode()
    catalog_store._put_immutable(store, key, payload, "application/json")
    catalog_store._put_immutable(store, key, payload, "application/json")
    report.check("identical_rewrite_is_a_no_op", True)

    try:
        catalog_store._put_immutable(store, key, payload + b" ", "application/json")
        report.check("different_bytes_are_refused", False, "immutability was not enforced")
    except catalog_store.ImmutableObjectError:
        report.check("different_bytes_are_refused", True)

    started = time.monotonic()
    try:
        store.get("catalog/generations/does-not-exist/manifest.json")
        report.check("missing_object_raises", False, "no error for a missing key")
    except catalog_store.CatalogError:
        report.check("missing_object_raises", True)
        report.timing("missing_object_ms", _ms(started))

    gz_key = catalog_store.generation_key("r2-staging-probe", "catalog.sqlite.gz")
    store.put(gz_key, gzip.compress(b"probe"), content_type="application/vnd.sqlite3",
              content_encoding="gzip", metadata={"sha256": "probe"})
    head = getattr(store, "_client", None)
    if head is not None:
        try:
            meta = store._client.head_object(Bucket=store.bucket, Key=store._key(gz_key))
            report.check("gzip_content_encoding_stored",
                         meta.get("ContentEncoding") == "gzip",
                         meta.get("ContentEncoding"))
            report.check("content_type_stored",
                         meta.get("ContentType") == "application/vnd.sqlite3",
                         meta.get("ContentType"))
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            report.check("gzip_content_encoding_stored", False, f"head_object failed: {exc}")

    for stale in store.list(catalog_store.GENERATION_PREFIX + "r2-staging-probe/"):
        store.delete(stale)
    report.check("probe_generation_removed",
                 not store.list(catalog_store.GENERATION_PREFIX + "r2-staging-probe/"))


def check_token_isolation(store, report: Report, required: bool) -> None:
    """Prove the API's credential cannot write.

    The token itself comes from ``R2_READ_ACCESS_KEY_ID`` /
    ``R2_READ_SECRET_ACCESS_KEY`` (the API service's variables). Nothing here
    prints them; only the outcome is recorded.
    """
    access = os.environ.get("R2_READ_ACCESS_KEY_ID")
    secret = os.environ.get("R2_READ_SECRET_ACCESS_KEY")
    if not access or not secret:
        report.check("read_token_cannot_write", not required,
                     "R2_READ_ACCESS_KEY_ID / R2_READ_SECRET_ACCESS_KEY are not set")
        return
    reader = catalog_store.R2Store(
        bucket=os.environ.get("R2_BUCKET", ""),
        endpoint=os.environ.get("R2_ENDPOINT", ""),
        access_key=access,
        secret_key=secret,
        prefix=os.environ.get("R2_PREFIX", ""),
    )
    report.check("read_token_can_read", reader.exists(catalog_store.POINTER_KEY),
                 "the read credential cannot see catalog/current.json")
    probe = "catalog/health/read-token-probe.json"
    started = time.monotonic()
    try:
        reader.put(probe, b"should not be allowed", content_type="application/json")
    except Exception:  # noqa: BLE001 - any refusal is the expected answer
        report.check("read_token_cannot_write", True)
        report.timing("read_token_put_refused_ms", _ms(started))
        return
    report.check("read_token_cannot_write", False,
                 "the read credential wrote an object; scope it to Object Read")
    try:
        reader.delete(probe)
    except Exception:  # noqa: BLE001 - best effort cleanup of an over-privileged probe
        pass


def publish(store, report: Report, cache_dir: str | None, database_url: str | None) -> None:
    lock = None
    if database_url:
        lock = ingest.PostgresLock(_connect(database_url))
    else:
        report.check("publication_lock", False,
                     "no DATABASE_URL: publishing with a process-local lock (staging only)")

        class MemoryLock:
            def acquire(self):
                return True

            def release(self):
                return None

        lock = MemoryLock()

    started = time.monotonic()
    result = ingest.ingest(publish=True, store=store, lock=lock, cache_dir=cache_dir,
                           gates=ingest.Gates(min_unique=1000))
    seconds = round(time.monotonic() - started, 2)
    report.data["ingest"] = {
        "status": result.get("status"),
        "generation": result.get("generation"),
        "rows": result.get("published"),
        "seconds": seconds,
        "timings": result.get("timings"),
        "artifacts": result.get("artifacts"),
    }
    report.check("published", result.get("status") == "published", result.get("status"))
    report.check("rows_present", (result.get("published") or 0) > 1000, result.get("published"))
    pointer = catalog_store.read_pointer(store)
    report.check("pointer_points_at_publication",
                 bool(pointer) and pointer.get("generation") == result.get("generation"),
                 pointer)
    report.check("status_object_written",
                 (catalog_store.read_status(store) or {}).get("last_attempt_status") == "published")


def _connect(url: str):
    import psycopg2

    return psycopg2.connect(url, connect_timeout=30)


def verify(store, report: Report) -> None:
    """Activate from the bucket and assert the endpoint contracts."""
    cache = tempfile.mkdtemp(prefix="r2-verify-")
    started = time.monotonic()
    snapshot = catalog.activate(store, cache)
    report.data["activation"] = {"generation": snapshot.generation,
                                 "rows": snapshot.rows, "seconds": round(time.monotonic() - started, 2)}
    report.check("activated", snapshot.rows > 1000, snapshot.rows)

    try:
        pointer = catalog_store.read_pointer(store) or {}
        report.check("generation_matches_pointer", pointer.get("generation") == snapshot.generation,
                     {"pointer": pointer.get("generation"), "active": snapshot.generation})

        rows = snapshot.all_rows()
        report.check("recent_count", len(rows) == snapshot.rows,
                     {"recent": len(rows), "rows": snapshot.rows})
        first = rows[0]
        job = snapshot.job(first["id"])
        report.check("job_lookup", job is not None and job["id"] == first["id"])

        dataset = json.loads(snapshot.dataset()["raw"])
        report.check("dataset_fields", dataset["fields"] == list(dataset_payload.COMPACT_FIELDS))
        report.check("dataset_count", dataset["count"] == snapshot.rows)

        sitemap = snapshot.sitemap().decode()
        report.check("sitemap_urls", sitemap.count("<loc>") >= snapshot.rows,
                     sitemap.count("<loc>"))

        matches = snapshot.search("software")
        report.check("keyword_search", isinstance(matches, list))
        report.check("empty_search", snapshot.search("   ") == [])

        by_location = snapshot.by_location("new york")
        report.check("location_search_is_case_insensitive",
                     all("new york" in (row["location"] or "").lower() for row in by_location),
                     len(by_location))

        prefs = foryou.sanitize_prefs({"roles": ["swe"], "jobTypes": ["summer"],
                                       "metros": [], "remoteOk": True,
                                       "workAuth": "f1_opt", "dailyCount": 5})
        picked = foryou.best_matches(rows, prefs, frozenset(), 5)
        report.check("for_you_returns_matches", all(m[0]["id"] for m in picked), len(picked))
    finally:
        snapshot.close()
        import shutil

        shutil.rmtree(cache, ignore_errors=True)


def cleanup(store, report: Report) -> None:
    prefix = (os.environ.get("R2_PREFIX") or "").strip().lower()
    if not any(hint in prefix for hint in STAGING_HINTS):
        report.check("cleanup_staging_only", False,
                     "refusing to delete objects outside a staging prefix")
        return
    report.check("cleanup_staging_only", True)
    pointer = catalog_store.read_pointer(store) or {}
    current = pointer.get("generation")
    removed = []
    for generation in catalog_store.generations(store):
        if generation == current:
            continue
        for key in store.list(catalog_store.generation_key(generation, "")):
            store.delete(key)
        removed.append(generation)
    report.data["cleanup"] = {"removed": removed, "kept": current}
    report.check("cleanup_kept_the_live_generation",
                 current is None or store.exists(
                     catalog_store.generation_key(current, "manifest.json")))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Verify the R2 catalog backend against a real bucket.")
    parser.add_argument("--check", action="store_true", help="connectivity and object semantics")
    parser.add_argument("--publish", action="store_true", help="publish the live feed to this bucket")
    parser.add_argument("--verify", action="store_true", help="activate and assert the endpoints")
    parser.add_argument("--cleanup", action="store_true", help="delete generations except the current")
    parser.add_argument("--cache-dir", default=None,
                        help="feed shard cache (offline staging); omitted means download from the release")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"),
                        help="database whose advisory lock serialises publishers")
    parser.add_argument("--allow-prefix", action="store_true",
                        help="permit a prefix that does not look like staging")
    parser.add_argument("--require-tokens", action="store_true",
                        help="fail if the read-only token is not configured for the isolation check")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if not any((args.check, args.publish, args.verify, args.cleanup)):
        parser.error("nothing to do: pass --check, --publish, --verify or --cleanup")

    report = Report()
    kind = (os.environ.get("CATALOG_STORE") or "").strip().lower()
    if kind != "r2":
        report.check("backend_is_r2", False, f"CATALOG_STORE is {kind or 'unset'!r}")
        return _finish(report, args)
    report.check("backend_is_r2", True)

    prefix = (os.environ.get("R2_PREFIX") or "").strip()
    if not any(hint in prefix.lower() for hint in STAGING_HINTS) and not args.allow_prefix:
        report.check("staging_prefix", False,
                     f"R2_PREFIX is {prefix!r}; pass --allow-prefix to write outside a staging namespace")
        return _finish(report, args)
    report.check("staging_prefix", True, prefix or "(none)")
    report.data["target"] = {"bucket": os.environ.get("R2_BUCKET"), "prefix": prefix,
                             "endpoint": os.environ.get("R2_ENDPOINT")}

    try:
        store = catalog_store.open_store()
    except catalog_store.CatalogError as exc:
        report.check("store_configured", False, str(exc))
        return _finish(report, args)
    report.check("store_configured", True)

    try:
        if args.check:
            check_connectivity(store, report)
            check_semantics(store, report)
            check_token_isolation(store, report, args.require_tokens)
        if args.publish:
            publish(store, report, args.cache_dir, args.database_url)
        if args.verify:
            verify(store, report)
        if args.cleanup:
            cleanup(store, report)
    except Exception as exc:  # noqa: BLE001 - report, do not traceback at an operator
        report.check("unhandled_error", False, f"{type(exc).__name__}: {exc}")
    return _finish(report, args)


def _finish(report: Report, args) -> int:
    report.data["ok"] = report.ok
    if args.json:
        print(json.dumps(report.data, indent=2, default=str))
    else:
        for name, result in report.data["checks"].items():
            mark = "ok  " if result["ok"] else "FAIL"
            detail = "" if result["detail"] is None else f"  {result['detail']}"
            print(f"{mark} {name}{detail}")
        for key in ("target", "timings", "ingest", "activation", "cleanup"):
            if key in report.data:
                print(f"\n{key}: {json.dumps(report.data[key], default=str)}")
        print("\nstaging: ok" if report.ok else f"\nstaging: {len(report.data['problems'])} problem(s)")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
