"""Scheduler and /update must both drive the validated ingestion pipeline.

The legacy scraper wrote straight into ``internships`` and recorded no feed
run, so a schedule pointed at it made production's publication path invisible
to /health, to listing_feed_runs, and to rollback. These tests pin the hourly
job and the manual endpoint to ``ingest.ingest()`` and prove the database
advisory lock keeps two triggers from publishing at once.

Database tests need a disposable Postgres and are skipped unless
``SEARCHTERN_TEST_DATABASE_URL`` points at one; they never inherit a
production DSN, because every one of them passes the URL explicitly.
"""

import os
import threading
import unittest
from unittest import mock

# api.py refuses to import without an app key. Set a placeholder before the
# import; the tests below authenticate with this value, never a real key.
os.environ.setdefault("API_KEY", "test-key")
# read_db reads the DSN at import time. When no test database is configured,
# point it at a closed port so an accidental unpatched call fails fast instead
# of reaching a real database.
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/nope")

import psycopg2

import api
import feed_source
import ingest
from ingest import Gates
from test_ingest import feed, row

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")


def fake_repo(rows):
    """Patch the process-wide catalog repository with a canned /update body."""
    repository = mock.Mock()
    repository.recent.return_value = rows
    return mock.patch.object(api.catalog_repo, "repo", return_value=repository)


def one_row_feed():
    return feed([[row(), row(role="Backend Engineer Intern", link="https://boards.greenhouse.io/acme/2")]])


class SourceSelectionTests(unittest.TestCase):
    """The web process must ingest the feed the selector names.

    ``SEARCHTERN_FEED_SOURCE=private`` reaches production only through this
    call: ``run_ingest`` used to call ``ingest.ingest(publish=True)`` without a
    source, so the deployment read the public release feed whatever the
    selector said and a private cutover changed nothing.
    """

    def test_run_ingest_forwards_the_configured_source(self):
        provider = mock.Mock()
        with mock.patch.object(api, "SERVE_ONLY", False), \
                mock.patch.object(api.feed_source, "open_source",
                                  return_value=provider) as opened, \
                mock.patch.object(api.ingest, "ingest",
                                  return_value={"status": "published"}) as run:
            report = api.run_ingest()
        opened.assert_called_once_with()
        self.assertIs(run.call_args.kwargs["source"], provider)
        self.assertTrue(run.call_args.kwargs["publish"])
        self.assertEqual(report["status"], "published")

    def test_serve_role_never_opens_a_source(self):
        with mock.patch.object(api, "SERVE_ONLY", True), \
                mock.patch.object(api.feed_source, "open_source") as opened, \
                mock.patch.object(api.ingest, "ingest") as run:
            with self.assertRaises(ingest.IngestError):
                api.run_ingest()
        opened.assert_not_called()
        run.assert_not_called()


class ServeRoleTests(unittest.TestCase):
    """CATALOG_ROLE=serve must not be able to publish a catalog."""

    def test_serve_role_does_not_register_the_publisher(self):
        # The scheduler is process-global, so a previous test may have added it.
        try:
            api.scheduler.remove_job("ingest")
        except Exception:  # noqa: BLE001 - absent is the starting state we want
            pass
        api.register_jobs(publish=False)
        ids = {job.id for job in api.scheduler.get_jobs()}
        self.assertNotIn("ingest", ids)
        self.assertIn("digest", ids)
        api.register_jobs()
        self.assertIn("ingest", {job.id for job in api.scheduler.get_jobs()})

    def test_serve_role_refuses_the_update_endpoint(self):
        from fastapi import HTTPException
        from starlette.requests import Request

        request = Request({"type": "http", "method": "POST", "path": "/update",
                           "headers": [], "client": ("127.0.0.1", 1234),
                           "query_string": b""})
        with mock.patch.object(api, "SERVE_ONLY", True):
            with self.assertRaises(HTTPException) as caught:
                api.update_base(request, verified=True)
        self.assertEqual(caught.exception.status_code, 409)

    def test_serve_role_refuses_to_ingest(self):
        with mock.patch.object(api, "SERVE_ONLY", True):
            with self.assertRaises(ingest.IngestError):
                api.run_ingest()


