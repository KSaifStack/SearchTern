"""Tests for the shared catalog repository and worker activation.

These cover the properties the API depends on and that a mocked object store
cannot prove by accident:

- every read goes through one generation,
- a request keeps its generation even if a refresh lands mid-request,
- a bad candidate never replaces a good one,
- a worker with no cache can start, and a worker with a cache does not
  re-download what it already has,
- two workers converge on the same generation without a restart.

No database and no credentials are needed.
"""

import gzip
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

import catalog
import catalog_build
import catalog_fixtures
import catalog_repo
import catalog_store

os.environ.setdefault("API_KEY", "test-only")
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/unused")

ROWS = [
    catalog_fixtures.job(1, company="Acme", role="Software Engineer Intern", location="Austin, TX",
                         date="1", category="Software Engineering", visa_sponsor=True),
    catalog_fixtures.job(2, company="Globex", role="Data Analyst Intern", location="Remote",
                         date="5", category="Business/Analytics"),
    catalog_fixtures.job(3, company="Initech", role="Machine Learning Intern", location="New York, NY",
                         date="30", category="Data/ML/AI"),
]


class RepositoryCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = catalog_store.LocalStore(self.root / "store")
        self.cache = self.root / "cache"
        self.repository = self._repository()

    def _repository(self, store=None, cache=None):
        return catalog_repo.CatalogRepository(
            catalog.ActiveCatalog(store or self.store, cache or self.cache, pointer_ttl=0)
        )

    def publish(self, rows, generation):
        catalog_fixtures.publish(rows, store=self.store, cache_dir=self.cache,
                                 generation=generation)

    def loaded(self, rows=ROWS, generation="gen-1"):
        self.publish(rows, generation)
        repository = self._repository()
        self.assertTrue(repository.load())
        return repository


class ReadTests(RepositoryCase):
    def test_job_lookup_returns_the_full_row(self):
        repository = self.loaded()
        job = repository.job(1)
        self.assertEqual(job["company"], "Acme")
        self.assertEqual(job["description"], "Build things.")
        self.assertIs(job["visa_sponsor"], True)
        self.assertIsNotNone(job["has_overview"])
        self.assertIsNone(repository.job(999))

    def test_fingerprint_lookup_is_indexed_equality(self):
        repository = self.loaded()
        found = repository.lookup("Acme", "Software Engineer Intern", "Austin, TX")
        self.assertEqual(found["id"], 1)
        self.assertIsNone(repository.lookup("Nope", "Nope", "Nope"))

    def test_filters_are_case_insensitive_substrings(self):
        repository = self.loaded()
        self.assertEqual([r["id"] for r in repository.by_location("austin")], [1])
        self.assertEqual([r["id"] for r in repository.by_keywords("DATA")], [2])
        self.assertEqual([r["id"] for r in repository.by_company("initech")], [3])

    def test_empty_search_terms_return_nothing(self):
        repository = self.loaded()
        self.assertEqual(repository.by_location("  "), [])
        self.assertEqual(repository.by_keywords(""), [])
        self.assertEqual(repository.by_company(""), [])

    def test_ordering_is_newest_first_with_a_stable_tiebreak(self):
        repository = self.loaded()
        self.assertEqual([r["id"] for r in repository.recent()], [1, 2, 3])

    def test_count_matches_the_generation(self):
        repository = self.loaded()
        self.assertEqual(repository.count(), 3)

    def test_dataset_and_sitemap_come_from_the_generation(self):
        repository = self.loaded()
        dataset = repository.dataset()
        self.assertEqual(json.loads(dataset["raw"])["count"], 3)
        self.assertTrue(dataset["etag"].startswith('"'))
        # Compare content, not compressed bytes: gzip headers carry a
        # timestamp, so byte equality splits whichever side of a second the
        # build lands on.
        self.assertEqual(gzip.decompress(dataset["gzip"]).decode(), dataset["raw"])
        sitemap = repository.sitemap()
        for job_id in (1, 2, 3):
            self.assertIn(f"https://searchtern.net/jobs/{job_id}".encode(), sitemap)

    def test_candidates_can_be_bounded(self):
        repository = self.loaded()
        with repository.candidate_rows(2) as rows:
            self.assertEqual(len(list(rows)), 2)

    def test_unicode_and_empty_values_survive_the_build(self):
        rows = [
            catalog_fixtures.job(11, company="Naïve Co", role="Développeur Intern",
                                 location="Montréal, QC", category=""),
            catalog_fixtures.job(12, company="", role="", location="", category=""),
        ]
        repository = self.loaded(rows, generation="gen-unicode")
        self.assertEqual(repository.job(11)["company"], "Naïve Co")
        self.assertEqual(repository.job(12)["location"], "")
        self.assertEqual([r["id"] for r in repository.by_company("naïve")], [11])

    def test_search_uses_fts_and_matches_any_indexed_column(self):
        repository = self.loaded()
        with repository.lease() as snapshot:
            self.assertTrue(snapshot.manifest.get("sqlite_fts"))
        self.assertIn(1, [r["id"] for r in repository.search("software")])


