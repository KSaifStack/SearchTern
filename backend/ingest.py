"""Publish the release feed into the listings table.

The old path was one HTTP GET of a committed JSON file, then a single
all-or-nothing ``_update_database``. The feed is now ~144k rows across eight
gzipped shards, and a half-read feed must never become the live board. So a run
happens in three steps:

1. **Stage** — download each shard, verify it against the manifest, filter and
   normalize its rows, and upsert them into ``listing_feed_rows`` tagged with a
   run id. Nothing the site serves reads staging tables.
2. **Validate** — required-field, shard-completeness, and shrinkage gates.
   A suspicious feed fails here, before publication, and leaves the previous
   dataset untouched.
3. **Publish** — one transaction that upserts the staged rows, prunes what the
   feed no longer contains, records provenance, and marks the run published.
   Postgres MVCC means readers keep seeing the old rows until that commit, so
   publication is atomic; it is never a sequence of independent writes.

Rows are streamed: one shard is decompressed at a time, parsed line by line, and
staged in 1,000-row batches. Deduplication happens in the staging table, so the
process never holds the feed's text in memory (the previous in-memory
accumulator needed ~1.2 GB; see docs/ingestion.md).

Runs are idempotent: a manifest whose content hash was already published is a
no-op, and a crashed staging run is abandoned (never published) by the next
run. ``--publish`` is required to write to the database.

Only rows with ``season = 'searchtern'`` are pruned. The legacy scraper still
owns the Simplify/JHU sources, so ingesting the release feed must not delete
listings that only those sources carry.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg2
import psycopg2.extras
from psycopg2.extras import execute_values

import categories
import release_feed
from scraper import MAX_AGE_DAYS, UNKNOWN_DAYS, _dedupe_location, ats_of, is_us_only, sort_date

logger = logging.getLogger(__name__)

# One ingest at a time across every replica. Distinct from the scraper's lock.
INGEST_ADVISORY_LOCK_ID = 742032

# A staging run older than this is treated as crashed and abandoned.
STALE_RUN_HOURS = 3

# Published runs kept with their staged rows so a bad publication can be
# reverted without re-downloading the feed.
ROLLBACK_RUNS_KEPT = 2

# Rows per staging write. Bounds both the parameter list and the batch's memory.
STAGE_BATCH = 1000

SEASON = "searchtern"

TRACKING_HOSTS = (
    "bit.ly", "tinyurl.com", "lnkd.in", "t.co", "goo.gl", "ow.ly",
    "buff.ly", "rb.gy", "shorturl.at", "rebrand.ly",
)
TRACKING_MARKERS = ("utm_source=", "utm_medium=", "utm_campaign=", "?ref=", "&ref=", "/redirect", "/track?")


class IngestError(Exception):
    """A run could not be staged, validated, or published."""


class IngestBusy(IngestError):
    """Another ingestion holds the advisory lock."""


@dataclass(frozen=True)
class Gates:
    """Thresholds a staged feed must clear before it may replace the board."""

    min_unique: int = 1000
    min_valid_share: float = 0.5
    max_missing_link_share: float = 0.5

    def check(self, stats: dict) -> list[str]:
        problems = []
        if stats["rows"] <= 0:
            problems.append("feed has no rows")
        if stats["unique"] < self.min_unique:
            problems.append(f"unique rows {stats['unique']} < {self.min_unique}")
        if stats["rows"] and stats["valid"] / stats["rows"] < self.min_valid_share:
            problems.append(
                f"valid rows {stats['valid']}/{stats['rows']} below "
                f"{self.min_valid_share:.0%}"
            )
        if stats["rows"] and stats["reasons"].get("missing link", 0) / stats["rows"] > self.max_missing_link_share:
            problems.append(
                f"missing-link rows above {self.max_missing_link_share:.0%}"
            )
        if stats["valid"] and stats["unique"] / stats["valid"] < 0.5:
            problems.append("more than half the valid rows duplicate each other")
        return problems


# ── link policy ───────────────────────────────────────────────────────────────

def is_tracking_link(url: str) -> bool:
    """Heuristic only: a tracking URL is still a real application URL.

    Nothing here is treated as invalid. It ranks two known working links so a
    direct ATS URL wins over a redirector; no link is discarded either way.
    """
    lowered = (url or "").strip().lower()
    if not lowered.startswith(("http://", "https://")):
        return True
    remainder = lowered.split("://", 1)[-1]
    host = re.split(r"[/?#]", remainder, maxsplit=1)[0]
    if any(host == tracked or host.endswith("." + tracked) for tracked in TRACKING_HOSTS):
        return True
    return any(marker in lowered for marker in TRACKING_MARKERS)


def link_rank(url: str) -> int:
    """0 for a direct URL, 1 for a tracking/redirect URL. Lower wins."""
    return 1 if is_tracking_link(url) else 0


def _dedupe_key(company: str, role: str, location: str) -> str:
    """Staging key. Normalizes location so two spellings merge into one row."""
    return "\x1f".join((company.lower(), role.lower(), _dedupe_location(location)))


# ── filtering + staging rows ─────────────────────────────────────────────────

@dataclass
class ListingStager:
    """Filter feed rows and turn them into staging rows.

    It keeps only the dedupe keys and the primary link per key — never the
    descriptions. Merging duplicate rows (borrowing description, date,
    category, alternate links) happens in SQL on the staging table, so memory
    stays proportional to the number of listings rather than their text.

    A duplicate is still staged: its upsert is what fills in the fields the
    first copy lacked.
    """

    max_age_days: int = MAX_AGE_DAYS
    us_only: bool = True

    def __post_init__(self):
        self._seen: set[str] = set()
        self._primary: dict[str, tuple[str, int]] = {}
        self.stats = {
            "rows": 0,
            "valid": 0,
            "rejected": 0,
            "duplicates_merged": 0,
            "alternate_links": 0,
            "non_us": 0,
            "undated": 0,
            "expired": 0,
            "unique": 0,
            "reasons": {},
        }

    def _count(self, reason: str) -> None:
        self.stats["reasons"][reason] = self.stats["reasons"].get(reason, 0) + 1

    def add(self, job: dict, shard: str) -> dict | None:
        """Return the row to stage, or ``None`` when the row is not publishable."""
        self.stats["rows"] += 1
        reason = release_feed.invalid_reason(job)
        if reason:
            self.stats["rejected"] += 1
            self._count(reason)
            return None
        self.stats["valid"] += 1

        if self.us_only and not is_us_only(job["location"]):
            self.stats["non_us"] += 1
            self._count("non-us")
            return None

        days = sort_date(job["date"])
        if days == UNKNOWN_DAYS:
            self.stats["undated"] += 1
            self._count("unreadable date")
            return None
        if float(days) > self.max_age_days:
            self.stats["expired"] += 1
            self._count(f"older than {self.max_age_days} days")
            return None

        key = _dedupe_key(job["company"], job["role"], job["location"])
        if key in self._seen:
            self.stats["duplicates_merged"] += 1
            current_link, current_rank = self._primary[key]
            candidate = job["link"]
            rank = link_rank(candidate)
            if candidate != current_link:
                self.stats["alternate_links"] += 1
                if rank < current_rank:
                    self._primary[key] = (candidate, rank)
        else:
            self._seen.add(key)
            self.stats["unique"] += 1
            self._primary[key] = (job["link"], link_rank(job["link"]))

        category = ""
        inferred = categories.infer_category(job["role"])
        if inferred:
            category = inferred[0]

        return {
            "dedupe_key": key,
            "company": job["company"],
            "role": job["role"],
            "location": job["location"],
            "date": days,
            "link": job["link"],
            "link_rank": link_rank(job["link"]),
            "type": job["type"],
            "season": job["season"],
            "ats": job.get("ats") or ats_of(job["link"]),
            "description": job.get("description"),
            "category": category,
            "category_source": "inferred" if category else "none",
            "visa_sponsor": bool(job.get("visa_sponsor")),
            "alternate_links": [],
            "source_shards": [shard],
        }


# ── schema ────────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS listing_feed_runs (
    id BIGSERIAL PRIMARY KEY,
    manifest_id TEXT NOT NULL,
    manifest_generated_at TEXT,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    published_at TIMESTAMPTZ,
    rows_raw INT,
    rows_valid INT,
    rows_rejected INT,
    rows_unique INT,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_listing_feed_runs_manifest
    ON listing_feed_runs (manifest_id) WHERE status = 'published';
CREATE TABLE IF NOT EXISTS listing_feed_shards (
    run_id BIGINT NOT NULL REFERENCES listing_feed_runs(id) ON DELETE CASCADE,
    shard_path TEXT NOT NULL,
    sha256_16 TEXT NOT NULL,
    rows INT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    loaded_at TIMESTAMPTZ,
    PRIMARY KEY (run_id, shard_path)
);
CREATE TABLE IF NOT EXISTS listing_feed_rows (
    run_id BIGINT NOT NULL REFERENCES listing_feed_runs(id) ON DELETE CASCADE,
    dedupe_key TEXT NOT NULL,
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    location TEXT NOT NULL,
    date TEXT NOT NULL,
    link TEXT NOT NULL,
    link_rank SMALLINT NOT NULL DEFAULT 1,
    type TEXT NOT NULL,
    season TEXT NOT NULL,
    ats TEXT,
    description TEXT,
    category TEXT NOT NULL DEFAULT '',
    category_source TEXT NOT NULL DEFAULT 'none',
    visa_sponsor BOOLEAN NOT NULL DEFAULT FALSE,
    alternate_links TEXT[] NOT NULL DEFAULT '{}',
    source_shards TEXT[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, dedupe_key)
);
CREATE TABLE IF NOT EXISTS listing_feed_provenance (
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    location TEXT NOT NULL,
    link TEXT NOT NULL,
    run_id BIGINT NOT NULL,
    shard_paths TEXT[] NOT NULL DEFAULT '{}',
    alternate_links TEXT[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company, role, location, link)
);
"""