class SchedulerWiringTests(unittest.TestCase):
    """The scheduled job publishes through ingest, and only through ingest."""

    def test_the_hourly_job_runs_the_canonical_ingest(self):
        with mock.patch.object(
            api.ingest, "ingest", return_value={"status": "published", "published": 1234, "generation": "gen-7"}
        ) as run, mock.patch.object(api, "refresh_after_publication") as invalidate:
            api.scheduled_ingest()
        run.assert_called_once()
        self.assertTrue(run.call_args.kwargs["publish"])
        self.assertIsNotNone(run.call_args.kwargs.get("source"))
        invalidate.assert_called_once()

    def test_registered_job_is_the_ingest_job_and_does_not_duplicate(self):
        api.register_jobs()
        api.register_jobs()
        jobs = [job for job in api.scheduler.get_jobs() if job.id == "ingest"]
        self.assertEqual(len(jobs), 1)
        self.assertIs(jobs[0].func, api.scheduled_ingest)

    def test_the_digest_job_ticks_every_fifteen_minutes(self):
        api.register_jobs()
        jobs = [job for job in api.scheduler.get_jobs() if job.id == "digest"]
        self.assertEqual(len(jobs), 1)
        self.assertIn("*/15", str(jobs[0].trigger))

    def test_the_legacy_scraper_is_not_reachable_from_the_scheduler(self):
        with mock.patch("subprocess.run") as subprocess_run, mock.patch.object(
            api.ingest, "ingest", return_value={"status": "published", "published": 1}
        ), mock.patch.object(api, "refresh_after_publication"):
            api.scheduled_ingest()
        subprocess_run.assert_not_called()
        self.assertFalse(hasattr(api, "run_scrape"), "the scraper entry point must stay gone")

    def test_a_busy_ingestion_is_skipped_quietly(self):
        with mock.patch.object(
            api.ingest, "ingest", side_effect=api.ingest.IngestBusy("another run holds the lock")
        ), mock.patch.object(api, "refresh_after_publication") as invalidate:
            api.scheduled_ingest()
        invalidate.assert_not_called()

    def test_a_failed_run_is_logged_and_never_refreshes_the_cache(self):
        with mock.patch.object(
            api.ingest, "ingest", side_effect=api.ingest.IngestError("unique rows 12 < 1000")
        ), mock.patch.object(api, "refresh_after_publication") as invalidate, self.assertLogs(
            "api", level="ERROR"
        ) as logs:
            api.scheduled_ingest()
        invalidate.assert_not_called()
        self.assertTrue(any("ingestion failed" in line for line in logs.output))

    def test_an_unchanged_feed_does_not_refresh_the_cache(self):
        with mock.patch.object(
            api.ingest, "ingest", return_value={"status": "unchanged", "generation": "gen-3"}
        ), mock.patch.object(api, "refresh_after_publication") as invalidate:
            api.scheduled_ingest()
        invalidate.assert_not_called()


