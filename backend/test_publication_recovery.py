"""Recovering from a publisher that was killed mid-upload.

The original failure: a publisher dies after writing some objects, the next run
builds the same generation id but different bytes (rows carry the time they were
seen), and ``_put_immutable`` refuses the retry with an error that looks like
corruption. These tests kill a real process, keep the pointer on the live
generation, and require the retry to succeed without weakening immutability for
the generation readers are actually served.
"""

import hashlib
import multiprocessing
import os
import signal
import tempfile
import unittest

import catalog_build
import catalog_store


def job(row_id=1, seen="2026-12-13T01:00:00+00:00"):
    return {
        "id": row_id,
        "company": "Acme",
        "role": "Software Engineer Intern",
        "location": "Austin, TX",
        "date": "3",
        "link": "https://boards.greenhouse.io/acme/1",
        "type": "internship",
        "season": "searchtern",
        "ats": "greenhouse",
        "category": "Software Engineering",
        "visa_sponsor": False,
        "has_overview": True,
        "last_seen_at": seen,
        "description": "Build things.",
    }


def artifacts(seen, generation="g2", extra_rows=0):
    rows = [job(index + 1, seen) for index in range(1 + extra_rows)]
    return catalog_build.build(
        rows, {"manifest_id": "abc123", "generated_at": "2026-12-13T01:00:00Z"}
    )


def _publish_then_die(root, generation, seen, kill_after_artifacts):
    """Child process: publish, then die without moving the pointer."""
    store = catalog_store.LocalStore(root)

    def die(store_, generation_, manifest):
        if kill_after_artifacts:
            raise SystemExit(3)  # nothing after this runs
        os.kill(os.getpid(), signal.SIGKILL)

    try:
        catalog_store.publish(store, generation, artifacts(seen)[0], before_pointer=die)
    except SystemExit:
        os.kill(os.getpid(), signal.SIGKILL)


class InterruptedPublicationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = self.dir.name
        self.store = catalog_store.LocalStore(self.root)
        catalog_store.publish(self.store, "g1", artifacts("2026-12-13T00:00:00+00:00", "g1")[0])

    def _kill_publish(self, generation, seen):
        ctx = multiprocessing.get_context("fork")
        proc = ctx.Process(target=_publish_then_die, args=(self.root, generation, seen, False))
        proc.start()
        proc.join(60)
        self.assertFalse(proc.is_alive(), "child publisher did not exit")
        self.assertEqual(proc.exitcode, -signal.SIGKILL)

    def test_a_killed_publish_leaves_the_live_generation_serving(self):
        self._kill_publish("g2", "2026-12-13T01:00:00+00:00")
        pointer = catalog_store.read_pointer(self.store)
        self.assertEqual(pointer["generation"], "g1")
        self.assertEqual(catalog_store.verify_generation(self.store, "g1")["generation"], "g1")
        self.assertTrue(
            self.store.list(catalog_store.GENERATION_PREFIX + "g2/"),
            "expected the killed publisher to have written candidate objects",
        )

    def test_retry_with_different_bytes_succeeds(self):
        self._kill_publish("g2", "2026-12-13T01:00:00+00:00")
        manifest = catalog_store.publish(
            self.store, "g2", artifacts("2026-12-13T05:00:00+00:00")[0]
        )
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g2")
        self.assertEqual(catalog_store.verify_generation(self.store, "g2")["generation"], "g2")
        self.assertEqual(manifest["generation"], "g2")
        # The abandoned candidate's objects were replaced, not left behind.
        self.assertEqual(len(self.store.list(catalog_store.GENERATION_PREFIX + "g2/")), 4)

    def test_the_previous_generation_is_untouched_by_recovery(self):
        before = {key: self.store.get(key) for key in self.store.list(
            catalog_store.GENERATION_PREFIX + "g1/")}
        self._kill_publish("g2", "2026-12-13T01:00:00+00:00")
        catalog_store.publish(self.store, "g2", artifacts("2026-12-13T05:00:00+00:00")[0])
        after = {key: self.store.get(key) for key in before}
        self.assertEqual(before, after)

    def test_the_live_generation_stays_immutable(self):
        with self.assertRaises(catalog_store.ImmutableObjectError):
            catalog_store.publish(
                self.store, "g1", artifacts("2026-12-13T07:00:00+00:00", "g1", extra_rows=1)[0]
            )
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g1")

    def test_republishing_identical_bytes_is_still_a_no_op(self):
        publishable = artifacts("2026-12-13T00:00:00+00:00", "g1")[0]
        catalog_store.publish(self.store, "g1", publishable)
        self.assertEqual(catalog_store.read_pointer(self.store)["generation"], "g1")


