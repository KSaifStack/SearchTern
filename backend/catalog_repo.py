"""The single catalog access layer for the whole backend.

Every catalog-dependent feature — /dataset, /recent, /jobs/<id>, /jobs/lookup,
/keywords, /location, /company, /count, /sitemap.xml, For You, Agent search and
/health — reads through one ``CatalogRepository`` over the active SQLite
generation. There is no second source of truth and no fallback to the
PostgreSQL ``internships`` table.

Reads take a lease on the active generation for their whole duration, so a
request that starts during a refresh finishes on the generation it started on.

PostgreSQL still holds user data (agent keys, proposals, For You profiles,
tracker writes via Supabase) and the publisher's advisory lock. It no longer
holds the catalog.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import catalog
import catalog_build
import catalog_store

logger = logging.getLogger(__name__)

# How old the published data may get before /health calls the pipeline stale.
MAX_DATA_AGE_HOURS = float(os.environ.get("SCRAPER_MAX_AGE_HOURS", "6"))
STAGING_STALE_HOURS = 3

_repo: "CatalogRepository | None" = None
_repo_lock = threading.Lock()


def job_fingerprint(company, role, location) -> str:
    """Content key shared with the frontend tracker and the agent proposals."""
    return catalog_build.job_fingerprint(company, role, location)


class CatalogUnavailable(catalog.CatalogUnavailable):
    """Re-exported so callers do not need to import two modules."""


class CatalogRepository:
    """Catalog reads over the active generation."""

    def __init__(self, active: catalog.ActiveCatalog):
        self.active = active

    # ── lifecycle ────────────────────────────────────────────────────────────

    @property
    def store(self):
        return self.active.store

    def load(self) -> bool:
        """Activate the pointer's generation. False if nothing is available."""
        try:
            self.active.refresh()
            return True
        except Exception as exc:  # noqa: BLE001 - startup must not crash the API
            logger.error("catalog: activation failed: %s", exc)
            return False

    def refresh(self):
        """Activate the newest generation after a publication."""
        return self.active.refresh(force=True)

    def poll(self) -> str:
        return self.active.poll()

    def ready(self) -> bool:
        return self.active.current() is not None

    def generation(self) -> str | None:
        snapshot = self.active.current()
        return snapshot.generation if snapshot else None

    def status(self) -> dict:
        """Local activation state: ready / degraded / unavailable / missing."""
        snapshot = self.active.current()
        return {
            "state": self.active.status,
            "generation": snapshot.generation if snapshot else None,
            "rows": snapshot.rows if snapshot else None,
            "published_at": snapshot.published_at if snapshot else None,
            "last_refresh_at": self.active.last_refresh_at,
            "last_error": self.active.last_error,
        }

    # ── reads ────────────────────────────────────────────────────────────────

    @contextmanager
    def lease(self):
        with self.active.lease() as snapshot:
            yield snapshot

    def recent(self) -> list[dict]:
        """Every listing, newest first — the shape /recent and /count use."""
        with self.active.lease() as snapshot:
            return snapshot.all_rows()

    def job(self, job_id: int) -> dict | None:
        with self.active.lease() as snapshot:
            return snapshot.job(job_id)

    def lookup(self, company: str = "", role: str = "", location: str = "") -> dict | None:
        """Resolve a content fingerprint to its current id."""
        wanted = job_fingerprint(company, role, location)
        with self.active.lease() as snapshot:
            return snapshot.job_by_fingerprint(wanted)

    def by_location(self, term: str, limit: int | None = None) -> list[dict]:
        with self.active.lease() as snapshot:
            return snapshot.by_location(term, limit)

    def by_keywords(self, term: str, limit: int | None = None) -> list[dict]:
        with self.active.lease() as snapshot:
            return snapshot.by_role(term, limit)

    def by_company(self, term: str, limit: int | None = None) -> list[dict]:
        with self.active.lease() as snapshot:
            return snapshot.by_company(term, limit)

    def search(self, term: str, limit: int = 100) -> list[dict]:
        with self.active.lease() as snapshot:
            return snapshot.search(term, limit)

    def count(self) -> int:
        with self.active.lease() as snapshot:
            return snapshot.count()

    def dataset(self) -> dict:
        with self.active.lease() as snapshot:
            return snapshot.dataset()

    def recent_artifact(self) -> dict:
        with self.active.lease() as snapshot:
            return snapshot.recent()

    def sitemap(self) -> bytes:
        with self.active.lease() as snapshot:
            return snapshot.sitemap()

    @contextmanager
    def candidate_rows(self, limit: int | None = None):
        """Streamed listings for For You ranking, under one lease.

        The generator is consumed inside the lease, so a refresh that lands
        mid-ranking cannot swap the database out from under it.
        """
        with self.active.lease() as snapshot:
            if limit is None:
                yield snapshot.iter_rows()
                return
            yield (row for index, row in enumerate(snapshot.iter_rows()) if index < limit)

    # ── health ───────────────────────────────────────────────────────────────

    def health(self, max_age_hours: float | None = None) -> dict:
        """Freshness of the catalog, not just liveness of the API.

        ``status`` is healthy, running, degraded, stale, failed, or never. The
        data comes from the published pointer and the publisher's status object,
        so a broken publication is visible without querying PostgreSQL.
        """
        max_age_hours = MAX_DATA_AGE_HOURS if max_age_hours is None else max_age_hours
        now_utc = datetime.now(timezone.utc)
        local = self.status()
        snapshot = {
            "status": "never",
            "last_attempt": None,
            "last_success": None,
            "last_publication": None,
            "last_manifest_id": None,
            "last_run_status": None,
            "last_row_count": None,
            "last_error": None,
            "data_age_hours": None,
            "max_age_hours": max_age_hours,
            "catalog_generation": local["generation"],
            "catalog_state": local["state"],
            "catalog_rows": local["rows"],
            "catalog_loaded": local["generation"] is not None,
        }

        try:
            pointer = self.active.pointer(force=True)
            status = catalog_store.read_status(self.store) or {}
        except Exception as exc:  # noqa: BLE001 - health must always answer
            snapshot["status"] = "failed"
            snapshot["last_error"] = "catalog storage unavailable"
            logger.warning("health: catalog status unavailable: %s", exc)
            return snapshot

        last_publish = pointer.get("published_at") if pointer else None
        last_publish_dt = _parse(last_publish)
        age = (now_utc - last_publish_dt).total_seconds() / 3600 if last_publish_dt else None

        attempt_status = status.get("last_attempt_status")
        started = _parse(status.get("last_attempt_at"))
        running = (
            attempt_status == "running"
            and started is not None
            and (now_utc - started).total_seconds() < STAGING_STALE_HOURS * 3600
        )
        broken = attempt_status in ("failed", "abandoned")
        recent = age is not None and age <= max_age_hours

        snapshot.update({
            "last_attempt": status.get("last_attempt_at"),
            "last_run_status": attempt_status,
            "last_manifest_id": (status.get("last_manifest_id") or "")[:12] or None,
            "last_row_count": status.get("last_row_count") or (pointer or {}).get("rows"),
            "last_error": _safe_error(status.get("last_error")),
            "last_publication": last_publish,
            "last_success": last_publish,
            "data_age_hours": round(age, 1) if age is not None else None,
        })

        if pointer is None and not status:
            snapshot["status"] = "never"
        elif running:
            snapshot["status"] = "running"
        elif broken and not recent:
            snapshot["status"] = "failed"
        elif broken and recent:
            snapshot["status"] = "degraded"
        elif recent:
            snapshot["status"] = "healthy"
        elif last_publish_dt is not None:
            snapshot["status"] = "stale"
        else:
            snapshot["status"] = "failed"

        # A worker that cannot load the newest generation keeps serving the one
        # it has, but must say so: freshness of the data and freshness of this
        # worker's view are different facts.
        if pointer is not None and not local["generation"]:
            snapshot["status"] = "degraded"
            snapshot["last_error"] = snapshot["last_error"] or "this worker has no catalog loaded"
        elif local["state"] == "degraded" and snapshot["status"] == "healthy":
            snapshot["status"] = "degraded"
        return snapshot


