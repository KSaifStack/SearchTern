"""Freshness tests for /health.

The old response was a hardcoded {"status": "Active"} next to a last_scrape of
25 days ago, so an operator could not tell a working pipeline from a dead one.

/health now reads the published pointer and the publisher's status object in
catalog storage. Neither is PostgreSQL, so these tests need no database: they
publish a generation with a chosen publication time and write the run status the
publisher would have written.
"""

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/unused")
os.environ.setdefault("API_KEY", "test-only")

import catalog
import catalog_fixtures
import catalog_repo
import catalog_store

ROWS = [catalog_fixtures.job(1), catalog_fixtures.job(2, company="Beta")]


def iso(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


class PipelineHealthTests(unittest.TestCase):
    def setUp(self):
        self.store, self.cache = catalog_fixtures.publish(ROWS)
        self.repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(catalog.ActiveCatalog(self.store, self.cache))
        )
        self.assertTrue(self.repository.load())

    def tearDown(self):
        catalog_repo.reset()

    def publish_at(self, hours_ago, generation="gen-test-0001"):
        catalog_fixtures.publish(ROWS, store=self.store, cache_dir=self.cache,
                                 generation=generation, meta={"published_at": iso(hours_ago)})
        self.repository.refresh()

    def status(self, **fields):
        catalog_store.write_status(self.store, **fields)

    def health(self):
        return self.repository.health()

    def test_recent_publication_is_healthy(self):
        self.publish_at(1, generation="gen-fresh")
        result = self.health()
        self.assertEqual(result["status"], "healthy")
        self.assertIsNotNone(result["last_success"])
        self.assertEqual(result["catalog_rows"], 2)

    def test_old_publication_is_stale_not_healthy(self):
        self.publish_at(25 * 24, generation="gen-old")
        result = self.health()
        self.assertEqual(result["status"], "stale")
        self.assertGreater(result["data_age_hours"], result["max_age_hours"])

    def test_failed_run_with_fresh_data_is_degraded(self):
        self.status(last_attempt_status="failed", last_attempt_at=iso(0),
                    last_error="HTTP 404 for shard", last_row_count=1234)
        result = self.health()
        self.assertEqual(result["status"], "degraded")
        self.assertIn("404", result["last_error"])

    def test_failed_run_without_fresh_data_is_failed(self):
        self.publish_at(25 * 24, generation="gen-old")
        self.status(last_attempt_status="failed", last_attempt_at=iso(0), last_error="boom")
        self.assertEqual(self.health()["status"], "failed")

    def test_active_staging_run_is_running(self):
        self.status(last_attempt_status="running", last_attempt_at=iso(0))
        self.assertEqual(self.health()["status"], "running")

    def test_no_runs_reports_never(self):
        empty = catalog_store.LocalStore(self.store.root / "empty")
        self.repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(catalog.ActiveCatalog(empty, self.cache / "empty"))
        )
        self.assertEqual(self.health()["status"], "never")
        self.assertFalse(self.health()["catalog_loaded"])

    def test_abandoned_run_without_fresh_data_is_failed(self):
        self.publish_at(25 * 24, generation="gen-old")
        self.status(last_attempt_status="abandoned", last_attempt_at=iso(0))
        self.assertEqual(self.health()["status"], "failed")

    def test_api_health_survives_a_catalog_failure(self):
        import api

        with mock.patch.object(
            catalog_repo, "repo",
            side_effect=RuntimeError("postgresql://u:hunter2@h/db"),
        ):
            body = api.health()
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["last_error"], "catalog unavailable")
        self.assertNotIn("hunter2", json.dumps(body, default=str))

    def test_api_health_exposes_pipeline_fields(self):
        import api

        body = api.health()
        self.assertEqual(body["service"], "ok")
        self.assertEqual(body["status"], "healthy")
        for name in ("last_success", "last_publication", "data_age_hours", "catalog_generation"):
            self.assertIn(name, body)
        self.assertEqual(body["next_scrape"], "unknown")

    def test_health_never_leaks_a_dsn(self):
        self.status(last_attempt_status="failed", last_attempt_at=iso(0),
                    last_error="could not connect postgresql://user:hunter2@db.example/prod")
        error = self.health()["last_error"]
        self.assertNotIn("hunter2", error)
        self.assertIn("redacted", error)

    def test_a_worker_without_a_loaded_catalog_reports_degraded(self):
        self.publish_at(1, generation="gen-fresh")
        self.repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(catalog.ActiveCatalog(self.store, self.cache / "cold"))
        )
        result = self.health()
        self.assertEqual(result["status"], "degraded")
        self.assertFalse(result["catalog_loaded"])

    def publish_feed(self, published_hours, feed_hours, generation="gen-feed"):
        catalog_fixtures.publish(
            ROWS, store=self.store, cache_dir=self.cache, generation=generation,
            meta={"published_at": iso(published_hours),
                  "source_generated_at": iso(feed_hours)},
        )
        self.repository.refresh()

    def test_fresh_feed_is_reported_as_fresh(self):
        self.publish_feed(published_hours=1, feed_hours=2)
        result = self.health()
        self.assertEqual(result["feed_state"], "fresh")
        self.assertFalse(result["upstream_stale"])
        self.assertAlmostEqual(result["feed_age_hours"], 2.0, delta=0.2)
        self.assertEqual(result["status"], "healthy")

    def test_recent_unchanged_check_keeps_old_catalog_healthy_with_fresh_feed(self):
        self.publish_feed(published_hours=10, feed_hours=10, generation="gen-old")
        fresh = iso(0)
        self.status(last_attempt_status="unchanged", last_attempt_at=fresh,
                    last_feed_generated_at=fresh)
        result = self.health()
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["feed_state"], "fresh")
        self.assertFalse(result["upstream_stale"])
        self.assertEqual(result["feed_generated_at"], fresh)
        self.assertAlmostEqual(result["feed_age_hours"], 0.0, delta=0.2)

    def test_recent_unchanged_check_with_stale_feed_is_degraded(self):
        self.publish_feed(published_hours=10, feed_hours=10, generation="gen-old")
        self.status(last_attempt_status="unchanged", last_attempt_at=iso(0),
                    last_feed_generated_at=iso(10))
        result = self.health()
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["feed_state"], "stale")
        self.assertTrue(result["upstream_stale"])

    def test_old_unchanged_check_does_not_keep_catalog_healthy(self):
        self.publish_feed(published_hours=10, feed_hours=10, generation="gen-old")
        self.status(last_attempt_status="unchanged", last_attempt_at=iso(10),
                    last_feed_generated_at=iso(10))
        result = self.health()
        self.assertEqual(result["status"], "stale")

    def test_stale_upstream_feed_is_visible_even_when_the_catalog_is_fresh(self):
        # The publisher rebuilt the catalog from a manifest that is a day old.
        # Catalog age is 1h, feed age is 30h: the feed is what is stale.
        self.publish_feed(published_hours=1, feed_hours=30)
        result = self.health()
        self.assertEqual(result["feed_state"], "stale")
        self.assertTrue(result["upstream_stale"])
        self.assertAlmostEqual(result["data_age_hours"], 1.0, delta=0.2)
        self.assertAlmostEqual(result["feed_age_hours"], 30.0, delta=0.2)
        self.assertEqual(result["status"], "degraded")

    def test_missing_feed_timestamp_is_unknown_not_fresh(self):
        self.publish_at(1, generation="gen-no-feed-time")
        result = self.health()
        self.assertEqual(result["feed_state"], "unknown")
        self.assertIsNone(result["upstream_stale"])

    def test_publisher_and_serving_freshness_are_separate_fields(self):
        self.publish_feed(published_hours=1, feed_hours=1)
        self.status(last_attempt_status="published", last_attempt_at=iso(0),
                    last_success_at=iso(0))
        result = self.health()
        self.assertAlmostEqual(result["publisher_age_hours"], 0.0, delta=0.2)
        self.assertAlmostEqual(result["serving_age_hours"], 1.0, delta=0.2)
        self.assertEqual(result["serving_generation"], result["catalog_generation"])

    def test_contention_is_reported(self):
        self.status(last_contention_at=iso(0))
        self.assertIsNotNone(self.health()["last_contention_at"])


if __name__ == "__main__":
    unittest.main()
