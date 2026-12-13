"""Run one catalog publication without the web process.

Ingestion used to live only inside the API process: an APScheduler job in the
same container that serves traffic. That couples publication to web-serving
availability, and a crashed or restarted web process silently stops the feed.

This entrypoint is the publisher half of the split:

    CATALOG_ROLE=publish  python publisher.py

It performs one bounded publication attempt (retrying only transient feed
transport errors), records the outcome through the normal ingest path, and
exits with a status a scheduler or orchestrator can act on:

    0  published, unchanged, or validated (dry run)
    1  failed (the previous generation is still live)
    2  busy: another publisher holds the advisory lock

It does not start a web server, register a scheduler, or import ``api``.
"""

from __future__ import annotations

import argparse
import json
import logging
import time

import feed_source
import ingest
import release_feed

logger = logging.getLogger("publisher")


def run(attempts: int = 3, backoff: float = 10.0, sleep=time.sleep, publish=None,
        busy_retries: int = 2) -> dict:
    """Attempt one publication with a bounded retry policy.

    Transient feed errors (network, short read, checksum) are retried because
    the next attempt re-reads the manifest. Contention is retried a bounded
    number of times rather than silently skipped: if another publisher is
    finishing, waiting briefly is correct. If the lock is still held after the
    budget, ``IngestBusy`` propagates and the caller reports exit 2. Validation
    failures are never retried; the feed failed a gate.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    # ``open_source`` fails closed before the first attempt when the private
    # source is selected without complete configuration, so a bad deployment
    # never publishes from an unintended feed.
    publish = publish or (lambda: ingest.ingest(
        publish=True, source=feed_source.open_source()))

    last_error: Exception | None = None
    contention = 0
    for attempt in range(1, attempts + 1):
        try:
            return publish()
        except ingest.IngestBusy:
            contention += 1
            ingest.note_contention()
            if contention > busy_retries:
                raise
            logger.warning(
                "publisher: lock held; retry %s/%s", contention, busy_retries
            )
            sleep(backoff * contention)
        except release_feed.FeedError as exc:
            last_error = exc
            logger.warning("publisher: attempt %s/%s failed: %s", attempt, attempts, exc)
            if attempt < attempts:
                sleep(backoff * attempt)
    raise ingest.IngestError(
        f"publication failed after {attempts} attempts: {last_error}"
    )


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(payload.get("status", "unknown"), payload.get("error") or "")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Publish the catalog once.")
    parser.add_argument("--attempts", type=int, default=3,
                        help="tries for transient feed errors (default 3)")
    parser.add_argument("--backoff", type=float, default=10.0,
                        help="base seconds between retries (default 10)")
    parser.add_argument("--busy-retries", type=int, default=2,
                        help="retries when another publisher holds the lock (default 2)")
    parser.add_argument("--json", action="store_true", help="print the ingest report as JSON")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        report = run(attempts=args.attempts, backoff=args.backoff,
                     busy_retries=args.busy_retries)
    except ingest.IngestBusy as exc:
        _emit({"status": "busy", "error": str(exc)}, args.json)
        return 2
    except Exception as exc:  # noqa: BLE001 - exit code, not a traceback, for a scheduler
        logger.error("publisher: failed — %s", exc)
        _emit({"status": "failed", "error": str(exc)}, args.json)
        return 1

    _emit(report, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
