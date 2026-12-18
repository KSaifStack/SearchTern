"""Publish the release feed as an immutable catalog generation.

One canonical pipeline, used by the hourly scheduler, ``POST /update`` and the
CLI. Nothing else may publish a catalog.

1. **Lock** — a session-level PostgreSQL advisory lock, held on one connection
   from before the manifest download until after the pointer moves.
2. **Download** — the manifest, then each shard, verified against its size and
   SHA-256 prefix.
3. **Stage locally** — rows are filtered and normalized, then written to a
   temporary SQLite file keyed by the dedupe key. This replaces the old
   ``listing_feed_rows`` staging table: duplicate merging happens on local disk,
   the database sees no catalog rows at all, and memory stays proportional to
   one shard rather than the whole feed.
4. **Gate** — required-field, shard-completeness and shrinkage thresholds. A
   suspicious feed stops here with the previous generation still live.
5. **Build** — SQLite read model, dataset artifact and sitemap, all from the
   same staged rows.
6. **Publish** — artifacts and manifest upload, read-back verification, then a
   candidate activation against the uploaded database, and only then the
   ``catalog/current.json`` pointer.
7. **Refresh** — this worker's reader swaps to the new generation; every other
   worker picks it up from the pointer within ``CATALOG_REFRESH_SECONDS``.

PostgreSQL is written to only for the advisory lock. There are no inserts into
staging tables and no full-catalog upserts into ``internships``. The previous
transitional path (batched 5,000-row upserts, staging truncation) has been
removed; ``publish_run`` no longer exists.

Runs are idempotent: the generation id is the manifest's content hash, so
re-publishing an unchanged feed is a no-op.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import psycopg2

import catalog
import catalog_build
import catalog_store
import categories
import feed_source
import release_feed
from scraper import MAX_AGE_DAYS, UNKNOWN_DAYS, _dedupe_location, ats_of, is_us_only, sort_date

logger = logging.getLogger(__name__)

# One ingest at a time across every replica. Session-level, so it survives the
# commits this process makes and is released by pg_advisory_unlock or by the
# connection going away.
INGEST_ADVISORY_LOCK_ID = 742032

# Rows per staging write. Bounds the batch's memory; the feed is streamed.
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


LINEAGE_EXCLUSIONS = ("non_us", "undated", "expired")


def reconcile_stats(stats: dict) -> dict:
    """Reconcile raw rows with published rows, or fail the run.

    Every row is either rejected for its fields, excluded by a filter, merged
    into an earlier duplicate, or staged as unique. The two identities below
    are exact, so a filter that starts dropping rows without counting them can
    no longer pass silently as a smaller feed.
    """
    excluded = {name: int(stats.get(name) or 0) for name in LINEAGE_EXCLUSIONS}
    valid = int(stats.get("valid") or 0)
    unique = int(stats.get("unique") or 0)
    duplicates = int(stats.get("duplicates_merged") or 0)
    rejected = int(stats.get("rejected") or 0)
    raw = int(stats.get("rows") or 0)

    if raw != valid + rejected:
        raise IngestError(
            f"row lineage: {raw} raw rows != {valid} valid + {rejected} rejected"
        )
    accounted = sum(excluded.values()) + unique + duplicates
    if valid != accounted:
        raise IngestError(
            "row lineage: "
            f"{valid} valid rows != {sum(excluded.values())} excluded + "
            f"{unique} unique + {duplicates} duplicates"
        )

    return {
        "raw_rows": raw,
        "invalid_rows": rejected,
        "non_us_rows": excluded["non_us"],
        "undated_rows": excluded["undated"],
        "expired_rows": excluded["expired"],
        "duplicate_rows": duplicates,
        "publishable_rows": unique,
        "reasons": dict(stats.get("reasons") or {}),
    }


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
    category) happens in SQL on the local staging database, so memory stays
    proportional to the number of listings rather than their text.

    A duplicate is still staged: its upsert is what fills in the fields the
    first copy lacked.
    """

    max_age_days: int = MAX_AGE_DAYS
    us_only: bool = False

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
            "source_shards": [shard],
        }


# ── local staging database ───────────────────────────────────────────────────