def ensure_schema(conn) -> None:
    """Create the ingestion tables and the columns they write.

    These are additive and idempotent. ``category_source`` also lands in the
    prepared migration (``migrations/0002_category_source.sql``); creating it
    here keeps a fresh or isolated database working without running migrations.
    """
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS internships (
                id SERIAL PRIMARY KEY,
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
                last_seen_at TIMESTAMPTZ DEFAULT NOW(),
                CONSTRAINT internships_unique_job UNIQUE (company, role, location, link)
            )
        """)
        cur.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS category_source TEXT")
        cur.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS visa_sponsor BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ DEFAULT NOW()")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pruned_job_ids (
                id BIGINT PRIMARY KEY,
                pruned_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_last_seen ON internships(last_seen_at)")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                cur.execute(statement)
        # Added after the in-memory accumulator was replaced by the SQL merge;
        # CREATE TABLE IF NOT EXISTS does not add columns to an existing table.
        cur.execute(
            "ALTER TABLE listing_feed_rows ADD COLUMN IF NOT EXISTS "
            "link_rank SMALLINT NOT NULL DEFAULT 1"
        )
    conn.commit()


# ── run bookkeeping ──────────────────────────────────────────────────────────

def manifest_id(manifest: dict) -> str:
    """Content hash of a manifest: an identical feed republished is a no-op.

    ``generated_at`` is deliberately excluded — the publisher rebuilds the
    timestamp even when no shard changed, and that must not re-run ingestion.
    """
    identity = {
        "rows": manifest["rows"],
        "shards": [
            {"path": s["path"], "rows": s["rows"], "sha256_16": s["sha256_16"]}
            for s in manifest["shards"]
        ],
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def published_run_for(conn, mid: str):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, rows_unique, published_at FROM listing_feed_runs "
            "WHERE manifest_id = %s AND status = 'published' ORDER BY id DESC LIMIT 1",
            (mid,),
        )
        return cur.fetchone()


def _start_run(conn, mid: str, manifest: dict) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO listing_feed_runs (manifest_id, manifest_generated_at, status) "
            "VALUES (%s, %s, 'staging') RETURNING id",
            (mid, manifest.get("generated_at")),
        )
        run_id = cur.fetchone()[0]
        execute_values(
            cur,
            "INSERT INTO listing_feed_shards (run_id, shard_path, sha256_16, rows) VALUES %s",
            [(run_id, s["path"], s["sha256_16"], s["rows"]) for s in manifest["shards"]],
        )
    conn.commit()
    return run_id


def _finish_run(conn, run_id: int, status: str, stats: dict | None = None, error: str | None = None) -> None:
    stats = stats or {}
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE listing_feed_runs SET status = %s, finished_at = now(), error = %s, "
            "rows_raw = %s, rows_valid = %s, rows_rejected = %s, rows_unique = %s "
            "WHERE id = %s",
            (
                status, (error or "")[:1000] or None,
                stats.get("rows"), stats.get("valid"), stats.get("rejected"), stats.get("unique"),
                run_id,
            ),
        )
    conn.commit()


def _mark_shard(conn, run_id: int, path: str, status: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE listing_feed_shards SET status = %s, loaded_at = now() "
            "WHERE run_id = %s AND shard_path = %s",
            (status, run_id, path),
        )
    conn.commit()


def abandon_stale_runs(conn, max_age_hours: int = STALE_RUN_HOURS) -> int:
    """A run that died mid-stage can never publish. Mark it so it is visible."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE listing_feed_runs SET status = 'abandoned', finished_at = now(), "
            "error = COALESCE(error, 'run stopped before publication') "
            "WHERE status = 'staging' AND started_at < now() - %s::interval",
            (f"{max_age_hours} hours",),
        )
        count = cur.rowcount
    conn.commit()
    return count


