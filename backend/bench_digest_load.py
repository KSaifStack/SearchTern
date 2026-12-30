"""Synthetic For You digest load harness. Sends nothing.

Creates N opted-in profiles in an isolated database and runs the real
``send_daily_digests`` loop with a mocked SMTP send, then reports wall time,
throughput and duplicate sends.

    SEARCHTERN_TEST_DATABASE_URL=postgresql://.../searchtern_test \
        python bench_digest_load.py --sizes 100,500,1000,5000

The database name must contain "test" unless ``--i-own-this-db`` is passed, so
this cannot be pointed at production by a copied DSN. Mocked throughput is not
provider capacity: Resend/SES/SMTP rate limits are an owner decision.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import time
import uuid

import psycopg2

import foryou
import read_db

JOBS = [
    ("Acme", "Software Engineer Intern", "Austin, TX", "internship", "1"),
    ("Beta", "Data Scientist Intern", "Remote", "internship", "2"),
    ("Gamma", "Product Manager Intern", "Seattle, WA", "internship", "3"),
    ("Delta", "Cybersecurity Analyst Intern", "New York, NY", "internship", "4"),
    ("Epsilon", "Software Engineer New Grad", "San Jose, CA", "newgrad", "5"),
]


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _publish_bench_catalog() -> None:
    """Build the listings the digest ranks, as a catalog generation.

    For You reads the published catalog now, so the benchmark seeds a
    generation instead of writing rows into PostgreSQL.
    """
    import tempfile

    import catalog
    import catalog_build
    import catalog_repo
    import catalog_store

    rows = []
    for company, role, location, job_type, days in JOBS:
        for index in range(8):
            link = f"https://jobs.test/{company}/{index}"
            rows.append({
                "company": company, "role": role, "location": location, "date": days,
                "link": link, "type": job_type, "season": "2027", "ats": "",
                "category": "", "visa_sponsor": False, "has_overview": False,
                "last_seen_at": "2027-01-01T00:00:00+00:00", "description": None,
                "id": abs(hash(link)) % 2_000_000_000 + 1,
            })
    store = catalog_store.LocalStore(tempfile.mkdtemp(prefix="digest-store-"))
    cache = tempfile.mkdtemp(prefix="digest-cache-")
    artifacts, meta = catalog_build.build(rows)
    catalog_store.publish(store, "digest-bench", artifacts, meta)
    repository = catalog_repo.configure(
        catalog_repo.CatalogRepository(catalog.ActiveCatalog(store, cache))
    )
    repository.load()


def reset(conn, size: int) -> None:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE foryou_profiles, foryou_sent, foryou_digest_claims, foryou_digest_attempts")
        rows = [
            (f"user-{index}", f"user{index}@example.test", json.dumps({}), True,
             uuid.uuid4().hex)
            for index in range(size)
        ]
        cur.executemany(
            "INSERT INTO foryou_profiles (user_id, email, prefs, opt_in, unsubscribe_token) "
            "VALUES (%s, %s, %s, %s, %s)",
            rows,
        )
    conn.commit()
    _publish_bench_catalog()


def run_size(conn, size: int, sent: list[str]) -> dict:
    reset(conn, size)
    sent.clear()
    started = time.monotonic()
    summary = foryou.send_daily_digests()
    elapsed = time.monotonic() - started

    # A second immediate run must find nobody due.
    started_again = time.monotonic()
    second = foryou.send_daily_digests()
    elapsed_again = time.monotonic() - started_again

    duplicates = len(sent) - len(set(sent))
    return {
        "recipients": size,
        "summary": summary,
        "second_run": second,
        "elapsed_s": round(elapsed, 2),
        "recipients_per_s": round(size / elapsed, 1) if elapsed else None,
        "second_run_s": round(elapsed_again, 2),
        "sends": len(sent),
        "duplicate_sends": duplicates,
        "rss_mb_after": round(rss_mb(), 1),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sizes", default="100,500,1000,5000")
    parser.add_argument("--database-url", default=os.environ.get("SEARCHTERN_TEST_DATABASE_URL"))
    parser.add_argument("--i-own-this-db", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if not args.database_url:
        print("SEARCHTERN_TEST_DATABASE_URL (or --database-url) is required")
        return 2
    if not args.i_own_this_db and "test" not in args.database_url.rsplit("/", 1)[-1].lower():
        print("refusing: database name does not look disposable; pass --i-own-this-db to override")
        return 2

    # The harness never contacts an SMTP server, and it measures the unbounded
    # loop rather than the production pacing and caps.
    foryou.smtp_configured = lambda: True
    foryou.smtp_problem = lambda: ""
    foryou._RATE_PER_SEC = 0
    foryou._MAX_PER_RUN = 10**9
    foryou._DAILY_CAP = 10**9
    foryou._MAX_SECONDS = 10**9
    sent: list[str] = []
    foryou._send = lambda to, *rest, **kwargs: sent.append(to)

    read_db.DATABASE_URL = args.database_url
    read_db._pool = None
    conn = psycopg2.connect(args.database_url, connect_timeout=10)
    try:
        foryou.ensure_tables()
        results = [run_size(conn, int(size), sent) for size in args.sizes.split(",") if size.strip()]
    finally:
        conn.close()

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    print(f"{'recipients':>10} {'sent':>6} {'no_match':>9} {'failed':>7} {'dup':>4} {'cost_s':>8} {'rps':>7} {'2nd_due':>8}")
    for row in results:
        summary = row["summary"] if isinstance(row["summary"], dict) else {}
        print(
            f"{row['recipients']:>10} {summary.get('sent', 0):>6} {summary.get('no_match', 0):>9} "
            f"{summary.get('failed', 0):>7} {row['duplicate_sends']:>4} {row['elapsed_s']:>8} "
            f"{row['recipients_per_s']:>7} {summary.get('due', 0) if row['second_run'].get('skipped') else row['second_run'].get('due', 0):>8}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