class ConsistencyTests(RepositoryCase):
    def test_a_lease_keeps_its_generation_across_a_refresh(self):
        repository = self.loaded()
        with repository.lease() as snapshot:
            self.publish([catalog_fixtures.job(99, company="Newcomer")], "gen-2")
            repository.refresh()
            # The in-flight request still sees its own generation.
            self.assertEqual(snapshot.generation, "gen-1")
            self.assertEqual(snapshot.count(), 3)
            self.assertEqual(snapshot.job(99), None)
        # The next request sees the new one.
        self.assertEqual(repository.count(), 1)

    def test_the_previous_database_survives_until_its_last_reader_lets_go(self):
        repository = self.loaded()
        lease = repository.active.lease()
        snapshot = lease.__enter__()
        path = snapshot.path
        self.publish([catalog_fixtures.job(42)], "gen-2")
        repository.refresh()
        self.assertTrue(path.exists(), "a retiring generation must stay on disk while read")
        self.assertEqual(snapshot.count(), 3)
        lease.__exit__(None, None, None)
        self.assertFalse(path.exists(), "the retired file is removed with its last lease")

    def test_a_concurrent_refresh_never_mixes_generations(self):
        repository = self.loaded()
        results = []
        started = threading.Event()

        def read_twice():
            with repository.lease() as snapshot:
                started.set()
                first = snapshot.count()
                # Force the refresh to interleave.
                threading.Event().wait(0.05)
                second = snapshot.count()
                results.append((snapshot.generation, first, second))

        thread = threading.Thread(target=read_twice)
        thread.start()
        started.wait(5)
        self.publish([catalog_fixtures.job(77)], "gen-2")
        repository.refresh()
        thread.join(5)
        self.assertEqual(results, [("gen-1", 3, 3)])

    def test_two_workers_converge_on_the_same_generation(self):
        first = self.loaded()
        second = self._repository(cache=self.root / "cache-b")
        self.assertTrue(second.load())
        self.publish([catalog_fixtures.job(5), catalog_fixtures.job(6)], "gen-2")

        self.assertEqual(first.poll(), "activated")
        self.assertEqual(second.poll(), "activated")
        self.assertEqual(first.generation(), second.generation())
        self.assertEqual(first.count(), 2)
        # A second poll is cheap and changes nothing.
        self.assertEqual(first.poll(), "unchanged")


class _BrokenStore(catalog_store.LocalStore):
    """A store whose reads fail after a chosen number of calls."""

    def __init__(self, root, fail_reads=False, corrupt=None, break_pointer=False):
        super().__init__(root)
        self.fail_reads = fail_reads
        self.corrupt = corrupt
        self.break_pointer = break_pointer

    def get(self, key):
        if self.fail_reads:
            raise catalog_store.CatalogError("R2 unavailable")
        data = super().get(key)
        if self.corrupt and key.endswith(self.corrupt):
            return data[:-10]
        if self.break_pointer and key == catalog_store.POINTER_KEY:
            return b"{not json"
        return data


