"""The private feed provider: fail closed, same contract, no leaked secrets.

Every test uses a fake API and fake signed downloads, so the private protocol is
exercised without a private deployment, a bucket, or a token. Generation
identity is computed with the real ``feed_identity`` implementation, so these
tests cannot drift from the producer's canonicalization.
"""

import gzip
import hashlib
import json
import unittest
from urllib.parse import quote, urlsplit

import feed_identity
import feed_source
import release_feed

GENERATION = "2026-12-01T00:00:00Z"
API = "https://api.example.test"
SIGNED = "https://signed.example.test"
TOKEN = "tok-secret-value"


def make_generation(rows, generated_at=GENERATION):
    body = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    raw = gzip.compress(body, mtime=0)
    name = f"searchtern-00000-{hashlib.sha256(raw).hexdigest()[:16]}.json.gz"
    digest = hashlib.sha256(body).hexdigest()
    shard = {
        "path": f"shards/{name}",
        "rows": len(rows),
        "bytes": len(raw),
        "sha256_16": digest[:16],
        "sha256": digest,
    }
    manifest = {
        "schema_version": 1,
        "generated_at": generated_at,
        "rows": len(rows),
        "shards": [shard],
    }
    manifest["generation_id"] = feed_identity.generation_id(manifest)
    return manifest, {name: raw}


def job(company="Acme", link="https://example.com/jobs/1"):
    return {
        "company": company,
        "role": "Software Engineer Intern",
        "location": "Austin, TX",
        "date": "2026-11-30T00:00:00Z",
        "link": link,
        "job_type": "internship",
        "visa_sponsor": "false",
        "ats_type": "greenhouse",
    }


class FakePrivateApi:
    """A private API that can be made incomplete, stale, or unavailable."""

    def __init__(self):
        self.manifest, self.assets = make_generation([job(), job(company="Beta")])
        self.complete = True
        self.schema_version = 1
        self.api_calls = []
        self.signed_calls = []
        self.expired = {}
        self.switch_after_expiry = None
        self.fail_times = 0
        self.omit = None
        self.override_url = {}
        self.download_generation = None
        self.omit_download_generation = False

    @property
    def generation_id(self):
        return self.manifest["generation_id"]

    def _downloads(self):
        downloads = {}
        for shard in self.manifest["shards"]:
            name = shard["path"].rsplit("/", 1)[-1]
            entry = {
                "url": self.override_url.get(shard["path"], f"{SIGNED}/{name}?sig=abc")
            }
            if not self.omit_download_generation:
                entry["generation_id"] = self.download_generation or self.generation_id
            downloads[shard["path"]] = entry
        return downloads

    def api(self, url, headers):
        self.api_calls.append((url, dict(headers)))
        if self.fail_times:
            self.fail_times -= 1
            raise release_feed.FeedError(f"HTTP 503 for {url}")
        downloads = self._downloads()
        if self.omit:
            downloads.pop(self.omit, None)
        return json.dumps({
            "schema_version": self.schema_version,
            "generation_id": self.generation_id,
            "complete": self.complete,
            "manifest": self.manifest,
            "downloads": downloads,
        }).encode()

    def signed(self, url):
        self.signed_calls.append(url)
        assert "Authorization" not in url  # never a header, and never in the URL
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        if self.expired.get(name):
            self.expired[name] -= 1
            raise release_feed.FeedError("HTTP 403 for signed download")
        return self.assets[name]

    def expire_then_switch(self):
        """After the 403, serve a *different* generation with the same paths."""
        old_name = self.manifest["shards"][0]["path"].rsplit("/", 1)[-1]
        self.expired = {old_name: 1}
        self.manifest, self.assets = make_generation(
            [job(company="New")], generated_at="2026-12-02T00:00:00Z"
        )


def private(api, hosts=None, generation=None, **kwargs):
    hosts = (urlsplit(SIGNED).hostname,) if hosts is None else hosts
    return feed_source.PrivateSource(
        api_url=API, token=TOKEN, generation=generation,
        allowed_hosts=frozenset(hosts), api_get=api.api, signed_get=api.signed,
        sleep=lambda _seconds: None, **kwargs,
    )


