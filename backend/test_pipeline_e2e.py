"""End-to-end: a published feed generation becomes the served catalog.

No network, no PostgreSQL, no R2. The producer half builds the same manifest and
gzip-sharded JSONL the upstream publication writes; the consumer half runs the
real ``release_feed`` validation followed by the real ``ingest`` pipeline into a
local ``catalog_store`` and activates it with the real catalog reader.

The private-API variant feeds the identical bytes through mocked signed URLs,
so both providers must produce the same generation id and the same catalog.

The upstream half of the chain (generation -> candidate record -> promotion ->
manifest verification) lives in ``SearchTern-Listings`` as
``Listings/test_publication_e2e.py``; the repositories are separate installs,
so the two harnesses are run side by side rather than imported into one process.
"""

import gzip
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import catalog
import catalog_store
import feed_identity
import feed_source
import ingest
import release_feed


def row(company, role="Software Engineer Intern", link=None, **extra):
    job = {
        "company": company,
        "role": role,
        "location": "Austin, TX",
        "date": "1",
        "link": link or f"https://example.com/jobs/{company.lower()}",
        "job_type": "internship",
        "visa_sponsor": "false",
        "ats_type": "greenhouse",
        "description": f"{company} builds things.",
    }
    job.update(extra)
    return job


ROWS = [row(name) for name in ("Acme", "Beta", "Gamma", "Delta")]


def synthetic_generation(rows, generated_at="2026-12-13T05:00:00Z"):
    """What the producer publishes: one manifest plus content-named shards."""
    half = (len(rows) + 1) // 2
    chunks = [rows[:half], rows[half:]]
    shards, assets = [], {}
    for index, chunk in enumerate(chunks):
        body = b"".join(json.dumps(item).encode() + b"\n" for item in chunk)
        raw = gzip.compress(body, mtime=0)
        name = f"searchtern-{index:05d}-{hashlib.sha256(raw).hexdigest()[:16]}.json.gz"
        digest = hashlib.sha256(body).hexdigest()
        shards.append({
            "path": f"shards/{name}",
            "rows": len(chunk),
            "bytes": len(raw),
            "sha256_16": digest[:16],
            "sha256": digest,
        })
        assets[name] = raw
    manifest = {
        "schema_version": 1,
        "generated_at": generated_at,
        "rows": len(rows),
        "shards": shards,
    }
    manifest["generation_id"] = feed_identity.generation_id(manifest)
    return manifest, assets


class FakeLock:
    def __init__(self):
        self.held = False
        self.acquired = 0

    def acquire(self):
        self.held = True
        self.acquired += 1
        return True

    def release(self):
        self.held = False


class PublicFeed:
    """The release endpoints, including one in-progress manifest 404."""

    def __init__(self, manifest, assets, flaky_manifest=False):
        self.manifest = manifest
        self.assets = assets
        self.flaky_manifest = flaky_manifest
        self.manifest_calls = 0

    def fetch(self, url):
        if url == release_feed.MANIFEST_URL:
            self.manifest_calls += 1
            if self.flaky_manifest and self.manifest_calls == 1:
                raise release_feed.FeedError(f"HTTP 404 for {url}")
            return json.dumps(self.manifest).encode()
        name = url.rsplit("/", 1)[-1]
        return self.assets[name]


