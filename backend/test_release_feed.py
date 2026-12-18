"""Tests for the release-shard parser.

Everything runs against in-memory shards and a fake fetch, so the suite never
downloads the real feed and never touches the network.
"""

import gzip
import hashlib
import json
import unittest

import release_feed


def make_shard(rows):
    """Build one shard the way the publisher does.

    sha256_16 covers the uncompressed payload; bytes is the compressed size.
    """
    body = "".join(json.dumps(row) + "\n" for row in rows).encode()
    data = gzip.compress(body)
    return data, {
        "path": "shards/searchtern-00000.json.gz",
        "rows": len(rows),
        "bytes": len(data),
        "sha256_16": hashlib.sha256(body).hexdigest()[:16],
    }


def feed_payload(shards, rows=None):
    return {
        "name": "searchtern",
        "generated_at": "2026-12-12T15:47:03Z",
        "rows": rows if rows is not None else sum(s["rows"] for s in shards),
        "shards": shards,
    }


def row(company="Acme", role="Software Engineer Intern", link="https://example.com/jobs/1", **extra):
    base = {
        "company": company,
        "role": role,
        "location": "Austin, TX",
        "date": "2026-12-01T00:00:00Z",
        "link": link,
        "job_type": "internship",
        "visa_sponsor": "false",
        "ats_type": "greenhouse",
        "description": "Build things.",
    }
    base.update(extra)
    return base


class ManifestTests(unittest.TestCase):
    def test_accepts_a_valid_manifest(self):
        data, shard = make_shard([row()])
        manifest = release_feed.parse_manifest(feed_payload([shard]))
        self.assertEqual(manifest["rows"], 1)
        self.assertEqual(manifest["shards"][0]["sha256_16"], shard["sha256_16"])

    def test_rejects_manifest_without_shards(self):
        with self.assertRaises(release_feed.FeedError):
            release_feed.parse_manifest({"rows": 1, "shards": []})

    def test_rejects_bad_checksum_format(self):
        with self.assertRaises(release_feed.FeedError):
            release_feed.parse_manifest({"rows": 1, "shards": [{"path": "a.json.gz", "rows": 1, "sha256_16": "nope"}]})

    def test_rejects_row_count_that_does_not_match_shards(self):
        _, shard = make_shard([row()])
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.parse_manifest(feed_payload([shard], rows=5))
        self.assertIn("shards sum", str(caught.exception))

    def test_shard_url_flattens_the_manifest_path(self):
        url = release_feed.shard_url("shards/searchtern-00000.json.gz")
        self.assertTrue(url.endswith("/searchtern-00000.json.gz"))
        self.assertNotIn("/shards/", url)


class ChecksumTests(unittest.TestCase):
    def test_checksum_mismatch_is_rejected_before_parsing(self):
        data, shard = make_shard([row()])
        shard = dict(shard, sha256_16="0" * 16)
        with self.assertRaises(release_feed.FeedError):
            release_feed.verify_shard(data, gzip.decompress(data), shard)

    def test_byte_length_mismatch_is_rejected(self):
        data, shard = make_shard([row()])
        shard = dict(shard, bytes=len(data) + 10)
        with self.assertRaises(release_feed.FeedError):
            release_feed.verify_shard(data, gzip.decompress(data), shard)

    def test_hash_is_over_the_uncompressed_payload(self):
        # The publisher hashes the inflated shard; hashing the .gz bytes would
        # reject every shard in the real feed.
        data, shard = make_shard([row()])
        release_feed.verify_shard(data, gzip.decompress(data), shard)