class SelectionTests(unittest.TestCase):
    def test_public_is_the_default_and_needs_no_private_settings(self):
        source = feed_source.open_source(env={})
        self.assertIsInstance(source, feed_source.PublicSource)

    def test_unknown_source_is_a_configuration_error(self):
        with self.assertRaises(feed_source.SourceConfigError) as caught:
            feed_source.open_source(env={feed_source.SELECTOR: "privte"})
        self.assertIn(feed_source.SELECTOR, str(caught.exception))

    def test_private_without_credentials_fails_closed_and_names_the_variable(self):
        with self.assertRaises(feed_source.SourceConfigError) as caught:
            feed_source.open_source(env={feed_source.SELECTOR: "private",
                                         feed_source.PRIVATE_URL_VAR: API})
        message = str(caught.exception)
        self.assertIn(feed_source.PRIVATE_TOKEN_VAR, message)
        self.assertNotIn("tok", message)

    def test_private_api_must_be_https(self):
        with self.assertRaises(feed_source.SourceConfigError):
            feed_source.open_source(env={
                feed_source.SELECTOR: "private",
                feed_source.PRIVATE_URL_VAR: "http://api.example.test",
                feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            })

    def test_private_source_is_created_when_fully_configured(self):
        source = feed_source.open_source(env={
            feed_source.SELECTOR: "private",
            feed_source.PRIVATE_URL_VAR: API,
            feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            feed_source.PRIVATE_HOSTS_VAR: urlsplit(SIGNED).hostname,
        })
        self.assertIsInstance(source, feed_source.PrivateSource)


class ContractTests(unittest.TestCase):
    def test_a_complete_generation_is_consumed_through_the_public_parser(self):
        api = FakePrivateApi()
        batches = list(release_feed.iter_batches(source=private(api)))
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]["jobs"]), 2)
        self.assertEqual(batches[0]["manifest"]["generated_at"], GENERATION)

    def test_load_jobs_accepts_a_private_source(self):
        api = FakePrivateApi()
        result = release_feed.load_jobs(source=private(api))
        self.assertEqual(len(result["jobs"]), 2)
        self.assertEqual(result["rejected"], 0)

    def test_an_incomplete_generation_is_refused(self):
        api = FakePrivateApi()
        api.complete = False
        with self.assertRaises(release_feed.FeedError) as caught:
            private(api).manifest()
        self.assertIn("not complete", str(caught.exception))

    def test_an_unsupported_api_schema_is_refused(self):
        api = FakePrivateApi()
        api.schema_version = 2
        with self.assertRaises(release_feed.FeedError) as caught:
            private(api).manifest()
        self.assertIn("schema_version", str(caught.exception))

    def test_a_generation_id_must_be_a_gen1_digest(self):
        api = FakePrivateApi()
        api.manifest["generation_id"] = GENERATION
        with self.assertRaises(release_feed.FeedError):
            private(api).manifest()

    def test_the_envelope_and_manifest_must_name_the_same_generation(self):
        api = FakePrivateApi()
        api.manifest["generation_id"] = "gen1-" + "0" * 64
        with self.assertRaises(release_feed.FeedError) as caught:
            private(api).manifest()
        self.assertRegex(str(caught.exception), "does not identify|does not match");

    def test_a_manifest_tampered_after_publication_is_refused(self):
        api = FakePrivateApi()
        # Same timestamp, different artifact, stale id: a timestamp comparison
        # would accept this. The identity comparison must not.
        api.manifest["shards"][0]["sha256"] = "c" * 64
        api.manifest["shards"][0]["sha256_16"] = "c" * 16
        with self.assertRaises(release_feed.FeedError):
            private(api).manifest()

    def test_equal_timestamps_with_different_content_are_different_generations(self):
        first = FakePrivateApi()
        old_id = first.generation_id
        second_manifest, _ = make_generation([job(company="Other")], generated_at=GENERATION)
        self.assertEqual(first.manifest["generated_at"], second_manifest["generated_at"])
        self.assertNotEqual(old_id, second_manifest["generation_id"])
        # A timestamp comparison would treat these as the same generation. The
        # identity comparison refuses the old id for the new contents.
        with self.assertRaises(feed_identity.IdentityError) as caught:
            feed_identity.verify(second_manifest, old_id)
        self.assertIn("does not identify", str(caught.exception))

    def test_a_missing_download_entry_is_refused(self):
        api = FakePrivateApi()
        api.omit = api.manifest["shards"][0]["path"]
        with self.assertRaises(release_feed.FeedError) as caught:
            private(api).manifest()
        self.assertIn("no download URL", str(caught.exception))

    def test_every_download_record_must_name_the_generation(self):
        api = FakePrivateApi()
        api.omit_download_generation = True
        with self.assertRaises(release_feed.FeedError) as caught:
            private(api).manifest()
        self.assertIn("does not belong to generation", str(caught.exception))

    def test_a_download_for_another_generation_is_refused(self):
        api = FakePrivateApi()
        api.download_generation = "gen1-" + "1" * 64
        with self.assertRaises(release_feed.FeedError):
            private(api).manifest()

    def test_a_non_https_download_url_is_refused(self):
        api = FakePrivateApi()
        path = api.manifest["shards"][0]["path"]
        api.override_url[path] = "http://signed.example.test/shard.json.gz"
        with self.assertRaises(release_feed.FeedError) as caught:
            list(release_feed.iter_batches(source=private(api)))
        self.assertIn("https", str(caught.exception))

    def test_an_untrusted_download_host_is_refused(self):
        api = FakePrivateApi()
        path = api.manifest["shards"][0]["path"]
        api.override_url[path] = "https://attacker.example.net/shard.json.gz"
        with self.assertRaises(release_feed.FeedError) as caught:
            list(release_feed.iter_batches(source=private(api)))
        self.assertIn("untrusted host", str(caught.exception))

    def test_a_pinned_generation_uses_its_own_endpoint(self):
        api = FakePrivateApi()
        pinned = api.generation_id
        list(release_feed.iter_batches(source=private(api, generation=pinned)))
        self.assertTrue(api.api_calls[0][0].endswith(f"/v1/feed/{quote(pinned, safe='')}"))

    def test_a_pinned_generation_cannot_be_swapped_by_the_api(self):
        api = FakePrivateApi()
        source = private(api, generation=api.generation_id)
        source.manifest()
        api.manifest, api.assets = make_generation(
            [job(company="New")], generated_at="2026-12-09T00:00:00Z")
        with self.assertRaises(release_feed.FeedError) as caught:
            source._load()
        self.assertIn("different generation than requested", str(caught.exception))


