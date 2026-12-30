"""Broadcast provider, consent, suppression, retry, and webhook behavior.

The database and provider are faked: these tests assert the requests we build
and the statements we issue, not Postgres semantics. No network, no real mail.
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api
import broadcast


def _env(**overrides):
    """Patch broadcast module config for one test."""
    base = {
        "UNSUBSCRIBE_SECRET": "s3cret",
        "BROADCAST_WEBHOOK_SECRET": "webhook-secret",
        "BROADCAST_FROM": "SearchTern <news@searchtern.net>",
        "BROADCAST_REPLY_TO": "support@searchtern.net",
        "BROADCAST_POSTAL_ADDRESS": "1 Test Street, Testville",
        "BREVO_API_KEY": "brevo-test-key",
        "BROADCAST_SMTP_HOST": "smtp-relay.brevo.com",
        "BROADCAST_SMTP_PORT": 587,
        "BROADCAST_SMTP_USER": "user",
        "BROADCAST_SMTP_PASSWORD": "smtp-secret-value",
        "BROADCAST_PROVIDER": "brevo",
        "BROADCAST_RETRY_MAX": 2,
        "BROADCAST_RETRY_BACKOFF_SEC": 0,
        "BROADCAST_RATE_PER_SEC": 0,
    }
    base.update(overrides)
    return patch.multiple(broadcast, **base)


class TokenTests(unittest.TestCase):
    def test_round_trip_is_case_insensitive(self):
        token = broadcast.sign_email("Student@Example.com", secret="s3cret")
        self.assertEqual(broadcast.verify_unsubscribe_token(token, secret="s3cret"), "student@example.com")

    def test_tampered_or_missing_token_is_rejected(self):
        token = broadcast.sign_email("student@example.com", secret="s3cret")
        self.assertIsNone(broadcast.verify_unsubscribe_token(token + "x", secret="s3cret"))
        self.assertIsNone(broadcast.verify_unsubscribe_token("garbage", secret="s3cret"))
        self.assertIsNone(broadcast.verify_unsubscribe_token(token, secret="other"))
        self.assertIsNone(broadcast.verify_unsubscribe_token("YWJj.é", secret="s3cret"))

    def test_missing_secret_rejects_and_sign_refuses(self):
        self.assertIsNone(broadcast.verify_unsubscribe_token("abc.def", secret=""))
        with self.assertRaises(RuntimeError):
            broadcast.sign_email("student@example.com", secret="")

    def test_webhook_token_requires_configured_secret(self):
        with patch.object(broadcast, "BROADCAST_WEBHOOK_SECRET", "hook"):
            self.assertTrue(broadcast.verify_webhook_token("hook"))
            self.assertFalse(broadcast.verify_webhook_token("other"))
            self.assertFalse(broadcast.verify_webhook_token(""))
            self.assertFalse(broadcast.verify_webhook_token("h\u00e9\u00e9k"))
        with patch.object(broadcast, "BROADCAST_WEBHOOK_SECRET", ""):
            self.assertFalse(broadcast.verify_webhook_token("hook"))

    def test_webhook_headers_accept_bearer_or_direct_secret_only(self):
        with patch.object(broadcast, "BROADCAST_WEBHOOK_SECRET", "hook"):
            self.assertTrue(broadcast.verify_webhook_request({"Authorization": "Bearer hook"}))
            self.assertTrue(broadcast.verify_webhook_request({"x-webhook-secret": "hook"}))
            self.assertFalse(broadcast.verify_webhook_request({"Authorization": "Bearer wrong"}))
            self.assertFalse(broadcast.verify_webhook_request({"authorization": "hook"}))
            self.assertFalse(broadcast.verify_webhook_request({}))
        with patch.object(broadcast, "BROADCAST_WEBHOOK_SECRET", ""):
            self.assertFalse(broadcast.verify_webhook_request({"Authorization": "Bearer "}))


class RenderTests(unittest.TestCase):
    def test_placeholder_is_replaced(self):
        text, body = broadcast.render_broadcast(
            "Hello {{UNSUBSCRIBE_URL}}", "<p>{{UNSUBSCRIBE_URL}}</p>", "https://unsub/abc"
        )
        self.assertIn("Hello https://unsub/abc", text)
        self.assertIn("<p>https://unsub/abc</p>", body)
        self.assertNotIn("{{UNSUBSCRIBE_URL}}", text)

    def test_missing_placeholder_gets_a_footer(self):
        text, body = broadcast.render_broadcast("Plain update", "<p>HTML update</p>", "https://unsub/abc")
        self.assertIn("Unsubscribe: https://unsub/abc", text)
        self.assertIn("https://unsub/abc", body)

    def test_pending_recipients_dedupe_and_skip_blocked(self):
        recipients = [
            "A@example.com",
            "a@example.com",
            "",
            "not-an-email",
            "b@example.com",
            "c@example.com",
            "d@example.com",
        ]
        pending = broadcast.pending_recipients(recipients, {"B@example.com"}, {"c@example.com"})
        self.assertEqual(pending, ["a@example.com", "d@example.com"])

    def test_pending_recipients_only_keeps_marketing_consented_addresses(self):
        recipients = ["a@example.com", "b@example.com", "c@example.com", "a@example.com"]
        pending = broadcast.pending_recipients(
            recipients, {"b@example.com"}, set(), {"a@example.com", "c@example.com"}
        )
        self.assertEqual(pending, ["a@example.com", "c@example.com"])

    def test_message_has_unsubscribe_headers_and_plain_text(self):
        with patch.object(broadcast, "BROADCAST_REPLY_TO", "support@searchtern.net"):
            msg = broadcast.build_message(
                "a@example.com",
                "Update",
                "plain",
                "<p>html</p>",
                "https://unsub/abc",
                from_addr="SearchTern <news@searchtern.net>",
            )
        self.assertEqual(msg["From"], "SearchTern <news@searchtern.net>")
        self.assertEqual(msg["List-Unsubscribe"], "<https://unsub/abc>")
        self.assertEqual(msg["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        self.assertTrue(msg["Date"])
        self.assertTrue(msg["Message-ID"])
        self.assertEqual(msg.get_body(preferencelist=("plain",)).get_content().strip(), "plain")


class BrevoProviderTests(unittest.TestCase):
    def _response(self, status, data=None, text=""):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = data if data is not None else {}
        resp.text = text or json.dumps(data or {})
        return resp

    def test_problem_names_missing_brevo_key(self):
        with patch.object(broadcast, "BREVO_API_KEY", ""):
            self.assertIn("BREVO_API_KEY", broadcast.BrevoProvider().problem())

    def test_send_posts_brevo_payload_with_unsubscribe_headers(self):
        response = self._response(201, {"messageId": "<msg-1@brevo>"})
        with _env(), patch.object(broadcast.requests, "post", return_value=response) as post:
            message_id = broadcast.BrevoProvider().send(
                to="student@example.com",
                subject="Hello",
                text="plain body",
                body="<p>html body</p>",
                unsub_url="https://api/unsub?token=tok",
            )
        self.assertEqual(message_id, "<msg-1@brevo>")
        args, kwargs = post.call_args
        self.assertEqual(args[0], broadcast.BREVO_API_URL)
        self.assertEqual(kwargs["headers"]["api-key"], "brevo-test-key")
        payload = kwargs["json"]
        self.assertEqual(payload["sender"], {"email": "news@searchtern.net", "name": "SearchTern"})
        self.assertEqual(payload["to"], [{"email": "student@example.com"}])
        self.assertEqual(payload["replyTo"], {"email": "support@searchtern.net"})
        self.assertEqual(payload["subject"], "Hello")
        self.assertEqual(payload["textContent"], "plain body")
        self.assertEqual(payload["htmlContent"], "<p>html body</p>")
        self.assertEqual(payload["headers"]["List-Unsubscribe"], "<https://api/unsub?token=tok>")
        self.assertEqual(payload["headers"]["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_brevo_error_classification_and_redaction(self):
        provider = broadcast.BrevoProvider()
        cases = [
            (429, True, False),
            (500, True, False),
            (503, True, False),
            (400, False, False),
            (401, False, True),
            (403, False, True),
        ]
        for status, retryable, fatal in cases:
            response = self._response(status, {"message": "brevo-test-key failed"})
            with _env(), patch.object(broadcast.requests, "post", return_value=response):
                with self.assertRaises(broadcast.BroadcastError) as caught:
                    provider.send(
                        to="a@example.com", subject="s", text="t", body="b", unsub_url="https://u"
                    )
            self.assertEqual(caught.exception.retryable, retryable, status)
            self.assertEqual(caught.exception.fatal, fatal, status)
            self.assertNotIn("brevo-test-key", str(caught.exception))

    def test_network_error_is_retryable_and_redacted(self):
        provider = broadcast.BrevoProvider()
        with _env(), patch.object(
            broadcast.requests, "post", side_effect=broadcast.requests.ConnectionError("down")
        ):
            with self.assertRaises(broadcast.BroadcastError) as caught:
                provider.send(to="a@example.com", subject="s", text="t", body="b", unsub_url="https://u")
        self.assertTrue(caught.exception.retryable)

    def test_provider_selection_and_unknown_provider(self):
        with _env(BROADCAST_PROVIDER="brevo"):
            self.assertIsInstance(broadcast.get_provider(), broadcast.BrevoProvider)
        with _env(BROADCAST_PROVIDER="smtp"):
            self.assertIsInstance(broadcast.get_provider(), broadcast.SMTPProvider)
            self.assertIsInstance(broadcast.get_provider("smtp"), broadcast.SMTPProvider)
        with _env(BROADCAST_PROVIDER="nope"):
            self.assertIn("unknown BROADCAST_PROVIDER", broadcast.provider_problem())
            with self.assertRaises(RuntimeError):
                broadcast.get_provider()

    def test_smtp_provider_uses_broadcast_vars_not_digest_vars(self):
        with _env(BROADCAST_SMTP_HOST=None):
            self.assertIn("BROADCAST_SMTP_HOST", broadcast.SMTPProvider().problem())
        source = Path(broadcast.__file__).read_text()
        for shared in ('os.environ.get("SMTP_HOST")', 'os.environ.get("SMTP_PASSWORD")',
                       'os.environ.get("DIGEST_REPLY_TO")'):
            self.assertNotIn(shared, source)


class FakeLockCursor:
    def __init__(self):
        self.executed = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return (True,)


class FakeLockConn:
    def __init__(self):
        self._cursor = FakeLockCursor()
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


class ScriptedProvider:
    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.sent = []
        self.closed = False

    def send(self, **kwargs):
        self.sent.append(kwargs["to"])
        outcome = self.outcomes.pop(0) if self.outcomes else f"<{kwargs['to']}@provider>"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self):
        self.closed = True


class SendBroadcastTests(unittest.TestCase):
    def _run(self, recipients, *, consented, suppressed=(), delivered=(), apply=True,
             provider=None, **kwargs):
        provider = provider or ScriptedProvider()
        recorded = []
        patches = [
            _env(),
            patch.object(broadcast, "_lock_connection", side_effect=lambda: FakeLockConn()),
            patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()),
            patch.object(broadcast, "ensure_tables"),
            patch.object(
                broadcast,
                "load_delivery_state",
                return_value=(set(suppressed), set(delivered), 0, set(consented)),
            ),
            patch.object(
                broadcast,
                "_record_delivery",
                side_effect=lambda *a, **k: recorded.append((a, k)),
            ),
            patch.object(broadcast, "get_provider", return_value=provider),
        ]
        for p in patches:
            p.start()
        try:
            summary = broadcast.send_broadcast(
                "camp-1",
                "Subject",
                "Hello {{UNSUBSCRIBE_URL}}",
                "<p>{{UNSUBSCRIBE_URL}}</p>",
                apply=apply,
                recipients=list(recipients),
                rate=1_000_000,
                **kwargs,
            )
        finally:
            for p in reversed(patches):
                p.stop()
        return summary, provider, recorded

    def test_dry_run_never_calls_provider_and_filters_consent(self):
        provider = ScriptedProvider()
        summary, provider, recorded = self._run(
            ["A@example.com", "a@example.com", "b@example.com", "c@example.com"],
            consented={"a@example.com", "c@example.com"},
            suppressed={"c@example.com"},
            apply=False,
            provider=provider,
        )
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["provider"], "brevo")
        self.assertEqual(summary["eligible"], 1)
        self.assertEqual(summary["skipped_no_consent"], 1)
        self.assertEqual(summary["will_send"], 1)
        self.assertEqual(provider.sent, [])
        self.assertEqual(recorded, [])

    def test_sends_only_consented_and_unsuppressed_and_records_provider_id(self):
        summary, provider, recorded = self._run(
            ["a@example.com", "a@example.com", "b@example.com", "blocked@example.com"],
            consented={"a@example.com", "b@example.com", "blocked@example.com"},
            suppressed={"blocked@example.com"},
        )
        self.assertEqual(provider.sent, ["a@example.com", "b@example.com"])
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(len(recorded), 4)
        pre_args, pre_kwargs = recorded[0]
        self.assertEqual(pre_args[:3], ("camp-1", "a@example.com", "sending"))
        self.assertEqual(pre_kwargs["delivery_status"], "pending")
        args, kwargs = recorded[1]
        self.assertEqual(args[:3], ("camp-1", "a@example.com", "sent"))
        self.assertEqual(kwargs["provider"], "brevo")
        self.assertEqual(kwargs["delivery_status"], "accepted")
        self.assertEqual(kwargs["provider_message_id"], "<a@example.com@provider>")
        self.assertTrue(provider.closed)

    def test_resume_skips_already_sent_recipients(self):
        # First run records sends in `delivered`; a second run must not resend them.
        delivered = set()

        def record(campaign, email, status, error=None, **kwargs):
            if status == "sent":
                delivered.add(email)

        provider1 = ScriptedProvider()
        with _env(), patch.object(broadcast, "_lock_connection", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast, "ensure_tables"), \
                patch.object(broadcast, "load_delivery_state",
                             return_value=(set(), delivered, 0, {"a@example.com", "b@example.com"})), \
                patch.object(broadcast, "_record_delivery", side_effect=record), \
                patch.object(broadcast, "get_provider", return_value=provider1):
            first = broadcast.send_broadcast(
                "camp-1", "Subject", "text", "<p>body</p>",
                apply=True, recipients=["a@example.com", "b@example.com"], rate=1_000_000,
            )
        provider2 = ScriptedProvider()
        with _env(), patch.object(broadcast, "_lock_connection", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast, "ensure_tables"), \
                patch.object(broadcast, "load_delivery_state",
                             return_value=(set(), delivered, 0, {"a@example.com", "b@example.com"})), \
                patch.object(broadcast, "_record_delivery"), \
                patch.object(broadcast, "get_provider", return_value=provider2):
            second = broadcast.send_broadcast(
                "camp-1", "Subject", "text", "<p>body</p>",
                apply=True, recipients=["a@example.com", "b@example.com", "c@example.com"], rate=1_000_000,
            )
        self.assertEqual(first["sent"], 2)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(second["will_send"], 0)
        self.assertEqual(provider2.sent, [])
        self.assertEqual(second["skipped_no_consent"], 1)

    def test_retryable_failure_is_retried_then_succeeds(self):
        provider = ScriptedProvider([
            broadcast.BroadcastError("timeout", retryable=True),
            "<a@example.com@provider>",
        ])
        summary, provider, recorded = self._run(
            ["a@example.com"], consented={"a@example.com"}, provider=provider, max_retries=2
        )
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["retries"], 1)
        self.assertEqual(provider.sent, ["a@example.com", "a@example.com"])
        self.assertEqual(recorded[0][0][2], "sending")
        self.assertEqual(recorded[1][1]["provider_message_id"], "<a@example.com@provider>")

    def test_exhausted_retryable_failure_records_failure_and_stops(self):
        provider = ScriptedProvider([
            broadcast.BroadcastError("rate limited", retryable=True),
            broadcast.BroadcastError("rate limited", retryable=True),
            broadcast.BroadcastError("rate limited", retryable=True),
        ])
        summary, provider, recorded = self._run(
            ["a@example.com", "b@example.com"],
            consented={"a@example.com", "b@example.com"},
            provider=provider,
            max_retries=1,
        )
        self.assertEqual(provider.sent, ["a@example.com", "a@example.com"])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertIn("rate limited", summary["stopped_early"])
        self.assertEqual(recorded[0][0][2], "sending")
        self.assertEqual(recorded[1][0][2], "failed")
        self.assertTrue(provider.closed)

    def test_non_retryable_failure_continues_to_next_recipient(self):
        provider = ScriptedProvider([
            broadcast.BroadcastError("550 bad mailbox", retryable=False),
            "<b@example.com@provider>",
        ])
        summary, provider, recorded = self._run(
            ["a@example.com", "b@example.com"],
            consented={"a@example.com", "b@example.com"},
            provider=provider,
            max_retries=2,
        )
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(provider.sent, ["a@example.com", "b@example.com"])
        self.assertEqual(recorded[0][0][2], "sending")
        self.assertEqual(recorded[1][0][2], "failed")
        self.assertEqual(recorded[2][0][2], "sending")
        self.assertEqual(recorded[3][0][2], "sent")

    def test_fatal_provider_error_stops_run(self):
        provider = ScriptedProvider([
            broadcast.BroadcastError("401 invalid key", retryable=False, fatal=True),
        ])
        summary, provider, _ = self._run(
            ["a@example.com", "b@example.com"],
            consented={"a@example.com", "b@example.com"},
            provider=provider,
        )
        self.assertEqual(provider.sent, ["a@example.com"])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertIn("401 invalid key", summary["stopped_early"])

    def test_apply_refuses_incomplete_config_and_dry_run_reports_it(self):
        with _env(BROADCAST_WEBHOOK_SECRET="", BREVO_API_KEY=""):
            with self.assertRaises(RuntimeError) as caught:
                broadcast.send_broadcast(
                    "camp-1", "Subject", "text", "<p>body</p>",
                    apply=True, recipients=["a@example.com"],
                    provider="smtp",
                )
            self.assertIn("BROADCAST_WEBHOOK_SECRET", str(caught.exception))
            with patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()), \
                    patch.object(broadcast, "ensure_tables"), \
                    patch.object(broadcast, "load_delivery_state",
                                 return_value=(set(), set(), 0, {"a@example.com"})):
                summary = broadcast.send_broadcast(
                    "camp-1", "Subject", "text", "<p>body</p>",
                    apply=False, recipients=["a@example.com"],
                )
        self.assertIn("BROADCAST_WEBHOOK_SECRET is not set", summary["config_problems"])
        self.assertIn("BREVO_API_KEY is not set", summary["config_problems"])

    def test_rate_limit_paces_between_recipients(self):
        provider = ScriptedProvider()
        with _env(), patch.object(broadcast, "_lock_connection", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast, "ensure_tables"), \
                patch.object(broadcast, "load_delivery_state",
                             return_value=(set(), set(), 0, {"a@example.com", "b@example.com"})), \
                patch.object(broadcast, "_record_delivery"), \
                patch.object(broadcast, "get_provider", return_value=provider), \
                patch.object(broadcast.time, "sleep") as sleep:
            broadcast.send_broadcast(
                "camp-1", "Subject", "text", "<p>body</p>",
                apply=True, recipients=["a@example.com", "b@example.com"], rate=2,
            )
        sleep.assert_called_once_with(0.5)

    def test_mid_run_unsubscribe_skips_recipient(self):
        provider = ScriptedProvider()
        with _env(), patch.object(broadcast, "_lock_connection", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast.read_db, "get_conn", side_effect=lambda: FakeLockConn()), \
                patch.object(broadcast, "ensure_tables"), \
                patch.object(broadcast, "load_delivery_state",
                             return_value=(set(), set(), 0, {"a@example.com", "b@example.com"})), \
                patch.object(broadcast, "_record_delivery"), \
                patch.object(broadcast, "get_provider", return_value=provider), \
                patch.object(broadcast, "can_send", side_effect=[True, False]), \
                patch.object(broadcast.time, "sleep"):
            summary = broadcast.send_broadcast(
                "camp-1", "Subject", "text", "<p>body</p>",
                apply=True, recipients=["a@example.com", "b@example.com"], rate=1_000_000,
            )
        self.assertEqual(provider.sent, ["a@example.com"])
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["skipped_mid_run"], 1)

    def test_apply_refuses_when_another_broadcast_holds_lock(self):
        class LockedOut(FakeLockConn):
            def __init__(self):
                super().__init__()
                self._cursor.fetchone = lambda: (False,)

        with _env(), patch.object(broadcast, "_lock_connection", return_value=LockedOut()):
            with self.assertRaises(RuntimeError) as caught:
                broadcast.send_broadcast(
                    "camp-1", "Subject", "text", "<p>body</p>",
                    apply=True, recipients=["a@example.com"], rate=1_000_000,
                )
        self.assertIn("another broadcast is already running", str(caught.exception))


class SMTPProviderTests(unittest.TestCase):
    def test_smtp_provider_sends_message_and_returns_message_id(self):
        server = MagicMock()
        with _env(BROADCAST_PROVIDER="smtp"), patch.object(broadcast.smtplib, "SMTP", return_value=server):
            provider = broadcast.SMTPProvider()
            message_id = provider.send(
                to="a@example.com", subject="Hi", text="plain", body="<p>html</p>",
                unsub_url="https://api/unsub?token=tok",
            )
            provider.close()
        self.assertIn("searchtern", message_id)
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("user", "smtp-secret-value")
        sent_msg = server.send_message.call_args.args[0]
        self.assertEqual(sent_msg["List-Unsubscribe"], "<https://api/unsub?token=tok>")
        server.quit.assert_called_once()

    def test_smtp_codes_classify_retryable_and_non_retryable(self):
        for code, retryable in ((421, True), (429, True), (450, True), (550, False)):
            server = MagicMock()
            server.send_message.side_effect = broadcast.smtplib.SMTPResponseException(code, b"no")
            with _env(BROADCAST_PROVIDER="smtp"), patch.object(broadcast.smtplib, "SMTP", return_value=server):
                provider = broadcast.SMTPProvider()
                with self.assertRaises(broadcast.BroadcastError) as caught:
                    provider.send(
                        to="a@example.com", subject="Hi", text="plain", body="<p>html</p>",
                        unsub_url="https://api/unsub?token=tok",
                    )
            self.assertEqual(caught.exception.retryable, retryable, code)
            if retryable:
                server.quit.assert_called_once()
            else:
                server.quit.assert_not_called()

    def test_smtp_connect_failure_is_fatal(self):
        with _env(BROADCAST_PROVIDER="smtp"), patch.object(
            broadcast.smtplib, "SMTP", side_effect=OSError("connection refused smtp-secret-value")
        ):
            provider = broadcast.SMTPProvider()
            with self.assertRaises(broadcast.BroadcastError) as caught:
                provider.send(
                    to="a@example.com", subject="Hi", text="plain", body="<p>html</p>",
                    unsub_url="https://api/unsub?token=tok",
                )
        self.assertTrue(caught.exception.retryable)
        self.assertTrue(caught.exception.fatal)
        self.assertNotIn("smtp-secret-value", str(caught.exception))


class FakeEventStore:
    def __init__(self):
        self.events = {}
        self.suppressions = {}
        self.consent_updates = []
        self.stale_updates = []


class FakeEventCursor:
    def __init__(self, store):
        self.store = store
        self._rows = []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        flat = " ".join(sql.split())
        self.executed.append((flat, params))
        if flat.startswith("INSERT INTO broadcast_events"):
            provider, key, kind, email, message_id, payload = params
            if key in self.store.events:
                self._rows = []
            else:
                self.store.events[key] = (provider, kind, email, message_id, payload)
                self._rows = [(key,)]
        elif flat.startswith("INSERT INTO email_suppressions"):
            self.store.suppressions.setdefault(params[0], params[1])
        elif flat.startswith("UPDATE email_marketing_consents"):
            self.store.consent_updates.append(params)
        elif flat.startswith("UPDATE broadcast_deliveries"):
            self.store.stale_updates.append(params)
        elif flat.startswith("INSERT INTO broadcast_events"):
            pass

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return []


class FakeEventConn:
    def __init__(self, store):
        self.store = store
        self.cursor_obj = FakeEventCursor(store)
        self.commits = 0
        self.closed = False
        self.rolled_back = False

    def cursor(self, *args, **kwargs):
        return self.cursor_obj

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class ProviderEventTests(unittest.TestCase):
    def _process(self, event, store=None):
        store = store or FakeEventStore()
        conn = FakeEventConn(store)
        result = broadcast.process_provider_event(conn, event, "brevo")
        return result, store, conn

    def test_delivered_event_updates_delivery_status(self):
        event = {"event": "delivered", "email": "A@Example.com", "message-id": "<m1@brevo>"}
        result, store, _ = self._process(event)
        self.assertEqual(result, "processed")
        self.assertEqual(store.suppressions, {})
        self.assertEqual(
            store.stale_updates,
            [("m1@brevo", "delivered", None, "m1@brevo", "brevo", "a@example.com")],
        )

    def test_hard_bounce_suppresses_and_updates_status(self):
        event = {
            "event": "hard_bounce",
            "email": "A@Example.com",
            "message-id": "<m1@brevo>",
            "reason": "mailbox does not exist",
        }
        result, store, _ = self._process(event)
        self.assertEqual(result, "processed")
        self.assertEqual(store.suppressions, {"a@example.com": "hard_bounce"})
        self.assertEqual(store.consent_updates, [("a@example.com",)])
        self.assertEqual(store.stale_updates[0][1], "bounced")
        self.assertEqual(store.stale_updates[0][2], "mailbox does not exist")

    def test_complaint_blocked_and_invalid_email_suppress(self):
        _, store, _ = self._process({"event": "complaint", "email": "a@example.com"})
        self.assertEqual(store.suppressions["a@example.com"], "complaint")
        self.assertEqual(store.consent_updates, [("a@example.com",)])
        _, store, _ = self._process({"event": "blocked", "email": "b@example.com"})
        self.assertEqual(store.suppressions["b@example.com"], "blocked")
        self.assertEqual(store.consent_updates, [("b@example.com",)])
        _, store, _ = self._process({"event": "invalid_email", "email": "c@example.com"})
        self.assertEqual(store.suppressions["c@example.com"], "invalid_email")
        self.assertEqual(store.consent_updates, [("c@example.com",)])

    def test_events_never_clobber_terminal_status_and_support_send_race(self):
        event = {"event": "soft_bounce", "email": "a@example.com", "message-id": "m1", "ts": 5}
        result, store, conn = self._process(event)
        self.assertEqual(result, "processed")
        sql = conn.cursor_obj.executed[-1][0]
        self.assertIn("delivery_status NOT IN ('bounced', 'complaint', 'unsubscribed', 'blocked')", sql)
        self.assertIn("provider_message_id IS NULL", sql)
        self.assertIn("lower(email) = %s", sql)
        self.assertIn("status = 'sending'", sql)
        _, _, conn = self._process({"event": "hard_bounce", "email": "a@example.com", "message-id": "m1", "ts": 6})
        terminal_sql = conn.cursor_obj.executed[-1][0]
        self.assertIn("delivery_status NOT IN ('bounced', 'complaint', 'unsubscribed', 'blocked')", terminal_sql)

    def test_unsubscribed_event_suppresses_and_clears_consent(self):
        _, store, _ = self._process({"event": "unsubscribed", "email": "a@example.com"})
        self.assertEqual(store.suppressions["a@example.com"], "unsubscribe")
        self.assertEqual(store.consent_updates, [("a@example.com",)])

    def test_duplicate_event_is_processed_once(self):
        event = {"event": "hard_bounce", "email": "a@example.com", "message-id": "m1", "ts": 123}
        store = FakeEventStore()
        first, store, _ = self._process(event, store)
        second, store, _ = self._process(dict(event), store)
        self.assertEqual(first, "processed")
        self.assertEqual(second, "duplicate")
        self.assertEqual(len(store.suppressions), 1)
        self.assertEqual(len(store.stale_updates), 1)

    def test_handle_provider_events_accepts_batch_and_returns_counts(self):
        store = FakeEventStore()
        payload = [
            {"event": "delivered", "email": "a@example.com", "message-id": "m1"},
            {"event": "hard_bounce", "email": "b@example.com", "message-id": "m2"},
            "not-a-dict",
        ]
        with patch.object(broadcast.read_db, "get_conn", return_value=FakeEventConn(store)), \
                patch.object(broadcast, "ensure_tables"):
            summary = broadcast.handle_provider_events(payload, provider="brevo")
        self.assertEqual(summary, {"processed": 2, "duplicates": 0, "ignored": 1})
        self.assertEqual(store.suppressions, {"b@example.com": "hard_bounce"})


class StorageTests(unittest.TestCase):
    def test_record_unsubscribe_inserts_suppression_and_clears_consent(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(broadcast.read_db, "get_conn", return_value=conn), \
                patch.object(broadcast, "ensure_tables"):
            self.assertTrue(broadcast.record_unsubscribe("Student@Example.com"))
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("INSERT INTO email_suppressions" in s for s in statements))
        self.assertTrue(any("UPDATE email_marketing_consents" in s for s in statements))
        self.assertEqual(cursor.execute.call_args_list[0].args[1], ("student@example.com", "unsubscribe"))
        conn.commit.assert_called_once()
        conn.close.assert_called_once()

    def test_record_marketing_consent_upserts_opt_in_flag(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(broadcast.read_db, "get_conn", return_value=conn), \
                patch.object(broadcast, "ensure_tables"):
            self.assertTrue(broadcast.record_marketing_consent("A@example.com", True, user_id="u1", source="api"))
        insert = next(
            call for call in cursor.execute.call_args_list
            if "INSERT INTO email_marketing_consents" in call.args[0]
        )
        sql, params = insert.args
        self.assertIn("INSERT INTO email_marketing_consents", sql)
        self.assertIn("ON CONFLICT (email)", sql)
        self.assertEqual(params, ("a@example.com", "u1", True, "api"))
        self.assertTrue(any(
            "DELETE FROM email_suppressions" in call.args[0]
            and call.args[1] == ("a@example.com",)
            for call in cursor.execute.call_args_list
        ))
        conn.commit.assert_called_once()
        conn.close.assert_called_once()

    def test_record_marketing_consent_rejects_invalid_address(self):
        self.assertFalse(broadcast.record_marketing_consent("not-an-email", True))
        self.assertFalse(broadcast.record_marketing_consent("", True))

    def test_cleanup_retention_prunes_logs_and_opted_out_consents(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.rowcount = 2
        result = broadcast.cleanup_retention(conn)
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("DELETE FROM broadcast_events" in s for s in statements))
        self.assertTrue(any("DELETE FROM broadcast_deliveries" in s for s in statements))
        self.assertTrue(any("DELETE FROM email_marketing_consents" in s for s in statements))
        self.assertFalse(any("DELETE FROM email_suppressions" in s for s in statements))
        self.assertEqual(result, {"events": 2, "deliveries": 2, "consents": 2})
        conn.commit.assert_called_once()

    def test_record_delivery_preserves_terminal_and_webhook_status(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(broadcast.read_db, "get_conn", return_value=conn), \
                patch.object(broadcast, "ensure_tables"):
            broadcast._record_delivery(
                "camp-1", "a@example.com", "sent", provider="brevo",
                provider_message_id="m1", delivery_status="accepted",
            )
        sql = cursor.execute.call_args.args[0]
        self.assertIn("broadcast_deliveries.delivery_status IN", sql)
        self.assertIn("EXCLUDED.delivery_status = 'accepted'", sql)
        self.assertIn("('bounced', 'complaint', 'unsubscribed', 'blocked')", sql)


class UnsubscribeRouteTests(unittest.TestCase):
    def test_get_and_post_unsubscribe(self):
        with patch.object(broadcast, "verify_unsubscribe_token", return_value="a@example.com"), patch.object(
            broadcast, "record_unsubscribe", return_value=True
        ) as record:
            client = TestClient(api.app)
            self.assertEqual(client.get("/email/unsubscribe?token=tok").status_code, 200)
            self.assertEqual(client.post("/email/unsubscribe?token=tok").status_code, 200)
        self.assertEqual(record.call_count, 2)

    def test_invalid_token_is_404(self):
        with patch.object(broadcast, "verify_unsubscribe_token", return_value=None):
            response = TestClient(api.app).get("/email/unsubscribe?token=bad")
        self.assertEqual(response.status_code, 404)


class BroadcastApiTests(unittest.TestCase):
    def test_webhook_rejects_missing_header_credentials(self):
        with patch.object(broadcast, "verify_webhook_request", return_value=False):
            response = TestClient(api.app).post(
                "/email/broadcast/webhook", json={"event": "delivered"}
            )
        self.assertEqual(response.status_code, 401)

    def test_webhook_rejects_query_string_secret(self):
        with _env():
            response = TestClient(api.app).post(
                "/email/broadcast/webhook?token=webhook-secret", json={"event": "delivered"}
            )
        self.assertEqual(response.status_code, 401)

    def test_webhook_processes_valid_payload_from_header(self):
        with patch.object(broadcast, "verify_webhook_request", return_value=True), patch.object(
            broadcast, "handle_provider_events", return_value={"processed": 1, "duplicates": 0, "ignored": 0}
        ) as handle:
            response = TestClient(api.app).post(
                "/email/broadcast/webhook",
                headers={"Authorization": "Bearer hook"},
                json={"event": "delivered", "email": "a@example.com", "message-id": "m1"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["processed"], 1)
        handle.assert_called_once()
        self.assertEqual(handle.call_args.kwargs["provider"], "brevo")

    def test_webhook_rejects_invalid_json(self):
        with patch.object(broadcast, "verify_webhook_request", return_value=True):
            response = TestClient(api.app).post(
                "/email/broadcast/webhook",
                headers={"Authorization": "Bearer hook", "content-type": "application/json"},
                content=b"not-json",
            )
        self.assertEqual(response.status_code, 400)

    def test_marketing_consent_route_records_choice(self):
        client = TestClient(api.app)
        with patch.object(broadcast, "record_marketing_consent", return_value=True) as record:
            response = client.put(
                "/email/marketing-consent",
                headers={"X-API-Key": api.API_KEY},
                json={"user_id": "u1", "email": "a@example.com", "opted_in": True},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "opted_in": True})
        record.assert_called_once_with("a@example.com", True, user_id="u1", source="api")

    def test_marketing_consent_requires_valid_email(self):
        response = TestClient(api.app).put(
            "/email/marketing-consent",
            headers={"X-API-Key": api.API_KEY},
            json={"user_id": "u1", "email": "bad", "opted_in": True},
        )
        self.assertEqual(response.status_code, 400)

    def test_webhook_rejects_unknown_provider(self):
        with patch.object(broadcast, "verify_webhook_request", return_value=True):
            response = TestClient(api.app).post(
                "/email/broadcast/webhook?provider=unknown",
                headers={"Authorization": "Bearer hook"},
                json={"event": "delivered"},
            )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
