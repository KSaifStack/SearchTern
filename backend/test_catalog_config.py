"""CATALOG_STORE is mandatory; misconfiguration must fail startup.

Before this, ``open_store`` defaulted to ``local``. A deployment that forgot the
variable booted against an empty ``backend/.catalog`` directory, answered 503
from every catalog endpoint, and reported ``/health`` 200 with
``status: never`` -- an outage that looked configured.

These tests pin the strict behaviour, the boundary between "misconfigured"
(fail now) and "storage is unreachable right now" (keep serving the generation
already activated), and the absence of any silent fallback.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/unused")
os.environ.setdefault("API_KEY", "test-only")

from fastapi.testclient import TestClient

import api
import catalog
import catalog_fixtures
import catalog_repo
import catalog_store

ROWS = [catalog_fixtures.job(1), catalog_fixtures.job(2, company="Beta")]

R2_ENV = {
    "CATALOG_STORE": "r2",
    "R2_BUCKET": "searchtern-catalog",
    "R2_ENDPOINT": "https://account-id.r2.cloudflarestorage.com",
    "R2_ACCESS_KEY_ID": "access-key-value",
    "R2_SECRET_ACCESS_KEY": "secret-key-value",
}


class ConfigValidationTests(unittest.TestCase):
    def assertConfigError(self, env, *fragments):
        with self.assertRaises(catalog_store.CatalogConfigError) as caught:
            catalog_store.open_store(env)
        message = str(caught.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)
        return message

    def test_missing_store_fails(self):
        self.assertConfigError({"CATALOG_LOCAL_ROOT": "/tmp/whatever"}, "CATALOG_STORE is not set")

    def test_empty_store_fails(self):
        self.assertConfigError({"CATALOG_STORE": ""}, "empty")
        self.assertConfigError({"CATALOG_STORE": "   "}, "empty")

    def test_unknown_store_fails(self):
        self.assertConfigError({"CATALOG_STORE": "gcs"}, "'gcs'", "local, r2")

    def test_explicit_local_works_and_needs_no_credentials(self):
        root = tempfile.mkdtemp(prefix="explicit-local-")
        store = catalog_store.open_store({"CATALOG_STORE": "local", "CATALOG_LOCAL_ROOT": root})
        self.assertIsInstance(store, catalog_store.LocalStore)
        self.assertEqual(store.root, Path(root))

    def test_case_and_whitespace_are_normalised(self):
        store = catalog_store.open_store(
            {"CATALOG_STORE": "  LOCAL  ", "CATALOG_LOCAL_ROOT": tempfile.mkdtemp()}
        )
        self.assertIsInstance(store, catalog_store.LocalStore)

    def test_explicit_r2_builds_the_r2_backend(self):
        store = catalog_store.open_store(dict(R2_ENV))
        self.assertIsInstance(store, catalog_store.R2Store)
        self.assertEqual(store.name, "r2")

    def test_r2_prefix_is_applied(self):
        store = catalog_store.open_store({**R2_ENV, "R2_PREFIX": "staging"})
        self.assertEqual(store.prefix, "staging/")

    def test_read_only_flag_applies_after_r2_selection(self):
        store = catalog_store.open_store(dict(R2_ENV), read_only=True)
        self.assertIsInstance(store, catalog_store.ReadOnlyStore)
        with self.assertRaises(catalog_store.CatalogError):
            store.put("anything", b"1")

    def test_each_missing_r2_variable_is_named(self):
        for name in catalog_store.REQUIRED_R2_VARS:
            with self.subTest(missing=name):
                env = {key: value for key, value in R2_ENV.items() if key != name}
                message = self.assertConfigError(env, name)
                self.assertIn("CATALOG_STORE=r2", message)

    def test_empty_r2_variable_counts_as_missing(self):
        env = {**R2_ENV, "R2_SECRET_ACCESS_KEY": "   "}
        self.assertConfigError(env, "R2_SECRET_ACCESS_KEY")

    def test_invalid_endpoint_fails_without_echoing_it(self):
        message = self.assertConfigError(
            {**R2_ENV, "R2_ENDPOINT": "typo-not-a-url.internal"}, "R2_ENDPOINT"
        )
        self.assertNotIn("typo-not-a-url", message)

    def test_errors_never_print_credential_values(self):
        combinations = [
            {key: value for key, value in R2_ENV.items() if key != "R2_BUCKET"},
            {**R2_ENV, "R2_ENDPOINT": "not a url"},
            {"CATALOG_STORE": "r2"},
            {},
        ]
        for env in combinations:
            with self.subTest(env=sorted(env)):
                try:
                    catalog_store.open_store(env)
                except catalog_store.CatalogConfigError as exc:
                    rendered = str(exc)
                    self.assertNotIn("access-key-value", rendered)
                    self.assertNotIn("secret-key-value", rendered)

    def test_incomplete_r2_never_falls_back_to_local(self):
        with self.assertRaises(catalog_store.CatalogConfigError):
            catalog_store.open_store({"CATALOG_STORE": "r2"})
        with self.assertRaises(catalog_store.CatalogConfigError):
            catalog_store.open_store({"CATALOG_STORE": "r2", "CATALOG_LOCAL_ROOT": tempfile.mkdtemp()})


class LocalPolicyTests(unittest.TestCase):
    """`local` is for laptops, not for a container that is replaced on deploy."""

    def test_local_is_refused_on_every_platform_marker(self):
        for marker in catalog_store.DEPLOYMENT_MARKERS:
            with self.subTest(marker=marker):
                with self.assertRaises(catalog_store.CatalogConfigError) as caught:
                    catalog_store.open_store({"CATALOG_STORE": "local", marker: "deployed"})
                message = str(caught.exception)
                self.assertIn(marker, message)
                self.assertIn(catalog_store.ALLOW_LOCAL_VAR, message)
                self.assertIn("CATALOG_STORE=r2", message)

    def test_explicit_override_allows_local_inside_a_container(self):
        root = tempfile.mkdtemp(prefix="allowed-local-")
        store = catalog_store.open_store({
            "CATALOG_STORE": "local",
            "RAILWAY_ENVIRONMENT_ID": "deployed",
            catalog_store.ALLOW_LOCAL_VAR: "1",
            "CATALOG_LOCAL_ROOT": root,
        })
        self.assertIsInstance(store, catalog_store.LocalStore)

    def test_blank_marker_does_not_count_as_a_deployment(self):
        store = catalog_store.open_store({
            "CATALOG_STORE": "local",
            "RAILWAY_ENVIRONMENT_ID": "   ",
            "CATALOG_LOCAL_ROOT": tempfile.mkdtemp(prefix="blank-marker-"),
        })
        self.assertIsInstance(store, catalog_store.LocalStore)

    def test_r2_is_unaffected_by_the_marker(self):
        self.assertIsInstance(
            catalog_store.open_store({**R2_ENV, "RAILWAY_ENVIRONMENT_ID": "deployed"}),
            catalog_store.R2Store,
        )


class EmptyInstanceTests(unittest.TestCase):
    """No generation means not ready, not an empty success."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(catalog_repo.reset)
        empty = catalog_store.LocalStore(Path(self.dir.name) / "store")
        self.repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(
                catalog.ActiveCatalog(empty, Path(self.dir.name) / "cache")
            )
        )

    def test_health_is_503_and_says_the_catalog_is_not_loaded(self):
        self.assertFalse(self.repository.load())
        response = TestClient(api.app, raise_server_exceptions=False).get("/health")
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertFalse(body["catalog_loaded"])
        self.assertEqual(body["status"], "never")

    def test_unreachable_storage_at_startup_is_not_ready(self):
        """Valid configuration, storage down, nothing activated yet: 503."""
        down = OutageTests._OutageStore(catalog_store.LocalStore(Path(self.dir.name) / "gone"))
        down.down = True
        repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(
                catalog.ActiveCatalog(down, Path(self.dir.name) / "gone-cache")
            )
        )
        self.assertFalse(repository.load())
        self.assertFalse(repository.ready())
        health = TestClient(api.app, raise_server_exceptions=False).get("/health")
        self.assertEqual(health.status_code, 503)
        self.assertFalse(health.json()["catalog_loaded"])

    def test_catalog_endpoints_are_503_not_empty(self):
        client = TestClient(api.app, raise_server_exceptions=False, headers={"Origin": "https://searchtern.net"})
        for path in ("/count", "/recent", "/dataset", "/sitemap.xml"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 503)

    def test_head_health_is_also_503(self):
        response = TestClient(api.app, raise_server_exceptions=False).head("/health")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.content, b"")

    def test_liveness_is_independent_of_the_catalog(self):
        client = TestClient(api.app, raise_server_exceptions=False)
        self.assertEqual(client.get("/livez").status_code, 200)
        self.assertEqual(client.get("/livez").json(), {"status": "alive"})
        self.assertEqual(client.head("/livez").status_code, 200)

    def test_readiness_is_503_without_a_generation(self):
        response = TestClient(api.app, raise_server_exceptions=False).get("/readyz")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ready"])


