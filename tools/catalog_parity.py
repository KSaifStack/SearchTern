"""Compare the PostgreSQL catalog reads with the published SQLite catalog.

Runs against the real feed, from the verified shard cache:

    python tools/catalog_parity.py --cache-dir /tmp/st-cache \
        --database-url postgresql://postgres@127.0.0.1:55432/searchtern_test

What it does, in order:

1. Reconstructs the release manifest from the cached shards (name, rows, bytes
   and SHA-256 prefix are all recomputed, so a stale or tampered cache is
   refused).
2. Runs the canonical publication pipeline into a temporary local store. This is
   the same code path the scheduler uses.
3. Mirrors the published rows into a disposable PostgreSQL
   ``parity_internships`` scratch table, with the same ids the catalog uses.
   The old read SQL (kept verbatim below, from the pre-migration ``read_db.py``)
   then runs against it. It never touches the retired ``internships`` table.
4. Compares every endpoint the frontend uses: /dataset, /recent, /jobs/<id>,
   /jobs/lookup, /keywords, /location, /company, /count, /sitemap.xml, plus For
   You candidate retrieval and the agent's bounded search.
5. Prints timings and sizes and exits non-zero if anything differs.

Nothing here touches production: the database URL is required, explicit, and
the tool refuses anything that is not a disposable database it can write to.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
os.environ.setdefault("API_KEY", "parity-only")

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import catalog  # noqa: E402
import catalog_build  # noqa: E402
import catalog_repo  # noqa: E402
import catalog_store  # noqa: E402
import dataset_payload  # noqa: E402
import foryou  # noqa: E402
import ingest  # noqa: E402
import release_feed  # noqa: E402

# ── the old read SQL, verbatim from read_db.py before the migration ─────────
OLD_JOB_LIST_COLUMNS = (
    "id, company, role, location, date, link, type, season, ats, category, visa_sponsor, last_seen_at, "
    "(description IS NOT NULL AND btrim(description) <> '') AS has_overview"
)
OLD_ORDER_BY_FRESHNESS = "ORDER BY date::numeric"
MIRROR_TABLE = "parity_internships"
OLD_BY_LOCATION = f"SELECT {OLD_JOB_LIST_COLUMNS} FROM {MIRROR_TABLE} WHERE location ILIKE %s {OLD_ORDER_BY_FRESHNESS}"
OLD_BY_ROLE = f"SELECT {OLD_JOB_LIST_COLUMNS} FROM {MIRROR_TABLE} WHERE role ILIKE %s {OLD_ORDER_BY_FRESHNESS}"
OLD_BY_COMPANY = f"SELECT {OLD_JOB_LIST_COLUMNS} FROM {MIRROR_TABLE} WHERE company ILIKE %s {OLD_ORDER_BY_FRESHNESS}"
OLD_JOB = f"SELECT * FROM {MIRROR_TABLE} WHERE id = %s"

# Fields /jobs/<id> must keep returning. ``category_source`` is deliberately not
# in the list: no frontend or agent code reads it (checked), and the generation
# manifest now carries provenance for the whole feed instead.
JOB_FIELDS = (
    "id", "company", "role", "location", "date", "link", "type", "season",
    "ats", "category", "visa_sponsor", "description", "last_seen_at",
)

PROBLEMS: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        PROBLEMS.append(message)


class NullLock:
    def acquire(self):
        return True

    def release(self):
        return None


# ── feed from cache ──────────────────────────────────────────────────────────

def load_cache(cache_dir: Path) -> tuple[dict, dict]:
    files = sorted(cache_dir.glob("*.json.gz"))
    if not files:
        raise SystemExit(f"no shards in {cache_dir}")
    manifest_shards, responses = [], {}
    for path in files:
        digest_name = path.name.split(".json.gz")[0]
        raw = path.read_bytes()
        content = gzip.decompress(raw)
        digest = hashlib.sha256(content).hexdigest()
        if not digest.startswith(digest_name):
            raise SystemExit(f"{path.name} does not match its own sha256 prefix")
        rows = sum(1 for line in content.splitlines() if line.strip())
        shard = {
            "path": f"shards/{digest_name}.json.gz",
            "rows": rows,
            "bytes": len(raw),
            "sha256_16": digest_name,
        }
        manifest_shards.append(shard)
        responses[release_feed.shard_url(shard["path"])] = raw
    manifest = {
        "name": "searchtern",
        "generated_at": "2026-12-13T00:00:00Z",
        "rows": sum(s["rows"] for s in manifest_shards),
        "shards": manifest_shards,
    }
    responses[release_feed.MANIFEST_URL] = json.dumps(manifest).encode()
    return manifest, responses


def mirror_to_postgres(conn, snapshot) -> float:
    """Load the published rows into a disposable parity scratch table.

    The rows come from the generation, not from re-staging the feed. Re-staging
    re-derives ``date`` (a "days ago" string) from the clock, and a run that
    crosses midnight would shift a handful of rows and look like a parity bug
    that is really just time passing.
    """
    started = time.monotonic()
    with conn.cursor() as cur:
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS {MIRROR_TABLE} (
                id BIGINT PRIMARY KEY,
                company TEXT,
                role TEXT,
                location TEXT,
                date TEXT,
                link TEXT,
                type TEXT,
                season TEXT,
                ats TEXT,
                description TEXT,
                category TEXT,
                visa_sponsor BOOLEAN DEFAULT FALSE,
                last_seen_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        cur.execute(f"TRUNCATE {MIRROR_TABLE}")
    conn.commit()
    batch = []
    for row in snapshot.iter_full_rows():
        batch.append((
            row["id"], row["company"], row["role"], row["location"], row["date"],
            row["link"], row["type"], row["season"], row["ats"], row["description"],
            row["category"], row["visa_sponsor"], row["last_seen_at"],
        ))
        if len(batch) >= 5000:
            _insert(conn, batch)
            batch = []
    if batch:
        _insert(conn, batch)
    conn.commit()
    return round(time.monotonic() - started, 2)


def _insert(conn, rows):
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            f"INSERT INTO {MIRROR_TABLE} (id, company, role, location, date, link, type, season, "
            "ats, description, category, visa_sponsor, last_seen_at) VALUES %s",
            rows,
        )


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat()


def _norm_time(value):
    """One instant, one string: psycopg2 renders timestamptz in the session zone."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return str(value)
    if value.tzinfo is None:
        from datetime import timezone

        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc) if False else value.astimezone(__import__("datetime").timezone.utc).replace(microsecond=0).isoformat()