_STAGING_SCHEMA = """
CREATE TABLE staged (
    dedupe_key TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    location TEXT NOT NULL,
    date TEXT NOT NULL,
    link TEXT NOT NULL,
    link_rank INTEGER NOT NULL DEFAULT 1,
    type TEXT NOT NULL,
    season TEXT NOT NULL,
    ats TEXT,
    description TEXT,
    category TEXT NOT NULL DEFAULT '',
    category_source TEXT NOT NULL DEFAULT 'none',
    visa_sponsor INTEGER NOT NULL DEFAULT 0
);
"""

# Same merge rules the PostgreSQL staging upsert used: fill what the first copy
# lacked, never overwrite better data, and let a direct link beat a redirect.
_STAGE_SQL = """
INSERT INTO staged (
    dedupe_key, company, role, location, date, link, link_rank, type, season,
    ats, description, category, category_source, visa_sponsor
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (dedupe_key) DO UPDATE SET
    description = COALESCE(staged.description, excluded.description),
    category = CASE
        WHEN trim(staged.category) <> '' THEN staged.category
        ELSE excluded.category END,
    category_source = CASE
        WHEN trim(staged.category) <> '' THEN staged.category_source
        ELSE excluded.category_source END,
    visa_sponsor = CASE
        WHEN excluded.visa_sponsor = 1 OR staged.visa_sponsor = 1 THEN 1
        ELSE 0 END,
    date = CASE
        WHEN staged.date IN ('', '999') THEN excluded.date
        ELSE staged.date END,
    link = CASE
        WHEN excluded.link_rank < staged.link_rank THEN excluded.link
        ELSE staged.link END,
    link_rank = MIN(excluded.link_rank, staged.link_rank)
"""