class ManualUpdateTests(unittest.TestCase):
    """POST /update keeps its contract but uses the same pipeline."""

    def setUp(self):
        from fastapi.testclient import TestClient

        self.client = TestClient(api.app)
        self.headers = {"X-API-Key": os.environ["API_KEY"]}

    def test_update_publishes_through_the_canonical_ingest(self):
        with mock.patch.object(
            api.ingest, "ingest", return_value={"status": "published", "published": 5}
        ) as run, mock.patch.object(api, "refresh_after_publication") as invalidate, fake_repo([{"id": 1}]):
            res = self.client.post("/update", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"result": [{"id": 1}]})
        run.assert_called_once()
        self.assertTrue(run.call_args.kwargs["publish"])
        self.assertIsNotNone(run.call_args.kwargs.get("source"))
        invalidate.assert_called_once()

    def test_unchanged_feed_still_answers_with_the_current_listings(self):
        with mock.patch.object(
            api.ingest, "ingest", return_value={"status": "unchanged", "generation": "gen-4"}
        ), mock.patch.object(api, "refresh_after_publication") as invalidate, fake_repo([{"id": 2}]):
            res = self.client.post("/update", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"result": [{"id": 2}]})
        invalidate.assert_not_called()

    def test_a_competing_run_answers_409_instead_of_queueing_a_publish(self):
        with mock.patch.object(
            api.ingest, "ingest", side_effect=api.ingest.IngestBusy("held")
        ):
            res = self.client.post("/update", headers=self.headers)
        self.assertEqual(res.status_code, 409)

    def test_a_failed_run_keeps_the_500_contract(self):
        with mock.patch.object(
            api.ingest, "ingest", side_effect=api.ingest.IngestError("bad feed")
        ):
            res = self.client.post("/update", headers=self.headers)
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.json()["detail"], "Scrape failed.")

    def test_update_still_requires_the_app_key(self):
        self.assertEqual(self.client.post("/update", headers={"X-API-Key": "wrong"}).status_code, 403)
        self.assertEqual(self.client.post("/update").status_code, 422)


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class ConcurrentIngestTests(unittest.TestCase):
    """The advisory lock, not a Python lock, is what serializes publishers."""

    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        import tempfile

        import catalog_store

        self.store = catalog_store.LocalStore(tempfile.mkdtemp(prefix="catalog-store-"))
        self.cache = tempfile.mkdtemp(prefix="catalog-cache-")
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        self.conn.commit()

    def test_two_triggers_cannot_publish_at_once(self):
        fetch, _ = one_row_feed()
        reached = threading.Event()
        release = threading.Event()

        def blocked_fetch(url):
            reached.set()
            # Hold the first run inside its download, with the lock taken.
            self.assertTrue(release.wait(20), "the competing ingest was never let through")
            return fetch(url)

        conn_a = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        outcome = {}

        def first_run():
            try:
                outcome["report"] = ingest.ingest(
                    conn=conn_a, fetch=blocked_fetch, publish=True,
                    gates=Gates(min_unique=1), store=self.store, cache_root=self.cache,
                )
            except Exception as exc:  # surfaced by the assertions below
                outcome["error"] = exc

        thread = threading.Thread(target=first_run, daemon=True)
        thread.start()
        self.assertTrue(reached.wait(20), "the first ingest never reached the feed")

        with self.assertRaises(ingest.IngestBusy):
            ingest.ingest(database_url=TEST_DB_URL, fetch=fetch, publish=True,
                          gates=Gates(min_unique=1), store=self.store, cache_root=self.cache)

        release.set()
        thread.join(30)
        conn_a.close()
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertEqual(outcome["report"]["status"], "published")

    def test_a_failed_run_releases_the_lock(self):
        fetch, _ = one_row_feed()
        with self.assertRaises(ingest.IngestError):
            ingest.ingest(database_url=TEST_DB_URL, fetch=fetch, publish=True,
                          gates=Gates(min_unique=50), store=self.store, cache_root=self.cache)
        report = ingest.ingest(database_url=TEST_DB_URL, fetch=fetch, publish=True,
                               gates=Gates(min_unique=1), store=self.store, cache_root=self.cache)
        self.assertEqual(report["status"], "published")

    def test_schema_helper_is_additive_and_no_longer_creates_staging(self):
        # The full-feed staging tables have no writer left. ensure_schema keeps
        # the legacy scraper tables working and must not recreate the staging
        # subsystem behind everyone's back.
        with self.conn.cursor() as cur:
            cur.execute("ALTER TABLE internships DROP COLUMN IF EXISTS category_source")
            cur.execute("DROP TABLE IF EXISTS listing_feed_rows, listing_feed_shards, "
                        "listing_feed_runs, listing_feed_provenance CASCADE")
        self.conn.commit()

        ingest.ensure_schema(self.conn)

        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'internships' AND column_name = 'category_source'"
            )
            self.assertIsNotNone(cur.fetchone(), "ensure_schema must keep the legacy columns")
            cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename LIKE 'listing_feed_%'"
            )
            self.assertEqual(cur.fetchall(), [], "staging tables must not be recreated")


if __name__ == "__main__":
    unittest.main()
