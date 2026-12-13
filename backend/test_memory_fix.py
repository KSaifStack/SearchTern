import asyncio
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient
import api
import read_db
import scraper


class FakeCursor:
    def __init__(self, constraint=True):
        self.constraint = constraint
        self.row = None

    def execute(self, query, params=None):
        if "pg_get_constraintdef" in query:
            self.row = ("UNIQUE (company, role, location, link)",) if self.constraint else None

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, constraint=True):
        self.cursor_obj = FakeCursor(constraint)
        self.closed = False
        self.commits = 0

    def cursor(self):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


class MemoryFixTests(unittest.TestCase):
    def test_source_failure_aborts_before_write_connection(self):
        with patch.object(scraper, "scrape_simplify_readme", side_effect=RuntimeError("source failed")), patch.object(
            scraper.psycopg2, "connect"
        ) as connect:
            with self.assertRaises(RuntimeError):
                scraper._update_database()
            connect.assert_not_called()

    def test_local_lock_skips_second_scrape(self):
        scraper._update_lock.acquire()
        try:
            with patch.object(scraper.psycopg2, "connect") as connect:
                self.assertIsNone(scraper.update_database())
                connect.assert_not_called()
        finally:
            scraper._update_lock.release()

    def test_advisory_lock_skips_locked_scrape(self):
        connection = FakeConnection()
        connection.cursor_obj.row = (False,)
        with patch.object(scraper.psycopg2, "connect", return_value=connection), patch.object(
            scraper, "_update_database"
        ) as update:
            self.assertIsNone(scraper.update_database())
            update.assert_not_called()
        self.assertTrue(connection.closed)
        self.assertEqual(connection.commits, 0)

    def test_advisory_lock_allows_scrape_and_closes_connection(self):
        connection = FakeConnection()
        connection.cursor_obj.row = (True,)
        with patch.object(scraper.psycopg2, "connect", return_value=connection), patch.object(
            scraper, "_update_database", return_value="done"
        ) as update:
            self.assertEqual(scraper.update_database(), "done")
            update.assert_called_once_with()
        self.assertTrue(connection.closed)
        self.assertEqual(connection.commits, 1)

    def test_write_connection_closes_on_database_failure(self):
        connection = FakeConnection()
        job = {
            "company": "Example",
            "role": "Intern",
            "location": "New York, NY",
            "date": "0",
            "link": "https://example.com/job",
            "type": "internship",
            "season": "2027",
            "ats": "",
            "description": "description",
        }
        with patch.object(scraper, "scrape_simplify_readme", return_value=[job]), patch.object(
            scraper, "scrape_markdown_readme", return_value=[]
        ), patch.object(scraper, "scrape_searchtern_listings", return_value=[]), patch.object(
            scraper.psycopg2, "connect", return_value=connection
        ), patch.object(scraper, "execute_values", side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                scraper._update_database()
        self.assertTrue(connection.closed)

    def test_list_projection_reports_overview_without_shipping_description(self):
        # The feed needs to know whether a listing has an overview, but must not
        # carry the description text: it is projected only as a boolean flag.
        self.assertIn("has_overview", read_db._JOB_LIST_COLUMNS)
        self.assertIn("visa_sponsor", read_db._JOB_LIST_COLUMNS)
        self.assertIn("company", read_db._JOB_LIST_COLUMNS)
        self.assertNotRegex(read_db._JOB_LIST_COLUMNS, r"(?:^|,)s*descriptions*(?:,|$)")

    def test_recent_endpoint_preserves_sponsorship_flag(self):
        client = TestClient(api.app, raise_server_exceptions=False)
        with patch.object(read_db, "recent_internships", return_value=[
            {"id": 123, "company": "Example", "visa_sponsor": True, "has_overview": True}
        ]):
            response = client.get("/recent")

        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["result"][0]["visa_sponsor"], True)

    def test_startup_does_not_scrape(self):
        calls = []
        original = api.scraper.update_database
        api.scraper.update_database = lambda: calls.append("scrape")
        try:
            async def run_lifespan():
                async with api.lifespan(api.app):
                    await asyncio.sleep(0)

            asyncio.run(run_lifespan())
        finally:
            api.scraper.update_database = original
        self.assertEqual(calls, [])

    def test_scheduled_ingestion_does_not_spawn_a_child_process(self):
        # The legacy scraper ran as a subprocess. The canonical ingest publishes
        # in-process, so no second copy of the dataset can be built elsewhere.
        with patch("subprocess.run") as run, patch.object(
            api.ingest, "ingest", return_value={"status": "published", "published": 1}
        ), patch.object(api.read_db, "invalidate_cache"):
            api.scheduled_ingest()
        run.assert_not_called()