def _parse(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _safe_error(text):
    """Errors reach a public endpoint, so no DSNs or newlines."""
    import re

    if not text:
        return None
    cleaned = " ".join(str(text).split())
    cleaned = re.sub(r"postgres(?:ql)?://\S+", "<redacted-dsn>", cleaned)
    return cleaned[:300]


def unavailable_health(max_age_hours: float | None = None) -> dict:
    """Shape-compatible answer when the catalog storage itself cannot be read."""
    return {
        "status": "failed",
        "last_attempt": None,
        "last_success": None,
        "last_publication": None,
        "last_manifest_id": None,
        "last_run_status": None,
        "last_row_count": None,
        "last_error": "catalog unavailable",
        "data_age_hours": None,
        "max_age_hours": MAX_DATA_AGE_HOURS if max_age_hours is None else max_age_hours,
        "catalog_generation": None,
        "catalog_state": "unavailable",
        "catalog_rows": None,
        "catalog_loaded": False,
    }


# ── process-wide instance ────────────────────────────────────────────────────

def build(cache_dir: str | Path | None = None, store=None) -> CatalogRepository:
    """Create a repository from configuration without touching the network."""
    store = store if store is not None else catalog_store.open_store()
    cache = cache_dir or os.environ.get("CATALOG_CACHE_DIR") or str(Path(__file__).parent / ".catalog-cache")
    return CatalogRepository(catalog.ActiveCatalog(store, cache))


def configure(repository: CatalogRepository | None = None, cache_dir=None, store=None) -> CatalogRepository:
    """Install the process-wide repository (tests use this with a LocalStore)."""
    global _repo
    with _repo_lock:
        if repository is None:
            repository = build(cache_dir=cache_dir, store=store)
        _repo = repository
        return _repo


def repo() -> CatalogRepository:
    global _repo
    if _repo is None:
        with _repo_lock:
            if _repo is None:
                _repo = build()
    return _repo


def reset() -> None:
    """Test helper: forget the process-wide repository."""
    global _repo
    with _repo_lock:
        _repo = None