class FailureModeTests(RepositoryCase):
    def test_a_worker_with_no_cache_downloads_a_generation(self):
        self.publish(ROWS, "gen-1")
        cold = self._repository(cache=self.root / "cold")
        self.assertTrue(cold.load())
        self.assertEqual(cold.count(), 3)
        self.assertTrue((self.root / "cold" / "catalog-gen-1.sqlite").exists())

    def test_a_warm_cache_is_reused_not_rewritten(self):
        self.publish(ROWS, "gen-1")
        first = self._repository(cache=self.root / "warm")
        self.assertTrue(first.load())
        path = self.root / "warm" / "catalog-gen-1.sqlite"
        stamp = path.stat().st_mtime_ns

        second = self._repository(cache=self.root / "warm")
        self.assertTrue(second.load())
        self.assertEqual(path.stat().st_mtime_ns, stamp, "the cached database was rewritten")

    def test_storage_failure_keeps_serving_the_local_generation(self):
        repository = self.loaded()
        repository.active.store = _BrokenStore(self.root / "store", fail_reads=True)
        self.assertEqual(repository.poll(), "failed")
        self.assertEqual(repository.count(), 3)
        self.assertEqual(repository.active.status, "degraded")

    def test_a_missing_pointer_does_not_clear_a_loaded_generation(self):
        repository = self.loaded()
        (self.root / "store" / catalog_store.POINTER_KEY).unlink()
        self.assertEqual(repository.poll(), "failed")
        self.assertEqual(repository.count(), 3)

    def test_an_invalid_pointer_is_rejected(self):
        repository = self.loaded()
        broken = _BrokenStore(self.root / "store", break_pointer=True)
        repository.active.store = broken
        with self.assertRaises(catalog.CatalogUnavailable):
            repository.refresh()
        self.assertEqual(repository.count(), 3)

    def test_a_missing_artifact_is_rejected(self):
        self.publish(ROWS, "gen-1")
        key = catalog_store.generation_key("gen-1", "catalog.sqlite.gz")
        (self.root / "store" / key).unlink()
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog.activate(self.store, self.cache, "gen-1")

    def test_corrupt_gzip_is_rejected(self):
        self.publish(ROWS, "gen-1")
        key = catalog_store.generation_key("gen-1", "catalog.sqlite.gz")
        (self.root / "store" / key).write_bytes(gzip.compress(b"definitely not sqlite"))
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog.activate(self.store, self.cache, "gen-1")

    def test_a_checksum_mismatch_is_rejected(self):
        self.publish(ROWS, "gen-1")
        repository = self._repository()
        self.assertTrue(repository.load())
        key = catalog_store.generation_key("gen-2", "dataset.json.gz")
        self.publish([catalog_fixtures.job(9)], "gen-2")
        (self.root / "store" / key).write_bytes(b"tampered bytes")
        with self.assertRaises(catalog.CatalogUnavailable):
            repository.refresh()
        self.assertEqual(repository.generation(), "gen-1")

    def test_an_unexpected_schema_version_is_rejected(self):
        self.publish(ROWS, "gen-1")
        manifest = catalog_store.read_manifest(self.store, "gen-1")
        manifest["schema_version"] = catalog_build.SCHEMA_VERSION + 1
        key = catalog_store.generation_key("gen-1", "manifest.json")
        (self.root / "store" / key).write_text(json.dumps(manifest))
        with self.assertRaises(catalog.CatalogUnavailable) as caught:
            catalog.activate(self.store, self.cache, "gen-1")
        self.assertIn("schema version", str(caught.exception))

    def test_a_row_count_mismatch_is_rejected(self):
        self.publish(ROWS, "gen-1")
        manifest = catalog_store.read_manifest(self.store, "gen-1")
        manifest["rows"] = 999
        key = catalog_store.generation_key("gen-1", "manifest.json")
        (self.root / "store" / key).write_text(json.dumps(manifest))
        with self.assertRaises(catalog.CatalogUnavailable) as caught:
            catalog.activate(self.store, self.cache, "gen-1")
        self.assertIn("999", str(caught.exception))

    def test_an_empty_catalog_is_never_a_successful_generation(self):
        with self.assertRaises(ValueError):
            catalog_build.build([])

    def test_a_failed_refresh_recovers_when_a_good_generation_appears(self):
        repository = self.loaded()
        repository.active.store = _BrokenStore(self.root / "store", fail_reads=True)
        self.assertEqual(repository.poll(), "failed")
        repository.active.store = self.store
        self.publish([catalog_fixtures.job(8)], "gen-2")
        self.assertEqual(repository.poll(), "activated")
        self.assertEqual(repository.count(), 1)
        self.assertEqual(repository.active.status, "ready")


if __name__ == "__main__":
    unittest.main()