class WriteAmplificationTests(unittest.TestCase):
    def test_upsert_only_touches_changed_rows(self):
        sql = scraper._UPSERT_SQL
        self.assertIn("DO UPDATE", sql)
        self.assertIn("IS DISTINCT FROM", sql)
        self.assertIn("last_seen_at = EXCLUDED.last_seen_at", sql)

    def test_closures_use_the_current_run_keyset(self):
        sql = scraper._PRUNE_MISSING_SQL
        self.assertIn("scrape_seen", sql)
        self.assertNotIn("last_seen_at <", sql)


class RunMarkerTests(unittest.TestCase):
    def test_last_scrape_at_prefers_the_run_marker(self):
        marker = object()

        class FakeReadCursor:
            def __init__(self):
                self.query = ""
                self.row = (marker,)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                self.query = query

            def fetchone(self):
                return self.row

        class FakeReadConnection:
            def __init__(self):
                self.cursor_obj = FakeReadCursor()
                self.closed = False

            def cursor(self):
                return self.cursor_obj

            def rollback(self):
                pass

            def close(self):
                self.closed = True

        connection = FakeReadConnection()
        with patch.object(read_db, "get_conn", return_value=connection):
            self.assertIs(read_db.last_scrape_at(), marker)
        self.assertIn("scrape_runs", connection.cursor_obj.query)
        self.assertTrue(connection.closed)


class SearchTernFeedTests(unittest.TestCase):
    def test_feed_uses_full_listings_copy_and_keeps_category(self):
        # The full listings copy carries the per-listing group/category the app
        # shows; the CS-filtered pages/listings.json does not.
        self.assertTrue(scraper.SEARCHTERN_LISTINGS_URL.endswith("/pages/searchtern.json"))

        class FakeResponse:
            status_code = 200

            def json(self):
                return [{
                    "company": "Acme",
                    "role": "Business Analytics Intern",
                    "location": "New York, NY",
                    "date": "2026-10-01",
                    "link": "https://example.com/jobs/1",
                    "job_type": "internship",
                    "category": "Business/Analytics",
                    "visa_sponsor": "true",
                }]

        with patch.object(scraper.requests, "get", return_value=FakeResponse()):
            jobs = scraper.scrape_searchtern_listings(scraper.SEARCHTERN_LISTINGS_URL)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["category"], "Business/Analytics")
        self.assertTrue(jobs[0]["visa_sponsor"])

    def test_feed_strips_ats_ids_from_company_and_drops_unnamed_rows(self):
        class FakeResponse:
            status_code = 200

            def json(self):
                return [
                    {
                        "company": "Tufamerica Inc 4ed3d875 4a83 4fe7 B67c 943d70dc170d",
                        "role": "Graphic Design Intern",
                        "location": "New York, NY",
                        "date": "2026-10-01",
                        "link": "https://jobs.gusto.com/postings/1",
                        "job_type": "internship",
                    },
                    {
                        "company": "Ad821003 1acc 4960 A85b 9945dae07487 19000101",
                        "role": "IT Intern",
                        "location": "Tampa, FL",
                        "date": "2026-10-01",
                        "link": "https://workforcenow.adp.com/job/2",
                        "job_type": "internship",
                    },
                    {
                        "company": "3M",
                        "role": "Software Intern",
                        "location": "Austin, TX",
                        "date": "2026-10-01",
                        "link": "https://example.com/jobs/3",
                        "job_type": "internship",
                    },
                ]

        with patch.object(scraper.requests, "get", return_value=FakeResponse()):
            jobs = scraper.scrape_searchtern_listings(scraper.SEARCHTERN_LISTINGS_URL)

        self.assertEqual([job["company"] for job in jobs], ["Tufamerica Inc", "3M"])