def open_staging(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.executescript(_STAGING_SCHEMA)
    return connection


def stage_rows(staging: sqlite3.Connection, rows: list[dict]) -> None:
    staging.executemany(
        _STAGE_SQL,
        [
            (
                row["dedupe_key"], row["company"], row["role"], row["location"],
                str(row["date"]), row["link"], row["link_rank"], row["type"],
                row["season"], row["ats"], row["description"], row["category"],
                row["category_source"], 1 if row["visa_sponsor"] else 0,
            )
            for row in rows
        ],
    )
    staging.commit()


def staged_rows(staging: sqlite3.Connection, published_at: str):
    """Stream staged rows in catalog order, with a stable id and overview flag."""
    taken: set[int] = set()
    cursor = staging.execute(
        "SELECT dedupe_key, company, role, location, date, link, type, season, ats, "
        "description, category, visa_sponsor FROM staged ORDER BY dedupe_key"
    )
    for key, company, role, location, date, link, job_type, season, ats, description, category, visa in cursor:
        fingerprint = catalog_build.job_fingerprint(company, role, location)
        row_id = catalog_build.stable_id(fingerprint, taken)
        taken.add(row_id)
        yield {
            "id": row_id,
            "company": company,
            "role": role,
            "location": location,
            "date": date,
            "link": link,
            "type": job_type,
            "season": season,
            "ats": ats,
            "description": description,
            "category": category,
            "visa_sponsor": bool(visa),
            "has_overview": bool((description or "").strip()),
            "last_seen_at": published_at,
        }


def count_staged(staging: sqlite3.Connection) -> int:
    return staging.execute("SELECT count(*) FROM staged").fetchone()[0]


# ── shard transport ──────────────────────────────────────────────────────────

def _cached_shard(shard: dict, fetch, cache_dir: str | None, source=None) -> bytes:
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

    if source is not None:
        raw = source.shard(shard)
    else:
        raw = release_feed.download(release_feed.shard_url(shard["path"]), fetch=fetch)
    release_feed.verify_shard(raw, release_feed.decompress_shard(raw, shard["path"]), shard)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    return raw


# ── publication lock ─────────────────────────────────────────────────────────

def acquire_lock(conn) -> bool:
    """Take the cross-process publication lock on this live session.

    ``pg_try_advisory_lock`` is session-scoped: it is not tied to a transaction,
    so it survives the commits this process makes, works in a read-only database
    (the lock is not a row write), and disappears when the connection does.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (INGEST_ADVISORY_LOCK_ID,))
        locked = cur.fetchone()[0]
    conn.commit()
    return bool(locked)


def release_lock(conn) -> None:
    """Release the lock if this session still holds it. Never raises."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (INGEST_ADVISORY_LOCK_ID,))
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - the connection may already be gone
        logger.warning("ingest: could not release the publication lock (%s)", type(exc).__name__)


class PostgresLock:
    """Session-level advisory lock over one dedicated connection.

    The connection is held open for the whole publication and closed only after
    the pointer has moved, because closing it is what releases the lock.
    """

    def __init__(self, conn, owns: bool = False):
        self.conn = conn
        self.owns = owns

    def acquire(self) -> bool:
        return acquire_lock(self.conn)

    def release(self) -> None:
        release_lock(self.conn)
        if self.owns:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass


# ── bookkeeping ──────────────────────────────────────────────────────────────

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


def generation_id(mid: str) -> str:
    """Generation name = manifest content hash prefix. Stable and immutable."""
    return mid[:16]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record(store, **fields) -> None:
    """Publisher status is diagnostic; a failure to record it never fails a run."""
    if store is None:
        return
    try:
        catalog_store.write_status(store, **fields)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ingest: could not write catalog status (%s)", type(exc).__name__)


def note_contention(store=None) -> None:
    """Record that a scheduled tick found the publication lock held.

    A skipped tick is not a failed publication, but it is not nothing either:
    before this, a schedule that always lost the advisory lock looked the same
    in /health as one that never fired. Best effort, and never raises.
    """
    try:
        store = store or catalog_store.open_store()
        catalog_store.write_status(store, last_contention_at=_now_iso())
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break a tick
        logger.info("ingest: could not record contention (%s)", type(exc).__name__)


# ── activation check for a candidate generation ──────────────────────────────

def _verify_candidate(cache_dir: str):
    """Return a ``before_pointer`` callback that opens and queries the candidate."""
    space = tempfile.TemporaryDirectory(prefix="searchtern-verify-")
    path = space.name

    def check(store, generation, manifest):
        snapshot = catalog.activate(store, path, generation)
        try:
            count = snapshot.count()
            if count != int(manifest.get("rows") or 0):
                raise IngestError(
                    f"candidate has {count} rows, manifest says {manifest.get('rows')}"
                )
            if not snapshot.job(snapshot.all_rows()[0]["id"]):
                raise IngestError("candidate database cannot answer a job lookup")
            snapshot.dataset()
            snapshot.sitemap()
        finally:
            snapshot.close()

    check.cleanup = space.cleanup
    return check


# ── orchestration ────────────────────────────────────────────────────────────

def _feed_source_name(source) -> str:
    """Which provider produced this feed: public unless a source says otherwise."""
    if source is None:
        return "public"
    name = getattr(source, "name", None)
    return str(name) if name else type(source).__name__


def ingest(
    database_url: str | None = None,
    fetch=release_feed.http_get,
    manifest_url: str = release_feed.MANIFEST_URL,
    publish: bool = False,
    gates: Gates | None = None,
    cache_dir: str | None = None,
    max_age_days: int = MAX_AGE_DAYS,
    us_only: bool = False,
    conn=None,
    store=None,
    cache_root: str | None = None,
    lock=None,
    source=None,
) -> dict:
    """Run the feed through download → stage → gate → build → publish.

    ``publish=False`` is the default and stops after validation, so an
    accidental call cannot change a published catalog. Returns a report dict;
    a gate failure raises ``IngestError``.

    ``conn``, ``store`` and ``lock`` are injectable for tests. ``lock`` is any
    object with ``acquire()``/``release()``; the default is a session-level
    PostgreSQL advisory lock over ``database_url`` (or ``DATABASE_URL``). The
    catalog itself is never read from or written to PostgreSQL.

    ``publish=True`` requires ``store`` (or ``CATALOG_STORE`` configuration).

    ``source`` is an optional ``feed_source`` provider. When omitted, the
    existing public-release download path is used unchanged; the publisher and
    CLI pass ``feed_source.open_source()`` so ``SEARCHTERN_FEED_SOURCE`` can
    select the private API without a second code path.
    """
    gates = gates or Gates()
    cache_dir = cache_dir or os.environ.get("SEARCHTERN_FEED_CACHE")
    owns_lock = lock is None and conn is None
    if lock is None:
        if conn is None:
            database_url = database_url or os.environ.get("DATABASE_URL")
            if not database_url:
                raise IngestError("DATABASE_URL is not set (needed for the publication lock)")
            conn = psycopg2.connect(database_url, connect_timeout=30)
        lock = PostgresLock(conn, owns=owns_lock)

    store = store or (catalog_store.open_store() if publish else None)
    timings: dict[str, float] = {}
    started = time.monotonic()
    mid = ""

    try:
        if not lock.acquire():
            raise IngestBusy("another ingestion run holds the lock")

        tick = time.monotonic()
        if source is not None:
            manifest = release_feed.parse_manifest(source.manifest())
        else:
            manifest = release_feed.parse_manifest(release_feed.download(manifest_url, fetch=fetch))
        mid = manifest_id(manifest)
        generation = generation_id(mid)
        timings["manifest"] = round(time.monotonic() - tick, 2)

        pointer = catalog_store.read_pointer(store) if store is not None else None
        if pointer and pointer.get("generation") == generation:
            logger.info("ingest: manifest %s is already the active generation", mid[:12])
            # The content is unchanged, but the upstream feed may have been
            # republished with a newer generated_at. Record that observation so
            # /health does not age out a catalog that still matches the feed.
            _record(
                store,
                last_attempt_at=_now_iso(),
                last_attempt_status="unchanged",
                last_manifest_id=mid,
                last_feed_source=_feed_source_name(source),
                last_feed_generation=(manifest.get("generation_id")
                                      or getattr(source, "generation_id", None)),
                last_feed_generated_at=manifest.get("generated_at"),
            )
            return {
                "status": "unchanged",
                "manifest_id": mid,
                "generation": generation,
                "rows_unique": pointer.get("rows"),
            }

        _record(store, last_attempt_at=_now_iso(), last_attempt_status="running",
                last_manifest_id=mid, last_error=None)

        stager = ListingStager(max_age_days=max_age_days, us_only=us_only)
        try:
            with tempfile.TemporaryDirectory(prefix="searchtern-ingest-") as workspace:
                staging = open_staging(Path(workspace) / "staging.sqlite")
                try:
                    timings.update(_download_and_stage(
                        manifest, stager, staging, fetch, cache_dir, source=source))

                    stats = dict(stager.stats)
                    lineage = reconcile_stats(stats)
                    stats["lineage"] = lineage
                    problems = gates.check(stats)
                    if problems:
                        raise IngestError("; ".join(problems))

                    staged_count = count_staged(staging)
                    if staged_count != stats["unique"]:
                        raise IngestError(
                            f"staged {staged_count} rows but {stats['unique']} unique were counted"
                        )

                    report = {
                        "status": "validated",
                        "manifest_id": mid,
                        "generation": generation,
                        "rows_unique": stats["unique"],
                        "lineage": lineage,
                        **stats,
                    }
                    if not publish:
                        logger.info("ingest: dry run complete; nothing published")
                        return report

                    published_at = _now_iso()
                    tick = time.monotonic()
                    artifacts, meta = catalog_build.build(
                        lambda: staged_rows(staging, published_at),
                        {"manifest_id": mid, "generated_at": manifest.get("generated_at")},
                    )
                    timings["build"] = round(time.monotonic() - tick, 2)
                    # Provenance is recorded on the immutable generation itself,
                    # so the manifest of a published catalog always says which
                    # provider produced it and which upstream generation it was.
                    meta.update({
                        "published_at": published_at,
                        "manifest_id": mid,
                        "manifest_generated_at": manifest.get("generated_at"),
                        "feed_source": _feed_source_name(source),
                        "feed_generation_id": (manifest.get("generation_id")
                                               or getattr(source, "generation_id", None)),
                        "feed_generated_at": manifest.get("generated_at"),
                        "feed_ingested_at": published_at,
                        "gate_stats": stats,
                    })

                    verify = _verify_candidate(
                        cache_root or os.environ.get("CATALOG_CACHE_DIR") or workspace)
                    tick = time.monotonic()
                    try:
                        final = catalog_store.publish(
                            store, generation, artifacts, meta,
                            keep=int(os.environ.get("CATALOG_KEEP_GENERATIONS", "3")),
                            before_pointer=verify,
                        )
                    finally:
                        verify.cleanup()
                    timings["publish"] = round(time.monotonic() - tick, 2)
                    timings["total"] = round(time.monotonic() - started, 2)

                    _record(
                        store,
                        last_attempt_status="published",
                        last_success_at=published_at,
                        last_manifest_id=mid,
                        last_row_count=final.get("rows"),
                        last_generation=generation,
                        # Provenance of the catalog that is actually live. A later
                        # failed attempt updates last_error but never these, so
                        # /health keeps reporting the serving generation.
                        last_feed_source=_feed_source_name(source),
                        last_feed_generation=(manifest.get("generation_id")
                                              or getattr(source, "generation_id", None)),
                        last_feed_generated_at=manifest.get("generated_at"),
                        last_error=None,
                        last_duration_seconds=timings["total"],
                        last_timings=timings,
                        last_lineage=lineage,
                    )

                    report.update({
                        "status": "published",
                        "published": final.get("rows"),
                        "generation": generation,
                        "artifacts": {
                            name: {"bytes": info["bytes"], "sha256": info["sha256"][:12]}
                            for name, info in final["artifacts"].items()
                        },
                        "timings": timings,
                    })
                    _ping_monitor(os.environ.get("INGEST_PING_URL"))
                    return report
                finally:
                    staging.close()
        except Exception as exc:
            _record(store, last_attempt_at=_now_iso(), last_attempt_status="failed",
                    last_manifest_id=mid or None, last_error=str(exc)[:1000])
            raise
    finally:
        lock.release()


def _download_and_stage(manifest, stager, staging, fetch, cache_dir, source=None) -> dict:
    """Download each shard once, stage its rows, and release its bytes."""
    download_total = 0.0
    stage_total = 0.0
    for shard in manifest["shards"]:
        shard_started = time.monotonic()
        raw = _cached_shard(shard, fetch, cache_dir, source=source)
        content = release_feed.decompress_shard(raw, shard["path"])
        release_feed.verify_shard(raw, content, shard)
        download_total += time.monotonic() - shard_started

        stage_started = time.monotonic()
        seen_rows = 0
        batch: list[dict] = []
        for row in release_feed.iter_shard_rows(content, shard["path"]):
            seen_rows += 1
            staged = stager.add(release_feed.normalize_row(row), shard["path"])
            if staged is None:
                continue
            batch.append(staged)
            if len(batch) >= STAGE_BATCH:
                stage_rows(staging, batch)
                batch = []
        if batch:
            stage_rows(staging, batch)
        if shard["rows"] and seen_rows != shard["rows"]:
            raise release_feed.FeedError(
                f"shard {shard['path']} has {seen_rows} rows, manifest says {shard['rows']}"
            )
        del content, raw, batch
        stage_total += time.monotonic() - stage_started
        logger.info(
            "ingest: staged %s (%s rows, %s unique so far)",
            shard["path"], seen_rows, stager.stats["unique"],
        )

    return {"download": round(download_total, 2), "stage": round(stage_total, 2)}


def rollback(store, generation: str) -> dict:
    """Point readers at an older, still-complete generation.

    Rollback is a pointer move, not a database write: the old generation's
    artifacts were never deleted while it was inside the retention window.
    """
    manifest = catalog_store.rollback(store, generation)
    _record(store, last_attempt_status="rolled_back", last_generation=generation,
            last_attempt_at=_now_iso())
    return manifest


# ── monitoring ───────────────────────────────────────────────────────────────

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

def latest_status(store) -> dict:
    """Last publication attempt, for /health. Never includes secrets or content."""
    status = catalog_store.read_status(store) or {}
    if not status:
        return {"state": "never"}
    return {
        "state": status.get("last_attempt_status") or "never",
        "manifest_id": (status.get("last_manifest_id") or "")[:12],
        "last_attempt_at": status.get("last_attempt_at"),
        "published_at": status.get("last_success_at"),
        "rows_unique": status.get("last_row_count"),
        "last_error": status.get("last_error"),
    }


# ── legacy schema helper ─────────────────────────────────────────────────────

def ensure_schema(conn) -> None:
    """Create the tables the legacy scraper still owns.

    The full-feed staging tables are no longer created here: the catalog
    publisher stages on local disk, and ``listing_feed_rows`` has no remaining
    writer. ``migrations/0003_feed_table_security.sql`` still hardens them in a
    database that already has them.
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
    conn.commit()


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Stage and optionally publish the release feed.")
    parser.add_argument("--publish", action="store_true",
                        help="build and publish a catalog generation (default: validate only)")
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
            source=feed_source.open_source(),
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
