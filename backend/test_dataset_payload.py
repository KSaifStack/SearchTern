"""Tests for the pre-serialized listing snapshots.

The bug these pin down: /recent rebuilt 34 MB of JSON and its ETag on every
request, so even the 304 that exists to save bandwidth cost a full
serialization. One artifact per cache generation fixes that, and /dataset adds a
compact gzipped body for the browser's local copy.

No database is required: the artifact builder is fed a patched row source.
"""

import gzip
import hashlib
import json
import os
import unittest
from unittest import mock

# read_db reads its DSN at import time; tests never connect.
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:1/unused")
os.environ.setdefault("API_KEY", "test-only")

import dataset_payload
import read_db

ROWS = [
    {
        "id": 7, "company": "Acme", "role": "SWE Intern", "location": "Remote",
        "date": "0", "link": "https://acme.test/jobs/7", "type": "internship",
        "season": "searchtern", "category": "Software Engineering",
        "visa_sponsor": True, "last_seen_at": "2026-12-12T00:00:00+00:00",
        "ats": "greenhouse", "has_overview": True,
    },
    {
        "id": 8, "company": "Globex", "role": "New Grad", "location": None,
        "date": "3", "link": "", "type": "newgrad", "season": None,
        "category": None, "visa_sponsor": False, "last_seen_at": None,
        "ats": None, "has_overview": False,
    },
]


class CompactRowTests(unittest.TestCase):
    def test_rows_follow_the_documented_field_order(self):
        rows = dataset_payload.compact_rows(ROWS)
        self.assertEqual(rows[0], [
            7, "Acme", "SWE Intern", "Remote", "0", "https://acme.test/jobs/7",
            "internship", "searchtern", "Software Engineering", 1, 1,
        ])

    def test_missing_values_become_empty_strings_and_zero_flags(self):
        row = dataset_payload.compact_rows(ROWS)[1]
        self.assertEqual(row[3], "")
        self.assertEqual(row[7], "")
        self.assertEqual(row[8], "")
        self.assertEqual(row[9], 0)
        self.assertEqual(row[10], 0)

    def test_field_list_matches_the_row_width(self):
        rows = dataset_payload.compact_rows(ROWS)
        width = len(dataset_payload.COMPACT_FIELDS)
        self.assertTrue(all(len(r) == width for r in rows))

    def test_description_and_last_seen_are_not_shipped(self):
        # Both are large (2.7 MB and unbounded) and the listings UI never reads
        # them; job detail comes from /jobs/<id>.
        self.assertNotIn("description", dataset_payload.COMPACT_FIELDS)
        self.assertNotIn("last_seen_at", dataset_payload.COMPACT_FIELDS)
        self.assertNotIn("ats", dataset_payload.COMPACT_FIELDS)

    def test_fields_the_listings_ui_reads_are_all_present(self):
        for name in ("id", "company", "role", "location", "date", "link",
                     "type", "season", "category", "visa_sponsor", "has_overview"):
            self.assertIn(name, dataset_payload.COMPACT_FIELDS)


