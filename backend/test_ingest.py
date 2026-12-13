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

    def test_non_us_rows_are_counted_not_silently_dropped(self):
        stager = ListingStager()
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


# ── database tests ───────────────────────────────────────────────────────────

@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class IngestDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        ingest.ensure_schema(cls.conn)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "TRUNCATE internships, listing_feed_rows, listing_feed_shards, "
                "listing_feed_runs, listing_feed_provenance, pruned_job_ids "
                "RESTART IDENTITY CASCADE"
            )
        self.conn.commit()

    # helpers
    def run_ingest(self, fetch, **kwargs):
        kwargs.setdefault("conn", self.conn)
        kwargs.setdefault("publish", True)
        kwargs.setdefault("gates", Gates(min_unique=1))
        return ingest.ingest(fetch=fetch, **kwargs)

    def internships(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT company, role, location, link, category, category_source, description FROM internships ORDER BY id")
            return cur.fetchall()

    def run_status(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT status, error FROM listing_feed_runs ORDER BY id DESC LIMIT 1")
            return cur.fetchone()

    def test_publishes_rows_with_inferred_categories(self):
        fetch, _ = feed([[row(), row(company="Beta", role="Data Scientist")]])
        report = self.run_ingest(fetch)
        self.assertEqual(report["status"], "published")
        rows = self.internships()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r[4] for r in rows}, {"Software Engineering", "Data/ML/AI"})
        self.assertEqual({r[5] for r in rows}, {"inferred"})

    def test_dry_run_never_publishes(self):
        fetch, _ = feed([[row()]])
        report = self.run_ingest(fetch, publish=False)
        self.assertEqual(report["status"], "validated")
        self.assertEqual(self.internships(), [])
        self.assertEqual(self.run_status()[0], "validated")

    def test_same_content_is_a_no_op_even_with_a_new_timestamp(self):
        stable = row()
        fetch, calls = feed([[stable]])
        self.run_ingest(fetch)
        before = calls["n"]
        again, _ = feed([[stable]], generated_at="2026-12-13T00:00:00Z")
        result = self.run_ingest(again)
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(calls["n"], before)
        self.assertEqual(len(self.internships()), 1)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM listing_feed_runs")
            self.assertEqual(cur.fetchone()[0], 1)

    def test_second_publication_updates_and_prunes(self):
        fetch, _ = feed([[row(description="old")]])
        self.run_ingest(fetch)

        with self.conn.cursor() as cur:
            cur.execute("SELECT id FROM internships")
            old_id = cur.fetchone()[0]
        self.conn.commit()

        fetch, _ = feed([[row(description="new")], [row(company="Beta")]])
        self.run_ingest(fetch)

        with self.conn.cursor() as cur:
            cur.execute("SELECT description FROM internships WHERE company = 'Acme'")
            self.assertEqual(cur.fetchone()[0], "new")
            cur.execute("SELECT count(*) FROM pruned_job_ids WHERE id = %s", (old_id,))
            self.assertEqual(cur.fetchone()[0], 0, "an updated listing must not be pruned")

        # Now drop Acme from the feed entirely.
        fetch, _ = feed([[row(company="Beta")]])
        self.run_ingest(fetch)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM internships")
            self.assertEqual(cur.fetchone()[0], 1)
            cur.execute("SELECT count(*) FROM pruned_job_ids")
            self.assertEqual(cur.fetchone()[0], 1)

    def test_prune_leaves_other_sources_alone(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO internships (company, role, location, date, link, type, season) "
                "VALUES ('Other', 'SWE Intern', 'Remote', '1', 'https://x.test/1', 'internship', 'simplify')"
            )
        self.conn.commit()
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM internships WHERE season = 'simplify'")
            self.assertEqual(cur.fetchone()[0], 1)

    def test_gate_failure_blocks_publication_and_keeps_previous_data(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        previous = self.internships()

        fetch, _ = feed([[row(company="Beta")]])
        with self.assertRaises(ingest.IngestError):
            self.run_ingest(fetch, gates=Gates(min_unique=100))
        self.assertEqual(self.internships(), previous)
        self.assertEqual(self.run_status()[0], "failed")

    def test_incomplete_shard_blocks_publication(self):
        fetch, _ = feed([[row()], [row(company="Beta")]])
        report = self.run_ingest(fetch, publish=False)
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE listing_feed_shards SET status = 'failed' WHERE run_id = %s", (report["run_id"],)
            )
        self.conn.commit()
        with self.assertRaises(ingest.IngestError) as caught:
            ingest.publish_run(self.conn, report["run_id"])
        self.assertIn("incomplete shard", str(caught.exception))
        self.assertEqual(self.internships(), [])

    def test_cross_shard_duplicate_publishes_once_and_records_provenance(self):
        fetch, _ = feed([
            [row(link="https://bit.ly/abc")],
            [row(link="https://boards.greenhouse.io/acme/1", location="Austin, TX, United States")],
        ])
        # The same listing with two links: one row in the board, direct link
        # primary, tracking link preserved in provenance.
        self.run_ingest(fetch, gates=Gates(min_unique=1))
        rows = self.internships()
        self.assertEqual(len(rows), 1)
        with self.conn.cursor() as cur:
            cur.execute("SELECT alternate_links, shard_paths FROM listing_feed_provenance")
            alternates, shards = cur.fetchone()
        self.assertIn("https://bit.ly/abc", alternates)
        self.assertEqual(len(shards), 2)

    def test_duplicate_metadata_is_merged_in_sql(self):
        # The merge moved from Python into the staging upsert to cut memory, so
        # these semantics now need database coverage.
        fetch, _ = feed([
            [row(description="", visa_sponsor="false", location="Cary, NC", date="5d")],
            [row(
                description="Real description", visa_sponsor="true",
                location="Cary HQ, NC, States", date="1d",
                link="https://jobs.lever.co/acme/2",
            )],
        ])
        self.run_ingest(fetch)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT company, location, link, description, date, visa_sponsor "
                "FROM internships"
            )
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        _, location, link, description, date, visa = rows[0]
        self.assertEqual(description, "Real description")
        self.assertTrue(visa)
        self.assertEqual(date, "5", "a newer duplicate must not re-date the listing")
        self.assertEqual(location, "Cary, NC", "the first spelling stays the row identity")
        self.assertEqual(link, "https://boards.greenhouse.io/acme/1")
        with self.conn.cursor() as cur:
            cur.execute("SELECT alternate_links FROM listing_feed_provenance")
            self.assertIn("https://jobs.lever.co/acme/2", cur.fetchone()[0])

    def test_provenance_for_a_removed_listing_is_dropped(self):
        first, _ = feed([[row(), row(company="Beta")]])
        self.run_ingest(first)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM listing_feed_provenance")
            self.assertEqual(cur.fetchone()[0], 2)

        second, _ = feed([[row()]])
        self.run_ingest(second)
        with self.conn.cursor() as cur:
            cur.execute("SELECT company FROM listing_feed_provenance")
            self.assertEqual([r[0] for r in cur.fetchall()], ["Acme"])

    def test_source_categories_are_never_overwritten_by_inference(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO internships (company, role, location, date, link, type, season, category, category_source) "
                "VALUES ('Acme', 'Software Engineer Intern', 'Austin, TX', '1', "
                "'https://boards.greenhouse.io/acme/1', 'internship', 'searchtern', 'Reviewed Label', 'source')"
            )
        self.conn.commit()
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        with self.conn.cursor() as cur:
            cur.execute("SELECT category, category_source FROM internships")
            self.assertEqual(cur.fetchone(), ("Reviewed Label", "source"))

    def test_unchanged_shard_is_not_downloaded_twice(self):
        import tempfile

        stable = row()
        with tempfile.TemporaryDirectory() as cache:
            first, _ = feed([[stable]])
            self.run_ingest(first, cache_dir=cache)

            second, calls = feed([[stable], [row(company="Beta")]])
            self.run_ingest(second, cache_dir=cache)
            # Manifest + only the new shard; the first shard came from cache.
            self.assertEqual(calls["n"], 2)

    def test_crashed_staging_run_is_abandoned(self):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO listing_feed_runs (manifest_id, status, started_at) "
                "VALUES ('deadbeef', 'staging', now() - interval '5 hours')"
            )
        self.conn.commit()
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        with self.conn.cursor() as cur:
            cur.execute("SELECT status FROM listing_feed_runs WHERE manifest_id = 'deadbeef'")
            self.assertEqual(cur.fetchone()[0], "abandoned")

    def test_rollback_republishes_previous_run(self):
        first, _ = feed([[row()]])
        first_report = self.run_ingest(first)
        second, _ = feed([[row(company="Beta")]])
        self.run_ingest(second)

        ingest.rollback(self.conn, first_report["run_id"])
        with self.conn.cursor() as cur:
            cur.execute("SELECT company FROM internships ORDER BY company")
            self.assertEqual([r[0] for r in cur.fetchall()], ["Acme"])

    def test_health_reports_last_run(self):
        fetch, _ = feed([[row()]])
        self.run_ingest(fetch)
        status = ingest.latest_status(self.conn)
        self.assertEqual(status["state"], "published")
        self.assertEqual(status["rows_raw"], 1)
        self.assertIsNotNone(status["published_at"])


if __name__ == "__main__":
    unittest.main()