class DownloadTests(unittest.TestCase):
    def test_retries_a_transient_failure_then_succeeds(self):
        calls = {"n": 0}

        def flaky(url):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("timed out")
            return b"ok"

        slept = []
        result = release_feed.download("u", fetch=flaky, sleep=slept.append)
        self.assertEqual(result, b"ok")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(slept), 2)

    def test_404_is_not_retried(self):
        calls = {"n": 0}

        def missing(url):
            calls["n"] += 1
            raise release_feed.FeedError(f"HTTP 404 for {url}")

        with self.assertRaises(release_feed.FeedError):
            release_feed.download("u", fetch=missing, sleep=lambda s: None)
        self.assertEqual(calls["n"], 1)

    def test_manifest_pointer_404_is_retried_as_in_progress(self):
        """GitHub replaces a release asset by deleting it first.

        A reader can hit the brief window where the pointer is absent; that is a
        publication in progress, not a broken layout, so it must be retried.
        """
        calls = {"n": 0}

        def promoting(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise release_feed.FeedError(f"HTTP 404 for {url}")
            return b"ok"

        slept = []
        result = release_feed.download("m", fetch=promoting, sleep=slept.append,
                                       transient_not_found=True)
        self.assertEqual(result, b"ok")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(slept), 1)

    def test_iter_batches_survives_a_manifest_pointer_404(self):
        data, shard = make_shard([row()])
        manifest = json.dumps(feed_payload([shard])).encode()
        seen_manifest = {"n": 0}

        def fetch(url):
            if url.endswith("manifest.json"):
                seen_manifest["n"] += 1
                if seen_manifest["n"] == 1:
                    raise release_feed.FeedError(f"HTTP 404 for {url}")
                return manifest
            return data

        batches = list(release_feed.iter_batches(fetch=fetch, sleep=lambda s: None))
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]["jobs"]), 1)
        self.assertEqual(seen_manifest["n"], 2)

    def test_a_shard_404_is_still_permanent(self):
        data, shard = make_shard([row()])
        manifest = json.dumps(feed_payload([shard])).encode()

        def fetch(url):
            if url.endswith("manifest.json"):
                return manifest
            raise release_feed.FeedError(f"HTTP 404 for {url}")

        with self.assertRaises(release_feed.FeedError) as caught:
            list(release_feed.iter_batches(fetch=fetch, sleep=lambda s: None))
        self.assertIn("404", str(caught.exception))

    def test_forbidden_is_permanent(self):
        calls = {"n": 0}

        def denied(url):
            calls["n"] += 1
            raise release_feed.FeedError(f"HTTP 403 for {url}")

        with self.assertRaises(release_feed.FeedError):
            release_feed.download("u", fetch=denied, sleep=lambda s: None)
        self.assertEqual(calls["n"], 1)

    def test_rate_limit_is_retried(self):
        calls = {"n": 0}

        def limited(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise release_feed.FeedError(f"HTTP 429 for {url}")
            return b"ok"

        self.assertEqual(release_feed.download("u", fetch=limited, sleep=lambda s: None), b"ok")
        self.assertEqual(calls["n"], 2)

    def test_gives_up_after_the_attempts_are_used(self):
        calls = {"n": 0}

        def broken(url):
            calls["n"] += 1
            raise OSError("connection reset")

        with self.assertRaises(release_feed.FeedError):
            release_feed.download("u", fetch=broken, attempts=2, sleep=lambda s: None)
        self.assertEqual(calls["n"], 2)


class BodyLengthTests(unittest.TestCase):
    def test_truncated_body_is_rejected(self):
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.check_body_length(b"short", {"Content-Length": "100"}, "u")
        self.assertIn("truncated", str(caught.exception))

    def test_matching_and_missing_lengths_are_accepted(self):
        release_feed.check_body_length(b"abc", {"Content-Length": "3"}, "u")
        release_feed.check_body_length(b"abc", {}, "u")


class LoadJobsTests(unittest.TestCase):
    def _feed(self, rows):
        data, shard = make_shard(rows)
        manifest = json.dumps(feed_payload([shard])).encode()
        responses = {
            release_feed.MANIFEST_URL: manifest,
            release_feed.shard_url(shard["path"]): data,
        }
        return lambda url: responses[url]

    def test_loads_valid_rows_and_counts_rejected_ones(self):
        fetch = self._feed([row(), row(company="Beta", link="")])
        result = release_feed.load_jobs(fetch=fetch)
        self.assertEqual(len(result["jobs"]), 1)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["reasons"]["missing link"], 1)

    def test_short_shard_is_treated_as_a_failure(self):
        data, shard = make_shard([row()])
        manifest = json.dumps({
            "generated_at": "2026-12-12T15:47:03Z",
            "rows": 2,
            "shards": [dict(shard, rows=2)],
        }).encode()
        responses = {
            release_feed.MANIFEST_URL: manifest,
            release_feed.shard_url(shard["path"]): data,
        }
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.load_jobs(fetch=lambda url: responses[url])
        self.assertIn("manifest says 2", str(caught.exception))

    def test_normalizes_types_and_visa_flag(self):
        job = release_feed.normalize_row(row(job_type="new_grad", visa_sponsor="true"))
        self.assertEqual(job["type"], "newgrad")
        self.assertTrue(job["visa_sponsor"])
        self.assertEqual(job["category"], "")

    def test_contract_job_type_is_preserved(self):
        job = release_feed.normalize_row(row(job_type="contract"))
        self.assertEqual(job["type"], "contract")

    def test_unknown_job_type_falls_back_to_other(self):
        job = release_feed.normalize_row(row(job_type="volunteer"))
        self.assertEqual(job["type"], "other")


