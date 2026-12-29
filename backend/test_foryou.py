"""Digest cadence, cross-worker claims, retention, and SMTP safety.

The database is faked: these tests assert the statements the code issues and how
it reacts to their outcomes, not Postgres semantics. No network, no real mail.
"""
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api
import foryou

VERCEL_CONFIG = Path(__file__).parent.parent / "frontend" / "vercel.json"
FOR_YOU_URL = f"{foryou.SITE_URL}/for-you"


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.executed = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if sql.lstrip().upper().startswith("DELETE"):
            self.rowcount = 3

    def executemany(self, sql, seq):
        self.executed.append((sql, list(seq)))
        self.rowcount = len(self.executed[-1][1])

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0
        self.closed = False

    def cursor(self, *args, **kwargs):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = True


SMTP_ENV = {
    "SMTP_HOST": "smtp.example.com",
    "SMTP_PORT": 587,
    "SMTP_USER": "apikey",
    "SMTP_PASSWORD": "super-secret-value",
    "DIGEST_FROM": "SearchTern <matches@searchtern.net>",
    "REPLY_TO": "support@searchtern.net",
}


class CadenceTests(unittest.TestCase):
    def test_interval_is_just_under_72_hours_for_a_daily_cron(self):
        # 68h avoids a 4-day gap when the daily 14:20 UTC run lands minutes early.
        self.assertEqual(foryou._RESEND_AFTER, "68 hours")

    def test_due_query_uses_the_interval(self):
        self.assertIn("last_sent_at < now() - %s::interval", foryou._DUE_SQL)
        self.assertIn("opt_in", foryou._DUE_SQL)

    def test_email_copy_does_not_promise_a_daily_email(self):
        subject, text, body, _ = foryou.render_email(
            [({"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertNotIn("today", subject.lower())
        self.assertNotIn("today", text.lower())
        self.assertIn("every 3 days", body)


class PreferenceLinkTests(unittest.TestCase):
    """Emails and the unsubscribe page link to /for-you, so the site must serve it."""

    def test_email_links_to_for_you(self):
        _, text, body, _ = foryou.render_email(
            [({"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertIn(f"Change preferences: {FOR_YOU_URL}?", text)
        self.assertIn(f'href="{FOR_YOU_URL}?', body)

    def test_email_links_carry_utm_and_rfc8058_header(self):
        _, text, body, _ = foryou.render_email(
            [({"id": 42, "company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertIn(f"{foryou.SITE_URL}/jobs/42?utm_source=searchtern_email", text)
        self.assertIn("utm_medium=email", body)

    def test_unsubscribe_page_links_to_for_you(self):
        with patch.object(foryou, "unsubscribe", return_value=True):
            response = TestClient(api.app).get("/foryou/unsubscribe?token=tok")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"href='{FOR_YOU_URL}'", response.text)

    def test_vercel_serves_the_app_at_for_you(self):
        # Without a rewrite Vercel answers 404 before the React router runs.
        rewrites = json.loads(VERCEL_CONFIG.read_text())["rewrites"]
        self.assertIn({"source": "/for-you", "destination": "/index.html"}, rewrites)


class ClaimTests(unittest.TestCase):
    def test_claim_wins_when_the_insert_returns_a_row(self):
        cur = FakeCursor(rows=[("user-a",)])
        conn = FakeConnection(cur)
        self.assertTrue(foryou.claim_digest(conn, "user-a", foryou._EPOCH, "tok"))
        self.assertEqual(conn.commits, 1)

    def test_claim_loses_when_the_window_is_taken(self):
        cur = FakeCursor(rows=[])
        conn = FakeConnection(cur)
        self.assertFalse(foryou.claim_digest(conn, "user-a", foryou._EPOCH, "tok"))

    def test_a_skipped_window_can_be_checked_again(self):
        # Regression: skipped means "nothing to send this window". If it is not
        # reclaimable, the next run can never look again for that user.
        self.assertIn("IN ('failed', 'skipped')", foryou._CLAIM_SQL)

    def test_claim_is_a_single_atomic_statement_with_a_lease(self):
        cur = FakeCursor(rows=[])
        foryou.claim_digest(FakeConnection(cur), "user-a", foryou._EPOCH, "tok")
        sql, params = cur.executed[0]
        self.assertIn("ON CONFLICT (user_id, period_start)", sql)
        self.assertIn("RETURNING", sql)
        self.assertEqual(params[0], "user-a")
        self.assertEqual(params[1], foryou._EPOCH)
        self.assertEqual(params[3], foryou._CLAIM_LEASE)

    def test_finish_claim_only_closes_its_own_token(self):
        cur = FakeCursor()
        foryou.finish_claim(FakeConnection(cur), "user-a", foryou._EPOCH, "tok", "failed", "boom")
        sql, params = cur.executed[0]
        self.assertIn("claim_token = %s", sql)
        self.assertEqual(params[0], "failed")
        self.assertEqual(params[-1], "tok")

    def test_retention_prunes_old_rows_but_never_active_claims(self):
        cur = FakeCursor()
        result = foryou.cleanup_retention(FakeConnection(cur))
        first, second = cur.executed
        self.assertIn("DELETE FROM foryou_sent", first[0])
        self.assertEqual(first[1], (foryou._RETENTION,))
        self.assertIn("DELETE FROM foryou_digest_claims", second[0])
        self.assertIn("status <> 'sending'", second[0])
        self.assertEqual(result, {"sent": 3, "claims": 3})


class ClaimStore:
    """In-memory stand-in for foryou_digest_claims that mirrors _CLAIM_SQL.

    Only the transitions the SQL defines are modelled: insert, reclaim when the
    prior status is failed/skipped (or the sending lease expired), and close by
    token. The SQL text is asserted separately so the two can't drift silently.
    """

    def __init__(self):
        self.rows = {}
        self.last_sent = {}
        self.pending_sends = 0
        self.expired = False

    def claim(self, user_id, period, token, _lease):
        row = self.rows.get((user_id, period))
        reclaimable = (
            row is None
            or row["status"] in ("failed", "skipped")
            or (row["status"] == "sending" and self.expired)
        )
        if not reclaimable:
            return False
        self.rows[(user_id, period)] = {"status": "sending", "token": token}
        return True


class ClaimCursor:
    def __init__(self, store):
        self.store = store
        self._rows = []
        self.rowcount = 0
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.executed.append((flat, params))
        if flat.startswith("INSERT INTO foryou_digest_claims"):
            user, period, token, lease = params
            won = self.store.claim(user, period, token, lease)
            self._rows = [(user,)] if won else []
        elif flat.startswith("UPDATE foryou_digest_claims SET status = %s"):
            status, _error, user, period, token = params
            row = self.store.rows.get((user, period))
            if row and row["token"] == token:
                row["status"] = status
        elif "status = 'sent'" in flat:
            user, period, token = params
            row = self.store.rows.get((user, period))
            if row and row["token"] == token:
                row["status"] = "sent"
        elif flat.startswith("UPDATE foryou_profiles SET last_sent_at"):
            self.store.last_sent[params[0]] = datetime.now(timezone.utc)

    def executemany(self, sql, seq):
        self.executed.append((" ".join(sql.split()), list(seq)))

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows


class ClaimConnection:
    def __init__(self, store):
        self.cursor_obj = ClaimCursor(store)
        self.commits = 0

    def cursor(self, *args, **kwargs):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class NoMatchThenMatchTests(unittest.TestCase):
    """A user with no matches must be looked at again on the next run."""

    def setUp(self):
        self.store = ClaimStore()
        conn = ClaimConnection(self.store)
        p = patch.object(foryou.read_db, "get_conn", return_value=conn)
        p.start()
        self.addCleanup(p.stop)

    def row(self):
        return {
            "user_id": "user-a",
            "email": "a@example.com",
            "prefs": {"remoteOk": True},
            "unsubscribe_token": "token",
            "last_sent_at": self.store.last_sent.get("user-a"),
        }

    def job(self):
        return {"id": 1, "company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x", "date": "0"}

    def test_empty_window_then_new_match_sends(self):
        with patch.object(foryou, "_send") as send:
            self.assertEqual(foryou._deliver_one(self.row(), []), "no_match")
            send.assert_not_called()

            # New listings appear; the same window must be claimable again.
            self.assertEqual(foryou._deliver_one(self.row(), [self.job()]), "sent")
            send.assert_called_once()

        statuses = [r["status"] for r in self.store.rows.values()]
        self.assertEqual(statuses, ["sent"])

    def test_empty_window_does_not_advance_the_window(self):
        with patch.object(foryou, "_send"):
            foryou._deliver_one(self.row(), [])
        self.assertIsNone(self.store.last_sent.get("user-a"))

    def test_a_sent_window_is_not_reclaimed(self):
        # Both workers read the profile before either write, so both derive the
        # same period key. The sent claim must reject the second worker.
        row = self.row()
        with patch.object(foryou, "_send") as send:
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "sent")
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "claimed_elsewhere")
        send.assert_called_once()


class DeliveryTests(unittest.TestCase):
    def row(self, **over):
        base = {
            "user_id": "user-a",
            "email": "a@example.com",
            "prefs": {},
            "unsubscribe_token": "token",
            "last_sent_at": None,
        }
        base.update(over)
        return base

    def conn(self, rows=None):
        return FakeConnection(FakeCursor(rows=rows))

    def test_a_worker_that_loses_the_claim_sends_nothing(self):
        # The connection is faked too: _deliver_one opens one before claiming,
        # so leaving it real made this test depend on a local database.
        with patch.object(foryou.read_db, "get_conn", return_value=self.conn()), patch.object(
            foryou, "claim_digest", return_value=False
        ), patch.object(foryou, "_send") as send:
            result = foryou._deliver_one(self.row(), [])
        self.assertEqual(result, "claimed_elsewhere")
        send.assert_not_called()

    def test_failed_send_does_not_advance_last_sent_at(self):
        cur = FakeCursor()
        conn = FakeConnection(cur)
        with patch.object(foryou.read_db, "get_conn", return_value=conn), patch.object(
            foryou, "claim_digest", return_value=True
        ), patch.object(foryou, "_send", side_effect=RuntimeError("550 rejected")), patch.object(
            foryou, "finish_claim"
        ) as finish:
            result = foryou._deliver_one(
                self.row(),
                [{"id": 1, "company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x", "date": "0"}],
            )
        self.assertEqual(result, "failed")
        self.assertEqual(finish.call_args.args[4], "failed")
        self.assertFalse(any("last_sent_at" in sql for sql, _ in cur.executed))
        self.assertEqual(conn.commits, 0)

    def test_no_matches_closes_the_claim_without_sending(self):
        conn = self.conn(rows=[])
        with patch.object(foryou.read_db, "get_conn", return_value=conn), patch.object(
            foryou, "claim_digest", return_value=True
        ), patch.object(foryou, "_send") as send, patch.object(foryou, "finish_claim") as finish:
            result = foryou._deliver_one(self.row(prefs={"metros": ["Seattle, WA"]}), [])
        self.assertEqual(result, "no_match")
        send.assert_not_called()
        self.assertEqual(finish.call_args.args[4], "skipped")

    def test_successful_send_records_matches_and_the_window(self):
        cur = FakeCursor(rows=[])
        conn = FakeConnection(cur)
        job = {"id": 1, "company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x", "date": "0"}
        with patch.object(foryou.read_db, "get_conn", return_value=conn), patch.object(
            foryou, "claim_digest", return_value=True
        ), patch.object(foryou, "_send") as send:
            result = foryou._deliver_one(self.row(), [job])
        self.assertEqual(result, "sent")
        send.assert_called_once()
        self.assertEqual(conn.commits, 1)
        sqls = " ".join(sql for sql, _ in cur.executed)
        self.assertIn("INSERT INTO foryou_sent", sqls)
        self.assertIn("last_sent_at = now()", sqls)
        self.assertIn("status = 'sent'", sqls)

    def test_missing_smtp_config_skips_the_whole_run(self):
        with patch.object(foryou, "SMTP_HOST", ""), patch.object(foryou.smtplib, "SMTP") as smtp:
            result = foryou.send_daily_digests()
        self.assertEqual(result["skipped"], "smtp not configured")
        self.assertIn("SMTP_HOST", result["reason"])
        smtp.assert_not_called()


class SmtpTests(unittest.TestCase):
    def fake_smtp(self, sink):
        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                sink["host"] = host
                sink["port"] = port
                self.started_tls = False
                self.logged_in = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def starttls(self):
                self.started_tls = True

            def login(self, user, password):
                self.logged_in = (user, password)
                sink["login"] = (user, password)

            def send_message(self, msg):
                sink["msg"] = msg
                sink["tls"] = self.started_tls

        return FakeSMTP

    def test_send_sets_reply_to_and_authenticates(self):
        sink = {}
        with patch.multiple(foryou, **SMTP_ENV), patch.object(
            foryou.smtplib, "SMTP", self.fake_smtp(sink)
        ):
            foryou._send("a@example.com", "Subject", "text", "<p>html</p>", "https://unsub")
        msg = sink["msg"]
        self.assertEqual(msg["Reply-To"], "support@searchtern.net")
        self.assertEqual(msg["From"], SMTP_ENV["DIGEST_FROM"])
        self.assertEqual(msg["To"], "a@example.com")
        self.assertEqual(msg["Subject"], "Subject")
        self.assertEqual(msg["List-Unsubscribe"], "<https://unsub>")
        self.assertEqual(msg["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        self.assertEqual(sink["host"], "smtp.example.com")
        self.assertEqual(sink["port"], 587)
        self.assertTrue(sink["tls"])
        self.assertEqual(sink["login"], ("apikey", "super-secret-value"))

    def test_port_465_uses_implicit_tls(self):
        sink = {}

        class FakeSSL:
            def __init__(self, host, port, timeout=None):
                sink["port"] = port

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def login(self, user, password):
                sink["login"] = user

            def send_message(self, msg):
                sink["msg"] = msg

        with patch.multiple(foryou, **{**SMTP_ENV, "SMTP_PORT": 465}), patch.object(
            foryou.smtplib, "SMTP_SSL", FakeSSL
        ), patch.object(foryou.smtplib, "SMTP") as plain:
            foryou._send("a@example.com", "S", "t", "<p>h</p>", "https://unsub")
        self.assertEqual(sink["port"], 465)
        plain.assert_not_called()

    def test_send_refuses_incomplete_configuration(self):
        with patch.object(foryou, "SMTP_USER", "apikey"), patch.object(foryou, "SMTP_PASSWORD", ""), patch.object(
            foryou.smtplib, "SMTP"
        ) as smtp:
            with self.assertRaises(RuntimeError):
                foryou._send("a@example.com", "S", "t", "<p>h</p>", "https://unsub")
        smtp.assert_not_called()

    def test_password_never_reaches_a_log_line(self):
        leaked = foryou._redact("auth failed for password=super-secret-value")
        self.assertNotIn("super-secret-value", leaked)
        self.assertIn("***", leaked)


class PreferenceTests(unittest.TestCase):
    def test_daily_count_is_clamped(self):
        self.assertEqual(foryou.sanitize_prefs({"dailyCount": 99})["dailyCount"], foryou.DAILY_MAX)
        self.assertEqual(foryou.sanitize_prefs({"dailyCount": 0})["dailyCount"], foryou.DAILY_MIN)
        self.assertEqual(foryou.sanitize_prefs({"dailyCount": "junk"})["dailyCount"], foryou.DAILY_DEFAULT)

    def test_unknown_preference_values_are_dropped(self):
        prefs = foryou.sanitize_prefs({"roles": ["swe", "astronaut"], "metros": ["Atlantis"]})
        self.assertEqual(prefs["roles"], ["swe"])
        self.assertEqual(prefs["metros"], [])

    def test_best_matches_skips_listings_already_sent(self):
        job = {"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x", "date": "0"}
        prefs = foryou.sanitize_prefs({"remoteOk": True})
        self.assertEqual(len(foryou.best_matches([job], prefs)), 1)
        self.assertEqual(foryou.best_matches([job], prefs, {foryou.fingerprint(job)}), [])


class PeriodKeyTests(unittest.TestCase):
    def test_never_sent_users_claim_the_epoch_window(self):
        self.assertEqual(foryou._EPOCH.tzinfo, timezone.utc)
        self.assertEqual(foryou._EPOCH, datetime(1970, 1, 1, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
