"""Generation identity: canonical, recomputed, and identical to the producer.

The vector here is asserted by ``searchtern-api``'s
``tests/identity.test.ts`` as well. If the two implementations ever disagree
about canonical JSON, one of the two suites fails.
"""

import unittest

import feed_identity

A = "a" * 64
B = "b" * 64
VECTOR_MANIFEST = {
    "schema_version": 1,
    "generated_at": "2026-12-13T00:00:00Z",
    "rows": 3,
    "shards": [
        {
            "path": "shards/searchtern-00001-1111111111111111.json.gz",
            "rows": 1,
            "bytes": 111,
            "sha256": A,
            "sha256_16": A[:16],
        },
        {
            "path": "shards/searchtern-00000-2222222222222222.json.gz",
            "rows": 2,
            "bytes": 222,
            "sha256": B,
            "sha256_16": B[:16],
        },
    ],
}
VECTOR_ID = "gen1-2d509775217d97f591465a81181e5a297c8c7a2ae7ef1b85fb37ef2de56d5fd6"


class CanonicalTests(unittest.TestCase):
    def test_canonical_json_is_sorted_and_compact(self):
        self.assertEqual(
            feed_identity.canonical_json({"b": 1, "a": [2, {"d": 3, "c": 4}]}),
            b'{"a":[2,{"c":4,"d":3}],"b":1}',
        )
        self.assertEqual(
            feed_identity.canonical_json({"text": "héllo"}),
            '{"text":"héllo"}'.encode(),
        )

    def test_the_shared_vector_matches_the_producer(self):
        self.assertEqual(feed_identity.generation_id(VECTOR_MANIFEST), VECTOR_ID)
        self.assertTrue(feed_identity.is_generation_id(VECTOR_ID))


class IdentityTests(unittest.TestCase):
    def test_shard_order_is_not_part_of_the_identity(self):
        reversed_manifest = dict(VECTOR_MANIFEST)
        reversed_manifest["shards"] = list(reversed(VECTOR_MANIFEST["shards"]))
        self.assertEqual(feed_identity.generation_id(reversed_manifest), VECTOR_ID)

    def test_same_timestamp_different_content_has_a_different_id(self):
        other = dict(VECTOR_MANIFEST)
        other["shards"] = [dict(VECTOR_MANIFEST["shards"][0], bytes=112),
                           VECTOR_MANIFEST["shards"][1]]
        self.assertNotEqual(
            feed_identity.generation_id(VECTOR_MANIFEST),
            feed_identity.generation_id(other),
        )

    def test_every_identity_bearing_field_changes_the_id(self):
        mutations = [
            {"generated_at": "2026-12-13T00:00:01Z"},
            {"rows": 4},
            {"schema_version": 2},
        ]
        ids = set()
        for mutation in mutations:
            manifest = {**VECTOR_MANIFEST, **mutation}
            ids.add(feed_identity.generation_id(manifest))
        self.assertEqual(len(ids), len(mutations))
        self.assertNotIn(VECTOR_ID, ids)

    def test_verify_requires_the_manifest_to_name_the_claimed_generation(self):
        manifest = {**VECTOR_MANIFEST, "generation_id": VECTOR_ID}
        self.assertEqual(feed_identity.verify(manifest, VECTOR_ID), VECTOR_ID)
        with self.assertRaises(feed_identity.IdentityError):
            feed_identity.verify({**VECTOR_MANIFEST, "generation_id": VECTOR_ID},
                                 "gen1-" + "0" * 64)
        with self.assertRaises(feed_identity.IdentityError):
            feed_identity.verify(manifest, "2026-12-13T00:00:00Z")
        tampered = {**manifest, "rows": 4}
        with self.assertRaises(feed_identity.IdentityError):
            feed_identity.verify(tampered, VECTOR_ID)

    def test_missing_shard_fields_are_a_clear_error(self):
        broken = {**VECTOR_MANIFEST, "shards": [{"path": "shards/x.json.gz", "rows": 1}]}
        with self.assertRaises(feed_identity.IdentityError):
            feed_identity.generation_id(broken)


if __name__ == "__main__":
    unittest.main()
