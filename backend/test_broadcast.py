"""Broadcast unsubscribe tokens, templates, headers, and opt-out endpoint."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api
import broadcast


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

    def test_message_has_unsubscribe_headers_and_plain_text(self):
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
