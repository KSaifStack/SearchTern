"""Build the immutable catalog artifacts from published rows.

Everything here is offline and side-effect free: it takes the rows the pipeline
validated and returns bytes. Nothing touches the network, PostgreSQL, or the
filesystem, which is what makes the publication path testable without
credentials.

Three artifacts, all derived from the same row list so a generation can never
mix two feeds:

- ``dataset.json.gz``  the exact compact body ``/dataset`` already serves.
- ``catalog.sqlite.gz`` the read model the API queries instead of PostgreSQL.
- ``sitemap.xml.gz``   the sitemap, built from the same ids.

The dataset body is produced by ``dataset_payload.compact_rows`` and the field
order comes from ``dataset_payload.COMPACT_FIELDS``, so the frontend contract
stays where it already lives.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import sqlite3
import tempfile
from pathlib import Path

import dataset_payload

SITE = "https://searchtern.net"
STATIC_SITEMAP_URLS = (
    (f"{SITE}/", "1.0"),
    (f"{SITE}/jobs", "0.9"),
    (f"{SITE}/privacy", "0.3"),
)

# Bumped when the SQLite schema changes in a way a reader must notice.
SCHEMA_VERSION = 2

# Columns the API reads. ``description`` is stored so /jobs/<id> keeps working
# from the catalog; ``has_overview`` is the cheap flag the listings UI uses.
# ``fingerprint`` is the content key the tracker uses (stable across id churn),
# so /jobs/lookup is an indexed equality lookup instead of a scan.
SQLITE_SCHEMA = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    location TEXT NOT NULL,
    date TEXT NOT NULL,
    date_num REAL NOT NULL,
    link TEXT NOT NULL,
    type TEXT NOT NULL,
    season TEXT NOT NULL,
    ats TEXT,
    category TEXT NOT NULL DEFAULT '',
    visa_sponsor INTEGER NOT NULL DEFAULT 0,
    description TEXT,
    has_overview INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT,
    fingerprint TEXT NOT NULL
);
CREATE INDEX idx_jobs_date ON jobs(date_num ASC, id ASC);
CREATE INDEX idx_jobs_company ON jobs(company);
CREATE INDEX idx_jobs_location ON jobs(location);
CREATE INDEX idx_jobs_category ON jobs(category);
CREATE INDEX idx_jobs_link ON jobs(link);
CREATE INDEX idx_jobs_fingerprint ON jobs(fingerprint);
"""

# FTS5 is not guaranteed to be compiled in every SQLite build (some distro
# packages omit it). Search falls back to LIKE when it is unavailable rather
# than failing publication.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE jobs_fts USING fts5(
    company, role, location, content='jobs', content_rowid='id'
);
INSERT INTO jobs_fts (rowid, company, role, location)
    SELECT id, company, role, location FROM jobs;
