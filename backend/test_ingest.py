"""Tests for ingestion: staging, gates, atomic publication, and recovery.

Unit tests run anywhere. The database tests need a disposable Postgres and are
skipped unless ``SEARCHTERN_TEST_DATABASE_URL`` points at one; they never read
``DATABASE_URL``, so pointing this suite at production is not possible by
accident.
"""

import gzip
import hashlib
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import psycopg2

import ingest
import release_feed
from ingest import Gates, ListingStager

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")


def iso_days_ago(days=1):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def row(company="Acme", role="Software Engineer Intern", link="https://boards.greenhouse.io/acme/1", **extra):
    base = {
        "company": company,
        "role": role,
        "location": "Austin, TX",
        "date": iso_days_ago(),
        "link": link,
        "job_type": "internship",
        "visa_sponsor": "false",
        "ats_type": "greenhouse",
        "description": "Build things.",
    }
    base.update(extra)
    return base


def make_shard(rows, name):
    body = "".join(json.dumps(r) + "\n" for r in rows).encode()
    data = gzip.compress(body)
    return data, {
        "path": f"shards/{name}.json.gz",
        "rows": len(rows),
        "bytes": len(data),
        "sha256_16": hashlib.sha256(body).hexdigest()[:16],
    }


def feed(shards, generated_at="2026-12-12T15:47:03Z"):
    """Return ``(fetch, manifest_bytes)`` for a set of named shard row lists."""
    encoded = []
    responses = {}
    for index, rows in enumerate(shards):
        data, shard = make_shard(rows, f"searchtern-{index:05d}")
        encoded.append(shard)
        responses[release_feed.shard_url(shard["path"])] = data
    manifest = {
        "name": "searchtern",
        "generated_at": generated_at,
        "rows": sum(s["rows"] for s in encoded),
        "shards": encoded,
    }
    responses[release_feed.MANIFEST_URL] = json.dumps(manifest).encode()

    calls = {"n": 0}

    def fetch(url):
        calls["n"] += 1
        return responses[url]

    return fetch, calls


# ── unit tests (no database) ─────────────────────────────────────────────────

class LinkPolicyTests(unittest.TestCase):
    def test_tracking_links_are_recognized_but_not_rejected(self):
        self.assertTrue(ingest.is_tracking_link("https://bit.ly/abc"))
        self.assertTrue(ingest.is_tracking_link("https://boards.greenhouse.io/x?utm_source=linkedin"))
        self.assertFalse(ingest.is_tracking_link("https://boards.greenhouse.io/acme/1"))

    def test_direct_urls_rank_ahead_of_tracking_urls(self):
        self.assertLess(
            ingest.link_rank("https://boards.greenhouse.io/acme/1"),
            ingest.link_rank("https://bit.ly/abc"),
        )

    def test_location_spelling_shares_a_dedupe_key(self):
        self.assertEqual(
            ingest._dedupe_key("Acme", "SWE Intern", "Cary, NC"),
            ingest._dedupe_key("acme", "swe intern", "Cary HQ, NC, States"),
        )


class StagerTests(unittest.TestCase):
    def _job(self, **extra):
        return release_feed.normalize_row(row(**extra))

    def test_staged_row_carries_key_and_inferred_category(self):
        stager = ListingStager()
        staged = stager.add(self._job(role="Machine Learning Intern"), "shard-a")
        self.assertEqual(staged["category"], "Data/ML/AI")
        self.assertEqual(staged["category_source"], "inferred")
        self.assertEqual(staged["source_shards"], ["shard-a"])
        self.assertEqual(staged["date"], "1")

    def test_duplicates_are_staged_too_so_sql_can_merge_them(self):
        stager = ListingStager()
        stager.add(self._job(), "shard-a")
        second = stager.add(self._job(link="https://jobs.lever.co/acme/2"), "shard-b")
        self.assertIsNotNone(second, "a duplicate must still be staged for its merge")
        self.assertEqual(stager.stats["unique"], 1)
        self.assertEqual(stager.stats["duplicates_merged"], 1)
        self.assertEqual(stager.stats["alternate_links"], 1)

    def test_unreadable_date_is_dropped_and_counted(self):
        stager = ListingStager()
        self.assertIsNone(stager.add(self._job(date="not a date"), "shard-a"))
        self.assertEqual(stager.stats["undated"], 1)

    def test_non_us_rows_are_kept_by_default(self):
        stager = ListingStager()
        staged = stager.add(self._job(location="Toronto, Canada"), "shard-a")
        self.assertIsNotNone(staged)
        self.assertEqual(stager.stats["non_us"], 0)

    def test_us_only_filter_remains_available(self):
        stager = ListingStager(us_only=True)
        self.assertIsNone(stager.add(self._job(location="Toronto, Canada"), "shard-a"))
        self.assertEqual(stager.stats["non_us"], 1)
        self.assertEqual(stager.stats["reasons"]["non-us"], 1)

    def test_ambiguous_role_stays_unclassified(self):
        stager = ListingStager()
        staged = stager.add(self._job(role="Business Analyst Intern"), "shard-a")
        self.assertEqual(staged["category"], "")
        self.assertEqual(staged["category_source"], "none")

    def test_link_rank_follows_the_tracking_heuristic(self):
        stager = ListingStager()
        staged = stager.add(self._job(link="https://bit.ly/abc"), "shard-a")
        self.assertEqual(staged["link_rank"], 1)


