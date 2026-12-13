"""Rehearsal for ``migrations/0002_category_source.sql``.

Runs against a disposable Postgres, never production. The point is to apply the
migration to a schema shaped like the existing one, twice, and prove it is
backward compatible before anyone runs it for real.

Skipped unless ``SEARCHTERN_TEST_DATABASE_URL`` is set.
"""

import os
import unittest
from pathlib import Path

import psycopg2

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")
MIGRATION = Path(__file__).with_name("migrations") / "0002_category_source.sql"

LEGACY_SCHEMA = """
DROP TABLE IF EXISTS internships CASCADE;
CREATE TABLE internships (
    id SERIAL PRIMARY KEY,
    company TEXT,
    role TEXT,
    location TEXT,
    date TEXT,
    link TEXT,
    type TEXT,
    season TEXT,
    ats TEXT,
    description TEXT,
    category TEXT,
    visa_sponsor BOOLEAN DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT internships_unique_job UNIQUE (company, role, location, link)
);
INSERT INTO internships (company, role, location, date, link, category) VALUES
    ('Legacy Co', 'Software Engineer Intern', 'Austin, TX', '3', 'https://a.test/1', 'Software Engineering'),
    ('Legacy Co', 'Analyst Intern', 'Austin, TX', '3', 'https://a.test/2', ''),
    ('Legacy Co', 'Designer Intern', 'Austin, TX', '3', 'https://a.test/3', NULL);
"""


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class CategorySourceMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        cls.sql = MIGRATION.read_text()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def setUp(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute(LEGACY_SCHEMA)
        self.conn.commit()

    def apply(self):
        with self.conn.cursor() as cur:
            cur.execute(self.sql)
        self.conn.commit()

    def categories(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT id, category FROM internships ORDER BY id")
            return cur.fetchall()

    def rows(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT id, category, category_source FROM internships ORDER BY id")
            return cur.fetchall()

    def test_migration_preserves_categories_and_marks_them_source(self):
        before = self.categories()
        self.apply()
        after = self.rows()
        self.assertEqual([(i, c) for i, c, _ in after], before, "category text must not change")
        by_category = {category: source for _, category, source in after}
        self.assertEqual(by_category["Software Engineering"], "source")
        self.assertIsNone(by_category[""], "a blank legacy category is not source-provided")
        self.assertIsNone(by_category[None])

    def test_rerunning_is_safe(self):
        self.apply()
        first = self.rows()
        self.apply()
        self.assertEqual(self.rows(), first, "a second run must be a no-op")

    def test_inferred_labels_stay_distinguishable(self):
        self.apply()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO internships (company, role, location, date, link, category, category_source) "
                "VALUES ('Feed Co', 'ML Intern', 'Austin, TX', '1', 'https://a.test/4', 'Data/ML/AI', 'inferred')"
            )
        self.conn.commit()
        with self.conn.cursor() as cur:
            cur.execute("SELECT category_source FROM internships WHERE company = 'Feed Co'")
            self.assertEqual(cur.fetchone()[0], "inferred")
            cur.execute("SELECT DISTINCT category_source FROM internships WHERE company = 'Legacy Co'")
            sources = {row[0] for row in cur.fetchall()}
        self.assertEqual(sources, {"source", None})

    def test_rollback_keeps_categories(self):
        self.apply()
        before = self.categories()
        with self.conn.cursor() as cur:
            cur.execute("ALTER TABLE internships DROP COLUMN IF EXISTS category_source")
        self.conn.commit()
        self.assertEqual(self.categories(), before, "dropping provenance must not touch category data")


if __name__ == "__main__":
    unittest.main()