"""


def _date_num(value) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        # date is "days ago"; an unparseable value sorts last, never first.
        return 1e9


def job_fingerprint(company, role, location) -> str:
    """Content-based key matching the frontend makeJobFingerprint().

    Stable across id rotation so tracker rows and agent proposals keep lining
    up with listings. Both the builder and /jobs/lookup use this one function.
    """
    def norm(value):
        value = (value or "").lower()
        value = re.sub(r"[^a-z0-9\s]", "", value)
        return re.sub(r"\s+", " ", value).strip()

    return f"{norm(company)}|{norm(role)}|{norm(location)}"


def stable_id(fingerprint: str, taken: set[int] | None = None) -> int:
    """Deterministic listing id derived from the content fingerprint.

    The old ids came from a PostgreSQL sequence, which the catalog no longer
    has and which renumbered listings on every prune/insert cycle anyway. A
    hash of the fingerprint is stable across republishes, so a URL that worked
    yesterday still resolves today as long as the listing is still in the feed.

    Collisions are resolved deterministically by rehashing with a counter, so
    two publishers building the same feed produce the same ids.
    """
    salt = 0
    while True:
        seed = fingerprint if not salt else f"{fingerprint}\x1f{salt}"
        candidate = int(hashlib.sha256(seed.encode()).hexdigest()[:15], 16) % 2_000_000_000 + 1
        if taken is None or candidate not in taken:
            return candidate
        salt += 1


def assign_ids(rows) -> list[dict]:
    """Give every row a stable id. Rows that already carry one keep it."""
    taken: set[int] = set()
    out = []
    for row in rows:
        item = dict(row)
        if not item.get("id"):
            item["id"] = stable_id(job_fingerprint(
                item.get("company"), item.get("role"), item.get("location")), taken)
        taken.add(int(item["id"]))
        out.append(item)
    return out


def _rows_once(rows):
    """Rows may arrive as a list, a generator, or a callable returning either.

    The publication path passes a callable so each artifact reads the staged
    rows from SQLite in one pass. Nothing here materialises the full feed: the
    ~~~~79k descriptions in it are several hundred megabytes, and a worker that
    held them would be the largest thing in the process by far.
    """
    return rows() if callable(rows) else rows


def _dataset_payload(rows) -> dict:
    compact = dataset_payload.compact_rows(rows)
    payload = {
        "fields": list(dataset_payload.COMPACT_FIELDS),
        "count": len(compact),
        "rows": compact,
    }
    body = json.dumps(payload, separators=(",", ":"), default=str).encode()
    etag = '"' + hashlib.md5(body).hexdigest() + '"'
    return {
        "raw": body,
        # mtime=0 keeps the header constant, so identical rows build identical
        # bytes and re-publishing a generation stays a no-op.
        "gzip": gzip.compress(body, dataset_payload.GZIP_LEVEL, mtime=0),
        "etag": etag,
        "version": etag.strip('"')[:16],
        "count": payload["count"],
    }


def dataset_artifact(rows) -> bytes:
    """The compact ``/dataset`` body, gzipped, byte-identical in shape to before."""
    return _dataset_payload(_rows_once(rows))["gzip"]


def sitemap_artifact(rows) -> bytes:
    lines = [f"  <url><loc>{u}</loc><priority>{p}</priority></url>" for u, p in STATIC_SITEMAP_URLS]
    lines += [f"  <url><loc>{SITE}/jobs/{j['id']}</loc><priority>0.6</priority></url>"
              for j in _rows_once(rows)]
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(lines) + "\n</urlset>\n"
    ).encode()
    return gzip.compress(body, 6, mtime=0)


def _sqlite_row(row):
    return (
        int(row["id"]),
        row.get("company") or "",
        row.get("role") or "",
        row.get("location") or "",
        str(row.get("date") or ""),
        _date_num(row.get("date")),
        row.get("link") or "",
        row.get("type") or "",
        row.get("season") or "",
        row.get("ats"),
        row.get("category") or "",
        1 if row.get("visa_sponsor") is True else 0,
        row.get("description"),
        1 if row.get("has_overview") else 0,
        str(row["last_seen_at"]) if row.get("last_seen_at") is not None else None,
        job_fingerprint(row.get("company"), row.get("role"), row.get("location")),
    )


def build_sqlite(rows, path: str | Path) -> dict:
    """Write a read-only catalog database at ``path`` and return its stats."""
    path = Path(path)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SQLITE_SCHEMA)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.executemany(
            "INSERT INTO jobs (id, company, role, location, date, date_num, link, type, "
            "season, ats, category, visa_sponsor, description, has_overview, last_seen_at, "
            "fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_sqlite_row(row) for row in rows),
        )
        fts = True
        try:
            connection.executescript(FTS_SCHEMA)
        except sqlite3.OperationalError:
            fts = False
        connection.commit()
        connection.execute("VACUUM")
        connection.commit()
        count = connection.execute("SELECT count(*) FROM jobs").fetchone()[0]
    finally:
        connection.close()
    return {"rows": count, "fts": fts}


def catalog_artifact(rows) -> tuple[bytes, dict]:
    """Build the SQLite read model in a temporary file and return its gzipped bytes.

    Compression is streamed to a second file rather than done in memory: the
    uncompressed catalog is a few hundred megabytes and a worker that held it
    would need that much headroom for no reason.
    """
    with tempfile.TemporaryDirectory(prefix="searchtern-catalog-") as directory:
        path = Path(directory) / "catalog.sqlite"
        stats = build_sqlite(rows, path)
        compressed_path = Path(directory) / "catalog.sqlite.gz"
        # GzipFile with mtime=0 rather than gzip.open: the latter stamps the
        # current time into the header, making every build of the same catalog
        # a different byte sequence.
        with path.open("rb") as source, gzip.GzipFile(
            compressed_path, "wb", compresslevel=6, mtime=0
        ) as sink:
            while chunk := source.read(1024 * 1024):
                sink.write(chunk)
        stats["raw_bytes"] = path.stat().st_size
        data = compressed_path.read_bytes()
    return data, stats


def build(rows, manifest: dict | None = None) -> tuple[dict[str, bytes], dict]:
    """Build every artifact for one generation.

    ``rows`` may be a list, a generator or a callable returning either; a
    callable is read once per artifact so peak memory stays near one row.

    Returns ``(artifacts, meta)``. ``meta`` is what goes into the generation
    manifest next to the artifact checksums.
    """
    if not callable(rows) and isinstance(rows, list) and not rows:
        raise ValueError("refusing to build an empty catalog generation")

    dataset = _dataset_payload(_rows_once(rows))
    sqlite_bytes, sqlite_stats = catalog_artifact(_rows_once(rows))
    artifacts = {
        "dataset.json.gz": dataset["gzip"],
        "catalog.sqlite.gz": sqlite_bytes,
        "sitemap.xml.gz": sitemap_artifact(_rows_once(rows)),
    }
    meta = {
        "rows": dataset["count"],
        "source_manifest": (manifest or {}).get("manifest_id") or (manifest or {}).get("id"),
        "source_generated_at": (manifest or {}).get("generated_at"),
        "sqlite_fts": sqlite_stats["fts"],
        "sqlite_bytes": len(sqlite_bytes),
        "sqlite_raw_bytes": sqlite_stats["raw_bytes"],
        "sqlite_rows": sqlite_stats["rows"],
        "dataset_etag": dataset["etag"],
        "dataset_version": dataset["version"],
        "dataset_bytes": len(dataset["gzip"]),
        "schema_version": SCHEMA_VERSION,
    }
    if not dataset["count"]:
        raise ValueError("refusing to build an empty catalog generation")
    return artifacts, meta
