"""Measure the listing-delivery architectures against the real feed.

Run against a disposable database that has a published feed (see docs/ingestion.md):

    DATABASE_URL=postgresql://.../searchtern_test \
      python bench_dataset_delivery.py

It answers, with numbers rather than opinions:

1. What /recent actually costs per request (it serialized 79k rows and hashed
   them before it could answer even a 304).
2. What the compact /dataset snapshot costs instead.
3. What server-side pagination would cost per page (full sort, every scroll).
4. What the browser pays to parse each payload and then search/filter 79k rows.

Node is optional; without it the browser half is skipped.

Nothing here writes to the database, and it refuses a database whose name does
not look like a test database unless --i-own-this-db is passed.
"""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

PAGE_SIZES = (60, 60, 60, 60, 60)  # five page views per "browsing session"
OFFSETS = (0, 60, 600, 6000, 60000)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def _median(values):
    return sorted(values)[len(values) // 2]


def bench_payload(rows):
    """Baseline /recent vs the compact snapshot, as bytes and as CPU."""
    print("\n== payload ==")
    out = {}

    t = time.perf_counter()
    for _ in range(3):
        legacy_body = json.dumps({"result": rows}, default=str).encode()
    legacy_serialize = (time.perf_counter() - t) / 3

    t = time.perf_counter()
    for _ in range(3):
        hashlib.md5(legacy_body).hexdigest()
    legacy_hash = (time.perf_counter() - t) / 3

    t = time.perf_counter()
    for _ in range(3):
        gzip.compress(legacy_body, 6)
    legacy_gzip = (time.perf_counter() - t) / 3

    import catalog_build

    t = time.perf_counter()
    compact = catalog_build._dataset_payload(rows)
    compact_build = time.perf_counter() - t

    out["legacy_raw_bytes"] = len(legacy_body)
    out["legacy_gzip_bytes"] = gzip.compress(legacy_body, 6).__len__()
    out["compact_raw_bytes"] = len(compact["raw"])
    out["compact_gzip_bytes"] = len(compact["gzip"])
    out["legacy_serialize_ms"] = _ms(legacy_serialize)
    out["legacy_hash_ms"] = _ms(legacy_hash)
    out["legacy_gzip_ms"] = _ms(legacy_gzip)
    out["legacy_per_request_ms"] = _ms(legacy_serialize + legacy_hash + legacy_gzip)
    out["compact_build_ms"] = _ms(compact_build)

    print(f"  rows                       {len(rows):>12,}")
    print(f"  /recent  raw               {out['legacy_raw_bytes']/1e6:>12.2f} MB")
    print(f"  /recent  gzip              {out['legacy_gzip_bytes']/1e6:>12.2f} MB")
    print(f"  /dataset raw               {out['compact_raw_bytes']/1e6:>12.2f} MB")
    print(f"  /dataset gzip              {out['compact_gzip_bytes']/1e6:>12.2f} MB")
    print(f"  /recent  serialise+hash+gzip per request "
          f"{out['legacy_per_request_ms']:>8.1f} ms")
    print(f"  /dataset build (once/scrape) {out['compact_build_ms']:>7.1f} ms")
    return out, legacy_body, compact["raw"]


def bench_cache(rows):
    """Cost of answering a request from the published generation."""
    print("\n== serving ==")
    import tempfile

    import catalog
    import catalog_build
    import catalog_store

    store = catalog_store.LocalStore(tempfile.mkdtemp(prefix="bench-store-"))
    cache = tempfile.mkdtemp(prefix="bench-cache-")
    artifacts, meta = catalog_build.build(rows)
    catalog_store.publish(store, "bench", artifacts, meta)
    snapshot = catalog.activate(store, cache)
    try:
        snapshot.dataset()  # warm: decompressed once per generation
        t = time.perf_counter()
        for _ in range(200):
            snapshot.dataset()
        warm = (time.perf_counter() - t) / 200
        t = time.perf_counter()
        snapshot.count()
        count = time.perf_counter() - t
    finally:
        snapshot.close()
    print(f"  cached /dataset lookup      {_ms(warm):>12.2f} ms")
    print(f"  SELECT count(*)             {_ms(count):>12.2f} ms")
    return {"artifact_lookup_ms": _ms(warm), "count_ms": _ms(count)}


def bench_pagination(dsn, limit=60):
    """What one page of server-side pagination costs while scrolling."""
    print("\n== server-side pagination (cursor vs offset) ==")
    import psycopg2

    conn = psycopg2.connect(dsn)
    results = {}
    sql = (
        "SELECT id, company, role, location, date, link, type, season, category, visa_sponsor "
        "FROM internships ORDER BY date::numeric LIMIT %s OFFSET %s"
    )
    cursor_sql = (
        "SELECT id, company, role, location, date, link, type, season, category, visa_sponsor "
        "FROM internships WHERE id < %s ORDER BY id DESC LIMIT %s"
    )
    search_sql = (
        "SELECT id, company, role, location, date, link FROM internships "
        "WHERE role ILIKE %s ORDER BY date::numeric LIMIT %s"
    )
    with conn.cursor() as cur:
        rows = []
        for offset in OFFSETS:
            samples = []
            for _ in range(3):
                cur.execute("SELECT pg_stat_clear_snapshot()")
                t = time.perf_counter()
                cur.execute(sql, (limit, offset))
                cur.fetchall()
                samples.append(time.perf_counter() - t)
            rows.append((offset, _median(samples)))
        results["offset_pages"] = [{"offset": o, "ms": _ms(s)} for o, s in rows]
        for offset, ms in rows:
            print(f"  offset {offset:>6}  {ms*1000:>8.1f} ms")

        samples = []
        for _ in range(3):
            t = time.perf_counter()
            cur.execute(cursor_sql, (80000, limit))
            cur.fetchall()
            samples.append(time.perf_counter() - t)
        results["cursor_page_ms"] = _ms(_median(samples))
        print(f"  cursor by id (indexed)  {results['cursor_page_ms']:>8.1f} ms  "
              f"(ordered by id, not by posting date)")

        samples = []
        for _ in range(3):
            t = time.perf_counter()
            cur.execute(search_sql, ("%software%", limit))
            cur.fetchall()
            samples.append(time.perf_counter() - t)
        results["search_page_ms"] = _ms(_median(samples))
        print(f"  keyword page            {results['search_page_ms']:>8.1f} ms  (seq scan per keystroke)")
    conn.close()
    return results


NODE_BENCH = r"""
const fs = require('node:fs');
const [legacyFile, compactFile] = process.argv.slice(1);
const mb = b => (b / 1048576).toFixed(2);
function heapUsed() { if (global.gc) global.gc(); return process.memoryUsage().heapUsed; }

function measure(label, file, map) {
  const raw = fs.readFileSync(file);
  const before = heapUsed();
  const t0 = performance.now();
  const parsed = JSON.parse(raw.toString('utf8'));
  const parseMs = performance.now() - t0;
  const afterParse = heapUsed();
  let jobs = parsed.result, mapMs = 0;
  if (map) {
    const t1 = performance.now();
    jobs = map(parsed);
    mapMs = performance.now() - t1;
  }
  const afterMap = heapUsed();
  return { label, bytes: raw.length, parseMs, mapMs,
           parseHeap: afterParse - before, totalHeap: afterMap - before, jobs };
}

const legacy = measure('recent', legacyFile, null);
const compact = measure('dataset', compactFile, p => {
  const out = new Array(p.rows.length);
  for (let i = 0; i < p.rows.length; i++) {
    const r = p.rows[i];
    out[i] = { id: r[0], company: r[1], role: r[2], location: r[3], date: r[4], link: r[5],
               type: r[6], season: r[7], category: r[8], visa_sponsor: r[9] === 1, has_overview: r[10] === 1 };
  }
  return out;
});

function work(jobs) {
  const t0 = performance.now();
  for (let i = 0; i < 5; i++) {
    let out = jobs.filter(j => j.link && (j.role + j.company + j.location).toLowerCase().includes('software'));
    out = out.slice().sort((a, b) => parseFloat(a.date) - parseFloat(b.date));
  }
  const searchMs = (performance.now() - t0) / 5;
  const t1 = performance.now();
  for (let i = 0; i < 5; i++) jobs.filter(j => j.category === 'Software Engineering');
  const filterMs = (performance.now() - t1) / 5;
  const t2 = performance.now();
  for (let i = 0; i < 5; i++) jobs.slice().sort((a, b) => parseFloat(a.date) - parseFloat(b.date));
  const sortMs = (performance.now() - t2) / 5;
  return { searchMs, filterMs, sortMs };
}

const out = { legacy: {}, compact: {} };
for (const [key, m] of [['legacy', legacy], ['compact', compact]]) {
  const w = work(m.jobs);
  out[key] = { bytes: m.bytes, parseMs: +m.parseMs.toFixed(1), mapMs: +m.mapMs.toFixed(1),
               parseHeapMB: +(m.parseHeap / 1048576).toFixed(1),
               totalHeapMB: +(m.totalHeap / 1048576).toFixed(1),
               searchMs: +w.searchMs.toFixed(1), filterMs: +w.filterMs.toFixed(1),
               sortMs: +w.sortMs.toFixed(1), rows: m.jobs.length };
}
out.rows = legacy.jobs.length;
console.log(JSON.stringify(out));
"""


def bench_browser(legacy_body, compact_body):
    node = shutil.which("node")
    if not node:
        print("\n== browser (skipped: node not installed) ==")
        return {}
    print("\n== browser (node, single-threaded like the main thread) ==")
    tmp = Path(tempfile.mkdtemp(prefix="st-delivery-"))
    (tmp / "legacy.json").write_bytes(legacy_body)
    (tmp / "compact.json").write_bytes(compact_body)
    try:
        proc = subprocess.run(
            [node, "--expose-gc", "-e", NODE_BENCH, str(tmp / "legacy.json"), str(tmp / "compact.json")],
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0:
            print("  node failed:", proc.stderr.strip()[:400])
            return {}
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    for key, label in (("legacy", "/recent"), ("compact", "/dataset")):
        d = data[key]
        print(f"  {label:>9}  parse {d['parseMs']:>6.1f} ms  map {d['mapMs']:>5.1f} ms  "
              f"heap {d['totalHeapMB']:>5.1f} MB  search {d['searchMs']:>5.1f} ms  "
              f"filter {d['filterMs']:>4.1f} ms  sort {d['sortMs']:>4.1f} ms")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--i-own-this-db", action="store_true",
                        help="allow running against a database not named like a test database")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("DATABASE_URL is required (point it at a disposable database).")
    dbname = dsn.rsplit("/", 1)[-1].split("?")[0]
    if "test" not in dbname and not args.i_own_this_db:
        sys.exit(f"refusing to benchmark against {dbname!r}: name it *test* or pass --i-own-this-db")

    import catalog_repo

    repository = catalog_repo.repo()
    t = time.perf_counter()
    loaded = repository.load()
    rows = repository.recent() if loaded else []
    cold = time.perf_counter() - t
    if not rows:
        sys.exit("no catalog generation is published; run the ingester first (docs/ingestion.md)")

    print(f"db {dbname}: {len(rows):,} listings, cold cache fill {_ms(cold)} ms")
    payload, legacy_body, compact_body = bench_payload(rows)
    served = bench_cache(rows)
    paging = bench_pagination(dsn)
    browser = bench_browser(legacy_body, compact_body)

    report = {"rows": len(rows), **payload, **served, **paging, "browser": browser}
    # Per-request CPU saved by the snapshot: the serialization that used to
    # happen on every request, 304s included.
    report["per_request_cpu_saved_ms"] = payload["legacy_per_request_ms"] - served["artifact_lookup_ms"]
    if args.json:
        print("\n" + json.dumps(report, indent=2, default=str))
    else:
        print(f"\nCPU saved per /recent request: {report['per_request_cpu_saved_ms']:.1f} ms")


if __name__ == "__main__":
    main()
