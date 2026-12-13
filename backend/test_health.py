"""Freshness tests for /health.

The old response was a hardcoded {"status": "Active"} next to a last_scrape of
25 days ago, so an operator could not tell a working pipeline from a dead one.
These tests pin the distinction down. They need a disposable Postgres and are
skipped without one; they never read DATABASE_URL from the environment.
"""

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import psycopg2

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")

if TEST_DB_URL:  # read_db reads the DSN at import time, so set it first.
    os.environ["DATABASE_URL"] = TEST_DB_URL


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class PipelineHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import read_db

        read_db.DATABASE_URL = TEST_DB_URL
        read_db._pool = None
        read_db._job_columns_ready = False
        cls.read_db = read_db
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        import ingest

        ingest.ensure_schema(cls.conn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute("TRUNCATE listing_feed_runs RESTART IDENTITY CASCADE")
            cur.execute("TRUNCATE internships RESTART IDENTITY")
        self.conn.commit()

    def _run(self, status, published_ago=None, started_ago=None):
        published = None
        if published_ago is not None:
            published = datetime.now(timezone.utc) - timedelta(hours=published_ago)
        started = datetime.now(timezone.utc) - timedelta(hours=started_ago or 0)
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO listing_feed_runs "
                "(manifest_id, status, started_at, published_at, rows_unique, error) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                ("abc123def456", status, started, published, 1234,
                 "HTTP 404 for shard" if status in ("failed", "abandoned") else None),
            )
        self.conn.commit()

    def health(self):
        return self.read_db.pipeline_health()

    def test_recent_publication_is_healthy(self):
        self._run("published", published_ago=1)
        result = self.health()
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["last_row_count"], 1234)
        self.assertIsNotNone(result["last_success"])

    def test_old_publication_is_stale_not_healthy(self):
        self._run("published", published_ago=25 * 24)
        result = self.health()
        self.assertEqual(result["status"], "stale")
        self.assertGreater(result["data_age_hours"], result["max_age_hours"])

    def test_failed_run_with_fresh_data_is_degraded(self):
        self._run("published", published_ago=1)
        self._run("failed", published_ago=None)
        result = self.health()
        self.assertEqual(result["status"], "degraded")
        self.assertIn("404", result["last_error"])

    def test_failed_run_without_fresh_data_is_failed(self):
        self._run("published", published_ago=25 * 24)
        self._run("failed", published_ago=None)
        self.assertEqual(self.health()["status"], "failed")

    def test_active_staging_run_is_running(self):
        self._run("staging", started_ago=0)
        self.assertEqual(self.health()["status"], "running")

    def test_no_runs_reports_never(self):
        self.assertEqual(self.health()["status"], "never")

    def test_abandoned_run_without_fresh_data_is_failed(self):
        self._run("published", published_ago=25 * 24)
        self._run("abandoned")
        self.assertEqual(self.health()["status"], "failed")

    def test_api_health_survives_a_database_failure(self):
        import api

        with mock.patch.object(
            self.read_db, "pipeline_health", side_effect=RuntimeError("postgresql://u:hunter2@h/db")
        ):
            body = api.health()
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["last_error"], "database unavailable")
        self.assertNotIn("hunter2", json.dumps(body, default=str))

    def test_api_health_exposes_pipeline_fields(self):
        self._run("published", published_ago=1)
        import api

        body = api.health()
        self.assertEqual(body["service"], "ok")
        self.assertEqual(body["status"], "healthy")
        self.assertIn("last_success", body)
        self.assertIn("last_publication", body)
        self.assertIn("data_age_hours", body)
        self.assertEqual(body["next_scrape"], "unknown")

    def test_health_never_leaks_a_dsn(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO listing_feed_runs (manifest_id, status, started_at, error) "
                "VALUES ('x', 'failed', now(), %s)",
                ("could not connect postgresql://user:hunter2@db.example/prod",),
            )
        self.conn.commit()
        error = self.health()["last_error"]
        self.assertNotIn("hunter2", error)
        self.assertIn("redacted", error)


if __name__ == "__main__":
    unittest.main()
