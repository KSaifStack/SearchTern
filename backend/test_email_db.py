"""Database-backed tests for digest/broadcast sharing, retries, events, and retention.

Skipped unless ``SEARCHTERN_TEST_DATABASE_URL`` is set. These tests exercise real
Postgres SQL semantics, unlike the faked unit tests in test_foryou/test_broadcast.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg2
import psycopg2.extras

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

import broadcast
import email_schema
import foryou

TEST_DB_URL = os.environ.get("SEARCHTERN_TEST_DATABASE_URL")
TABLES = tuple(reversed(email_schema.TABLES))


class KeepConn:
    """Let tested functions close without closing the shared test connection."""

    def __init__(self, conn):
        self.conn = conn

    def cursor(self, *args, **kwargs):
        return self.conn.cursor(*args, **kwargs)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        pass


@unittest.skipUnless(TEST_DB_URL, "SEARCHTERN_TEST_DATABASE_URL not set")
class EmailDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg2.connect(TEST_DB_URL, connect_timeout=10)

    @classmethod
    def tearDownClass(cls):
        cls._drop_tables()
        cls.conn.close()

    @classmethod
    def _drop_tables(cls):
        with cls.conn.cursor() as cur:
            for table in TABLES:
                cur.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        cls.conn.commit()

    def setUp(self):
        self.conn.rollback()
        self._drop_tables()
        email_schema.ensure_email_tables(self.conn)
        self.conn.commit()
        foryou._tables_ready = False
        broadcast._tables_ready = False

    def apply_profile(self, user_id="u1", email="a@example.com", opt_in=True):
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", side_effect=lambda: KeepConn(self.conn)
        ):
            foryou.upsert_profile(user_id, email, {"roles": ["swe"]}, opt_in)

    def due_rows(self):
        with self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                foryou._DUE_SQL + foryou._DUE_ORDER,
                (foryou._RESEND_AFTER, foryou._CLAIM_LEASE, foryou._FAILED_RETRY),
            )
            return cur.fetchall()

    def test_digest_skips_globally_suppressed_address(self):
        self.apply_profile("u1", "A@Example.com", True)
        self.assertEqual([r["user_id"] for r in self.due_rows()], ["u1"])
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO email_suppressions (email, reason) VALUES ('a@example.com', 'hard_bounce')"
            )
        self.conn.commit()
        self.assertEqual(self.due_rows(), [])
        with self.conn.cursor() as cur:
            cur.execute("DELETE FROM email_suppressions WHERE email = 'a@example.com'")
        self.conn.commit()
        self.assertEqual([r["user_id"] for r in self.due_rows()], ["u1"])

    def test_digest_retry_backoff_is_bounded_and_exhausts(self):
        self.apply_profile("u1", "a@example.com", True)
        period = foryou._EPOCH
        self.assertTrue(foryou.claim_digest(self.conn, "u1", period, "t1"))
        foryou.finish_claim(self.conn, "u1", period, "t1", "failed", "first")
        # Immediate retry is blocked by the first backoff.
        self.assertFalse(foryou.claim_digest(self.conn, "u1", period, "t2"))
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE foryou_digest_claims SET finished_at = now() - interval '7 hours' "
                "WHERE user_id = 'u1'"
            )
        self.conn.commit()
        self.assertTrue(foryou.claim_digest(self.conn, "u1", period, "t2"))
        foryou.finish_claim(self.conn, "u1", period, "t2", "failed", "second")
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE foryou_digest_claims SET finished_at = now() - interval '13 hours' "
                "WHERE user_id = 'u1'"
            )
        self.conn.commit()
        self.assertTrue(foryou.claim_digest(self.conn, "u1", period, "t3"))
        foryou.finish_claim(self.conn, "u1", period, "t3", "failed", "third")
        with self.conn.cursor() as cur:
            cur.execute("SELECT status, attempts FROM foryou_digest_claims WHERE user_id = 'u1'")
            self.assertEqual(cur.fetchone(), ("exhausted", 3))
            cur.execute(
                "UPDATE foryou_digest_claims SET finished_at = now() - interval '100 hours' "
                "WHERE user_id = 'u1'"
            )
        self.conn.commit()
        self.assertFalse(foryou.claim_digest(self.conn, "u1", period, "t4"))
        self.assertEqual(self.due_rows(), [])

    def test_opt_out_and_unsubscribe_delete_profile_and_suppress_globally(self):
        self.apply_profile("u1", "a@example.com", True)
        with self.conn.cursor() as cur:
            cur.execute("SELECT unsubscribe_token FROM foryou_profiles WHERE user_id = 'u1'")
            token = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO email_marketing_consents (email, opted_in) VALUES ('a@example.com', true)"
            )
            cur.execute("INSERT INTO foryou_sent (user_id, fingerprint) VALUES ('u1', 'f1')")
            cur.execute("INSERT INTO foryou_digest_attempts (user_id) VALUES ('u1')")
        self.conn.commit()
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", side_effect=lambda: KeepConn(self.conn)
        ):
            self.assertTrue(foryou.unsubscribe(token))
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM foryou_profiles")
            self.assertEqual(cur.fetchone()[0], 0)
            cur.execute("SELECT reason FROM email_suppressions WHERE email = 'a@example.com'")
            self.assertEqual(cur.fetchone()[0], "unsubscribe")
            cur.execute("SELECT opted_in FROM email_marketing_consents WHERE email = 'a@example.com'")
            self.assertFalse(cur.fetchone()[0])
            for table in ("foryou_sent", "foryou_digest_attempts", "foryou_digest_claims"):
                cur.execute(f"SELECT count(*) FROM {table}")
                self.assertEqual(cur.fetchone()[0], 0, table)

        self.apply_profile("u2", "b@example.com", True)
        self.apply_profile("u2", "b@example.com", False)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM foryou_profiles WHERE user_id = 'u2'")
            self.assertEqual(cur.fetchone()[0], 0)

    def test_retention_cleanup_deletes_old_opted_out_profiles_and_logs(self):
        self.apply_profile("old-out", "old@example.com", True)
        self.apply_profile("old-in", "in@example.com", True)
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE foryou_profiles SET opt_in = false, updated_at = now() - interval '40 days' "
                "WHERE user_id = 'old-out'"
            )
            cur.execute(
                "UPDATE foryou_profiles SET updated_at = now() - interval '40 days' "
                "WHERE user_id = 'old-in'"
            )
            cur.execute("INSERT INTO foryou_sent (user_id, fingerprint, sent_at) "
                        "VALUES ('old-in', 'f1', now() - interval '100 days')")
            cur.execute("INSERT INTO foryou_digest_claims (user_id, period_start, status, claim_token, claimed_at) "
                        "VALUES ('old-in', '1970-01-01', 'failed', 'c', now() - interval '100 days')")
            cur.execute("INSERT INTO foryou_digest_attempts (user_id, attempted_at) "
                        "VALUES ('old-in', now() - interval '100 days')")
            cur.execute("INSERT INTO broadcast_events (provider, event_key, received_at) "
                        "VALUES ('brevo', 'old-event', now() - interval '100 days')")
            cur.execute("INSERT INTO broadcast_deliveries (campaign, email, status, sent_at) "
                        "VALUES ('old-camp', 'old@example.com', 'sent', now() - interval '100 days')")
            cur.execute("INSERT INTO email_marketing_consents (email, opted_in, updated_at) "
                        "VALUES ('old@example.com', false, now() - interval '40 days')")
            cur.execute("INSERT INTO email_suppressions (email, reason, created_at) "
                        "VALUES ('keep@example.com', 'hard_bounce', now() - interval '400 days')")
        self.conn.commit()
        digest_result = foryou.cleanup_retention(self.conn)
        self.assertEqual(digest_result["profiles"], 1)
        self.assertEqual(digest_result["sent"], 1)
        self.assertEqual(digest_result["attempts"], 1)
        broadcast_result = broadcast.cleanup_retention(self.conn)
        self.assertEqual(broadcast_result, {"events": 1, "deliveries": 1, "consents": 1})
        with self.conn.cursor() as cur:
            cur.execute("SELECT user_id FROM foryou_profiles ORDER BY user_id")
            self.assertEqual([r[0] for r in cur.fetchall()], ["old-in"])
            cur.execute("SELECT count(*) FROM email_suppressions WHERE email = 'keep@example.com'")
            self.assertEqual(cur.fetchone()[0], 1)

    def _record(self, campaign, email, status, **kwargs):
        with patch.object(broadcast, "ensure_tables"), patch.object(
            broadcast.read_db, "get_conn", side_effect=lambda: KeepConn(self.conn)
        ):
            broadcast._record_delivery(campaign, email, status, **kwargs)

    def test_webhook_suppresses_dedupes_and_preserves_terminal_status_and_send_race(self):
        # Out-of-order: a terminal bounce stays even after a later delivered event.
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO email_marketing_consents (email, opted_in) VALUES ('a@example.com', true)"
            )
            cur.execute(
                "INSERT INTO broadcast_deliveries "
                "(campaign, email, status, provider, provider_message_id, delivery_status) "
                "VALUES ('c1', 'a@example.com', 'sent', 'brevo', 'm1', 'delivered')"
            )
        self.conn.commit()
        self.assertEqual(
            broadcast.process_provider_event(
                self.conn,
                {"event": "hard_bounce", "email": "a@example.com", "message-id": "m1", "ts": 100},
            ),
            "processed",
        )
        self.conn.commit()
        self.assertEqual(
            broadcast.process_provider_event(
                self.conn,
                {"event": "hard_bounce", "email": "a@example.com", "message-id": "m1", "ts": 100},
            ),
            "duplicate",
        )
        self.assertEqual(
            broadcast.process_provider_event(
                self.conn,
                {"event": "delivered", "email": "a@example.com", "message-id": "m1", "ts": 101},
            ),
            "processed",
        )
        self.conn.commit()
        with self.conn.cursor() as cur:
            cur.execute("SELECT delivery_status FROM broadcast_deliveries WHERE campaign = 'c1'")
            self.assertEqual(cur.fetchone()[0], "bounced")
            cur.execute("SELECT opted_in FROM email_marketing_consents WHERE email = 'a@example.com'")
            self.assertFalse(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM broadcast_events")
            self.assertEqual(cur.fetchone()[0], 2)

        # Send/webhook race: webhook arrives while the row is still 'sending'.
        self._record("c2", "b@example.com", "sending", provider="brevo", delivery_status="pending")
        self.assertEqual(
            broadcast.process_provider_event(
                self.conn,
                {"event": "delivered", "email": "b@example.com", "message-id": "m2", "ts": 200},
            ),
            "processed",
        )
        self.conn.commit()
        self._record(
            "c2", "b@example.com", "sent", provider="brevo",
            provider_message_id="m2", delivery_status="accepted",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT delivery_status, provider_message_id FROM broadcast_deliveries WHERE campaign = 'c2'"
            )
            self.assertEqual(cur.fetchone(), ("delivered", "m2"))

        # A late webhook after the send record is also preserved.
        self._record("c3", "c@example.com", "sending", provider="brevo", delivery_status="pending")
        self._record(
            "c3", "c@example.com", "sent", provider="brevo",
            provider_message_id="m3", delivery_status="accepted",
        )
        self.assertEqual(
            broadcast.process_provider_event(
                self.conn,
                {"event": "complaint", "email": "c@example.com", "message-id": "m3", "ts": 300},
            ),
            "processed",
        )
        self.conn.commit()
        self._record(
            "c3", "c@example.com", "sent", provider="brevo",
            provider_message_id="m3", delivery_status="accepted",
        )
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT delivery_status FROM broadcast_deliveries WHERE campaign = 'c3'"
            )
            self.assertEqual(cur.fetchone()[0], "complaint")


if __name__ == "__main__":
    unittest.main()
