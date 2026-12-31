"""Digest cadence, cross-worker claims, retention, and SMTP safety.

The database is faked: these tests assert the statements the code issues and how
it reacts to their outcomes, not Postgres semantics. No network, no real mail.
"""
import json
import os
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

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
        if sql.lstrip().startswith("SELECT 1 FROM foryou_profiles"):
            self.rows = [(1,)]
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
    def test_interval_is_weekly_for_now(self):
        self.assertEqual(foryou._RESEND_AFTER, "7 days")

    def test_due_query_uses_the_interval(self):
        self.assertIn("last_sent_at < now() - %s::interval", foryou._DUE_SQL)
        self.assertIn("opt_in", foryou._DUE_SQL)

    def test_due_query_skips_active_claims_and_failed_backoff(self):
        self.assertIn("NOT EXISTS", foryou._DUE_SQL)
        self.assertIn("c.status IN ('sent', 'exhausted')", foryou._DUE_SQL)
        self.assertIn("c.claimed_at >= now() - %s::interval", foryou._DUE_SQL)
        self.assertIn("c.finished_at >= now()", foryou._DUE_SQL)
        self.assertIn("GREATEST(c.attempts, 1)", foryou._DUE_SQL)

    def test_due_query_skips_globally_suppressed_addresses(self):
        self.assertIn("FROM email_suppressions", foryou._DUE_SQL)
        self.assertIn("s.email = lower(p.email)", foryou._DUE_SQL)

    def test_never_sent_users_are_queued_first(self):
        self.assertIn("ORDER BY last_sent_at ASC NULLS FIRST", foryou._DUE_ORDER)

    def test_email_copy_does_not_promise_a_daily_email(self):
        subject, text, body, _ = foryou.render_email(
            [({"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertNotIn("daily", subject.lower())
        self.assertNotIn("daily", text.lower())
        self.assertNotIn("every day", body.lower())
        self.assertIn("Weekly", body)
        self.assertIn("weekly", text.lower())
        self.assertNotIn("Every 3 days", body)

    def test_email_uses_the_brand_logo(self):
        _, _, body, _ = foryou.render_email(
            [({"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertIn(f'src="{foryou.SITE_URL}/favicon.png"', body)


class EmailLayoutTests(unittest.TestCase):
    def jobs(self):
        return [
            {"id": 1, "company": "Nvidia", "role": "AI Research Scientist – New Grad", "location": "Santa Clara, CA", "link": "https://x", "date": "0", "category": "Data/ML/AI", "type": "newgrad", "season": "2027"},
            {"id": 2, "company": "Salesforce", "role": "Product Management Intern", "location": "San Francisco, CA", "link": "https://x", "date": "0", "category": "Product/Design", "type": "summer", "season": "2027"},
            {"id": 3, "company": "IBM", "role": "AI Foundations Research Intern", "location": "Cambridge, MA", "link": "https://x", "date": "3", "category": "Data/ML/AI", "type": "summer", "season": "2027"},
        ]

    def test_compact_card_has_summary_badge_cta_and_footer(self):
        matches = [
            (self.jobs()[0], ["AI / Machine Learning", "New grad", "New today"]),
            (self.jobs()[1], ["Product / Design", "Summer internship", "New today"]),
            (self.jobs()[2], ["AI / Machine Learning", "Summer internship"]),
        ]
        prefs = foryou.sanitize_prefs({"roles": ["ai", "swe"], "jobTypes": ["summer", "newgrad"]})
        self.assertEqual(prefs["cadence"], "weekly")
        subject, text, body, _ = foryou.render_email(matches, "token", "weekly", prefs=prefs, total_matches=746)
        self.assertEqual(subject, "AI Research Scientist – New Grad at Nvidia + 2 more")
        self.assertIn("3 new job matches for you. 2 were posted today.", body)
        self.assertIn("New today · New grad 2027 · AI / ML", body)
        self.assertIn("Matches your AI / Machine Learning and new-graduate preferences.", body)
        self.assertIn("View &rarr;", body)
        self.assertIn("Explore all your matches &rarr;", body)
        self.assertNotIn("746", body)
        self.assertIn("You're receiving this because you enabled For You job-match emails.", body)
        self.assertIn("Edit preferences", body)
        self.assertIn("Weekly", body)
        self.assertIn('font-weight:600;">Weekly</span>', body)
        self.assertNotIn("Every 3 days", body)
        self.assertIn("weekly", body)
        self.assertIn("Unsubscribe", body)
        self.assertIn("searchtern.net</a>", body)
        self.assertIn("#FAFAF8", body)
        self.assertIn("max-width:540px", body)
        self.assertIn("prefers-color-scheme: dark", body)
        self.assertIn("Explore all your matches", text)

        _, weekly_text, weekly_body, _ = foryou.render_email(matches, "token", "weekly", prefs=prefs)
        self.assertIn('font-weight:600;">Weekly</span>', weekly_body)
        self.assertIn("Weekly", weekly_text)
        self.assertIn("· weekly", weekly_body)

    def test_normalizes_company_casing_locations_and_req_prefixes(self):
        job = {
            "id": 4, "company": "LYFT", "role": "815003-105:Data Science Intern (Summer 2027)",
            "location": "US, CA, Santa Clara", "link": "https://boards.greenhouse.io/lyft/jobs/1",
            "date": "0", "type": "internship", "season": "searchtern", "category": "Data/ML/AI",
            "visa_sponsor": True, "compensation": "$55/hr",
        }
        _, _, body, _ = foryou.render_email([(job, ["AI / Machine Learning"])], "token")
        self.assertNotIn("815003-105:", body)
        self.assertIn("Lyft · Santa Clara, CA", body)
        self.assertIn("New today · Summer 2027 · AI / ML · H-1B · $55/hr", body)
        self.assertIn("Matches your AI / Machine Learning preference.", body)
        self.assertEqual(foryou._clean_location("Menlo Park, California, United States"), "Menlo Park, CA")
        self.assertEqual(foryou._clean_location("Fremont, CA, United States"), "Fremont, CA")
        self.assertEqual(foryou._clean_location("California San Francisco"), "San Francisco, CA")
        self.assertEqual(foryou._clean_location("New York, NY"), "New York, NY")
        self.assertEqual(foryou._clean_location("New York, New York"), "New York, NY")
        self.assertEqual(foryou._clean_location("Washington, DC"), "Washington, DC")
        self.assertEqual(foryou._clean_location("Washington DC"), "Washington, DC")
        self.assertEqual(foryou._clean_location("New York City"), "New York City")
        self.assertEqual(foryou._clean_role("815003-105:Summer Intern"), "Summer Intern")
        self.assertEqual(foryou._normalize_company("META"), "Meta")
        self.assertEqual(foryou._normalize_company("IBM"), "IBM")


class PreferenceLinkTests(unittest.TestCase):
    """Emails and the unsubscribe page link to /for-you, so the site must serve it."""

    def test_email_links_to_for_you(self):
        _, text, body, _ = foryou.render_email(
            [({"company": "Acme", "role": "SWE Intern", "location": "NYC", "link": "https://x"}, ["SWE"])],
            "token",
        )
        self.assertIn(f"Edit preferences: {FOR_YOU_URL}?", text)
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
        self.assertIn("status = 'skipped'", foryou._CLAIM_SQL)

    def test_a_failed_window_waits_before_it_is_retried(self):
        # One bad address must not be retried on every 15-minute run.
        self.assertIn("status = 'failed'", foryou._CLAIM_SQL)
        self.assertIn("finished_at < now()", foryou._CLAIM_SQL)
        self.assertIn("GREATEST(foryou_digest_claims.attempts, 1)", foryou._CLAIM_SQL)
        self.assertIn("foryou_digest_claims.attempts < %s", foryou._CLAIM_SQL)

    def test_claim_is_a_single_atomic_statement_with_a_lease(self):
        cur = FakeCursor(rows=[])
        foryou.claim_digest(FakeConnection(cur), "user-a", foryou._EPOCH, "tok")
        sql, params = cur.executed[0]
        self.assertIn("ON CONFLICT (user_id, period_start)", sql)
        self.assertIn("RETURNING", sql)
        self.assertEqual(params[0], "user-a")
        self.assertEqual(params[1], foryou._EPOCH)
        self.assertEqual(params[3], foryou._MAX_ATTEMPTS)
        self.assertEqual(params[4], foryou._FAILED_RETRY)
        self.assertEqual(params[5], foryou._CLAIM_LEASE)

    def test_finish_claim_only_closes_its_own_token_and_exhausts_bounded_retries(self):
        cur = FakeCursor()
        foryou.finish_claim(FakeConnection(cur), "user-a", foryou._EPOCH, "tok", "failed", "boom")
        sql, params = cur.executed[0]
        self.assertIn("claim_token = %s", sql)
        self.assertIn("THEN 'exhausted'", sql)
        self.assertEqual(params[0], "failed")
        self.assertEqual(params[1], foryou._MAX_ATTEMPTS)
        self.assertEqual(params[-1], "tok")

    def test_retention_prunes_old_rows_and_opted_out_profiles(self):
        cur = FakeCursor()
        result = foryou.cleanup_retention(FakeConnection(cur))
        first, second, third, fourth = cur.executed
        self.assertIn("DELETE FROM foryou_sent", first[0])
        self.assertEqual(first[1], (foryou._RETENTION,))
        self.assertIn("DELETE FROM foryou_digest_claims", second[0])
        self.assertIn("status <> 'sending'", second[0])
        self.assertIn("DELETE FROM foryou_digest_attempts", third[0])
        self.assertIn("DELETE FROM foryou_profiles", fourth[0])
        self.assertIn("opt_in = false", fourth[0])
        self.assertEqual(fourth[1], (foryou._OPTED_OUT_RETENTION,))
        self.assertEqual(result, {"sent": 3, "claims": 3, "attempts": 3, "profiles": 3})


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
        self.failed_ready = True
        self.profile_active = True

    def claim(self, user_id, period, token, max_attempts, _retry_after, _lease):
        row = self.rows.get((user_id, period))
        reclaimable = (
            row is None
            or row["status"] == "skipped"
            or (row["status"] == "failed" and self.failed_ready
                and row.get("attempts", 1) < max_attempts)
            or (row["status"] == "sending" and self.expired)
        )
        if not reclaimable:
            return False
        attempts = row.get("attempts", 1) if row else 1
        if row and row["status"] == "failed":
            attempts += 1
        self.rows[(user_id, period)] = {"status": "sending", "token": token, "attempts": attempts}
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
            user, period, token, max_attempts, retry_after, lease = params
            won = self.store.claim(user, period, token, max_attempts, retry_after, lease)
            self._rows = [(user,)] if won else []
        elif flat.startswith("SELECT 1 FROM foryou_profiles"):
            self._rows = [(1,)] if self.store.profile_active else []
        elif flat.startswith("DELETE FROM foryou_digest_claims"):
            user, period, token = params
            row = self.store.rows.get((user, period))
            if row and row["token"] == token:
                self.store.rows.pop((user, period), None)
        elif flat.startswith("UPDATE foryou_digest_claims SET status = CASE"):
            status, max_attempts, _status_again, _error, user, period, token = params
            row = self.store.rows.get((user, period))
            if row and row["token"] == token:
                row["status"] = (
                    "exhausted" if status == "failed" and row.get("attempts", 1) >= max_attempts
                    else status
                )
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

    def test_opt_out_after_the_due_snapshot_cancels_send_and_releases_claim(self):
        self.store.profile_active = False
        with patch.object(foryou, "_send") as send:
            self.assertEqual(foryou._deliver_one(self.row(), [self.job()]), "no_match")
        send.assert_not_called()
        self.assertEqual(self.store.rows, {})

    def test_a_sent_window_is_not_reclaimed(self):
        # Both workers read the profile before either write, so both derive the
        # same period key. The sent claim must reject the second worker.
        row = self.row()
        with patch.object(foryou, "_send") as send:
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "sent")
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "claimed_elsewhere")
        send.assert_called_once()

    def test_a_failed_window_is_not_reclaimed_during_backoff(self):
        row = self.row()
        with patch.object(foryou, "_send", side_effect=RuntimeError("550 rejected")):
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "failed")
        self.store.failed_ready = False
        with patch.object(foryou, "_send") as send:
            self.assertEqual(foryou._deliver_one(row, [self.job()]), "claimed_elsewhere")
        send.assert_not_called()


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
        self.assertTrue(msg["Date"])
        self.assertTrue(msg["Message-ID"].endswith("@searchtern.net>"))
        self.assertEqual(msg["List-Unsubscribe"], "<https://unsub>")
        self.assertEqual(msg["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        self.assertEqual(sink["host"], "smtp.example.com")
        self.assertEqual(sink["port"], 587)
        self.assertTrue(sink["tls"])
        self.assertEqual(sink["login"], ("apikey", "super-secret-value"))

    def test_resend_host_uses_https_api_instead_of_smtp(self):
        resp = MagicMock(status_code=200, text='{"id": "ok"}')
        env = {
            "SMTP_HOST": "smtp.resend.com",
            "SMTP_PORT": 465,
            "SMTP_USER": "resend",
            "SMTP_PASSWORD": "re_test_key",
            "DIGEST_FROM": "SearchTern <matches@searchtern.net>",
            "REPLY_TO": "support@searchtern.net",
        }
        with patch.multiple(foryou, **env), patch.object(
            foryou.requests, "post", return_value=resp
        ) as post:
            foryou._send("a@example.com", "Subject", "text", "<p>html</p>", "https://unsub")
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.resend.com/emails")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test_key")
        payload = kwargs["json"]
        self.assertEqual(payload["from"], "SearchTern <matches@searchtern.net>")
        self.assertEqual(payload["to"], ["a@example.com"])
        self.assertEqual(payload["reply_to"], "support@searchtern.net")
        self.assertEqual(payload["subject"], "Subject")
        self.assertEqual(payload["headers"]["List-Unsubscribe"], "<https://unsub>")
        self.assertEqual(payload["headers"]["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_resend_api_error_marks_send_failed(self):
        resp = MagicMock(status_code=422, text='{"message": "invalid"}')
        env = {
            "SMTP_HOST": "smtp.resend.com",
            "SMTP_PORT": 465,
            "SMTP_USER": "resend",
            "SMTP_PASSWORD": "re_test_key",
            "DIGEST_FROM": "SearchTern <matches@searchtern.net>",
            "REPLY_TO": "support@searchtern.net",
        }
        with patch.multiple(foryou, **env), patch.object(
            foryou.requests, "post", return_value=resp
        ):
            with self.assertRaises(RuntimeError):
                foryou._send("a@example.com", "Subject", "text", "<p>html</p>", "https://unsub")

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
        self.assertEqual(foryou.DAILY_MAX, 14)
        self.assertEqual(foryou.sanitize_prefs({"dailyCount": 99})["dailyCount"], foryou.DAILY_MAX)
        self.assertEqual(foryou.sanitize_prefs({"dailyCount": 14})["dailyCount"], 14)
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

    def test_best_matches_prefers_diverse_companies_and_never_triples_one(self):
        def job(company, role, days):
            return {"company": company, "role": role, "location": "NYC", "link": "https://x", "date": str(days)}

        jobs = [
            job("IBM", "AI Intern 1", 0), job("IBM Inc", "AI Intern 2", 0), job("IBM Corporation", "AI Intern 3", 0),
            job("Acme", "SWE Intern", 1), job("Beta", "ML Intern", 2),
        ]
        prefs = foryou.sanitize_prefs({"remoteOk": True})
        matches, total = foryou.best_matches(jobs, prefs, limit=5, with_total=True)
        companies = [j["company"] for j, _ in matches]
        self.assertEqual(total, 5)
        self.assertEqual({c for c in companies if not c.startswith("IBM")}, {"Acme", "Beta"})
        self.assertEqual(sum(1 for c in companies if c.startswith("IBM")), foryou._MAX_PER_COMPANY)
        self.assertIn("Acme", companies)
        self.assertIn("Beta", companies)


class PeriodKeyTests(unittest.TestCase):
    def test_never_sent_users_claim_the_epoch_window(self):
        self.assertEqual(foryou._EPOCH.tzinfo, timezone.utc)
        self.assertEqual(foryou._EPOCH, datetime(1970, 1, 1, tzinfo=timezone.utc))


class DigestSafetyTests(unittest.TestCase):
    """A signup spike must not hammer SMTP, the provider, or the database."""

    DUE3 = [{"user_id": f"u{i}"} for i in (1, 2, 3)]

    def run_digest(self, due, outcomes=None, attempts_24h=0, db_lock=True, clock=None, **attrs):
        data_conn = FakeConnection(FakeCursor(rows=[{"n": attempts_24h}] + list(due)))
        lock_conn = FakeConnection(FakeCursor())
        results = list(outcomes or [])
        delivered = []

        def deliver(row, jobs):
            delivered.append(row["user_id"])
            return results.pop(0) if results else "sent"

        defaults = dict(
            _ENABLED=True, _RATE_PER_SEC=1, _MAX_PER_RUN=100, _DAILY_CAP=100, _MAX_SECONDS=600,
        )
        defaults.update(attrs)
        clock_ctx = patch.object(foryou, "time", side_effect=clock) if clock is not None else nullcontext()
        with patch.multiple(foryou, **defaults), patch.object(
            foryou, "ensure_tables"
        ), patch.object(
            foryou, "cleanup_retention", return_value={"sent": 0, "claims": 0}
        ), patch.object(
            foryou, "_lock_connection", return_value=lock_conn
        ), patch.object(
            foryou, "_acquire_db_lock", return_value=db_lock
        ), patch.object(foryou, "_release_db_lock") as release, patch.object(
            foryou, "_CatalogCandidates", return_value=[]
        ), patch.object(
            foryou.read_db, "get_conn", side_effect=[data_conn]
        ), patch.object(foryou, "_deliver_one", side_effect=deliver        ), patch.object(
            foryou, "sleep"
        ) as sleep, patch.object(foryou, "smtp_configured", return_value=True), clock_ctx:
            result = foryou.send_daily_digests()
        self.last_lock_conn = lock_conn
        return result, delivered, sleep, release

    def test_kill_switch_stops_all_digest_sends(self):
        with patch.object(foryou, "_ENABLED", False), patch.object(foryou.read_db, "get_conn") as conn:
            result = foryou.send_daily_digests()
        self.assertEqual(result["skipped"], "digest disabled")
        conn.assert_not_called()

    def test_an_acquired_lock_is_released_and_its_connection_closed(self):
        result, _, _, release = self.run_digest(self.DUE3)
        self.assertEqual(result["sent"], 3)
        self.assertEqual(release.call_count, 1)
        self.assertTrue(self.last_lock_conn.closed)

    def test_run_lock_is_released_if_closing_the_lock_connection_raises(self):
        class BadConn(FakeConnection):
            def close(self):
                super().close()
                raise RuntimeError("boom")

        with patch.multiple(
            foryou, _ENABLED=True, _RATE_PER_SEC=1, _MAX_PER_RUN=100,
            _DAILY_CAP=100, _MAX_SECONDS=600,
        ), patch.object(
            foryou, "_lock_connection", return_value=BadConn(FakeCursor())
        ), patch.object(
            foryou, "_acquire_db_lock", return_value=False
        ), patch.object(foryou, "smtp_configured", return_value=True):
            with self.assertRaises(RuntimeError):
                foryou.send_daily_digests()
        self.assertTrue(foryou._run_lock.acquire(blocking=False))
        foryou._run_lock.release()

    def test_rate_zero_disables_sleep(self):
        result, delivered, sleep, _ = self.run_digest(self.DUE3, _RATE_PER_SEC=0)
        self.assertEqual(result["sent"], 3)
        self.assertEqual(len(delivered), 3)
        sleep.assert_not_called()

    def test_no_match_after_a_send_is_not_paced_again(self):
        result, _, sleep, _ = self.run_digest(
            self.DUE3, outcomes=["sent", "no_match", "no_match"]
        )
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["no_match"], 2)
        self.assertEqual(len(sleep.call_args_list), 1)

    def test_a_second_worker_skips_while_a_run_is_active(self):
        result, delivered, _, release = self.run_digest(self.DUE3, db_lock=False)
        self.assertEqual(result["skipped"], "already running")
        self.assertEqual(delivered, [])
        release.assert_not_called()

    def test_lock_connection_is_autocommit(self):
        class Conn:
            pass

        conn = Conn()
        with patch.object(foryou.psycopg2, "connect", return_value=conn):
            got = foryou._lock_connection()
        self.assertIs(got, conn)
        self.assertTrue(conn.autocommit)

    def test_sends_are_paced_by_the_rate_limit(self):
        result, delivered, sleep, _ = self.run_digest(self.DUE3, _RATE_PER_SEC=2)
        self.assertEqual(result["sent"], 3)
        self.assertEqual(delivered, ["u1", "u2", "u3"])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5, 0.5])

    def test_per_run_limit_leaves_the_rest_due(self):
        result, delivered, _, _ = self.run_digest(self.DUE3, _MAX_PER_RUN=2)
        self.assertEqual(result["sent"], 2)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["deferred"], 1)
        self.assertEqual(delivered, ["u1", "u2"])

    def test_no_match_checks_also_count_toward_the_per_run_limit(self):
        result, _, sleep, _ = self.run_digest(
            self.DUE3, outcomes=["no_match"] * 3, _MAX_PER_RUN=2
        )
        self.assertEqual(result["no_match"], 2)
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(result["deferred"], 1)
        sleep.assert_not_called()

    def test_time_budget_stops_the_run(self):
        result, delivered, _, _ = self.run_digest(self.DUE3, clock=[0, 0, 9999])
        self.assertEqual(result["aborted"], "time budget")
        self.assertEqual(len(delivered), 1)
        self.assertEqual(result["deferred"], 2)

    def test_daily_cap_reached_skips_the_run(self):
        result, delivered, _, _ = self.run_digest([], attempts_24h=100, _DAILY_CAP=100)
        self.assertEqual(result["skipped"], "daily cap reached")
        self.assertEqual(result["attempts_24h"], 100)
        self.assertEqual(delivered, [])

    def test_daily_cap_room_limits_the_batch(self):
        result, delivered, _, _ = self.run_digest(self.DUE3, attempts_24h=99, _DAILY_CAP=100)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["deferred"], 2)
        self.assertEqual(delivered, ["u1"])

    def test_repeated_failures_abort_the_run(self):
        due = [{"user_id": f"u{i}"} for i in range(10)]
        result, delivered, _, _ = self.run_digest(due, outcomes=["failed"] * 10)
        self.assertEqual(result["failed"], 5)
        self.assertEqual(result["attempts"], 5)
        self.assertEqual(result["deferred"], 5)
        self.assertEqual(result["aborted"], "too many failures")
        self.assertEqual(len(delivered), 5)


class ProfileDeletionTests(unittest.TestCase):
    def test_opt_out_deletes_profile_and_digest_history(self):
        cur = FakeCursor()
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", return_value=FakeConnection(cur)
        ):
            foryou.upsert_profile("user-a", "a@example.com", {"roles": ["swe"]}, False)
        sqls = [sql for sql, _ in cur.executed]
        self.assertTrue(any("DELETE FROM foryou_profiles" in s for s in sqls))
        self.assertTrue(any("DELETE FROM foryou_digest_claims" in s for s in sqls))
        self.assertTrue(any("DELETE FROM foryou_digest_attempts" in s for s in sqls))
        self.assertTrue(any("DELETE FROM foryou_sent" in s for s in sqls))
        self.assertFalse(any("INSERT INTO foryou_profiles" in s for s in sqls))

    def test_opt_in_upserts_profile(self):
        cur = FakeCursor()
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", return_value=FakeConnection(cur)
        ):
            foryou.upsert_profile("user-a", "a@example.com", {}, True)
        self.assertIn("INSERT INTO foryou_profiles", cur.executed[0][0])
        self.assertTrue(cur.executed[0][1][3])
        self.assertTrue(any(
            "DELETE FROM email_suppressions" in sql and "reason = 'unsubscribe'" in sql
            for sql, _ in cur.executed
        ))

    def test_unsubscribe_deletes_profile_and_suppresses_globally(self):
        cur = FakeCursor(rows=[("user-a", "A@Example.com")])
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", return_value=FakeConnection(cur)
        ):
            self.assertTrue(foryou.unsubscribe("tok"))
        sqls = [sql for sql, _ in cur.executed]
        self.assertTrue(any("DELETE FROM foryou_profiles WHERE unsubscribe_token" in s for s in sqls))
        self.assertTrue(any("INSERT INTO email_suppressions" in s for s in sqls))
        self.assertTrue(any("UPDATE email_marketing_consents" in s for s in sqls))

    def test_unsubscribe_of_missing_token_returns_false(self):
        cur = FakeCursor(rows=[])
        with patch.object(foryou, "ensure_tables"), patch.object(
            foryou.read_db, "get_conn", return_value=FakeConnection(cur)
        ):
            self.assertFalse(foryou.unsubscribe("missing"))


class ApiAuthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)
        self.headers = {"X-API-Key": api.API_KEY}
        limiter = patch.object(api.limiter, "enabled", False)
        limiter.start()
        self.addCleanup(limiter.stop)

    def test_profile_requires_a_session_when_supabase_is_configured(self):
        with patch.object(api, "_supabase_configured", return_value=True):
            response = self.client.put(
                "/foryou/profile",
                headers=self.headers,
                json={"user_id": "u1", "email": "a@example.com", "opt_in": False, "prefs": {}},
            )
        self.assertEqual(response.status_code, 401)

    def test_profile_requires_a_verified_session_email(self):
        with patch.object(api, "_supabase_configured", return_value=True), patch.object(
            api, "enforce_signin", return_value=None
        ), patch.object(api.foryou, "upsert_profile") as upsert:
            response = self.client.put(
                "/foryou/profile",
                headers=self.headers,
                json={"user_id": "u1", "email": "a@example.com", "opt_in": True, "prefs": {}},
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("no email", response.json()["detail"].lower())
        upsert.assert_not_called()

    def test_profile_opt_out_is_allowed_without_a_session_email(self):
        with patch.object(api, "_supabase_configured", return_value=True), patch.object(
            api, "enforce_signin", return_value=None
        ), patch.object(api.foryou, "upsert_profile") as upsert:
            response = self.client.put(
                "/foryou/profile",
                headers=self.headers,
                json={"user_id": "u1", "opt_in": False, "prefs": {}},
            )
        self.assertEqual(response.status_code, 200)
        upsert.assert_called_once()
        self.assertFalse(upsert.call_args.args[3])

    def test_profile_uses_verified_email_and_never_body_email(self):
        with patch.object(api, "_supabase_configured", return_value=True), patch.object(
            api, "enforce_signin", return_value="verified@example.com"
        ), patch.object(api.foryou, "digest_enabled", return_value=False), patch.object(
            api.foryou, "upsert_profile"
        ) as upsert:
            response = self.client.put(
                "/foryou/profile",
                headers=self.headers,
                json={
                    "user_id": "u1",
                    "email": "attacker@example.com",
                    "opt_in": False,
                    "prefs": {"roles": ["swe"]},
                },
            )
        self.assertEqual(response.status_code, 200)
        upsert.assert_called_once()
        args = upsert.call_args.args
        self.assertEqual(args[0], "u1")
        self.assertEqual(args[1], "verified@example.com")
        self.assertFalse(args[3])

    def test_digest_trigger_rejects_missing_or_public_key_only(self):
        with patch.object(api, "DIGEST_TRIGGER_SECRET", "trigger-secret"), patch.object(
            api.foryou, "send_daily_digests"
        ) as run:
            response = self.client.post("/foryou/digest/run", headers=self.headers)
        self.assertEqual(response.status_code, 401)
        run.assert_not_called()

    def test_digest_trigger_rejects_wrong_secret(self):
        with patch.object(api, "DIGEST_TRIGGER_SECRET", "trigger-secret"), patch.object(
            api.foryou, "send_daily_digests"
        ) as run:
            response = self.client.post(
                "/foryou/digest/run", headers={"X-Digest-Secret": "wrong"}
            )
        self.assertEqual(response.status_code, 401)
        run.assert_not_called()

    def test_digest_trigger_accepts_server_secret_header(self):
        with patch.object(api, "DIGEST_TRIGGER_SECRET", "trigger-secret"), patch.object(
            api.foryou, "send_daily_digests", return_value={"sent": 0}
        ) as run:
            response = self.client.post(
                "/foryou/digest/run", headers={"X-Digest-Secret": "trigger-secret"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"result": {"sent": 0}})
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
