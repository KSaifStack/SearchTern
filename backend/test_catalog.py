"""Tests for the catalog storage, build, and read layers.

Everything runs against a temporary directory: no Cloudflare account, no
credentials, no network. The R2 adapter is exercised with a fake S3 client so
the adapter's own key mapping and pagination are tested without pretending a
real bucket was involved.
"""

import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import catalog
import catalog_build
import catalog_store
import dataset_payload


def job(row_id=1, company="Acme", role="Software Engineer Intern", location="Austin, TX",
        date="3", link="https://boards.greenhouse.io/acme/1", **extra):
    item = {
        "id": row_id,
        "company": company,
        "role": role,
        "location": location,
        "date": date,
        "link": link,
        "type": "internship",
        "season": "searchtern",
        "ats": "greenhouse",
        "category": "Software Engineering",
        "visa_sponsor": False,
        "has_overview": True,
        "last_seen_at": "2026-12-13T01:00:00+00:00",
        "description": "Build things.",
    }
    item.update(extra)
    return item


def artifacts(rows=None, generation="g1"):
    rows = [job()] if rows is None else rows
    return catalog_build.build(rows, {"manifest_id": "abc123", "generated_at": "2026-12-13T01:00:00Z"})


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = catalog_store.LocalStore(self.dir.name)
        self.addCleanup(self.dir.cleanup)

    def test_round_trip_and_prefix_listing(self):
        self.store.put("a/b/one.txt", b"1")
        self.store.put("a/b/two.txt", b"2")
        self.store.put("other.txt", b"3")
        self.assertTrue(self.store.exists("a/b/one.txt"))
        self.assertEqual(self.store.get("a/b/one.txt"), b"1")
        self.assertEqual(self.store.list("a/b/"), ["a/b/one.txt", "a/b/two.txt"])
        self.store.delete("a/b/one.txt")
        self.assertFalse(self.store.exists("a/b/one.txt"))

    def test_parent_traversal_is_refused(self):
        with self.assertRaises(catalog_store.CatalogError):
            self.store.put("../escape.txt", b"x")


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = catalog_store.LocalStore(self.dir.name)
        self.addCleanup(self.dir.cleanup)

    def _publish(self, generation="g1", rows=None, meta=None, keep=2):
        built, built_meta = artifacts(rows)
        meta = {**built_meta, **(meta or {})}
        return catalog_store.publish(self.store, generation, built, meta, keep=keep)

    def test_publish_writes_generation_manifest_and_pointer(self):
        manifest = self._publish()
        self.assertEqual(manifest["generation"], "g1")
        self.assertEqual(set(manifest["artifacts"]), set(catalog_store.REQUIRED_ARTIFACTS))
        pointer = catalog_store.read_pointer(self.store)
        self.assertEqual(pointer["generation"], "g1")
        self.assertEqual(pointer["rows"], manifest["rows"])
        catalog_store.verify_generation(self.store, "g1")

    def test_missing_artifact_fails_before_anything_is_written(self):
        built, _ = artifacts()
        built.pop("sitemap.xml.gz")
        with self.assertRaises(catalog_store.CatalogError):
            catalog_store.publish(self.store, "g1", built, {})
        self.assertIsNone(catalog_store.read_pointer(self.store))
        self.assertEqual(catalog_store.generations(self.store), [])

    def test_failure_before_the_pointer_leaves_the_previous_generation_live(self):
        self._publish("g1")

        class BrokenManifest(catalog_store.LocalStore):
            def put(self, key, data, content_type="application/octet-stream", **extra):
                if key.endswith("manifest.json"):
                    raise OSError("network down")
                return super().put(key, data, content_type, **extra)

        broken = BrokenManifest(self.dir.name)
        built, meta = artifacts(rows=[job(row_id=2, company="Beta")])
        with self.assertRaises(OSError):
            catalog_store.publish(broken, "g2", built, meta, keep=2)
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g1")
        catalog_store.verify_generation(self.store, "g1")

    def test_republishing_identical_bytes_is_idempotent(self):
        self._publish("g1")
        self._publish("g1")
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g1")

    def test_immutable_object_cannot_change(self):
        self._publish("g1")
        built, meta = artifacts(rows=[job(company="Changed")])
        with self.assertRaises(catalog_store.ImmutableObjectError):
            catalog_store.publish(self.store, "g1", built, meta)

    def test_corrupted_artifact_is_caught(self):
        self._publish("g1")
        key = catalog_store.generation_key("g1", "dataset.json.gz")
        self.store.put(key, b"tampered")
        with self.assertRaises(catalog_store.CatalogError):
            catalog_store.verify_generation(self.store, "g1")

    def test_retention_keeps_the_window_and_the_current_generation(self):
        for index in range(4):
            self._publish(f"g{index}", rows=[job(row_id=index + 1)], keep=2)
        remaining = catalog_store.generations(self.store)
        self.assertEqual(remaining, ["g2", "g3"])
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g3")

    def test_rollback_verifies_then_repoints(self):
        self._publish("g1", keep=2)
        self._publish("g2", rows=[job(row_id=2, company="Beta")], keep=2)
        catalog_store.rollback(self.store, "g1")
        pointer = catalog_store.read_pointer(self.store)
        self.assertEqual(pointer["generation"], "g1")
        with self.assertRaises(catalog_store.CatalogError):
            catalog_store.rollback(self.store, "nope")

    def test_open_store_requires_an_explicit_kind(self):
        # No default and no fallback: see test_catalog_config for the matrix.
        with self.assertRaises(catalog_store.CatalogConfigError):
            catalog_store.open_store({"CATALOG_LOCAL_ROOT": self.dir.name})
        with self.assertRaises(catalog_store.CatalogConfigError):
            catalog_store.open_store({"CATALOG_STORE": "gcs"})