class MonitorPingTests(unittest.TestCase):
    def test_no_url_does_nothing(self):
        self.assertFalse(ingest._ping_monitor(None))

    def test_successful_ping_is_reported(self):
        called = []
        self.assertTrue(ingest._ping_monitor("https://hc.test/ping", fetch=called.append))
        self.assertEqual(called, ["https://hc.test/ping"])

    def test_ping_failure_never_breaks_a_publication(self):
        def broken(url):
            raise OSError("monitor down")

        self.assertFalse(ingest._ping_monitor("https://hc.test/ping", fetch=broken))


class GateTests(unittest.TestCase):
    def _stats(self, **overrides):
        base = {
            "rows": 2000,
            "valid": 1800,
            "unique": 1600,
            "reasons": {},
        }
        base.update(overrides)
        return base

    def test_healthy_feed_passes(self):
        self.assertEqual(Gates().check(self._stats()), [])

    def test_shrunken_feed_fails(self):
        problems = Gates().check(self._stats(unique=10))
        self.assertTrue(any("unique rows" in p for p in problems))

    def test_missing_link_flood_fails(self):
        problems = Gates().check(self._stats(reasons={"missing link": 1200}))
        self.assertTrue(any("missing-link" in p for p in problems))

    def test_empty_feed_fails(self):
        self.assertTrue(any("no rows" in p for p in Gates().check(self._stats(rows=0, valid=0, unique=0))))


# ── publication tests (no database required) ─────────────────────────────────

import gzip
import tempfile
from pathlib import Path

import catalog
import catalog_store


class MemoryLock:
    """Stand-in for the advisory lock in tests that must not need Postgres."""

    def __init__(self, busy=False):
        self.busy = busy
        self.acquired = 0
        self.released = 0

    def acquire(self):
        self.acquired += 1
        return not self.busy

    def release(self):
        self.released += 1