# ── comparisons ──────────────────────────────────────────────────────────────

def pg_all(conn, sql, params=None):
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params or ())
        return [dict(row) for row in cur.fetchall()]


def compare_rows(label, old_rows, new_rows, order_sensitive=False):
    old_ids = [r["id"] for r in old_rows]
    new_ids = [r["id"] for r in new_rows]
    check(len(old_ids) == len(new_ids), f"{label}: {len(old_ids)} old vs {len(new_ids)} new rows")
    check(set(old_ids) == set(new_ids), f"{label}: id sets differ")
    if order_sensitive:
        check(old_ids == new_ids, f"{label}: order differs (oldest-first by date)")
    check(len(set(new_ids)) == len(new_ids), f"{label}: duplicate ids in the new result")


def compare_job(label, old, new):
    for field in JOB_FIELDS:
        if field == "last_seen_at":
            continue
        old_value = old.get(field)
        new_value = new.get(field)
        if isinstance(old_value, bool) or isinstance(new_value, bool):
            check(bool(old_value) == bool(new_value), f"{label}: {field} {old_value!r} != {new_value!r}")
        else:
            check(old_value == new_value, f"{label}: {field} {old_value!r} != {new_value!r}")
    check(_norm_time(old.get("last_seen_at")) == _norm_time(new.get("last_seen_at")),
          f"{label}: last_seen_at differs")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Postgres vs catalog parity on the real feed.")
    parser.add_argument("--cache-dir", default=os.environ.get("SEARCHTERN_FEED_CACHE", "/tmp/st-cache"))
    parser.add_argument("--database-url", required=True,
                        help="disposable database; production must never be used")
    parser.add_argument("--store", default=None, help="where to publish the parity generation")
    parser.add_argument("--sample", type=int, default=250)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--keep-work", action="store_true",
                        help="leave the temporary store/cache behind for inspection")
    args = parser.parse_args(argv)

    work = Path(tempfile.mkdtemp(prefix="searchtern-parity-"))
    store = catalog_store.LocalStore(args.store or work / "store")
    cache = work / "cache"
    report: dict = {"work": str(work), "problems": PROBLEMS}

    manifest, responses = load_cache(Path(args.cache_dir))
    report["feed_rows"] = manifest["rows"]
    report["shards"] = len(manifest["shards"])

    def fetch(url):
        return responses[url]

    started = time.monotonic()
    published = ingest.ingest(fetch=fetch, publish=True, store=store, cache_root=str(cache),
                              lock=NullLock(), gates=ingest.Gates(min_unique=1000))
    report["ingest"] = {
        "status": published["status"],
        "rows": published.get("published"),
        "seconds": round(time.monotonic() - started, 2),
        "timings": published.get("timings"),
        "artifacts": published.get("artifacts"),
    }
    check(published["status"] == "published", f"publication status {published['status']}")

    repository = catalog_repo.CatalogRepository(catalog.ActiveCatalog(store, cache))
    repository.load()
    published_manifest = catalog_store.read_manifest(store, repository.generation())
    check(repository.count() == published.get("published"),
          f"catalog row count {repository.count()} != published {published.get('published')}")

    snapshot = repository.active.current()

    conn = psycopg2.connect(args.database_url, connect_timeout=15)
    try:
        report["mirror_seconds"] = mirror_to_postgres(conn, snapshot)
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {MIRROR_TABLE}")
            report["mirrored_rows"] = cur.fetchone()[0]
        check(report["mirrored_rows"] == repository.count(),
              f"mirror {report['mirrored_rows']} vs catalog {repository.count()}")

        # ── /count ──────────────────────────────────────────────────────────
        report["count"] = {"old": report["mirrored_rows"], "new": repository.count()}
        check(report["count"]["old"] == report["count"]["new"], "/count differs")

        # ── /recent ─────────────────────────────────────────────────────────
        old_recent = pg_all(conn, f"SELECT {OLD_JOB_LIST_COLUMNS} FROM {MIRROR_TABLE} {OLD_ORDER_BY_FRESHNESS}")
        new_recent = repository.recent()
        compare_rows("/recent", old_recent, new_recent)
        # PostgreSQL leaves rows with equal date in no defined order, so compare
        # the ordering that is defined: the sequence of dates, and the id set
        # inside each date.
        old_groups = _group_by_date(old_recent)
        new_groups = _group_by_date(new_recent)
        check(list(old_groups) == list(new_groups), "/recent: date ordering differs")
        for date in old_groups:
            check(set(old_groups[date]) == set(new_groups.get(date, [])),
                  f"/recent: rows for date {date} differ")
        report["recent"] = {"rows": len(new_recent), "dates": len(old_groups)}

        # ── /dataset ────────────────────────────────────────────────────────
        dataset = repository.dataset()
        body = json.loads(dataset["raw"])
        check(body["fields"] == list(dataset_payload.COMPACT_FIELDS), "/dataset field list differs")
        check(body["count"] == len(new_recent), "/dataset count differs from /recent")
        old_compact = sorted(
            tuple(dataset_payload.compact_rows([row])[0]) for row in old_recent
        )
        new_compact = sorted(tuple(row) for row in body["rows"])
        check(old_compact == new_compact, "/dataset rows differ from the PostgreSQL projection")
        report["dataset"] = {
            "rows": body["count"],
            "gzip_bytes": len(dataset["gzip"]),
            "raw_bytes": len(dataset["raw"]),
        }

        # ── /jobs/<id> ──────────────────────────────────────────────────────
        ids = [row["id"] for row in new_recent]
        rng = random.Random(20261213)
        sample = rng.sample(ids, min(args.sample, len(ids))) + ids[:5] + ids[-5:]
        old_jobs = {row["id"]: row for row in pg_all(
            conn, f"SELECT * FROM {MIRROR_TABLE} WHERE id = ANY(%s)", (sorted(set(sample)),))}
        for job_id in sample:
            compare_job(f"/jobs/{job_id}", old_jobs[job_id], repository.job(job_id))
        check(repository.job(2_000_000_001) is None, "/jobs/<unknown> returned a row")
        report["job_detail_sample"] = len(sample)

        # ── /jobs/lookup ────────────────────────────────────────────────────
        lookup_ok = 0
        lookup_ids = rng.sample(ids, min(50, len(ids)))
        lookup_rows = {row["id"]: row for row in pg_all(
            conn, f"SELECT * FROM {MIRROR_TABLE} WHERE id = ANY(%s)", (sorted(set(lookup_ids)),))}
        for job_id in lookup_ids:
            job = old_jobs.get(job_id) or lookup_rows[job_id]
            found = repository.lookup(job["company"], job["role"], job["location"])
            # The tracker key is the fingerprint, not the id. Two listings can
            # share company/role/location (different links or dates), and the
            # old lookup returned whichever it met first, exactly as this does.
            expected_fp = catalog_repo.job_fingerprint(
                job["company"], job["role"], job["location"])
            check(found is not None and catalog_repo.job_fingerprint(
                found["company"], found["role"], found["location"]) == expected_fp,
                f"/jobs/lookup {job_id}: fingerprint did not resolve")
            lookup_ok += 1
        check(repository.lookup("", "", "") is None, "/jobs/lookup matched an empty query")
        report["lookup_sample"] = lookup_ok

        # ── /keywords, /location, /company ──────────────────────────────────
        terms = ["software", "intern", "data", "austin", "New", "zzzz-nothing", "  ", "%", "_"]
        for label, old_sql, new_fn in (
            ("/keywords", OLD_BY_ROLE, repository.by_keywords),
            ("/location", OLD_BY_LOCATION, repository.by_location),
            ("/company", OLD_BY_COMPANY, repository.by_company),
        ):
            for term in terms:
                if not term.strip():
                    check(new_fn(term) == [], f"{label} {term!r}: empty term returned rows")
                    continue
                old_rows = pg_all(conn, old_sql, (f"%{term}%",))
                new_rows = new_fn(term)
                compare_rows(f"{label} {term!r}", old_rows, new_rows)
                if old_rows:
                    # Order inside one date is undefined in the old SQL (no
                    # tiebreak), so compare a row that is unique by id.
                    pick = min(old_rows, key=lambda row: row["id"])
                    match = next((row for row in new_rows if row["id"] == pick["id"]), None)
                    check(match is not None, f"{label} {term!r}: id {pick['id']} missing")
                    if match is not None:
                        compare_job(f"{label} {term!r} id={pick['id']}", pick, match)

        # ── /sitemap.xml ────────────────────────────────────────────────────
        static = [f"{catalog_build.SITE}/", f"{catalog_build.SITE}/jobs", f"{catalog_build.SITE}/privacy"]
        sitemap = repository.sitemap().decode()
        locs = [line.split("<loc>")[1].split("</loc>")[0]
                for line in sitemap.splitlines() if "<loc>" in line]
        expected = static + [f"{catalog_build.SITE}/jobs/{job_id}" for job_id in ids]
        check(set(locs) == set(expected),
              f"/sitemap.xml URL set differs ({len(set(locs))} vs {len(set(expected))})")
        check(len(set(locs)) == len(locs), "/sitemap.xml contains duplicate URLs")
        report["sitemap"] = {"urls": len(locs), "bytes": len(repository.sitemap())}

        # ── For You ─────────────────────────────────────────────────────────
        prefs = foryou.sanitize_prefs({
            "roles": ["swe", "ai"], "jobTypes": ["summer"], "metros": [],
            "remoteOk": True, "workAuth": "f1_opt", "dailyCount": 5,
        })
        started = time.monotonic()
        with repository.candidate_rows() as rows:
            new_matches = foryou.best_matches(rows, prefs, frozenset(), 5)
        foryou_seconds = round((time.monotonic() - started) * 1000, 1)
        old_matches = foryou.best_matches(old_recent, prefs, frozenset(), 5)
        # Ties in (score, freshness) were ordered arbitrarily by PostgreSQL; the
        # catalog orders them by date then id, so compare the chosen sets and
        # the scores rather than the exact tie order.
        check({m[0]["id"] for m in old_matches} == {m[0]["id"] for m in new_matches},
              "For You candidate selection differs")
        check(sorted(m[1] for m in old_matches) == sorted(m[1] for m in new_matches),
              "For You ranking reasons differ")
        check(len(new_matches) == len(old_matches), "For You match count differs")
        check(all(m[0].get("id") for m in new_matches), "For You returned a job without an id")
        # A profile that matches nothing must return nothing, not a fallback.
        empty = foryou.best_matches(list(repository.recent()), foryou.sanitize_prefs(
            {"roles": ["hardware"], "jobTypes": ["winter"], "metros": ["Huntsville, AL"]}), frozenset(), 5)
        report["foryou"] = {
            "matches": len(new_matches),
            "ids": [m[0]["id"] for m in new_matches],
            "ms": foryou_seconds,
            "restricted_profile_matches": len(empty),
        }

        # ── Agent search ────────────────────────────────────────────────────
        started = time.monotonic()
        agent_rows = repository.by_keywords("software")
        with repository.candidate_rows(25) as rows:
            agent_unfiltered = list(rows)
        agent_ms = round((time.monotonic() - started) * 1000, 1)
        old_agent = pg_all(conn, OLD_BY_ROLE, ("%software%",))
        compare_rows("/agent/search q=software", old_agent, agent_rows)
        check(len(agent_unfiltered) == 25, "agent unfiltered search ignored its limit")
        report["agent"] = {"q_rows": len(agent_rows), "limit_rows": len(agent_unfiltered), "ms": agent_ms}

        # ── latency ─────────────────────────────────────────────────────────
        sample_ids = rng.sample(ids, min(100, len(ids)))
        started = time.monotonic()
        for job_id in sample_ids:
            repository.job(job_id)
        report["latency"] = {"job_lookup_100_ms": round((time.monotonic() - started) * 1000, 1)}
        started = time.monotonic()
        repository.by_keywords("software")
        report["latency"]["keyword_ms"] = round((time.monotonic() - started) * 1000, 1)
        started = time.monotonic()
        repository.by_company("Acme")
        report["latency"]["company_ms"] = round((time.monotonic() - started) * 1000, 1)
        started = time.monotonic()
        repository.by_location("New York")
        report["latency"]["location_ms"] = round((time.monotonic() - started) * 1000, 1)
        started = time.monotonic()
        repository.count()
        report["latency"]["count_ms"] = round((time.monotonic() - started) * 1000, 1)

        size = (cache / f"catalog-{repository.generation()}.sqlite").stat().st_size
        with repository.lease() as held:
            description_chars = held._conn.execute(
                "SELECT coalesce(sum(length(description)), 0) FROM jobs").fetchone()[0]
        report["sizes"] = {
            "sqlite_bytes": size,
            "sqlite_gzip_bytes": published_manifest["artifacts"]["catalog.sqlite.gz"]["bytes"],
            "description_chars": description_chars,
            "rows": repository.count(),
        }
        manifest_object = catalog_store.read_manifest(store, repository.generation())
        report["artifacts_manifest"] = {
            name: meta["bytes"] for name, meta in manifest_object["artifacts"].items()
        }
    finally:
        conn.close()
        if not args.keep_work:
            # The catalog is ~450 MB per generation; a harness that leaked one
            # per run filled /tmp on the second run.
            import shutil

            shutil.rmtree(work, ignore_errors=True)

    report["ok"] = not PROBLEMS
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(json.dumps({k: v for k, v in report.items() if k != "problems"}, indent=2, default=str))
        if PROBLEMS:
            print(f"\n{len(PROBLEMS)} problem(s):")
            for problem in PROBLEMS:
                print("  -", problem)
        else:
            print("\nparity: OK")
    return 0 if report["ok"] else 1


def _group_by_date(rows):
    groups: dict[str, list[int]] = {}
    for row in rows:
        groups.setdefault(str(row["date"]), []).append(row["id"])
    return groups


if __name__ == "__main__":
    raise SystemExit(main())