class _FakeBody:
    """Streaming body with small chunks, so a one-chunk test proves nothing."""

    def __init__(self, data: bytes, chunk: int = 7):
        self._data = data
        self._chunk = chunk
        self._pos = 0
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            out, self._pos = self._data[self._pos:], len(self._data)
            return out
        out = self._data[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def iter_chunks(self, size: int):
        while True:
            chunk = self.read(size)
            if not chunk:
                return
            yield chunk

    def close(self) -> None:
        self.closed = True


class FakeS3:
    """Minimal S3 surface the adapter uses."""

    def __init__(self):
        self.objects = {}
        self.calls = []
        self.content_types = {}
        self.content_encodings = {}
        self.metadata = {}

    def put_object(self, Bucket, Key, Body, ContentType=None, ContentEncoding=None,
                   Metadata=None):
        self.calls.append(("put", Key))
        self.objects[Key] = Body
        self.content_types[Key] = ContentType
        self.content_encodings[Key] = ContentEncoding
        self.metadata[Key] = Metadata

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Body": _FakeBody(self.objects[Key])}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"ContentLength": len(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        # Two pages, so continuation handling is actually exercised.
        if ContinuationToken is None:
            page, rest = keys[:1], keys[1:]
        else:
            page, rest = keys[1:], []
        return {"Contents": [{"Key": k} for k in page], "IsTruncated": bool(rest),
                "NextContinuationToken": "next" if rest else None}


class ReadOnlyStoreTests(unittest.TestCase):
    """A serving process must not be able to publish, even by accident."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = catalog_store.LocalStore(Path(self.dir.name) / "store")
        built, meta = artifacts()
        catalog_store.publish(self.store, "g1", built, meta)

    def tearDown(self):
        self.dir.cleanup()

    def test_reads_pass_through_and_writes_are_refused(self):
        store = catalog_store.ReadOnlyStore(self.store)
        self.assertTrue(store.exists(catalog_store.POINTER_KEY))
        self.assertEqual(json.loads(store.get(catalog_store.POINTER_KEY))["generation"], "g1")
        self.assertIn(catalog_store.generation_key("g1", "manifest.json"), store.list("catalog/"))
        self.assertTrue(list(store.stream(catalog_store.generation_key("g1", "manifest.json"))))
        with self.assertRaises(catalog_store.CatalogError):
            store.put("anything", b"1")
        with self.assertRaises(catalog_store.CatalogError):
            store.delete(catalog_store.POINTER_KEY)
        self.assertTrue(catalog_store.read_pointer(self.store))

    def test_open_store_honours_the_read_only_flag(self):
        read_only = catalog_store.open_store(
            {"CATALOG_STORE": "local", "CATALOG_LOCAL_ROOT": self.dir.name}, read_only=True
        )
        self.assertIsInstance(read_only, catalog_store.ReadOnlyStore)
        writable = catalog_store.open_store(
            {"CATALOG_STORE": "local", "CATALOG_LOCAL_ROOT": self.dir.name}
        )
        self.assertIsInstance(writable, catalog_store.LocalStore)


class R2AdapterTests(unittest.TestCase):
    def test_prefix_mapping_and_pagination(self):
        client = FakeS3()
        store = catalog_store.R2Store("bucket", "https://example.invalid", "key", "secret",
                                      prefix="searchtern", client=client)
        store.put("a/one", b"1")
        store.put("a/two", b"2")
        self.assertIn("searchtern/a/one", client.objects)
        self.assertEqual(store.get("a/one"), b"1")
        self.assertTrue(store.exists("a/two"))
        self.assertEqual(store.list("a/"), ["a/one", "a/two"])
        store.delete("a/one")
        self.assertFalse(store.exists("a/one"))

    def test_incomplete_configuration_is_refused(self):
        with self.assertRaises(catalog_store.CatalogError):
            catalog_store.R2Store("bucket", "", "key", "secret", client=FakeS3())

    def test_publish_and_activate_through_the_adapter(self):
        """The whole publication and activation path, over the R2 key mapping."""
        client = FakeS3()
        store = catalog_store.R2Store("bucket", "https://example.invalid", "key", "secret",
                                      prefix="staging", client=client)
        built, meta = artifacts(generation="gen-r2")
        catalog_store.publish(store, "gen-r2", built, meta)

        sqlite_key = "staging/catalog/generations/gen-r2/catalog.sqlite.gz"
        self.assertEqual(client.content_encodings[sqlite_key], "gzip")
        self.assertEqual(client.content_types[sqlite_key], "application/vnd.sqlite3")
        self.assertEqual(client.metadata[sqlite_key]["sha256"],
                         catalog_store.sha256(client.objects[sqlite_key]))

        with tempfile.TemporaryDirectory() as cache:
            snapshot = catalog.activate(store, cache)
            try:
                self.assertEqual(snapshot.rows, 1)
                self.assertEqual(snapshot.job(snapshot.all_rows()[0]["id"])["company"], "Acme")
                self.assertEqual(snapshot.dataset()["count"], 1)
            finally:
                snapshot.close()

    def test_missing_object_is_not_retried(self):
        class Missing(Exception):
            response = {"Error": {"Code": "NoSuchKey"},
                        "ResponseMetadata": {"HTTPStatusCode": 404}}

        class Empty(FakeS3):
            attempts = 0

            def get_object(self, Bucket, Key):
                Empty.attempts += 1
                raise Missing()

        store = catalog_store.R2Store("bucket", "https://example.invalid", "key", "secret",
                                      client=Empty())
        with self.assertRaises(catalog_store.CatalogError):
            store.get("catalog/current.json")
        self.assertEqual(Empty.attempts, 1)

    def test_transient_error_is_retried(self):
        class Flaky(FakeS3):
            attempts = 0

            def get_object(self, Bucket, Key):
                Flaky.attempts += 1
                if Flaky.attempts < 2:
                    raise OSError("connection reset")
                return super().get_object(Bucket, Key)

        client = Flaky()
        client.objects["catalog/current.json"] = b'{"generation": "g"}'
        store = catalog_store.R2Store("bucket", "https://example.invalid", "key", "secret",
                                      client=client)
        with mock.patch.object(catalog_store, "RETRY_DELAY", 0):
            self.assertEqual(json.loads(store.get("catalog/current.json"))["generation"], "g")
        self.assertEqual(Flaky.attempts, 2)

    def test_streamed_artifact_is_verified_against_the_manifest(self):
        class Tampering(catalog_store.LocalStore):
            def stream(self, key, chunk_size=catalog_store.CHUNK_SIZE):
                yield from super().stream(key, chunk_size)
                # gzip ignores trailing bytes, so this inflates cleanly and can
                # only be caught by the size and digest check.
                yield b"\x00"

        with tempfile.TemporaryDirectory() as root:
            store = catalog_store.LocalStore(Path(root) / "store")
            built, meta = artifacts(generation="gen-tamper")
            catalog_store.publish(store, "gen-tamper", built, meta)
            cache = Path(root) / "cache"
            cache.mkdir()
            with self.assertRaises(catalog.CatalogUnavailable):
                catalog.activate(Tampering(Path(root) / "store"), cache, "gen-tamper")
            self.assertEqual(list(cache.glob("catalog-*.sqlite")), [])


class BuildTests(unittest.TestCase):
    def test_dataset_artifact_matches_the_served_contract(self):
        rows = [job(), job(row_id=2, company="Beta")]
        body = json.loads(gzip.decompress(catalog_build.dataset_artifact(rows)))
        self.assertEqual(body["fields"], list(dataset_payload.COMPACT_FIELDS))
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["rows"], dataset_payload.compact_rows(rows))

    def test_sitemap_lists_every_job(self):
        xml = gzip.decompress(catalog_build.sitemap_artifact([job(row_id=7), job(row_id=9)])).decode()
        self.assertIn("https://searchtern.net/jobs/7", xml)
        self.assertIn("https://searchtern.net/jobs/9", xml)

    def test_sqlite_model_answers_the_reader_queries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "catalog.sqlite"
            stats = catalog_build.build_sqlite([job(row_id=1), job(row_id=2, company="Beta")], path)
            self.assertEqual(stats["rows"], 2)
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                self.assertEqual(connection.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)
                self.assertEqual(
                    connection.execute("SELECT company FROM jobs WHERE id = 2").fetchone()[0], "Beta"
                )
            finally:
                connection.close()

    def test_empty_catalog_is_refused(self):
        with self.assertRaises(ValueError):
            catalog_build.build([])


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cache = tempfile.TemporaryDirectory()
        self.store = catalog_store.LocalStore(self.dir.name)
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(self.cache.cleanup)

    def _publish(self, generation, rows, keep=2):
        built, meta = artifacts(rows)
        return catalog_store.publish(self.store, generation, built, meta, keep=keep)

    def test_activate_opens_a_verified_generation(self):
        self._publish("g1", [job(row_id=1), job(row_id=2, company="Beta")])
        snapshot = catalog.activate(self.store, self.cache.name)
        self.addCleanup(snapshot.close)
        self.assertEqual(snapshot.count(), 2)
        self.assertEqual(snapshot.job(2)["company"], "Beta")
        self.assertTrue(snapshot.job(1)["has_overview"])
        self.assertIsInstance(snapshot.job(1)["visa_sponsor"], bool)
        self.assertEqual(len(snapshot.all_rows()), 2)

    def test_activate_without_a_pointer_is_unavailable(self):
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog.activate(self.store, self.cache.name)

    def test_corrupt_sqlite_is_rejected(self):
        self._publish("g1", [job()])
        key = catalog_store.generation_key("g1", "catalog.sqlite.gz")
        self.store.put(key, gzip.compress(b"not a database"))
        with self.assertRaises(catalog.CatalogUnavailable):
            catalog.activate(self.store, self.cache.name, "g1")

    def test_refresh_swaps_and_drops_the_previous_file(self):
        self._publish("g1", [job(row_id=1)], keep=2)
        active = catalog.ActiveCatalog(self.store, self.cache.name)
        first = active.refresh()
        old_path = first.path

        self._publish("g2", [job(row_id=2, company="Beta")], keep=2)
        second = active.refresh()
        self.addCleanup(second.close)
        self.assertEqual(second.generation, "g2")
        self.assertEqual(second.count(), 1)
        self.assertFalse(old_path.exists())

    def test_failed_refresh_keeps_the_previous_generation_active(self):
        self._publish("g1", [job(row_id=1)], keep=2)
        active = catalog.ActiveCatalog(self.store, self.cache.name)
        first = active.refresh()
        self.addCleanup(first.close)

        self._publish("g2", [job(row_id=2)], keep=2)
        self.store.put(catalog_store.generation_key("g2", "catalog.sqlite.gz"), b"junk")
        with self.assertRaises(catalog.CatalogUnavailable):
            active.refresh()
        self.assertEqual(active.current().generation, "g1")
        self.assertEqual(active.current().count(), 1)

    def test_find_and_search(self):
        self._publish("g1", [
            job(row_id=1, role="Machine Learning Intern"),
            job(row_id=2, company="Beta", role="Data Analyst Intern"),
        ])
        snapshot = catalog.activate(self.store, self.cache.name)
        self.addCleanup(snapshot.close)
        self.assertEqual([r["id"] for r in snapshot.find(company="Beta")], [2])
        found = snapshot.search("machine")
        self.assertIn(1, [r["id"] for r in found])


if __name__ == "__main__":
    unittest.main()