class _HookStore:
    """LocalStore that runs a one-shot callback after the next ``put``.

    Used to interleave a second publication at an exact point in the first one,
    deterministically, instead of hoping a thread scheduler cooperates.
    """

    def __init__(self, inner):
        self.inner = inner
        self.hook = None
        self.keys = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def put(self, key, *args, **kwargs):
        self.inner.put(key, *args, **kwargs)
        self.keys.append(key)
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()


class InterleavedPublicationTests(unittest.TestCase):
    """Two attempts at one generation without the advisory lock.

    The lock is the supported answer (``test_publication`` proves it works
    across processes). This bounds the damage when someone calls ``publish``
    directly -- a tool, a script, or a retry started before the dead publisher's
    connection was reaped -- and the attempts interleave.

    The property under test is not "both succeed". It is: whichever attempt
    finishes, the pointer names a generation that verifies, and the live
    generation keeps its bytes.
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.inner = catalog_store.LocalStore(self.dir.name)
        catalog_store.publish(self.inner, "g1", artifacts("2026-12-13T00:00:00+00:00", "g1")[0])
        self.live_before = {key: self.inner.get(key)
                            for key in self.inner.list(catalog_store.GENERATION_PREFIX + "g1/")}

    def test_interleaved_publication_never_leaves_a_mixed_generation(self):
        first_artifacts, first_meta = artifacts("2026-12-13T01:00:00+00:00")
        second_artifacts, second_meta = artifacts("2026-12-13T06:00:00+00:00")

        store = _HookStore(self.inner)
        finished = {}

        def second_publisher():
            finished["second"] = catalog_store.publish(
                store, "g2", second_artifacts, second_meta
            )

        # Fire the second attempt immediately after the first writes its
        # manifest, i.e. while the first is about to verify.
        store.hook = second_publisher
        with self.assertRaises(catalog_store.CatalogError):
            catalog_store.publish(store, "g2", first_artifacts, first_meta)

        self.assertEqual(finished["second"]["generation"], "g2")
        pointer = catalog_store.read_pointer(self.inner)
        self.assertEqual(pointer["generation"], "g2")
        # The published generation is internally consistent: exactly the four
        # objects, and every artifact matches the manifest that names it.
        catalog_store.verify_generation(self.inner, "g2")
        self.assertEqual(len(self.inner.list(catalog_store.GENERATION_PREFIX + "g2/")), 4)
        # And the generation readers were on before the race is byte-identical.
        self.assertEqual(
            self.live_before,
            {key: self.inner.get(key)
             for key in self.inner.list(catalog_store.GENERATION_PREFIX + "g1/")},
        )
        catalog_store.verify_generation(self.inner, "g1")

    def test_a_second_publisher_cannot_touch_the_live_generation(self):
        live = catalog_store.read_pointer(self.inner)["generation"]
        with self.assertRaises(catalog_store.ImmutableObjectError):
            catalog_store.publish(
                self.inner, live, artifacts("2026-12-13T09:00:00+00:00", live, extra_rows=1)[0]
            )
        self.assertEqual(catalog_store.read_pointer(self.inner)["generation"], live)
        catalog_store.verify_generation(self.inner, live)


class DeterministicBuildTests(unittest.TestCase):
    """What a retry may rely on, and what it may not."""

    def test_the_same_rows_build_byte_identical_artifacts(self):
        first, first_meta = artifacts("2026-12-13T01:00:00+00:00")
        second, second_meta = artifacts("2026-12-13T01:00:00+00:00")
        self.assertEqual(sorted(first), sorted(second))
        self.assertEqual(
            {name: hashlib.sha256(data).hexdigest() for name, data in first.items()},
            {name: hashlib.sha256(data).hexdigest() for name, data in second.items()},
        )
        self.assertEqual(first_meta, second_meta)

    def test_clock_stamped_rows_change_the_artifacts(self):
        """Why a retry cannot assume the bytes an interrupted run wrote.

        ``last_seen_at`` reaches the SQLite artifact; the publisher recomputes
        relative row dates too, which reaches the dataset. Either way, a second
        attempt at the same generation id is not guaranteed to be byte-identical,
        so recovery must clear the abandoned candidate rather than refuse it.
        """
        first, _ = artifacts("2026-12-13T01:00:00+00:00")
        second, _ = artifacts("2026-12-13T05:00:00+00:00")
        changed = [name for name in first if first[name] != second[name]]
        self.assertIn("catalog.sqlite.gz", changed)
        self.assertTrue(changed)


if __name__ == "__main__":
    unittest.main()