def prune_old_runs(conn, keep: int = ROLLBACK_RUNS_KEPT) -> int:
    """Drop staged rows of old published runs, keeping a rollback window."""
    with conn.cursor() as cur:
        cur.execute("""
            DELETE FROM listing_feed_runs
            WHERE status IN ('published', 'failed', 'abandoned')
              AND id NOT IN (
                SELECT id FROM listing_feed_runs WHERE status = 'published'
                ORDER BY id DESC LIMIT %s
              )
              AND started_at < now() - interval '7 days'
        """, (keep,))
        count = cur.rowcount
    conn.commit()
    return count


# ── shard transport ──────────────────────────────────────────────────────────

def _cached_shard(shard: dict, fetch, cache_dir: str | None) -> bytes:
    """Download a shard, reusing a previously verified copy when it matches.

    Cache hits are only accepted after the manifest checksum still matches, so a
    publisher silently swapping bytes under the same path cannot poison a run.
    """
    path = None
    if cache_dir:
        path = Path(cache_dir) / f"{shard['sha256_16']}.json.gz"
        if path.exists():
            raw = path.read_bytes()
            try:
                release_feed.verify_shard(raw, release_feed.decompress_shard(raw, shard["path"]), shard)
                logger.info("ingest: shard %s reused from cache", shard["path"])
                return raw
            except release_feed.FeedError:
                path.unlink(missing_ok=True)

    raw = release_feed.download(release_feed.shard_url(shard["path"]), fetch=fetch)
    release_feed.verify_shard(raw, release_feed.decompress_shard(raw, shard["path"]), shard)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    return raw


