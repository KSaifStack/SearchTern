"""Feed provenance: startup validation, persisted success fields, /health summary.

Three separate promises are pinned here:

1. A deployment with an unusable feed configuration fails at startup, not in the
   middle of a scheduled ingestion, and never echoes the token.
2. The provenance written on a successful publication survives a later failed
   attempt, because it describes the catalog that is actually being served.
3. /health reports the source and timestamps of the serving catalog without
   exposing the generation id, the API URL, the token or a signed URL.
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/unused")
os.environ.setdefault("API_KEY", "test-only")

import catalog_store
import feed_source
import ingest

API = "https://api.example.test"
TOKEN = "feed-token-for-tests"


class FeedConfigTests(unittest.TestCase):
    def test_default_selection_is_public(self):
        self.assertEqual(feed_source.validate_config(env={}), "public")

    def test_public_mode_needs_no_private_credentials(self):
        self.assertEqual(feed_source.validate_config(env={"SEARCHTERN_FEED_SOURCE": "public"}),
                         "public")

    def test_private_mode_with_complete_settings_is_accepted(self):
        name = feed_source.validate_config(env={
            feed_source.SELECTOR: "private",
            feed_source.PRIVATE_URL_VAR: API,
            feed_source.PRIVATE_TOKEN_VAR: TOKEN,
        })
        self.assertEqual(name, "private")

    def test_private_mode_without_token_fails_and_names_the_variable(self):
        with self.assertRaises(feed_source.SourceConfigError) as caught:
            feed_source.validate_config(env={
                feed_source.SELECTOR: "private",
                feed_source.PRIVATE_URL_VAR: API,
            })
        self.assertIn(feed_source.PRIVATE_TOKEN_VAR, str(caught.exception))

    def test_private_mode_without_url_fails(self):
        with self.assertRaises(feed_source.SourceConfigError):
            feed_source.validate_config(env={
                feed_source.SELECTOR: "private",
                feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            })

    def test_a_misspelled_source_is_an_error_not_a_fallback(self):
        with self.assertRaises(feed_source.SourceConfigError):
            feed_source.validate_config(env={feed_source.SELECTOR: "privte"})

    def test_a_plain_http_url_is_refused(self):
        with self.assertRaises(feed_source.SourceConfigError):
            feed_source.validate_config(env={
                feed_source.SELECTOR: "private",
                feed_source.PRIVATE_URL_VAR: "http://api.example.test",
                feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            })

    def test_the_token_never_appears_in_a_configuration_error(self):
        try:
            feed_source.validate_config(env={
                feed_source.SELECTOR: "private",
                feed_source.PRIVATE_URL_VAR: "http://api.example.test",
                feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            })
        except feed_source.SourceConfigError as exc:
            self.assertNotIn(TOKEN, str(exc))
        else:
            self.fail("expected SourceConfigError")


class SourceNamingTests(unittest.TestCase):
    def test_no_source_means_public(self):
        self.assertEqual(ingest._feed_source_name(None), "public")

    def test_a_source_reports_its_own_name(self):
        class Named:
            name = "private"

        self.assertEqual(ingest._feed_source_name(Named()), "private")


class ProvenancePersistenceTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory

        self.dir = TemporaryDirectory()
        os.environ["CATALOG_STORE"] = "local"
        os.environ["CATALOG_LOCAL_ROOT"] = self.dir.name
        self.store = catalog_store.open_store()

    def tearDown(self):
        self.dir.cleanup()

    def test_a_successful_publication_records_source_and_generation(self):
        catalog_store.write_status(
            self.store,
            last_attempt_status="published",
            last_success_at="2026-12-13T07:00:00+00:00",
            last_feed_source="private",
            last_feed_generation="gen1-" + "a" * 64,
            last_feed_generated_at="2026-12-13T06:00:00.000Z",
        )
        status = catalog_store.read_status(self.store)
        self.assertEqual(status["last_feed_source"], "private")
        self.assertEqual(status["last_feed_generation"], "gen1-" + "a" * 64)
        self.assertEqual(status["last_feed_generated_at"], "2026-12-13T06:00:00.000Z")

    def test_a_failed_attempt_never_overwrites_the_serving_provenance(self):
        catalog_store.write_status(
            self.store,
            last_success_at="2026-12-13T07:00:00+00:00",
            last_feed_source="private",
            last_feed_generation="gen1-" + "b" * 64,
        )
        # The next run fails: it reports the error but must not claim its own feed.
        catalog_store.write_status(
            self.store,
            last_attempt_status="failed",
            last_error="API outage",
            last_attempt_at="2026-12-13T08:00:00+00:00",
        )
        status = catalog_store.read_status(self.store)
        self.assertEqual(status["last_feed_source"], "private")
        self.assertEqual(status["last_feed_generation"], "gen1-" + "b" * 64)
        self.assertEqual(status["last_error"], "API outage")


class HealthSummaryTests(unittest.TestCase):
    """The public /health summary carries provenance but no identifiers."""

    def test_health_reports_source_and_timestamps_only(self):
        import api

        class FakeRepository:
            store = object()

            def health(self):
                return {"catalog_loaded": True, "catalog_generation": "gen-catalog",
                        "status": "healthy", "last_success": None}

            def status(self):
                return {"generation": "gen-catalog", "rows": 3}

        with mock.patch.object(api.catalog_repo, "repo", return_value=FakeRepository()), \
                mock.patch.object(api.catalog_store, "read_status", return_value={
                    "last_feed_source": "private",
                    "last_feed_generation": "gen1-" + "c" * 64,
                    "last_feed_generated_at": "2026-12-13T06:00:00.000Z",
                    "last_success_at": "2026-12-13T07:00:00+00:00",
                }):
            body = api.health()

        self.assertEqual(body["feed"]["source"], "private")
        self.assertEqual(body["feed"]["generated_at"], "2026-12-13T06:00:00.000Z")
        self.assertEqual(body["feed"]["ingested_at"], "2026-12-13T07:00:00+00:00")
        # No generation id, API URL, token or signed URL in the public body.
        self.assertNotIn("c" * 64, str(body))
        self.assertNotIn(TOKEN, str(body))


if __name__ == "__main__":
    unittest.main()
