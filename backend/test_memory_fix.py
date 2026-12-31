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
import catalog_store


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
        # The listings feed needs to know whether a job has an overview, but must
        # not carry the description text: the catalog projects it as a boolean.
        import catalog

        self.assertIn("has_overview", catalog.JOB_COLUMNS)
        self.assertIn("visa_sponsor", catalog.JOB_COLUMNS)
        self.assertIn("company", catalog.JOB_COLUMNS)
        self.assertNotIn("description", catalog.JOB_COLUMNS)

    def test_recent_endpoint_preserves_sponsorship_flag(self):
        import catalog_fixtures
        import catalog_repo

        catalog_fixtures.install([catalog_fixtures.job(123, company="Example", visa_sponsor=True)])
        was_enabled = api.limiter.enabled
        api.limiter.enabled = False
        try:
            client = TestClient(api.app, raise_server_exceptions=False)
            response = client.get("/recent", headers={"Origin": "https://searchtern.net"})
        finally:
            api.limiter.enabled = was_enabled
            catalog_repo.reset()

        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["result"][0]["visa_sponsor"], True)

    def test_startup_does_not_scrape(self):
        calls = []
        original = api.scraper.update_database
        api.scraper.update_database = lambda: calls.append("scrape")
        # CATALOG_STORE is mandatory, so startup needs an explicit local store.
        import tempfile

        env = {"CATALOG_STORE": "local",
               "CATALOG_LOCAL_ROOT": tempfile.mkdtemp(prefix="startup-catalog-")}
        try:
            async def run_lifespan():
                async with api.lifespan(api.app):
                    await asyncio.sleep(0)

            with patch.dict(os.environ, env):
                asyncio.run(run_lifespan())
        finally:
            api.scraper.update_database = original
        self.assertEqual(calls, [])

    def test_scheduled_ingestion_does_not_spawn_a_child_process(self):
        # The legacy scraper ran as a subprocess. The canonical ingest publishes
        # in-process, so no second copy of the dataset can be built elsewhere.
        with patch("subprocess.run") as run, patch.object(
            api.ingest, "ingest", return_value={"status": "published", "published": 1}
        ), patch.object(api, "refresh_after_publication"):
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


class SearchTernFeedTests(unittest.TestCase):
    def test_the_stale_pages_source_is_retired(self):
        # pages/searchtern.json stopped updating on 2026-11-17. Keeping it in
        # ALL_SOURCES made a month-old static file a fallback listing source.
        self.assertFalse(hasattr(scraper, "SEARCHTERN_LISTINGS_URL"))
        self.assertFalse(any(
            str(source.get("url", "")).endswith("/pages/searchtern.json")
            for source in scraper.ALL_SOURCES
        ))

    def test_feed_parser_still_keeps_category_for_explicit_backfills(self):
        # The parser remains for historical/backfill runs that pass a URL.
        url = "https://example.test/pages/searchtern.json"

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
            jobs = scraper.scrape_searchtern_listings(url)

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
            jobs = scraper.scrape_searchtern_listings(
                "https://example.test/pages/searchtern.json")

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


class JobDetailTests(unittest.TestCase):
    def test_unknown_id_answers_404_and_a_live_id_answers_200(self):
        # Ids are content-derived, so a listing that left the feed is simply
        # absent; there is no tombstone table and no 410 to distinguish.
        import catalog_fixtures
        import catalog_repo

        catalog_fixtures.install([catalog_fixtures.job(12345, company="Example")])
        try:
            client = TestClient(api.app, raise_server_exceptions=False)
            self.assertEqual(client.get("/jobs/999999", headers={"Origin": "https://searchtern.net"}).status_code, 404)
            self.assertEqual(client.get("/jobs/12345", headers={"Origin": "https://searchtern.net"}).json()["result"]["id"], 12345)
        finally:
            catalog_repo.reset()


def catalog_store_empty():
    import tempfile

    import catalog_store

    return catalog_store.LocalStore(tempfile.mkdtemp(prefix="empty-catalog-"))


class MissingCatalogTests(unittest.TestCase):
    def test_endpoints_answer_503_not_an_empty_catalog(self):
        import catalog_repo

        catalog_repo.configure(catalog_repo.build(
            cache_dir=Path(os.environ.get("TMPDIR", "/tmp")) / "searchtern-empty-catalog",
            store=catalog_store_empty(),
        ))
        try:
            client = TestClient(api.app, raise_server_exceptions=False)
            self.assertEqual(client.get("/count").status_code, 503)
        finally:
            catalog_repo.reset()


class SitemapTests(unittest.TestCase):
    def test_sitemap_lists_every_live_job_and_nothing_else(self):
        import catalog_fixtures
        import catalog_repo

        catalog_fixtures.install([
            catalog_fixtures.job(111), catalog_fixtures.job(222), catalog_fixtures.job(333),
        ])
        try:
            body = TestClient(api.app).get("/sitemap.xml").text
        finally:
            catalog_repo.reset()
        self.assertIn("<loc>https://searchtern.net/</loc>", body)
        self.assertIn("<loc>https://searchtern.net/jobs</loc>", body)
        ids = re.findall(r"/jobs/(\d+)</loc>", body)
        self.assertEqual(sorted(ids, key=int), ["111", "222", "333"])

    def test_large_sitemap_is_split_into_index_and_chunks(self):
        import catalog

        entries = [
            f"  <url><loc>https://searchtern.net/jobs/{i}</loc><priority>0.6</priority></url>"
            for i in range(50001)
        ]
        full = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(entries) + "\n</urlset>\n"
        ).encode()
        index, chunks = catalog._split_sitemap(full)
        self.assertIn(b"<sitemapindex", index)
        self.assertIn(b"https://searchtern.net/sitemap.xml?part=1", index)
        self.assertIn(b"https://searchtern.net/sitemap.xml?part=2", index)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].count(b"<url>"), 50000)
        self.assertEqual(chunks[1].count(b"<url>"), 1)


if __name__ == "__main__":
    unittest.main()