# ── staging ──────────────────────────────────────────────────────────────────

_STAGE_SQL = """
    INSERT INTO listing_feed_rows (
        run_id, dedupe_key, company, role, location, date, link, link_rank,
        type, season, ats, description, category, category_source,
        visa_sponsor, alternate_links, source_shards
    ) VALUES %s
    ON CONFLICT (run_id, dedupe_key) DO UPDATE SET
        -- Fill only what the first copy lacked; never overwrite better data.
        description = COALESCE(listing_feed_rows.description, EXCLUDED.description),
        category = CASE
            WHEN btrim(listing_feed_rows.category) <> '' THEN listing_feed_rows.category
            ELSE EXCLUDED.category END,
        category_source = CASE
            WHEN btrim(listing_feed_rows.category) <> '' THEN listing_feed_rows.category_source
            ELSE EXCLUDED.category_source END,
        visa_sponsor = listing_feed_rows.visa_sponsor OR EXCLUDED.visa_sponsor,
        date = CASE
            WHEN listing_feed_rows.date IN ('', '999') THEN EXCLUDED.date
            ELSE listing_feed_rows.date END,
        link = CASE
            WHEN EXCLUDED.link_rank < listing_feed_rows.link_rank THEN EXCLUDED.link
            ELSE listing_feed_rows.link END,
        link_rank = LEAST(EXCLUDED.link_rank, listing_feed_rows.link_rank),
        alternate_links = (
            SELECT COALESCE(array_agg(DISTINCT url), '{}')
            FROM unnest(
                listing_feed_rows.alternate_links
                || ARRAY[listing_feed_rows.link, EXCLUDED.link]
            ) AS links(url)
            WHERE url <> CASE
                WHEN EXCLUDED.link_rank < listing_feed_rows.link_rank THEN EXCLUDED.link
                ELSE listing_feed_rows.link END
        ),
        source_shards = (
            SELECT COALESCE(array_agg(DISTINCT shard), '{}')
            FROM unnest(listing_feed_rows.source_shards || EXCLUDED.source_shards) AS s(shard)
        )
"""