class ArtifactCacheTests(unittest.TestCase):
    def setUp(self):
        dataset_payload.reset()
        self.stamp = 1000.0
        self.patcher = mock.patch.multiple(
            read_db,
            cache_stamp=mock.Mock(side_effect=lambda: self.stamp),
            recent_internships=mock.Mock(side_effect=lambda: ROWS),
        )
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        dataset_payload.reset()

    def test_compact_body_is_gzipped_json_with_a_content_etag(self):
        art = dataset_payload.compact_artifact()
        self.assertEqual(gzip.decompress(art["gzip"]), art["raw"])
        self.assertEqual(art["etag"], '"' + hashlib.md5(art["raw"]).hexdigest() + '"')
        payload = json.loads(art["raw"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["fields"], list(dataset_payload.COMPACT_FIELDS))
        self.assertEqual(len(payload["rows"]), 2)

    def test_compressed_body_is_smaller_than_the_raw_body(self):
        art = dataset_payload.compact_artifact()
        self.assertLess(len(art["gzip"]), len(art["raw"]))

    def test_body_is_built_once_per_cache_generation(self):
        dataset_payload.compact_artifact()
        dataset_payload.compact_artifact()
        dataset_payload.compact_artifact()
        self.assertEqual(read_db.recent_internships.call_count, 1)

    def test_a_new_cache_generation_rebuilds(self):
        first = dataset_payload.compact_artifact()
        self.stamp = 2000.0
        second = dataset_payload.compact_artifact()
        self.assertEqual(read_db.recent_internships.call_count, 2)
        self.assertEqual(first["etag"], second["etag"])  # same rows, same bytes
        self.assertEqual(second["stamp"], 2000.0)

    def test_invalidated_cache_never_serves_a_stale_artifact(self):
        dataset_payload.compact_artifact()
        self.stamp = 0  # what read_db.invalidate_cache() leaves behind
        dataset_payload.compact_artifact()
        self.assertEqual(read_db.recent_internships.call_count, 2)

    def test_legacy_body_keeps_the_recent_shape(self):
        art = dataset_payload.legacy_artifact()
        self.assertEqual(json.loads(art["raw"]), {"result": ROWS})
        self.assertEqual(art["etag"], '"' + hashlib.md5(art["raw"]).hexdigest() + '"')

    def test_version_is_derived_from_the_etag(self):
        art = dataset_payload.compact_artifact()
        self.assertEqual(art["version"], art["etag"].strip('"')[:16])


class DatasetEndpointTests(unittest.TestCase):
    def setUp(self):
        dataset_payload.reset()
        self.stamp = 1000.0
        self.patcher = mock.patch.multiple(
            read_db,
            cache_stamp=mock.Mock(side_effect=lambda: self.stamp),
            recent_internships=mock.Mock(side_effect=lambda: ROWS),
        )
        self.patcher.start()
        import api
        from fastapi.testclient import TestClient

        self.api = api
        self.client = TestClient(api.app)

    def tearDown(self):
        self.patcher.stop()
        dataset_payload.reset()
        self.client.close()

    def test_dataset_returns_every_row(self):
        res = self.client.get("/dataset")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["rows"][0][1], "Acme")
        self.assertEqual(res.headers["x-dataset-count"], "2")
        self.assertTrue(res.headers["x-dataset-version"])

    def test_dataset_is_gzipped_when_the_client_accepts_it(self):
        res = self.client.get("/dataset", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(res.headers.get("content-encoding"), "gzip")
        self.assertEqual(len(res.json()["rows"]), 2)  # client decodes it

    def test_dataset_answers_304_for_a_matching_etag(self):
        etag = self.client.get("/dataset").headers["etag"]
        res = self.client.get("/dataset", headers={"If-None-Match": etag})
        self.assertEqual(res.status_code, 304)
        self.assertEqual(res.content, b"")
        self.assertEqual(res.headers["etag"], etag)

    def test_dataset_answers_304_for_a_matching_version_param(self):
        # ?v= exists because If-None-Match is not a CORS-safelisted header, so
        # sending it forced a preflight before every revalidation.
        version = self.client.get("/dataset").headers["x-dataset-version"]
        res = self.client.get(f"/dataset?v={version}")
        self.assertEqual(res.status_code, 304)
        self.assertEqual(res.content, b"")

    def test_dataset_version_param_mismatch_returns_the_dataset(self):
        res = self.client.get("/dataset?v=staleversion")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()["rows"]), 2)

    def test_browsers_can_read_the_etag_header(self):
        # Cross-origin fetch() hides ETag and X-Dataset-* without this, which is
        # why the old /recent conditional request could never 304 in production.
        res = self.client.get("/dataset", headers={"Origin": "https://searchtern.net"})
        exposed = res.headers.get("access-control-expose-headers", "")
        for name in ("ETag", "X-Dataset-Version", "X-Dataset-Count"):
            self.assertIn(name.lower(), exposed.lower())

    def test_dataset_etag_changes_when_the_listings_change(self):
        etag = self.client.get("/dataset").headers["etag"]
        self.stamp = 2000.0
        rows = [dict(ROWS[0], id=99, role="Changed")]
        with mock.patch.object(read_db, "recent_internships", side_effect=lambda: rows):
            res = self.client.get("/dataset", headers={"If-None-Match": etag})
        self.assertEqual(res.status_code, 200)
        self.assertNotEqual(res.headers["etag"], etag)

    def test_dataset_response_is_cacheable_but_revalidated(self):
        res = self.client.get("/dataset")
        cache = res.headers["cache-control"]
        self.assertIn("public", cache)
        self.assertIn("must-revalidate", cache)
        self.assertIn("s-maxage", cache)

    def test_legacy_recent_still_serves_its_original_shape(self):
        res = self.client.get("/recent")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["result"][0]["id"], 7)
        etag = res.headers["etag"]
        self.assertEqual(self.client.get("/recent", headers={"If-None-Match": etag}).status_code, 304)

    def test_recent_and_dataset_agree_on_the_row_set(self):
        recent = self.client.get("/recent").json()["result"]
        compact = self.client.get("/dataset").json()["rows"]
        self.assertEqual([r["id"] for r in recent], [r[0] for r in compact])
        self.assertEqual([r["link"] for r in recent], [r[5] for r in compact])


if __name__ == "__main__":
    unittest.main()
