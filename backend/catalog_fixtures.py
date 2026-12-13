"""Test support: publish a small catalog generation and point the API at it.

Only the test suite imports this. Keeping it out of ``catalog_*`` means the
production modules never carry a fixture path, and every test that needs a
catalog exercises the same build → publish → activate path the real publisher
uses.
"""

from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path

import catalog
import catalog_build
import catalog_repo
import catalog_store


def job(row_id, company="Acme", role="Software Engineer Intern", location="Austin, TX",
        date="3", link=None, **extra):
    item = {
        "id": row_id,
        "company": company,
        "role": role,
        "location": location,
        "date": date,
        "link": link or f"https://boards.greenhouse.io/acme/{row_id}",
        "type": "internship",
        "season": "searchtern",
        "ats": "greenhouse",
        "category": "Software Engineering",
        "visa_sponsor": False,
        "has_overview": True,
        "last_seen_at": "2026-12-13T01:00:00+00:00",
        "description": "Build things.",
    }
    item.update(extra)
    return item


def publish(rows, store=None, root=None, cache_dir=None, generation="gen-test-0001",
            meta=None) -> tuple[catalog_store.LocalStore, Path]:
    """Publish ``rows`` as one generation. Returns (store, cache dir)."""
    root = root or tempfile.mkdtemp(prefix="catalog-store-")
    store = store or catalog_store.LocalStore(root)
    cache = Path(cache_dir or tempfile.mkdtemp(prefix="catalog-cache-"))
    artifacts, built_meta = catalog_build.build(rows, {"manifest_id": "fixture-manifest"})
    # Publication time defaults to now so /health sees a fresh generation; a
    # test that wants to look stale passes ``meta={"published_at": ...}``.
    built_meta.update({"published_at": datetime.now(timezone.utc).isoformat(), **(meta or {})})
    catalog_store.publish(store, generation, artifacts, built_meta, keep=3)
    return store, cache


def install(rows, generation="gen-test-0001") -> catalog_repo.CatalogRepository:
    """Publish ``rows`` and make them the process-wide repository."""
    store, cache = publish(rows, generation=generation)
    repository = catalog_repo.configure(
        catalog_repo.CatalogRepository(catalog.ActiveCatalog(store, cache))
    )
    assert repository.load(), "fixture generation should activate"
    return repository