def _stage_rows(conn, run_id: int, rows: list[dict]) -> None:
    with conn.cursor() as cur:
        execute_values(
            cur,
            _STAGE_SQL,
            [
                (
                    run_id, row["dedupe_key"], row["company"], row["role"], row["location"],
                    row["date"], row["link"], row["link_rank"], row["type"], row["season"],
                    row["ats"] or None, row["description"], row["category"],
                    row["category_source"], row["visa_sponsor"], [], [s for s in row["source_shards"]],
                )
                for row in rows
            ],
            page_size=STAGE_BATCH,
        )
    conn.commit()


# ── publication ──────────────────────────────────────────────────────────────

_UPSERT_FROM_STAGING = """
    INSERT INTO internships (
        company, role, location, date, link, type, season, ats, description,
        category, category_source, visa_sponsor, last_seen_at
    )
    SELECT company, role, location, date, link, type, season, ats, description,
           category, category_source, visa_sponsor, now()
    FROM listing_feed_rows WHERE run_id = %s
    ON CONFLICT (company, role, location, link)
    DO UPDATE SET
        date = EXCLUDED.date,
        type = EXCLUDED.type,
        season = EXCLUDED.season,
        ats = EXCLUDED.ats,
        description = COALESCE(EXCLUDED.description, internships.description),
        -- A source-provided category is never overwritten by an inference.
        category = CASE
            WHEN internships.category_source = 'source'
             AND btrim(COALESCE(internships.category, '')) <> ''
            THEN internships.category ELSE EXCLUDED.category END,
        category_source = CASE
            WHEN internships.category_source = 'source'
             AND btrim(COALESCE(internships.category, '')) <> ''
            THEN 'source' ELSE EXCLUDED.category_source END,
        visa_sponsor = COALESCE(internships.visa_sponsor, FALSE) OR EXCLUDED.visa_sponsor,
        last_seen_at = EXCLUDED.last_seen_at
    WHERE (
        internships.date, internships.type, internships.season, internships.ats,
        internships.description, internships.category, internships.category_source,
        internships.visa_sponsor
    ) IS DISTINCT FROM (
        EXCLUDED.date, EXCLUDED.type, EXCLUDED.season, EXCLUDED.ats,
        EXCLUDED.description, EXCLUDED.category, EXCLUDED.category_source,
        EXCLUDED.visa_sponsor
    )
"""

_PRUNE_FROM_STAGING = """
    WITH gone AS (
        DELETE FROM internships AS i
        WHERE i.season = %s
          AND NOT EXISTS (
            SELECT 1 FROM listing_feed_rows AS r
            WHERE r.run_id = %s
              AND r.company = i.company AND r.role = i.role
              AND r.location = i.location AND r.link = i.link
          )
        RETURNING i.id
    )
    INSERT INTO pruned_job_ids (id) SELECT id FROM gone
    ON CONFLICT (id) DO NOTHING
"""

# Provenance is keyed by listing, not by run, so a listing that disappears from
# every source would keep its row forever. Drop provenance that no longer
# matches any published listing; rows still carried by another source stay.
_PRUNE_PROVENANCE = """
    DELETE FROM listing_feed_provenance AS p
    WHERE NOT EXISTS (
        SELECT 1 FROM internships AS i
        WHERE i.company = p.company AND i.role = p.role
          AND i.location = p.location AND i.link = p.link
    )
"""

_PROVENANCE_FROM_STAGING = """
    INSERT INTO listing_feed_provenance (
        company, role, location, link, run_id, shard_paths, alternate_links, updated_at
    )
    SELECT company, role, location, link, %s, source_shards, alternate_links, now()
    FROM listing_feed_rows WHERE run_id = %s
    ON CONFLICT (company, role, location, link) DO UPDATE SET
        run_id = EXCLUDED.run_id,
        shard_paths = EXCLUDED.shard_paths,
        alternate_links = EXCLUDED.alternate_links,
        updated_at = now()
"""