class SecretBoundaryTests(unittest.TestCase):
    def test_the_bearer_token_is_sent_only_to_the_api(self):
        api = FakePrivateApi()
        source = private(api)
        list(release_feed.iter_batches(source=source))
        self.assertTrue(api.api_calls)
        for _url, headers in api.api_calls:
            self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertTrue(api.signed_calls)
        for url in api.signed_calls:
            self.assertNotIn(TOKEN, url)

    def test_the_token_never_appears_in_an_error_message(self):
        def denied(url, headers):
            raise release_feed.FeedError(f"HTTP 401 for {url}")

        api = FakePrivateApi()
        source = feed_source.PrivateSource(
            api_url=API, token=TOKEN, allowed_hosts=frozenset({"signed.example.test"}),
            api_get=denied, signed_get=api.signed, sleep=lambda _s: None,
        )
        with self.assertRaises(release_feed.FeedError) as caught:
            source.manifest()
        self.assertNotIn(TOKEN, str(caught.exception))


class RecoveryTests(unittest.TestCase):
    def test_a_temporary_api_outage_is_retried(self):
        api = FakePrivateApi()
        api.fail_times = 1
        batches = list(release_feed.iter_batches(source=private(api)))
        self.assertEqual(len(batches[0]["jobs"]), 2)

    def test_an_expired_download_url_is_refreshed_without_restarting_ingestion(self):
        api = FakePrivateApi()
        source = private(api)
        path = api.manifest["shards"][0]["path"]
        api.expired = {path.rsplit("/", 1)[-1]: 1}
        raw = source.shard(api.manifest["shards"][0])
        self.assertTrue(raw)
        self.assertEqual(len(api.api_calls), 2)

    def test_a_refresh_that_changes_generation_stops_instead_of_mixing(self):
        api = FakePrivateApi()
        source = private(api)
        source.manifest()
        shard = dict(api.manifest["shards"][0])
        api.expire_then_switch()
        with self.assertRaises(release_feed.FeedError) as caught:
            source.shard(shard)
        self.assertIn("generation changed", str(caught.exception))

    def test_an_expired_url_with_a_second_expiry_gives_up(self):
        api = FakePrivateApi()
        source = private(api, refreshes=1)
        path = api.manifest["shards"][0]["path"]
        name = path.rsplit("/", 1)[-1]
        api.expired = {name: 5}
        with self.assertRaises(release_feed.FeedError) as caught:
            source.shard(api.manifest["shards"][0])
        self.assertIn("could not be refreshed", str(caught.exception))
        self.assertEqual(len(api.api_calls), 2)

    def test_public_provider_still_works_without_private_configuration(self):
        api = FakePrivateApi()
        manifest = json.dumps(api.manifest).encode()
        responses = {
            release_feed.MANIFEST_URL: manifest,
            release_feed.shard_url(api.manifest["shards"][0]["path"]):
                next(iter(api.assets.values())),
        }
        source = feed_source.PublicSource(fetch=lambda url: responses[url])
        batches = list(release_feed.iter_batches(source=source))
        self.assertEqual(len(batches[0]["jobs"]), 2)


if __name__ == "__main__":
    unittest.main()
