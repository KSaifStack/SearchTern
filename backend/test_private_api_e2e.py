"""End-to-end: SearchTern consumes a real local private API.

Skipped unless the integration harness supplies its environment. Unlike the
mocked-provider tests, this one talks HTTPS to the actual Worker application
routing code, receives genuinely SigV4-presigned URLs (verified by a local
gateway), downloads and verifies the shards, and builds a real catalog.

Environment:
  SEARCHTERN_E2E_API          https://localhost:<port>
  SEARCHTERN_E2E_TOKEN        feed token
  SEARCHTERN_E2E_DOWNLOAD_HOSTS  comma-separated signed-URL hosts
  SEARCHTERN_E2E_PUBLIC_MANIFEST public baseline manifest URL (plain http is local)
  SEARCHTERN_E2E_GENERATION   exact generation id the API must return
  SEARCHTERN_E2E_ROWS         expected unique rows
  SEARCHTERN_E2E_WORKDIR      scratch directory
  SEARCHTERN_E2E_EXPECT        "pass" or "unauthorized"
"""

import gzip
import os
import unittest
from pathlib import Path

import catalog
import catalog_store
import feed_identity
import feed_source
import ingest
import release_feed

API = os.environ.get("SEARCHTERN_E2E_API")
TOKEN = os.environ.get("SEARCHTERN_E2E_TOKEN")
HOSTS = os.environ.get("SEARCHTERN_E2E_DOWNLOAD_HOSTS", "")
MANIFEST = os.environ.get("SEARCHTERN_E2E_PUBLIC_MANIFEST")
GENERATION = os.environ.get("SEARCHTERN_E2E_GENERATION")
EXPECTED_ROWS = int(os.environ.get("SEARCHTERN_E2E_ROWS", "0"))
WORKDIR = os.environ.get("SEARCHTERN_E2E_WORKDIR")


class Lock:
    def acquire(self):
        return True

    def release(self):
        return None


@unittest.skipUnless(API and TOKEN and MANIFEST and WORKDIR, "local private API harness not configured")
class PrivateApiEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(WORKDIR)
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = catalog_store.LocalStore(self.root / "catalog")
        self.env = {
            feed_source.SELECTOR: "private",
            feed_source.PRIVATE_URL_VAR: API,
            feed_source.PRIVATE_TOKEN_VAR: TOKEN,
            feed_source.PRIVATE_HOSTS_VAR: HOSTS,
        }

    def ingest_from(self, env, store=None, cache="cache"):
        source = feed_source.open_source(env=env)
        return ingest.ingest(
            publish=True,
            store=store or self.store,
            lock=Lock(),
            source=source,
            gates=ingest.Gates(min_unique=1),
            cache_root=str(self.root / cache),
        )

    def snapshot_ids(self, generation):
        snapshot = catalog.activate(self.store, self.root / "read", generation)
        try:
            return {row["id"] for row in snapshot.all_rows()}
        finally:
            snapshot.close()

    def test_the_api_returns_the_exact_generation_and_a_usable_catalog(self):
        expect = os.environ.get("SEARCHTERN_E2E_EXPECT", "pass")
        if expect == "unauthorized":
            self.check_bad_token()
            return
        if expect == "outage":
            self.check_outage()
            return

        # 1. The private API names the generation the harness just published.
        import requests

        response = requests.get(
            f"{API}/v1/feed/current",
            headers={"Authorization": f"Bearer {TOKEN}"},
            timeout=20,
        )
        self.assertEqual(response.status_code, 200)
        envelope = response.json()
        self.assertEqual(envelope["generation_id"], GENERATION)
        self.assertEqual(
            feed_identity.verify(envelope["manifest"], envelope["generation_id"]),
            GENERATION,
        )
        self.assertTrue(envelope["complete"])
        self.assertTrue(all(
            entry["generation_id"] == GENERATION
            for entry in envelope["downloads"].values()
        ))
        self.assertTrue(all(
            entry["url"].startswith("https://")
            for entry in envelope["downloads"].values()
        ))

        # 2. Ingestion through the real provider and pipeline.
        report = self.ingest_from(self.env)
        # A rollback replays a retained generation, so it may report either.
        self.assertIn(report["status"], ("published", "unchanged"))
        self.assertEqual(report["rows_unique"], EXPECTED_ROWS)
        pointer = catalog_store.read_pointer(self.store)
        self.assertEqual(pointer["rows"], EXPECTED_ROWS)
        private_ids = self.snapshot_ids(pointer["generation"])

        # 3. The public provider builds a coherent catalog through the same
        #    pipeline, and every public row is present in the private catalog.
        public_env = {
            feed_source.SELECTOR: "public",
            "SEARCHTERN_FEED_MANIFEST_URL": MANIFEST,
        }
        public_store = catalog_store.LocalStore(self.root / "catalog-public")
        public_report = self.ingest_from(public_env, store=public_store, cache="cache-public")
        # On a second harness run the public snapshot is unchanged.
        self.assertIn(public_report["status"], ("published", "unchanged"))
        public_pointer = catalog_store.read_pointer(public_store)
        snapshot = catalog.activate(public_store, self.root / "read-public", public_pointer["generation"])
        try:
            public_rows = snapshot.all_rows()
        finally:
            snapshot.close()
        self.assertGreater(len(public_rows), 0)
        self.assertTrue({row["id"] for row in public_rows}.issubset(private_ids))

        # 4. A restart reuses the active generation instead of rebuilding.
        again = self.ingest_from(self.env)
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["generation"], report["generation"])

        # 5. The catalog artifact is a real SQLite database with the same rows.
        pointer = catalog_store.read_pointer(self.store)
        _manifest, blobs = catalog_store.fetch_verified(self.store, pointer["generation"])
        path = self.root / "verify.sqlite"
        path.write_bytes(gzip.decompress(blobs["catalog.sqlite.gz"]))
        import sqlite3

        connection = sqlite3.connect(path)
        try:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM jobs").fetchone()[0],
                EXPECTED_ROWS,
            )
        finally:
            connection.close()

    def check_bad_token(self):
        before = catalog_store.read_pointer(self.store)
        with self.assertRaises(release_feed.FeedError):
            source = feed_source.open_source(env={**self.env,
                feed_source.PRIVATE_TOKEN_VAR: "wrong-token"})
            source.manifest()
        self.assertEqual(catalog_store.read_pointer(self.store), before)

    def check_outage(self):
        before = catalog_store.read_pointer(self.store)
        with self.assertRaises(release_feed.FeedError):
            source = feed_source.open_source(env=self.env)
            source.manifest()
        # The catalog the API serves is untouched by a private API outage.
        self.assertEqual(catalog_store.read_pointer(self.store), before)
        snapshot = catalog.activate(self.store, self.root / "read-outage", before["generation"])
        try:
            self.assertEqual(snapshot.count(), EXPECTED_ROWS)
        finally:
            snapshot.close()


if __name__ == "__main__":
    unittest.main()
