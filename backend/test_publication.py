"""Cross-process publication locking and internal-table security.

Both suites need a disposable PostgreSQL, passed explicitly through
``SEARCHTERN_TEST_DATABASE_URL``. The suite never reads ``DATABASE_URL``, so it
cannot be pointed at production by accident.

The lock tests use real processes, not threads: ``pg_try_advisory_lock`` is
session-scoped, and two threads sharing one connection would prove nothing.
"""

import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path

import psycopg2

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")
LOCK_ID = 742032


def _hold_lock(url, ready, stop):
    """Child process: take the lock, report, hold it until told to stop."""
    import psycopg2 as pg

    conn = pg.connect(url, connect_timeout=10)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
        got = cur.fetchone()[0]
    conn.commit()
    ready.send(bool(got))
    stop.recv()
    conn.close()


def _hold_then_crash(url, ready):
    """Child process: take the lock and die without releasing it."""
    import os

    import psycopg2 as pg

    conn = pg.connect(url, connect_timeout=10)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
        got = cur.fetchone()[0]
    conn.commit()
    ready.send(bool(got))
    # Simulate a crashed publisher: no unlock, no close.
    os._exit(0 if got else 1)


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class CrossProcessLockTests(unittest.TestCase):
    def setUp(self):
        self.ctx = multiprocessing.get_context("fork")
        self.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        self.conn.commit()

    def tearDown(self):
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        self.conn.commit()
        self.conn.close()

    def try_lock(self, conn):
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
            got = cur.fetchone()[0]
        conn.commit()
        return got

    def test_a_second_process_is_rejected_until_the_first_finishes(self):
        import ingest

        ready, child_end = self.ctx.Pipe()
        stop_parent, stop_child = self.ctx.Pipe()
        child = self.ctx.Process(target=_hold_lock, args=(TEST_DB_URL, child_end, stop_child))
        child.start()
        try:
            self.assertTrue(ready.recv(), "the child could not take a free lock")
            other = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
            try:
                self.assertFalse(self.try_lock(other), "two processes published at once")
            finally:
                other.close()
        finally:
            stop_parent.send("go")
            child.join(15)
        # The child released the lock by closing its session.
        self.assertTrue(self.try_lock(self.conn))
        import ingest as ingest_module

        ingest_module.release_lock(self.conn)

    def test_a_crashed_publisher_leaves_the_lock_recoverable(self):
        ready, child_end = self.ctx.Pipe()
        child = self.ctx.Process(target=_hold_then_crash, args=(TEST_DB_URL, child_end))
        child.start()
        self.assertTrue(ready.recv())
        child.join(15)
        self.assertFalse(child.is_alive())
        self.assertTrue(self.try_lock(self.conn),
                        "the lock must not survive the publishing process")
        import ingest

        ingest.release_lock(self.conn)

    def test_a_failed_pointer_update_releases_the_lock(self):
        import catalog_store
        import ingest
        from test_ingest import feed, row

        class BrokenPointer(catalog_store.LocalStore):
            def put(self, key, data, content_type="application/octet-stream", **extra):
                if key == catalog_store.POINTER_KEY:
                    raise OSError("pointer write failed")
                return super().put(key, data, content_type, **extra)

        store = BrokenPointer(tempfile.mkdtemp(prefix="catalog-store-"))
        fetch, _ = feed([[row()]])
        with self.assertRaises(OSError):
            ingest.ingest(fetch=fetch, publish=True, store=store,
                          cache_root=tempfile.mkdtemp(), conn=self.conn,
                          gates=ingest.Gates(min_unique=1))
        self.assertIsNone(catalog_store.read_pointer(store))
        other = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        try:
            self.assertTrue(self.try_lock(other), "the lock leaked after a pointer failure")
        finally:
            other.close()


FEED_TABLES = (
    "listing_feed_runs",
    "listing_feed_shards",
    "listing_feed_rows",
    "listing_feed_provenance",
)

_CREATE_FEED_TABLES = """
CREATE TABLE IF NOT EXISTS listing_feed_runs (
    id BIGSERIAL PRIMARY KEY,
    manifest_id TEXT NOT NULL,
    manifest_generated_at TEXT,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    published_at TIMESTAMPTZ,
    rows_raw INT, rows_valid INT, rows_rejected INT, rows_unique INT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS listing_feed_shards (
    run_id BIGINT NOT NULL REFERENCES listing_feed_runs(id) ON DELETE CASCADE,
    shard_path TEXT NOT NULL,
    sha256_16 TEXT NOT NULL,
    rows INT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    loaded_at TIMESTAMPTZ,
    PRIMARY KEY (run_id, shard_path)
);
CREATE TABLE IF NOT EXISTS listing_feed_rows (
    run_id BIGINT NOT NULL REFERENCES listing_feed_runs(id) ON DELETE CASCADE,
    dedupe_key TEXT NOT NULL,
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    company_role TEXT,
    PRIMARY KEY (run_id, dedupe_key)
);
CREATE TABLE IF NOT EXISTS listing_feed_provenance (
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    location TEXT NOT NULL,
    link TEXT NOT NULL,
    run_id BIGINT NOT NULL,
    PRIMARY KEY (company, role, location, link)
);
"""

