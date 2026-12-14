"""The publisher entrypoint: bounded retries, honest exit codes."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

os.environ.setdefault("API_KEY", "test-only")
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/none")

import ingest
import publisher
import release_feed


class RunTests(unittest.TestCase):
    def test_transient_feed_errors_retry_then_succeed(self):
        calls = []
        sleeps = []

        def publish():
            calls.append(1)
            if len(calls) < 3:
                raise release_feed.FeedError("HTTP 503 for shard")
            return {"status": "published", "published": 10}

        report = publisher.run(attempts=3, sleep=sleeps.append, publish=publish)
        self.assertEqual(report["status"], "published")
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [10, 20])

    def test_validation_failures_are_not_retried(self):
        calls = []

        def publish():
            calls.append(1)
            raise ingest.IngestError("unique rows 12 < 1000")

        with self.assertRaises(ingest.IngestError):
            publisher.run(attempts=3, sleep=lambda _s: None, publish=publish)
        self.assertEqual(len(calls), 1)

    def test_contention_is_retried_within_a_bounded_budget(self):
        calls = []

        def publish():
            calls.append(1)
            raise ingest.IngestBusy("held")

        with self.assertRaises(ingest.IngestBusy):
            publisher.run(attempts=5, sleep=lambda _s: None, publish=publish,
                          busy_retries=2)
        self.assertEqual(len(calls), 3)

    def test_contention_can_be_made_terminal(self):
        calls = []

        def publish():
            calls.append(1)
            raise ingest.IngestBusy("held")

        with self.assertRaises(ingest.IngestBusy):
            publisher.run(attempts=5, sleep=lambda _s: None, publish=publish,
                          busy_retries=0)
        self.assertEqual(len(calls), 1)


class MainTests(unittest.TestCase):
    def run_main(self, argv, **patches):
        buffer = io.StringIO()
        with mock.patch.object(publisher.ingest, "ingest", **patches), redirect_stdout(buffer):
            code = publisher.main(argv)
        return code, buffer.getvalue()

    def test_published_report_exits_zero(self):
        code, out = self.run_main(
            ["--json"], return_value={"status": "published", "published": 7}
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["published"], 7)

    def test_busy_exits_two(self):
        code, out = self.run_main(
            ["--json"], side_effect=ingest.IngestBusy("another run holds the lock")
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["status"], "busy")

    def test_failed_run_exits_one_and_keeps_the_message(self):
        code, out = self.run_main(
            ["--json"], side_effect=ingest.IngestError("feed has no rows")
        )
        self.assertEqual(code, 1)
        self.assertIn("feed has no rows", json.loads(out)["error"])

    def test_publisher_does_not_import_the_web_app(self):
        self.assertNotIn("api", str(publisher.__dict__.get("api", "")))
        with open(publisher.__file__, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("import api", source)
        self.assertNotIn("BackgroundScheduler", source)


if __name__ == "__main__":
    unittest.main()