class SignedApi:
    """The private API contract: envelope + short-lived https downloads."""

    def __init__(self, manifest, assets):
        self.manifest = manifest
        self.assets = assets
        self.calls = []

    def api(self, url, headers):
        self.calls.append((url, headers))
        generation = self.manifest["generation_id"]
        return json.dumps({
            "schema_version": 1,
            "generation_id": generation,
            "complete": True,
            "manifest": self.manifest,
            "downloads": {
                shard["path"]: {
                    "url": "https://signed.example.test/"
                           + shard["path"].rsplit("/", 1)[-1] + "?sig=x",
                    "generation_id": generation,
                    "expires_at": "2026-12-13T06:20:00Z",
                }
                for shard in self.manifest["shards"]
            },
        }).encode()

    def signed(self, url):
        from urllib.parse import urlsplit

        return self.assets[urlsplit(url).path.rsplit("/", 1)[-1]]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="searchtern-e2e-")
        self.root = Path(self._tmp.name)
        self.store = catalog_store.LocalStore(self.root / "store")
        self.gates = ingest.Gates(min_unique=1)

    def tearDown(self):
        self._tmp.cleanup()

    def publish(self, source, rows=ROWS, store=None):
        return ingest.ingest(
            publish=True, store=store or self.store, lock=FakeLock(),
            source=source, gates=self.gates,
            cache_root=str(self.root / "cache"),
        )

    def public(self, rows=ROWS, flaky=False):
        manifest, assets = synthetic_generation(rows)
        return feed_source.PublicSource(
            fetch=PublicFeed(manifest, assets, flaky_manifest=flaky).fetch,
            sleep=lambda _seconds: None,
        )

    def private(self, rows=ROWS):
        manifest, assets = synthetic_generation(rows)
        api = SignedApi(manifest, assets)
        return feed_source.PrivateSource(
            api_url="https://api.example.test", token="tok",
            allowed_hosts=frozenset({"signed.example.test"}),
            api_get=api.api, signed_get=api.signed, sleep=lambda _seconds: None,
        ), api

    def assert_served(self, generation, expected_rows):
        pointer = catalog_store.read_pointer(self.store)
        self.assertEqual(pointer["generation"], generation)
        self.assertEqual(pointer["rows"], expected_rows)
        manifest, blobs = catalog_store.fetch_verified(self.store, generation)
        payload = json.loads(gzip.decompress(blobs["dataset.json.gz"]))
        self.assertEqual(payload["count"], expected_rows)
        self.assertEqual(len(payload["rows"]), expected_rows)
        # The reader the API uses must activate the same generation.
        snapshot = catalog.activate(self.store, self.root / "read", generation)
        try:
            self.assertEqual(snapshot.count(), expected_rows)
            dataset = snapshot.dataset()
            payload = dataset[0] if isinstance(dataset, tuple) else dataset
            if isinstance(payload, (bytes, str)):
                payload = json.loads(payload)
            self.assertEqual(payload["count"], expected_rows)
            self.assertTrue(snapshot.job(snapshot.all_rows()[0]["id"]))
            self.assertTrue(snapshot.sitemap())
        finally:
            snapshot.close()
        # The SQLite artifact is a real database, not just bytes.
        path = self.root / "read.sqlite"
        path.write_bytes(gzip.decompress(blobs["catalog.sqlite.gz"]))
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("SELECT count(*) FROM jobs").fetchone()[0],
                             expected_rows)
        finally:
            connection.close()
        return manifest

    # ── public provider ──────────────────────────────────────────────────────
    def test_public_generation_is_staged_built_published_and_activated(self):
        report = self.publish(self.public(flaky=True))
        self.assertEqual(report["status"], "published")
        self.assertEqual(report["rows_unique"], len(ROWS))
        self.assertEqual(report["lineage"]["raw_rows"], len(ROWS))
        self.assert_served(report["generation"], len(ROWS))

    # ── private provider ─────────────────────────────────────────────────────
    def test_private_generation_takes_the_identical_pipeline(self):
        source, api = self.private()
        report = self.publish(source)
        self.assertEqual(report["status"], "published")
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][1]["Authorization"], "Bearer tok")
        self.assert_served(report["generation"], len(ROWS))
        # The served catalog must carry the provenance of the feed it came from,
        # not just the fact that some publication succeeded.
        status = catalog_store.read_status(self.store)
        self.assertEqual(status.get("last_feed_source"), "private")
        self.assertTrue(str(status.get("last_feed_generation") or "").startswith("gen1-"))
        self.assertTrue(status.get("last_feed_generated_at"))

    def test_public_and_private_generations_are_the_same_catalog(self):
        public_report = self.publish(self.public())
        private_source, _ = self.private()
        private_report = self.publish(private_source, store=catalog_store.LocalStore(
            self.root / "store-private"))
        self.assertEqual(public_report["generation"], private_report["generation"])
        self.assertEqual(public_report["rows_unique"], private_report["rows_unique"])

    # ── restart, failure, rollback ───────────────────────────────────────────
    def test_a_restarted_publisher_reuses_the_active_generation(self):
        first = self.publish(self.public())
        second = self.publish(self.public())
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["generation"], first["generation"])
        self.assert_served(first["generation"], len(ROWS))

    def test_a_corrupt_shard_leaves_the_previous_generation_serving(self):
        first = self.publish(self.public())
        manifest, assets = synthetic_generation([row("Omega")])
        name = next(iter(assets))
        assets[name] = gzip.compress(b'{"company": "Mallory"}\n', mtime=0)
        broken = feed_source.PublicSource(
            fetch=PublicFeed(manifest, assets).fetch, sleep=lambda _s: None)
        with self.assertRaises(release_feed.FeedError):
            self.publish(broken)
        self.assert_served(first["generation"], len(ROWS))
        status = catalog_store.read_status(self.store)
        self.assertEqual(status["last_attempt_status"], "failed")
        # A failed run records its error but never rewrites the provenance of
        # the catalog that is still being served.
        self.assertEqual(status["last_feed_source"], "public")

    def test_a_gate_failure_never_moves_the_pointer(self):
        first = self.publish(self.public())
        with self.assertRaises(ingest.IngestError):
            ingest.ingest(
                publish=True, store=self.store, lock=FakeLock(),
                source=self.public([row("Omega")]),
                gates=ingest.Gates(min_unique=1000),
                cache_root=str(self.root / "cache"),
            )
        self.assert_served(first["generation"], len(ROWS))

    def test_rollback_points_readers_at_the_retained_generation(self):
        first = self.publish(self.public())
        second = self.publish(self.public([row("Acme"), row("Beta"), row("Gamma"),
                                           row("Delta"), row("Omega")]))
        self.assertNotEqual(first["generation"], second["generation"])
        self.assert_served(second["generation"], len(ROWS) + 1)
        ingest.rollback(self.store, first["generation"])
        self.assert_served(first["generation"], len(ROWS))


if __name__ == "__main__":
    unittest.main()