def publish_run(conn, run_id: int) -> dict:
    """Publish a staged run in one transaction.

    Everything a reader can observe flips at one commit: upserts, prunes, and
    the run marker. If any statement fails, the transaction rolls back and the
    previous publication is still live.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM listing_feed_rows WHERE run_id = %s", (run_id,))
        rows = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM listing_feed_shards WHERE run_id = %s", (run_id,))
        total_shards = cur.fetchone()[0]

    if not rows:
        raise IngestError(f"run {run_id} has no staged rows")
    if not total_shards:
        raise IngestError(f"run {run_id} has no shard records")

    try:
        with conn.cursor() as cur:
            # Shard completeness is checked close to publication, not at start:
            # a shard could have failed after the run began staging.
            cur.execute(
                "SELECT count(*) FROM listing_feed_shards "
                "WHERE run_id = %s AND status NOT IN ('loaded', 'reused')",
                (run_id,),
            )
            incomplete = cur.fetchone()[0]
            if incomplete:
                raise IngestError(f"run {run_id} has {incomplete} incomplete shard(s)")

            cur.execute(_UPSERT_FROM_STAGING, (run_id,))
            cur.execute(_PRUNE_FROM_STAGING, (SEASON, run_id))
            cur.execute(_PROVENANCE_FROM_STAGING, (run_id, run_id))
            cur.execute(_PRUNE_PROVENANCE)
            cur.execute(
                "UPDATE listing_feed_runs SET status = 'published', published_at = now(), "
                "finished_at = now(), error = NULL, rows_unique = %s WHERE id = %s",
                (rows, run_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"run_id": run_id, "rows_published": rows, "shards": total_shards}


def rollback(conn, run_id: int) -> dict:
    """Re-publish an earlier run's staged rows.

    Only runs kept by ``prune_old_runs`` can be restored. Listing ids are not
    preserved across the swap, so /jobs/<id> links for rows that changed in
    between will 404 rather than resolve to a different listing.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM listing_feed_runs WHERE id = %s", (run_id,))
        row = cur.fetchone()
        if row is None:
            raise IngestError(f"run {run_id} not found")
        if row[0] != "published":
            raise IngestError(f"run {run_id} is {row[0]}, not published")
    return publish_run(conn, run_id)


# ── orchestration ────────────────────────────────────────────────────────────

def ingest(
    database_url: str | None = None,
    fetch=release_feed.http_get,
    manifest_url: str = release_feed.MANIFEST_URL,
    publish: bool = False,
    gates: Gates | None = None,
    cache_dir: str | None = None,
    max_age_days: int = MAX_AGE_DAYS,
    us_only: bool = True,
    conn=None,
) -> dict:
    """Run the feed through stage → validate → publish.

    ``publish=False`` is the default and stops after validation, so an
    accidental call cannot change a database. Returns a report dict; a gate
    failure raises ``IngestError`` after recording it on the run row.

    Pass ``conn`` for tests; otherwise ``database_url`` (or ``DATABASE_URL``)
    is required.
    """
    gates = gates or Gates()
    cache_dir = cache_dir or os.environ.get("SEARCHTERN_FEED_CACHE")
    owns_conn = conn is None
    database_url = database_url or os.environ.get("DATABASE_URL")
    if owns_conn:
        if not database_url:
            raise IngestError("DATABASE_URL is not set")
        conn = psycopg2.connect(database_url, connect_timeout=30)

    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (INGEST_ADVISORY_LOCK_ID,))
            locked = cur.fetchone()[0]
        conn.commit()
        if not locked:
            raise IngestBusy("another ingestion run holds the lock")

        abandoned = abandon_stale_runs(conn)
        if abandoned:
            logger.warning("ingest: abandoned %s stale staging run(s)", abandoned)

        manifest = release_feed.parse_manifest(release_feed.download(manifest_url, fetch=fetch))
        mid = manifest_id(manifest)

        previous = published_run_for(conn, mid)
        if previous is not None:
            logger.info("ingest: manifest %s already published as run %s", mid[:12], previous[0])
            return {
                "status": "unchanged",
                "manifest_id": mid,
                "run_id": previous[0],
                "rows_unique": previous[1],
            }

        run_id = _start_run(conn, mid, manifest)
        stager = ListingStager(max_age_days=max_age_days, us_only=us_only)
        started = time.monotonic()
        try:
            for shard in manifest["shards"]:
                raw = _cached_shard(shard, fetch, cache_dir)
                content = release_feed.decompress_shard(raw, shard["path"])
                # verify_shard already ran inside _cached_shard; the second call
                # is cheap and keeps this loop correct if the cache code changes.
                release_feed.verify_shard(raw, content, shard)

                seen_rows = 0
                # Keyed by dedupe_key: one INSERT statement may not update the
                # same staged row twice, so a duplicate inside the batch flushes
                # it first and the next statement merges into the stored row.
                batch: dict[str, dict] = {}
                for row in release_feed.iter_shard_rows(content, shard["path"]):
                    seen_rows += 1
                    staged = stager.add(release_feed.normalize_row(row), shard["path"])
                    if staged is None:
                        continue
                    if staged["dedupe_key"] in batch:
                        _stage_rows(conn, run_id, list(batch.values()))
                        batch.clear()
                    batch[staged["dedupe_key"]] = staged
                    if len(batch) >= STAGE_BATCH:
                        _stage_rows(conn, run_id, list(batch.values()))
                        batch.clear()
                if batch:
                    _stage_rows(conn, run_id, list(batch.values()))

                if shard["rows"] and seen_rows != shard["rows"]:
                    raise release_feed.FeedError(
                        f"shard {shard['path']} has {seen_rows} rows, manifest says {shard['rows']}"
                    )
                # Release the shard's bytes before downloading the next one.
                del content, raw, batch
                _mark_shard(conn, run_id, shard["path"], "loaded")
                logger.info(
                    "ingest: staged %s (%s rows, %s unique so far)",
                    shard["path"], seen_rows, stager.stats["unique"],
                )

            stats = dict(stager.stats)
            problems = gates.check(stats)
            if problems:
                raise IngestError("; ".join(problems))

            _finish_run(conn, run_id, "validated", stats)
            report = {
                "status": "validated",
                "run_id": run_id,
                "manifest_id": mid,
                "duration_seconds": round(time.monotonic() - started, 1),
                **stats,
            }
            if not publish:
                logger.info("ingest: dry run complete; nothing published")
                return report

            published = publish_run(conn, run_id)
            _finish_run(conn, run_id, "published", stats)
            report.update(published=published["rows_published"], status="published")
            prune_old_runs(conn)
            # External dead-man's switch: proves publication happened even when
            # the API itself is the thing that is down.
            _ping_monitor(os.environ.get("INGEST_PING_URL"))
            return report
        except Exception as exc:
            conn.rollback()
            _finish_run(conn, run_id, "failed", stager.stats, error=str(exc))
            raise
    finally:
        if owns_conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (INGEST_ADVISORY_LOCK_ID,))
                conn.commit()
            except Exception:
                pass
            conn.close()