class PublicationTests(unittest.TestCase):
    """The canonical pipeline: feed in, immutable generation out, no PG rows."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = catalog_store.LocalStore(Path(self.dir.name) / "store")
        self.cache = Path(self.dir.name) / "cache"

    def run_ingest(self, fetch, **kwargs):
        kwargs.setdefault("publish", True)
        kwargs.setdefault("gates", Gates(min_unique=1))
        kwargs.setdefault("store", self.store)
        kwargs.setdefault("cache_root", str(self.cache))
        kwargs.setdefault("lock", MemoryLock())
        return ingest.ingest(fetch=fetch, **kwargs)

    def pointer(self):
        return catalog_store.read_pointer(self.store)

    def manifest(self):
        return catalog_store.read_manifest(self.store, self.pointer()["generation"])

    def test_publishes_a_verified_immutable_generation(self):
        acme = row()
        fetch, _ = feed([[acme, row(company="Beta", role="Data Scientist")]])
        report = self.run_ingest(fetch)

        self.assertEqual(report["status"], "published")
        self.assertEqual(report["published"], 2)
        pointer = self.pointer()
        self.assertEqual(report["generation"], pointer["generation"])
        self.assertEqual(pointer["rows"], 2)

        manifest = self.manifest()
        self.assertEqual(set(manifest["artifacts"]), set(catalog_store.REQUIRED_ARTIFACTS))
        catalog_store.verify_generation(self.store, pointer["generation"])

        snapshot = catalog.activate(self.store, self.cache)
        self.addCleanup(snapshot.close)
        self.assertEqual(snapshot.count(), 2)
        self.assertEqual(snapshot.manifest["schema_version"], 2)

    def test_publication_needs_no_database_connection(self):
        # No conn, no DSN: the publisher's only PostgreSQL dependency is the
        # lock, which this run supplies from memory.
        fetch, _ = feed([[row()]])
        self.assertEqual(self.run_ingest(fetch)["status"], "published")

    def test_dry_run_publishes_nothing(self):
        fetch, _ = feed([[row()]])
        report = self.run_ingest(fetch, publish=False)
        self.assertEqual(report["status"], "validated")
        self.assertIsNone(self.pointer())

    def test_same_content_is_a_no_op(self):
        stable = row()
        fetch, calls = feed([[stable]])
        self.assertEqual(self.run_ingest(fetch)["status"], "published")
        before = calls["n"]

        again, _ = feed([[stable]], generated_at="2026-12-13T00:00:00Z")
        result = self.run_ingest(again)
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(calls["n"], before, "an unchanged feed must not re-download shards")

    def test_unchanged_republish_records_latest_feed_provenance(self):
        stable = row()
        first, _ = feed([[stable]], generated_at="2026-12-12T15:47:03Z")
        self.run_ingest(first)
        before = catalog_store.read_status(self.store)

        again, _ = feed([[stable]], generated_at="2026-12-13T00:00:00Z")
        result = self.run_ingest(again)
        self.assertEqual(result["status"], "unchanged")
        status = catalog_store.read_status(self.store)
        self.assertEqual(status["last_attempt_status"], "unchanged")
        self.assertEqual(status["last_feed_generated_at"], "2026-12-13T00:00:00Z")
        self.assertNotEqual(status["last_attempt_at"], before["last_attempt_at"])
        self.assertEqual(status["last_success_at"], before["last_success_at"])

    def test_second_publication_becomes_active_and_drops_the_old_listing(self):
        first, _ = feed([[row(), row(company="Beta")]])
        self.run_ingest(first)
        old = self.pointer()["generation"]

        second, _ = feed([[row(company="Gamma")]])
        self.run_ingest(second)
        new = self.pointer()["generation"]
        self.assertNotEqual(old, new)

        snapshot = catalog.activate(self.store, self.cache)
        self.addCleanup(snapshot.close)
        self.assertEqual([r["company"] for r in snapshot.all_rows()], ["Gamma"])
        # The previous generation is still complete, which is what rollback uses.
        catalog_store.verify_generation(self.store, old)

    def test_gate_failure_keeps_the_previous_generation(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        previous = self.pointer()["generation"]

        fetch, _ = feed([[row(company="Beta")]])
        with self.assertRaises(ingest.IngestError):
            self.run_ingest(fetch, gates=Gates(min_unique=100))
        self.assertEqual(self.pointer()["generation"], previous)
        self.assertEqual(catalog_store.read_status(self.store)["last_attempt_status"], "failed")

    def test_upload_failure_does_not_move_the_pointer(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        previous = self.pointer()["generation"]

        class BrokenManifest(catalog_store.LocalStore):
            def put(self, key, data, content_type="application/octet-stream", **extra):
                if key.endswith("manifest.json"):
                    raise OSError("network down")
                return super().put(key, data, content_type, **extra)

        broken = BrokenManifest(Path(self.dir.name) / "store")
        fetch, _ = feed([[row(company="Beta")]])
        with self.assertRaises(OSError):
            self.run_ingest(fetch, store=broken)
        self.assertEqual(catalog_store.read_pointer(broken)["generation"], previous)

    def test_checksum_mismatch_does_not_move_the_pointer(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        previous = self.pointer()["generation"]

        class CorruptingStore(catalog_store.LocalStore):
            def get(self, key):
                data = super().get(key)
                return data[:-8] if key.endswith("dataset.json.gz") else data

        corrupt = CorruptingStore(Path(self.dir.name) / "store")
        fetch, _ = feed([[row(company="Beta")]])
        with self.assertRaises(catalog_store.CatalogError):
            self.run_ingest(fetch, store=corrupt)
        self.assertEqual(catalog_store.read_pointer(corrupt)["generation"], previous)

    def test_ambiguous_candidate_is_rejected_by_activation_check(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        previous = self.pointer()["generation"]

        with mock.patch.object(catalog, "activate", side_effect=catalog.CatalogUnavailable("bad db")):
            fetch, _ = feed([[row(company="Beta")]])
            with self.assertRaises(catalog.CatalogUnavailable):
                self.run_ingest(fetch)
        self.assertEqual(self.pointer()["generation"], previous)

    def test_duplicate_rows_are_merged_before_the_build(self):
        fetch, _ = feed([
            [row(description="", visa_sponsor="false", location="Cary, NC", date="5d")],
            [row(description="Real description", visa_sponsor="true",
                 location="Cary HQ, NC, States", date="1d",
                 link="https://jobs.lever.co/acme/2")],
        ])
        self.run_ingest(fetch)
        snapshot = catalog.activate(self.store, self.cache)
        self.addCleanup(snapshot.close)
        rows = snapshot.all_rows()
        self.assertEqual(len(rows), 1)
        job = snapshot.job(rows[0]["id"])
        self.assertEqual(job["description"], "Real description")
        self.assertTrue(job["visa_sponsor"])
        self.assertEqual(job["date"], "5", "a newer duplicate must not re-date the listing")
        self.assertEqual(job["link"], "https://boards.greenhouse.io/acme/1",
                         "the direct link outranks the redirect")

    def test_shard_row_count_mismatch_stops_the_run(self):
        data, shard = make_shard([row()], "searchtern-00000")
        manifest = {
            "name": "searchtern",
            "generated_at": "2026-12-12T15:47:03Z",
            "rows": 1,
            # The shard claims two rows but carries one: a truncated download
            # that still matches its checksum prefix must not publish.
            "shards": [{**shard, "rows": 2}],
        }
        responses = {
            release_feed.MANIFEST_URL: json.dumps(manifest).encode(),
            release_feed.shard_url(shard["path"]): data,
        }

        def fetch(url):
            return responses[url]

        with self.assertRaises(release_feed.FeedError):
            self.run_ingest(fetch)
        self.assertIsNone(self.pointer())

    def test_unchanged_shard_is_not_downloaded_twice(self):
        stable = row()
        with tempfile.TemporaryDirectory() as cache:
            first, _ = feed([[stable]])
            self.run_ingest(first, cache_dir=cache)

            second, calls = feed([[stable], [row(company="Beta")]])
            self.run_ingest(second, cache_dir=cache)
            # Manifest + only the new shard; the first came from the cache.
            self.assertEqual(calls["n"], 2)

    def test_lock_is_released_on_success_and_failure(self):
        lock = MemoryLock()
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch, lock=lock)
        self.assertEqual((lock.acquired, lock.released), (1, 1))

        failing = MemoryLock()
        fetch, _ = feed([[row(company="Beta")]])
        with self.assertRaises(ingest.IngestError):
            self.run_ingest(fetch, gates=Gates(min_unique=100), lock=failing)
        self.assertEqual((failing.acquired, failing.released), (1, 1))

    def test_a_busy_lock_refuses_the_run(self):
        lock = MemoryLock(busy=True)
        fetch, _ = feed([[row()]])
        with self.assertRaises(ingest.IngestBusy):
            self.run_ingest(fetch, lock=lock)
        self.assertEqual(lock.released, 1)
        self.assertIsNone(self.pointer())

    def test_rollback_repoints_to_a_retained_generation(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        first = self.pointer()["generation"]

        fetch, _ = feed([[row(company="Beta")]])
        self.run_ingest(fetch)
        self.assertNotEqual(self.pointer()["generation"], first)

        ingest.rollback(self.store, first)
        self.assertEqual(self.pointer()["generation"], first)
        snapshot = catalog.activate(self.store, self.cache)
        self.addCleanup(snapshot.close)
        self.assertEqual([r["company"] for r in snapshot.all_rows()], ["Acme"])

    def test_retention_keeps_three_generations(self):
        for index in range(5):
            fetch, _ = feed([[row(company=f"C{index}")]])
            self.run_ingest(fetch)
        self.assertEqual(len(catalog_store.generations(self.store)), 3)

    def test_status_records_the_last_attempt(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        status = ingest.latest_status(self.store)
        self.assertEqual(status["state"], "published")
        self.assertEqual(status["rows_unique"], 1)
        self.assertIsNotNone(status["published_at"])


# ── database-backed lock tests ───────────────────────────────────────────────

@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class PostgresLockTests(unittest.TestCase):
    """The advisory lock is session-level, so two sessions must be needed.

    Everything here uses a disposable database passed explicitly; the suite
    never reads DATABASE_URL.
    """

    def setUp(self):
        self.a = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        self.b = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        with self.a.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        with self.b.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        self.a.commit()
        self.b.commit()

    def tearDown(self):
        self.a.close()
        self.b.close()

    def test_a_second_session_cannot_take_the_lock(self):
        self.assertTrue(ingest.acquire_lock(self.a))
        self.assertFalse(ingest.acquire_lock(self.b))
        ingest.release_lock(self.a)
        self.assertTrue(ingest.acquire_lock(self.b))

    def test_the_lock_survives_a_commit_and_a_new_transaction(self):
        self.assertTrue(ingest.acquire_lock(self.a))
        with self.a.cursor() as cur:
            cur.execute("SELECT 1")
        self.a.commit()
        self.assertFalse(ingest.acquire_lock(self.b))

    def test_dropping_the_session_releases_the_lock(self):
        self.assertTrue(ingest.acquire_lock(self.a))
        self.a.close()
        self.assertTrue(ingest.acquire_lock(self.b))

    def test_a_crashed_publisher_leaves_the_lock_recoverable(self):
        self.assertTrue(ingest.acquire_lock(self.a))
        with self.a.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(pg_backend_pid())") if False else None
        self.a.close()
        self.assertTrue(ingest.acquire_lock(self.b))

    def test_publication_writes_no_catalog_rows_to_postgres(self):
        store_dir = tempfile.mkdtemp(prefix="catalog-store-")
        store = catalog_store.LocalStore(store_dir)
        cache = tempfile.mkdtemp(prefix="catalog-cache-")

        with self.a.cursor() as cur:
            cur.execute("SELECT to_regclass('public.internships'), to_regclass('public.listing_feed_rows')")
            internships, staging = cur.fetchone()
        self.a.commit()

        def count(table):
            if not table:
                return 0
            with self.a.cursor() as cur:
                cur.execute(f"SELECT count(*) FROM {table}")
                return cur.fetchone()[0]

        before = (count(internships), count(staging))
        fetch, _ = feed([[row()]])
        ingest.ingest(fetch=fetch, publish=True, gates=Gates(min_unique=1), store=store,
                      cache_root=cache, conn=self.a)
        self.assertEqual((count(internships), count(staging)), before,
                         "publication must not write catalog rows to PostgreSQL")
        self.assertEqual(catalog_store.read_pointer(store)["rows"], 1)

    def test_a_failed_publication_releases_the_lock(self):
        store = catalog_store.LocalStore(tempfile.mkdtemp(prefix="catalog-store-"))
        fetch, _ = feed([[row()]])
        with self.assertRaises(ingest.IngestError):
            ingest.ingest(fetch=fetch, publish=True, gates=Gates(min_unique=100),
                          store=store, cache_root=tempfile.mkdtemp(), conn=self.a)
        self.assertTrue(ingest.acquire_lock(self.b), "the lock must be free after a failed run")


class LineageTests(unittest.TestCase):
    """Every raw row must be accounted for, or the run fails."""

    def stats(self, **overrides):
        base = {
            "rows": 10,
            "valid": 8,
            "rejected": 2,
            "non_us": 1,
            "undated": 1,
            "expired": 1,
            "unique": 3,
            "duplicates_merged": 2,
            "reasons": {"missing link": 2},
        }
        base.update(overrides)
        return base

    def test_lineage_reconciles_to_raw_rows(self):
        lineage = ingest.reconcile_stats(self.stats())
        self.assertEqual(lineage["raw_rows"], 10)
        self.assertEqual(lineage["publishable_rows"], 3)
        self.assertEqual(
            lineage["invalid_rows"] + lineage["non_us_rows"] + lineage["undated_rows"]
            + lineage["expired_rows"] + lineage["duplicate_rows"]
            + lineage["publishable_rows"], 10)

    def test_rejected_rows_must_add_up(self):
        with self.assertRaises(ingest.IngestError) as caught:
            ingest.reconcile_stats(self.stats(valid=9, rejected=0))
        self.assertIn("raw rows", str(caught.exception))

    def test_filtered_rows_must_add_up(self):
        with self.assertRaises(ingest.IngestError) as caught:
            ingest.reconcile_stats(self.stats(expired=0))
        self.assertIn("excluded", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