class OutageTests(unittest.TestCase):
    """A temporary storage outage is not a configuration error."""

    class _OutageStore:
        """Passes everything through until ``down`` is set, then fails reads."""

        name = "outage"

        def __init__(self, inner):
            self.inner = inner
            self.down = False

        def __getattr__(self, item):
            return getattr(self.inner, item)

        def _fail(self, key):
            raise catalog_store.CatalogError(f"R2 request for {key} failed after 3 attempts")

        def exists(self, key):
            if self.down:
                self._fail(key)
            return self.inner.exists(key)

        def get(self, key):
            if self.down:
                self._fail(key)
            return self.inner.get(key)

    def setUp(self):
        self.addCleanup(catalog_repo.reset)
        store, cache = catalog_fixtures.publish(ROWS)
        self.outage = self._OutageStore(store)
        self.repository = catalog_repo.configure(
            catalog_repo.CatalogRepository(catalog.ActiveCatalog(self.outage, cache))
        )
        self.assertTrue(self.repository.load())

    def test_activated_generation_keeps_serving_during_an_outage(self):
        generation = self.repository.generation()
        self.outage.down = True

        # refresh() forces the pointer read; a cached pointer inside its TTL is
        # why poll() alone can report "unchanged" during a short blip.
        with self.assertRaises(catalog.CatalogUnavailable):
            self.repository.refresh()
        self.assertEqual(self.repository.generation(), generation)

        client = TestClient(api.app, raise_server_exceptions=False)
        self.assertEqual(client.get("/count").status_code, 200)
        self.assertEqual(client.get("/count").json()["result"], 2)
        self.assertEqual(client.get("/recent", headers={"Origin": "https://searchtern.net"}).status_code, 200)

        health = client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["catalog_loaded"])
        self.assertEqual(health.json()["status"], "failed")
        self.assertNotIn("secret-key-value", json.dumps(health.json()))

    def test_health_is_200_once_a_generation_is_loaded(self):
        health = TestClient(api.app).get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["catalog_loaded"])
        self.assertEqual(health.json()["catalog_generation"], self.repository.generation())

    def test_readiness_is_200_and_reports_the_generation(self):
        response = TestClient(api.app).get("/readyz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["catalog_generation"], self.repository.generation())
        self.assertTrue(response.json()["ready"])

    def test_count_and_dataset_describe_the_same_generation(self):
        client = TestClient(api.app)
        count = client.get("/count")
        dataset = client.get("/dataset", headers={"Origin": "https://searchtern.net"})
        self.assertEqual(count.status_code, 200)
        self.assertEqual(dataset.status_code, 200)
        self.assertEqual(count.json()["result"], dataset.json()["count"])
        self.assertEqual(count.headers["X-Catalog-Generation"],
                         dataset.headers["X-Catalog-Generation"])
        self.assertEqual(count.headers["X-Catalog-Generation"],
                         self.repository.generation())

    def test_the_count_is_attributed_to_one_generation_under_one_lease(self):
        count, generation = self.repository.count_and_generation()
        self.assertEqual(count, 2)
        self.assertEqual(generation, self.repository.generation())

    def test_readiness_stays_200_during_a_storage_outage(self):
        # Serving does not depend on the store once the generation is activated.
        self.outage.down = True
        response = TestClient(api.app).get("/readyz")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ready"])

    def test_recovery_needs_no_restart(self):
        self.outage.down = True
        with self.assertRaises(catalog.CatalogUnavailable):
            self.repository.refresh()
        self.outage.down = False
        self.repository.refresh()
        health = TestClient(api.app).get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["catalog_loaded"])
        self.assertEqual(TestClient(api.app).get("/count").status_code, 200)


if __name__ == "__main__":
    unittest.main()
