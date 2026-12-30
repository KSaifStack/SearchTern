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
LEGACY_MIGRATION = Path(__file__).with_name("migrations") / "0005_legacy_public_tables_security.sql"
RETIRE_MIGRATION = Path(__file__).with_name("migrations") / "0006_retire_legacy_catalog_tables.sql"
EMAIL_MIGRATION = Path(__file__).with_name("migrations") / "0007_email_tables_security.sql"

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


EMAIL_TABLES = (
    "foryou_profiles",
    "foryou_sent",
    "foryou_digest_claims",
    "foryou_digest_attempts",
    "email_suppressions",
    "email_marketing_consents",
    "broadcast_deliveries",
    "broadcast_events",
)

LEGACY_TABLES = (
    "internships",
    "pruned_job_ids",
    "scrape_runs",
    "listing_feed_runs",
    "listing_feed_shards",
    "listing_feed_rows",
    "listing_feed_provenance",
)


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class LegacyMigrationTests(unittest.TestCase):
    """0005 hardens the retired tables; 0006 drops them atomically."""

    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        with cls.conn.cursor() as cur:
            cur.execute("SELECT current_setting('is_superuser')")
            cls.superuser = cur.fetchone()[0] == "on"
        cls.conn.commit()
        if cls.superuser:
            for role in ("anon", "authenticated"):
                with cls.conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                    if cur.fetchone() is None:
                        cur.execute(f"CREATE ROLE {role} NOLOGIN")
            cls.conn.commit()
        cls.roles_ready = cls._have_roles()

    @classmethod
    def _have_roles(cls):
        with cls.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
            return cur.fetchone()[0] == 2

    @classmethod
    def tearDownClass(cls):
        cls.conn.rollback()
        with cls.conn.cursor() as cur:
            cur.execute("DROP VIEW IF EXISTS legacy_dep_view")
            for table in LEGACY_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        cls.conn.commit()
        cls.conn.close()

    def setUp(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute("DROP VIEW IF EXISTS legacy_dep_view")
            for table in LEGACY_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            cur.execute("""
                CREATE TABLE internships (
                    id SERIAL PRIMARY KEY,
                    company TEXT, role TEXT
                );
                CREATE TABLE pruned_job_ids (id BIGINT PRIMARY KEY);
                CREATE TABLE scrape_runs (id BIGSERIAL PRIMARY KEY, ran_at TIMESTAMPTZ);
                CREATE TABLE listing_feed_runs (id BIGSERIAL PRIMARY KEY);
                CREATE TABLE listing_feed_shards (run_id BIGINT);
                CREATE TABLE listing_feed_rows (run_id BIGINT, dedupe_key TEXT);
                CREATE TABLE listing_feed_provenance (company TEXT);
            """)
            if self.roles_ready:
                for table in LEGACY_TABLES:
                    for role in ("anon", "authenticated"):
                        cur.execute(f"GRANT ALL ON TABLE {table} TO {role}")
            cur.execute("INSERT INTO internships (company, role) VALUES ('Keep Co', 'SWE')")
        self.conn.commit()

    def apply(self, path):
        with self.conn.cursor() as cur:
            cur.execute(path.read_text())
        self.conn.commit()

    def test_0005_hardens_all_retired_tables_and_is_idempotent(self):
        self.apply(LEGACY_MIGRATION)
        self.apply(LEGACY_MIGRATION)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT c.relname, c.relrowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(LEGACY_TABLES),),
            )
            rls = dict(cur.fetchall())
        self.assertEqual(set(rls), set(LEGACY_TABLES))
        self.assertTrue(all(rls.values()), f"RLS missing on {[k for k, v in rls.items() if not v]}")
        if not self.roles_ready:
            self.skipTest("the test database has no anon/authenticated roles to verify")
        with self.conn.cursor() as cur:
            for table in LEGACY_TABLES:
                for role in ("anon", "authenticated"):
                    cur.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", (role, table))
                    self.assertFalse(cur.fetchone()[0], f"{role} still reads {table}")
                cur.execute("SELECT has_table_privilege(current_user, %s, 'SELECT')", (table,))
                self.assertTrue(cur.fetchone()[0])

    def test_0006_fails_atomically_when_a_dependent_view_exists(self):
        with self.conn.cursor() as cur:
            cur.execute("CREATE VIEW legacy_dep_view AS SELECT id, company FROM internships")
        self.conn.commit()
        with self.assertRaises(psycopg2.Error):
            self.apply(RETIRE_MIGRATION)
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename = ANY(%s)",
                (list(LEGACY_TABLES),),
            )
            self.assertEqual({r[0] for r in cur.fetchall()}, set(LEGACY_TABLES))
            cur.execute("SELECT count(*) FROM internships")
            self.assertEqual(cur.fetchone()[0], 1, "failed migration must keep rows")

    def test_0006_drops_all_retired_tables_once_dependencies_are_gone(self):
        self.apply(RETIRE_MIGRATION)
        self.apply(RETIRE_MIGRATION)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename = ANY(%s)",
                (list(LEGACY_TABLES),),
            )
            self.assertEqual(cur.fetchall(), [])
        self.assertIn("RESTRICT", RETIRE_MIGRATION.read_text())


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class EmailTablesMigrationTests(unittest.TestCase):
    """0007 creates/updates email tables, preserves rows, and hardens RLS/grants."""

    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        with cls.conn.cursor() as cur:
            cur.execute("SELECT current_setting('is_superuser')")
            cls.superuser = cur.fetchone()[0] == "on"
        cls.conn.commit()
        if cls.superuser:
            for role in ("anon", "authenticated"):
                with cls.conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                    if cur.fetchone() is None:
                        cur.execute(f"CREATE ROLE {role} NOLOGIN")
            cls.conn.commit()
        cls.roles_ready = cls._have_roles()

    @classmethod
    def _have_roles(cls):
        with cls.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
            return cur.fetchone()[0] == 2

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            for table in EMAIL_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        cls.conn.commit()
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            for table in EMAIL_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            cur.execute("""
                CREATE TABLE foryou_profiles (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    prefs JSONB NOT NULL DEFAULT '{}'::jsonb,
                    opt_in BOOLEAN NOT NULL DEFAULT false,
                    unsubscribe_token TEXT NOT NULL UNIQUE,
                    last_sent_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE TABLE foryou_sent (
                    user_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (user_id, fingerprint)
                );
                CREATE TABLE foryou_digest_claims (
                    user_id TEXT NOT NULL,
                    period_start TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL DEFAULT 'sending',
                    claim_token TEXT NOT NULL,
                    error TEXT,
                    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    finished_at TIMESTAMPTZ,
                    PRIMARY KEY (user_id, period_start)
                );
                CREATE TABLE broadcast_deliveries (
                    campaign TEXT NOT NULL,
                    email TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (campaign, email)
                );
            """)
            if self.roles_ready:
                for table in ("foryou_profiles", "foryou_sent", "foryou_digest_claims", "broadcast_deliveries"):
                    for role in ("anon", "authenticated"):
                        cur.execute(f"GRANT ALL ON TABLE {table} TO {role}")
            cur.execute(
                "INSERT INTO foryou_profiles (user_id, email, unsubscribe_token) "
                "VALUES ('u1', 'a@example.com', 'tok')"
            )
            cur.execute(
                "INSERT INTO foryou_digest_claims (user_id, period_start, status, claim_token) "
                "VALUES ('u1', '1970-01-01T00:00:00Z', 'failed', 'c1')"
            )
            cur.execute(
                "INSERT INTO broadcast_deliveries (campaign, email, status) "
                "VALUES ('camp', 'a@example.com', 'sent')"
            )
        self.conn.commit()

    def apply(self):
        with self.conn.cursor() as cur:
            cur.execute(EMAIL_MIGRATION.read_text())
        self.conn.commit()

    def test_0007_preserves_data_adds_attempts_and_hardens_rls_grants(self):
        self.apply()
        self.apply()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)",
                (list(EMAIL_TABLES),),
            )
            self.assertEqual({r[0] for r in cur.fetchall()}, set(EMAIL_TABLES))
            cur.execute("SELECT count(*) FROM foryou_profiles WHERE user_id = 'u1'")
            self.assertEqual(cur.fetchone()[0], 1)
            cur.execute("SELECT attempts FROM foryou_digest_claims WHERE user_id = 'u1'")
            self.assertEqual(cur.fetchone()[0], 1)
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'broadcast_deliveries' AND column_name IN "
                "('provider', 'provider_message_id', 'delivery_status', 'delivery_detail', 'updated_at')"
            )
            self.assertEqual({r[0] for r in cur.fetchall()}, {
                "provider", "provider_message_id", "delivery_status", "delivery_detail", "updated_at"
            })
            cur.execute(
                "SELECT c.relname, c.relrowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(EMAIL_TABLES),),
            )
            rls = dict(cur.fetchall())
        self.assertEqual(set(rls), set(EMAIL_TABLES))
        self.assertTrue(all(rls.values()), f"RLS missing on {[k for k, v in rls.items() if not v]}")
        if not self.roles_ready:
            self.skipTest("the test database has no anon/authenticated roles to verify")
        with self.conn.cursor() as cur:
            for table in EMAIL_TABLES:
                for role in ("anon", "authenticated"):
                    cur.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", (role, table))
                    self.assertFalse(cur.fetchone()[0], f"{role} still reads {table}")
                cur.execute("SELECT has_table_privilege(current_user, %s, 'SELECT')", (table,))
                self.assertTrue(cur.fetchone()[0])
            cur.execute(
                "SELECT has_sequence_privilege('anon', 'foryou_digest_attempts_id_seq', 'USAGE')"
            )
            self.assertFalse(cur.fetchone()[0])

    def test_0007_is_additive_without_destructive_statements(self):
        sql = EMAIL_MIGRATION.read_text().upper()
        self.assertNotIn("DROP TABLE", sql)
        self.assertNotIn("DELETE FROM", sql)
        self.assertNotIn("TRUNCATE", sql)


if __name__ == "__main__":
    unittest.main()