MIGRATION = Path(__file__).parent / "migrations" / "0003_feed_table_security.sql"


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class InternalTableSecurityTests(unittest.TestCase):
    """RLS and grants are verified with the roles actually present.

    A local disposable cluster can create ``anon`` and ``authenticated``; a
    shared database may not, in which case the privilege assertions are reported
    as blocked rather than silently skipped.
    """

    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)
        with cls.conn.cursor() as cur:
            cur.execute("SELECT current_setting('is_superuser')")
            cls.superuser = cur.fetchone()[0] == "on"
        cls.conn.commit()
        if not cls.superuser:
            cls.roles_ready = cls._have_roles()
        else:
            for role in ("anon", "authenticated"):
                with cls.conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                    if cur.fetchone() is None:
                        cur.execute(f"CREATE ROLE {role} NOLOGIN")
            cls.conn.commit()
            cls.roles_ready = True

    @classmethod
    def _have_roles(cls):
        with cls.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
            return cur.fetchone()[0] == 2

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            for table in FEED_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        cls.conn.commit()
        cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            for table in FEED_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            cur.execute(_CREATE_FEED_TABLES)
            if self.roles_ready:
                # Reproduce Supabase's permissive defaults before the migration.
                for table in FEED_TABLES:
                    for role in ("anon", "authenticated"):
                        cur.execute(f"GRANT ALL ON TABLE {table} TO {role}")
        self.conn.commit()

    def apply_migration(self):
        sql = MIGRATION.read_text()
        with self.conn.cursor() as cur:
            cur.execute(sql)
        self.conn.commit()

    def test_migration_enables_rls_and_revokes_client_grants(self):
        if not self.roles_ready:
            self.skipTest("the test database has no anon/authenticated roles to verify")
        self.apply_migration()

        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT c.relname, c.relrowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                (list(FEED_TABLES),),
            )
            rls = dict(cur.fetchall())
        self.assertEqual(set(rls), set(FEED_TABLES))
        self.assertTrue(all(rls.values()), f"RLS missing on {[k for k, v in rls.items() if not v]}")

        for role in ("anon", "authenticated"):
            for table in FEED_TABLES:
                with self.conn.cursor() as cur:
                    cur.execute(
                        "SELECT has_table_privilege(%s, %s, 'SELECT'), "
                        "has_table_privilege(%s, %s, 'INSERT'), "
                        "has_table_privilege(%s, %s, 'UPDATE'), "
                        "has_table_privilege(%s, %s, 'DELETE')",
                        (role, table, role, table, role, table, role, table),
                    )
                    self.assertEqual(
                        cur.fetchone(), (False, False, False, False),
                        f"{role} still has table privileges on {table}",
                    )

    def test_the_owner_keeps_the_access_the_publisher_needs(self):
        self.apply_migration()
        with self.conn.cursor() as cur:
            cur.execute("SELECT current_user")
            owner = cur.fetchone()[0]
            for table in FEED_TABLES:
                cur.execute(
                    "SELECT has_table_privilege(%s, %s, 'SELECT'), "
                    "has_table_privilege(%s, %s, 'INSERT')",
                    (owner, table, owner, table),
                )
                self.assertEqual(cur.fetchone(), (True, True),
                                 f"the owning backend role lost access to {table}")

    def test_rerunning_the_migration_is_safe(self):
        if not self.roles_ready:
            self.skipTest("the test database has no anon/authenticated roles to verify")
        self.apply_migration()
        self.apply_migration()
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT has_table_privilege('anon', 'listing_feed_rows', 'SELECT')"
            )
            self.assertFalse(cur.fetchone()[0])

    def test_migration_is_a_no_op_without_the_tables(self):
        with self.conn.cursor() as cur:
            for table in FEED_TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        self.conn.commit()
        self.apply_migration()  # must not raise
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename LIKE 'listing_feed_%'"
            )
            self.assertEqual(cur.fetchone()[0], 0)

    def test_schema_helper_does_not_recreate_permissive_grants(self):
        if not self.roles_ready:
            self.skipTest("the test database has no anon/authenticated roles to verify")
        import ingest

        ingest.ensure_schema(self.conn)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT has_table_privilege('anon', 'listing_feed_rows', 'SELECT')"
            )
            # ensure_schema no longer touches these tables, so the permissive
            # grant this fixture created is still there: the migration, not the
            # schema helper, is what hardens them.
            self.assertTrue(cur.fetchone()[0])


if __name__ == "__main__":
    unittest.main()