class BatchStreamingTests(unittest.TestCase):
    def test_one_batch_per_shard(self):
        first_data, first = make_shard([row()])
        second_data, second = make_shard([row(company="Beta"), row(company="Gamma", link="")])
        second = dict(second, path="shards/searchtern-00001.json.gz")
        manifest = json.dumps(feed_payload([first, second])).encode()
        responses = {
            release_feed.MANIFEST_URL: manifest,
            release_feed.shard_url(first["path"]): first_data,
            release_feed.shard_url(second["path"]): second_data,
        }
        batches = list(release_feed.iter_batches(fetch=lambda url: responses[url]))
        self.assertEqual([b["rows"] for b in batches], [1, 2])
        self.assertEqual([len(b["jobs"]) for b in batches], [1, 1])
        self.assertEqual(batches[1]["reasons"], {"missing link": 1})

    def test_first_batch_is_yielded_before_the_second_is_fetched(self):
        # Streaming has to be observable, otherwise ingestion still holds the feed.
        first_data, first = make_shard([row()])
        second_data, second = make_shard([row(company="Beta")])
        second = dict(second, path="shards/searchtern-00001.json.gz")
        manifest = json.dumps(feed_payload([first, second])).encode()
        fetched = []

        def fetch(url):
            fetched.append(url)
            if url == release_feed.MANIFEST_URL:
                return manifest
            return first_data if url.endswith("00000.json.gz") else second_data

        stream = release_feed.iter_batches(fetch=fetch)
        next(stream)
        self.assertEqual(len(fetched), 2, "second shard must not be fetched before the first batch is consumed")
        next(stream)
        self.assertEqual(len(fetched), 3)


class RowValidationTests(unittest.TestCase):
    def test_rejects_rows_that_cannot_be_published(self):
        self.assertEqual(release_feed.invalid_reason(release_feed.normalize_row(row(company=""))), "missing company")
        self.assertEqual(release_feed.invalid_reason(release_feed.normalize_row(row(role=""))), "missing role")
        self.assertEqual(
            release_feed.invalid_reason(release_feed.normalize_row(row(role="市场销售实习生 Trainee"))),
            "non-english",
        )
        self.assertEqual(
            release_feed.invalid_reason(release_feed.normalize_row(row(company="Société Générale"))),
            "non-english",
        )
        self.assertEqual(release_feed.invalid_reason(release_feed.normalize_row(row(link=""))), "missing link")
        self.assertEqual(
            release_feed.invalid_reason(release_feed.normalize_row(row(link="ftp://x"))), "non-http link"
        )

    def test_accepts_a_complete_row(self):
        self.assertEqual(release_feed.invalid_reason(release_feed.normalize_row(row())), "")

    def test_markdown_company_link_becomes_display_name(self):
        job = release_feed.normalize_row(row(
            company="[Calpion/Plutus Health](https://calpionplutus.bamboohr.com/careers/310/)"
        ))
        self.assertEqual(job["company"], "Calpion/Plutus Health")
        self.assertEqual(release_feed.invalid_reason(job), "")
        kept = release_feed.normalize_row(row(company="Dein Einstieg bei der ]init[ AG"))
        self.assertEqual(kept["company"], "Dein Einstieg bei der ]init[ AG")


class GeneratedAtTests(unittest.TestCase):
    """The manifest timestamp is the only evidence a feed is fresh."""

    def test_valid_timestamp_is_accepted(self):
        _, shard = make_shard([row()])
        manifest = release_feed.parse_manifest(feed_payload([shard]))
        self.assertEqual(manifest["generated_at"], "2026-12-12T15:47:03Z")

    def test_missing_timestamp_is_rejected(self):
        _, shard = make_shard([row()])
        payload = feed_payload([shard])
        payload.pop("generated_at")
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.parse_manifest(payload)
        self.assertIn("generated_at", str(caught.exception))

    def test_unparseable_timestamp_is_rejected(self):
        with self.assertRaises(release_feed.FeedError):
            release_feed.parse_generated_at("last tuesday")

    def test_impossible_future_timestamp_is_rejected(self):
        from datetime import datetime, timezone

        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        with self.assertRaises(release_feed.FeedError) as caught:
            release_feed.parse_generated_at("2026-12-15T00:00:00Z", now=now)
        self.assertIn("future", str(caught.exception))

    def test_small_clock_skew_is_tolerated(self):
        from datetime import datetime, timezone

        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        parsed = release_feed.parse_generated_at("2026-12-13T12:30:00Z", now=now)
        self.assertEqual(parsed.tzinfo, timezone.utc)


if __name__ == "__main__":
    unittest.main()
