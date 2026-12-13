"""Retry-After aware, bounded retries for the feed transport.

A 429 is transient, but retrying a throttled request immediately is how a
consumer turns a short throttle into a longer one. The transport honours
``Retry-After`` (delta-seconds or an HTTP-date), caps the wait, and gives up
after a bounded number of attempts with an error that names the URL.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import feed_source
import release_feed


def flaky(statuses, retry_after=None):
    calls = []

    def fetch(url):
        calls.append(url)
        status = statuses[len(calls) - 1] if len(calls) <= len(statuses) else statuses[-1]
        if status == 429:
            raise release_feed.RateLimited(f"HTTP 429 for {url}", retry_after)
        return b"ok"

    return fetch, calls


class ParseRetryAfterTests(unittest.TestCase):
    def test_delta_seconds(self):
        self.assertEqual(release_feed.parse_retry_after("7"), 7.0)

    def test_http_date(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        when = format_datetime(now + timedelta(seconds=30), usegmt=True)
        self.assertAlmostEqual(release_feed.parse_retry_after(when, now=now), 30.0, places=0)

    def test_a_date_in_the_past_means_no_wait(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        when = format_datetime(now - timedelta(seconds=30), usegmt=True)
        self.assertEqual(release_feed.parse_retry_after(when, now=now), 0.0)

    def test_missing_and_unparseable_headers(self):
        self.assertIsNone(release_feed.parse_retry_after(None))
        self.assertIsNone(release_feed.parse_retry_after(""))
        self.assertIsNone(release_feed.parse_retry_after("soon"))
        self.assertIsNone(release_feed.parse_retry_after("not a date at all"))

    def test_the_wait_is_capped(self):
        self.assertEqual(release_feed.parse_retry_after("86400"), release_feed.MAX_RETRY_AFTER)


class DownloadRetryTests(unittest.TestCase):
    def test_a_429_is_retried_after_the_declared_wait(self):
        fetch, calls = flaky([429, 200], retry_after=3.0)
        slept = []
        body = release_feed.download(
            "https://api.example.test/feed", fetch=fetch, sleep=slept.append, attempts=3
        )
        self.assertEqual(body, b"ok")
        self.assertEqual(len(calls), 2)
        self.assertEqual(slept, [3.0])

    def test_a_429_without_a_header_uses_bounded_backoff(self):
        fetch, _ = flaky([429, 429, 200])
        slept = []
        release_feed.download(
            "https://api.example.test/feed", fetch=fetch, sleep=slept.append, attempts=4
        )
        self.assertEqual(len(slept), 2)
        self.assertGreater(slept[1], slept[0])
        self.assertLessEqual(max(slept), release_feed.MAX_RETRY_AFTER)

    def test_repeated_429_exhausts_attempts_and_raises_clearly(self):
        fetch, calls = flaky([429])
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.download(
                "https://api.example.test/feed", fetch=fetch,
                sleep=lambda _seconds: None, attempts=3,
            )
        self.assertEqual(len(calls), 3)
        self.assertIn("giving up", str(caught.exception))
        self.assertIn("HTTP 429", str(caught.exception))

    def test_a_forbidden_download_is_not_retried(self):
        calls = []

        def fetch(url):
            calls.append(url)
            raise release_feed.FeedError("HTTP 403 for signed download")

        with self.assertRaises(release_feed.FeedError):
            release_feed.download("https://x.test/shard", fetch=fetch,
                                  sleep=lambda _seconds: None, attempts=3)
        self.assertEqual(len(calls), 1)

    def test_a_huge_declared_wait_is_clamped(self):
        fetch, _ = flaky([429, 200], retry_after=100000.0)
        slept = []
        release_feed.download("https://x.test/f", fetch=fetch, sleep=slept.append, attempts=2)
        self.assertEqual(slept, [release_feed.MAX_RETRY_AFTER])


class PrivateApiRateLimitTests(unittest.TestCase):
    def test_a_429_from_the_private_api_carries_its_retry_after(self):
        import requests

        response = mock.Mock(status_code=429, headers={"Retry-After": "4"}, content=b"")
        with mock.patch.object(requests, "get", return_value=response):
            with self.assertRaises(release_feed.RateLimited) as caught:
                feed_source._default_api_get(
                    "https://api.example.test/v1/feed/current", {"Authorization": "Bearer x"}
                )
        self.assertEqual(caught.exception.retry_after, 4.0)

    def test_a_429_on_a_signed_download_carries_its_retry_after(self):
        import requests

        response = mock.Mock(status_code=429, headers={"Retry-After": "2"}, content=b"")
        with mock.patch.object(requests, "get", return_value=response):
            with self.assertRaises(release_feed.RateLimited) as caught:
                feed_source._default_signed_get("https://download.example.test/shard")
        self.assertEqual(caught.exception.retry_after, 2.0)


if __name__ == "__main__":
    unittest.main()