class DedupeTests(unittest.TestCase):
    def _job(self, location, category=""):
        return {
            "company": "Acme",
            "role": "Software Intern",
            "location": location,
            "date": "2026-10-01",
            "link": "https://example.com/jobs/1",
            "type": "internship",
            "season": "2027",
            "ats": "greenhouse",
            "category": category,
        }

    def test_same_listing_with_different_location_spelling_is_one_tagged_row(self):
        # The CS feed spells the location its own way and carries no category;
        # the full listings feed has the category. Without a normalised key both
        # survived, so the board showed a clone with no tag.
        jobs = [
            self._job("Moses Lake, WA"),
            self._job("Moses Lake, Washington", "Software Engineering"),
            self._job("Cary HQ, NC, States"),
            self._job("Cary, NC", "Product/Design"),
        ]
        merged = scraper.dedupe_jobs(jobs)
        self.assertEqual(len(merged), 2)
        self.assertEqual(
            sorted(job["category"] for job in merged),
            ["Product/Design", "Software Engineering"],
        )

    def test_role_and_company_still_separate_listings(self):
        jobs = [self._job("Austin, TX"), {**self._job("Austin, TX"), "role": "Data Intern"}]
        self.assertEqual(len(scraper.dedupe_jobs(jobs)), 2)

    def test_genuinely_different_cities_never_merge(self):
        # Two offices of the same role are separate listings, not duplicates.
        jobs = [self._job("Austin, TX"), self._job("Dallas, TX")]
        self.assertEqual(len(scraper.dedupe_jobs(jobs)), 2)

    def test_merge_keeps_description_and_real_date(self):
        first = self._job("Austin, TX") | {"date": "", "description": None}
        second = self._job("Austin, TX") | {"date": "2026-10-01", "description": "Build things.", "category": "Software Engineering"}
        merged = scraper.dedupe_jobs([first, second])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["description"], "Build things.")
        self.assertNotEqual(merged[0]["date"], scraper.UNKNOWN_DAYS)

    def test_conflicting_categories_keep_the_first_row(self):
        # Deterministic: source order decides, so a merge never flip-flops
        # between runs when two feeds disagree.
        a = self._job("Austin, TX", "Software Engineering")
        b = self._job("Austin, TX", "Data/ML/AI")
        self.assertEqual(scraper.dedupe_jobs([a, b])[0]["category"], "Software Engineering")


class PrunedJobTests(unittest.TestCase):
    def test_pulled_listing_answers_410_and_unknown_id_answers_404(self):
        client = TestClient(api.app, raise_server_exceptions=False)
        with patch.object(read_db, "get_internship", return_value=None), patch.object(
            read_db, "job_pruned", return_value=True
        ):
            self.assertEqual(client.get("/jobs/12345").status_code, 410)
        with patch.object(read_db, "get_internship", return_value=None), patch.object(
            read_db, "job_pruned", return_value=False
        ):
            self.assertEqual(client.get("/jobs/12345").status_code, 404)
        job = {"id": 12345, "company": "Example", "role": "Intern", "location": "NY, NY", "date": "0"}
        with patch.object(read_db, "get_internship", return_value=job):
            self.assertEqual(client.get("/jobs/12345").json()["result"]["id"], 12345)


class SitemapTests(unittest.TestCase):
    def test_sitemap_lists_every_live_job_and_nothing_else(self):
        jobs = [{"id": 111}, {"id": 222}, {"id": 333}]
        with patch.object(read_db, "recent_internships", return_value=jobs):
            body = TestClient(api.app).get("/sitemap.xml").text
        self.assertIn("<loc>https://searchtern.net/</loc>", body)
        self.assertIn("<loc>https://searchtern.net/jobs</loc>", body)
        ids = re.findall(r"/jobs/(\d+)</loc>", body)
        self.assertEqual(sorted(ids, key=int), ["111", "222", "333"])


if __name__ == "__main__":
    unittest.main()