def _ping_monitor(url: str | None, fetch=None) -> bool:
    """Best-effort ping after a successful publish. Never fails a run."""
    if not url:
        return False
    try:
        (fetch or release_feed.http_get)(url)
        return True
    except Exception as exc:
        logger.warning("ingest: monitor ping failed (%s)", type(exc).__name__)
        return False


# ── health ───────────────────────────────────────────────────────────────────

def latest_status(conn) -> dict:
    """Last run state, for /health. Never includes secrets or row content."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT id, manifest_id, status, started_at, finished_at, published_at,
                   rows_raw, rows_valid, rows_unique, error
            FROM listing_feed_runs ORDER BY id DESC LIMIT 1
        """)
        run = cur.fetchone()
    if not run:
        return {"state": "never"}
    return {
        "state": run["status"],
        "run_id": run["id"],
        "manifest_id": (run["manifest_id"] or "")[:12],
        "started_at": run["started_at"],
        "published_at": run["published_at"],
        "rows_raw": run["rows_raw"],
        "rows_unique": run["rows_unique"],
        "last_error": run["error"],
    }


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Stage and optionally publish the release feed.")
    parser.add_argument("--publish", action="store_true", help="write to the database (default: validate only)")
    parser.add_argument("--manifest-url", default=release_feed.MANIFEST_URL)
    parser.add_argument("--cache-dir", default=os.environ.get("SEARCHTERN_FEED_CACHE"))
    parser.add_argument("--min-unique", type=int, default=Gates.min_unique)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    gates = Gates(min_unique=args.min_unique)
    try:
        report = ingest(
            manifest_url=args.manifest_url,
            publish=args.publish,
            gates=gates,
            cache_dir=args.cache_dir,
        )
    except IngestError as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}) if args.json else f"FAILED: {exc}")
        return 1
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(json.dumps({k: v for k, v in report.items() if k != "reasons"}, indent=2, default=str))
        if report.get("reasons"):
            print("rejections:", report["reasons"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
