"""Read the published listing feed from its GitHub release assets.

The listings pipeline used to commit one monolithic ``pages/searchtern.json``.
It now publishes a small manifest plus gzipped newline-delimited shards as
assets of the ``feed-latest`` release, so consumers must discover the parts
instead of downloading a single 481 MB file.

This module is read-only: it downloads and parses, it never touches the
database. Ingestion decides what to do with the rows.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

MANIFEST_URL = (
    "https://github.com/KSaifStack/SearchTern-Listings/releases/download/feed-latest/manifest.json"
)
RELEASE_BASE_URL = "https://github.com/KSaifStack/SearchTern-Listings/releases/download/feed-latest/"

DEFAULT_TIMEOUT = 120
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 1.5
MAX_BACKOFF = 20.0
# A Retry-After header is honoured, but never unboundedly: a publisher cannot
# ask us to sleep for hours inside a scheduled ingestion.
RETRY_AFTER_DEFAULT = 5.0
MAX_RETRY_AFTER = 60.0

_SHA16_RE = re.compile(r"^[0-9a-f]{16}$")
JOB_TYPES = (
    "internship",
    "newgrad",
    "fulltime",
    "parttime",
    "contract",
    "temporary",
    "other",
)
_JOB_TYPE_ALIASES = {
    "intern": "internship",
    "interns": "internship",
    "internships": "internship",
    "new_grad": "newgrad",
    "newgrad": "newgrad",
    "new grad": "newgrad",
    "graduate": "newgrad",
    "full-time": "fulltime",
    "full time": "fulltime",
    "full_time": "fulltime",
    "part-time": "parttime",
    "part time": "parttime",
    "part_time": "parttime",
    "contractor": "contract",
    "contracts": "contract",
    "temp": "temporary",
    "temps": "temporary",
    "temporary": "temporary",
}
# A publisher's clock can be slightly ahead of ours; more than this is not
# skew, it is a corrupt or fabricated generation timestamp.
MAX_CLOCK_SKEW = timedelta(hours=1)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://)[^)]+\)", re.IGNORECASE)
# 4xx means the request or the release layout is wrong, so retrying the same
# URL only delays the failure. Timeouts and rate limits are still transient.
_RETRYABLE_4XX = ("408", "429")


def _is_permanent(error: Exception) -> bool:
    match = re.search(r"HTTP (\d{3})", str(error))
    if not match:
        return False
    status = match.group(1)
    return status.startswith("4") and status not in _RETRYABLE_4XX


class FeedError(Exception):
    """The published feed is missing, malformed, or failed validation."""


class RateLimited(FeedError):
    """A 429 from the feed host, carrying the wait it asked for (if any).

    Its own type so the retry loop can honour ``Retry-After`` instead of
    applying its own backoff, while every caller that already handles
    ``FeedError`` keeps working unchanged.
    """

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def parse_retry_after(value, now: datetime | None = None) -> float | None:
    """Seconds to wait, from a Retry-After header in either permitted form.

    RFC 9110 allows delta-seconds or an HTTP-date; both appear in the wild.
    Junk, a missing header, or a date in the past all yield ``None``/``0``, and
    every result is capped by ``MAX_RETRY_AFTER``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, min(float(text), MAX_RETRY_AFTER))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    return max(0.0, min((when - reference).total_seconds(), MAX_RETRY_AFTER))


# ── transport ────────────────────────────────────────────────────────────────


def http_get(url: str, timeout: int = DEFAULT_TIMEOUT) -> bytes:
    """GET a URL and return the body. Patched out in tests."""
    import requests  # imported here so importing this module needs no network stack

    response = requests.get(url, timeout=timeout, headers={"Accept-Encoding": "identity"})
    if response.status_code == 429:
        raise RateLimited(
            f"HTTP 429 for {url}", parse_retry_after(response.headers.get("Retry-After"))
        )
    if response.status_code != 200:
        raise FeedError(f"HTTP {response.status_code} for {url}")
    check_body_length(response.content, response.headers, url)
    return response.content


def check_body_length(body: bytes, headers, url: str) -> None:
    """Catch a truncated download here rather than at the checksum.

    A proxy that drops the connection can still hand back a 200 with a short
    body. Retrying is the right response, and the checksum would also catch it,
    but this makes the error legible and covers the manifest, which has no hash.
    """
    declared = headers.get("Content-Length") if headers else None
    if declared is None:
        return
    try:
        expected = int(declared)
    except (TypeError, ValueError):
        return
    if expected and len(body) != expected:
        raise FeedError(f"truncated body for {url}: {len(body)} of {expected} bytes")


def download(
    url: str,
    fetch=http_get,
    attempts: int = DEFAULT_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    sleep=time.sleep,
    transient_not_found: bool = False,
) -> bytes:
    """Fetch ``url``, retrying transient failures with capped exponential backoff.

    A 404 is normally permanent: it means the publisher changed the release
    layout, and retrying only delays the failure. The one exception is the
    manifest pointer, which is replaced in place during promotion. GitHub's
    asset replacement deletes the old asset before uploading the new one, so a
    reader can observe a brief 404 that is actually a publication in progress.
    ``transient_not_found=True`` retries that case; a shard 404 still fails
    immediately, because a missing shard is a real contract break.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        wait: float | None = None
        try:
            return fetch(url)
        except RateLimited as exc:
            # Honour the publisher's requested delay; this is not a broken
            # request, it is a throttled one.
            last_error = exc
            wait = exc.retry_after
        except FeedError as exc:
            last_error = exc
            if _is_permanent(exc) and not (transient_not_found and "HTTP 404" in str(exc)):
                raise
        except Exception as exc:  # timeouts, connection resets, TLS errors
            last_error = exc
        if attempt < attempts:
            delay = wait if wait is not None else backoff ** attempt
            sleep(min(delay, MAX_RETRY_AFTER))
    raise FeedError(f"giving up on {url} after {attempts} attempts: {last_error}")


# ── manifest ─────────────────────────────────────────────────────────────────


def parse_generated_at(value, now: datetime | None = None) -> datetime:
    """Validate the generation timestamp before any shard is downloaded.

    ``generated_at`` is the only way to tell a fresh feed from a re-uploaded
    old one. A missing, unparseable, or future timestamp means the publisher's
    contract is broken, so the feed is rejected here instead of being measured
    against the wrong age later.
    """
    if not isinstance(value, str) or not value.strip():
        raise FeedError("manifest has no generated_at")
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FeedError(f"manifest generated_at is not ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if parsed > now + MAX_CLOCK_SKEW:
        raise FeedError(f"manifest generated_at {value} is in the future")
    return parsed


def parse_manifest(payload: bytes | str | dict) -> dict:
    """Validate and normalize the release manifest.

    Returns ``{"generated_at", "rows", "shards": [{"path", "rows", "bytes", "sha256_16"}]}``.
    Anything unexpected raises ``FeedError`` rather than producing a half-trusted feed.
    """
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise FeedError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise FeedError("manifest is not an object")

    generated_at = payload.get("generated_at")
    parse_generated_at(generated_at)

    rows = payload.get("rows")
    if not isinstance(rows, int) or rows <= 0:
        raise FeedError(f"manifest rows must be a positive integer, got {rows!r}")

    raw_shards = payload.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise FeedError("manifest has no shards")

    shards = []
    for index, item in enumerate(raw_shards):
        if not isinstance(item, dict):
            raise FeedError(f"shard {index} is not an object")
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            raise FeedError(f"shard {index} has no path")
        part_rows = item.get("rows")
        if not isinstance(part_rows, int) or part_rows < 0:
            raise FeedError(f"shard {path} has invalid rows {part_rows!r}")
        digest = str(item.get("sha256_16", "")).lower()
        if not _SHA16_RE.match(digest):
            raise FeedError(f"shard {path} has no usable sha256_16 ({digest!r})")
        entry = {
            "path": path,
            "rows": part_rows,
            "bytes": item.get("bytes"),
            "sha256_16": digest,
        }
        # Additive private-contract field: a full digest over the inflated
        # payload. Public manifests do not carry it, and its absence changes
        # nothing for them.
        full = item.get("sha256")
        if full is not None:
            full = str(full).lower()
            if not re.match(r"^[0-9a-f]{64}$", full):
                raise FeedError(f"shard {path} has an invalid full sha256 ({full!r})")
            if full[:16] != digest:
                raise FeedError(f"shard {path} sha256 does not match its sha256_16")
            entry["sha256"] = full
        shards.append(entry)

    declared = sum(shard["rows"] for shard in shards)
    if declared != rows:
        raise FeedError(f"manifest rows={rows} but shards sum to {declared}")

    return {"generated_at": generated_at, "rows": rows, "shards": shards}


def shard_url(path: str, base: str = RELEASE_BASE_URL) -> str:
    """Release assets are flat, while manifest paths keep their ``shards/`` prefix."""
    name = path.rsplit("/", 1)[-1]
    return base + name


def decompress_shard(raw: bytes, path: str = "shard") -> bytes:
    """Inflate a shard once, so hashing and parsing share the same bytes."""
    try:
        return gzip.decompress(raw)
    except (OSError, EOFError) as exc:
        raise FeedError(f"{path} is not readable gzip: {exc}") from exc


def verify_shard(raw: bytes, content: bytes, shard: dict) -> None:
    """Check a shard against the manifest before parsing it.

    The publisher hashes the *uncompressed* payload (``sha256_16``) but records
    the *compressed* size (``bytes``), so both checks use different inputs.
    """
    full = hashlib.sha256(content).hexdigest()
    digest = full[:16]
    if digest != shard["sha256_16"]:
        raise FeedError(f"shard {shard['path']} checksum {digest} != {shard['sha256_16']}")
    declared_full = shard.get("sha256")
    if declared_full and full != declared_full:
        raise FeedError(
            f"shard {shard['path']} full checksum {full} != {declared_full}"
        )
    declared = shard.get("bytes")
    if isinstance(declared, int) and declared and len(raw) != declared:
        raise FeedError(f"shard {shard['path']} is {len(raw)} compressed bytes, manifest says {declared}")


# ── rows ─────────────────────────────────────────────────────────────────────


def iter_shard_rows(content: bytes, path: str = "shard"):
    """Yield decompressed newline-delimited JSON rows, one at a time.

    A generator on purpose: a shard holds 20,000 rows with multi-KB
    descriptions, and materializing them all as dicts doubled peak ingestion
    memory for no benefit.
    """
    text = io.TextIOWrapper(io.BytesIO(content), encoding="utf-8")
    for number, line in enumerate(text, 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise FeedError(f"{path}:{number} is not valid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise FeedError(f"{path}:{number} is not an object")
        yield row


def normalize_row(row: dict) -> dict:
    """Map one feed row onto the database columns the scraper already writes.

    The feed carries ISO timestamps and no category; ``date`` is left as the
    source string so ingestion can pass it through ``scraper.sort_date``.
    """
    job_type = str(row.get("job_type", "")).strip().lower()
    job_type = _JOB_TYPE_ALIASES.get(job_type, job_type)
    if job_type not in JOB_TYPES:
        job_type = "other"

    def text(key: str) -> str:
        value = row.get(key)
        return re.sub(r"\s+", " ", str(value or "")).strip()

    company = _MARKDOWN_LINK_RE.sub(r"\1", text("company"))
    return {
        "company": company,
        "role": text("role"),
        "location": text("location"),
        "date": text("date"),
        "link": text("link"),
        "type": job_type,
        "season": "searchtern",
        "ats": text("ats_type"),
        "description": text("description") or None,
        "visa_sponsor": str(row.get("visa_sponsor", "")).strip().lower() == "true",
        # Kept apart on purpose: the feed has no category, so anything here was
        # inferred, and inferred values must never look like source data.
        "category": "",
    }


def invalid_reason(job: dict) -> str:
    """Why a normalized row cannot be published, or ``""`` when it can."""
    if not job["company"]:
        return "missing company"
    if not job["role"]:
        return "missing role"
    if not job["company"].isascii() or not job["role"].isascii():
        return "non-english"
    link = job["link"]
    if not link:
        return "missing link"
    if not link.startswith(("http://", "https://")):
        return "non-http link"
    return ""


def iter_batches(
    fetch=http_get,
    manifest_url: str = MANIFEST_URL,
    attempts: int = DEFAULT_ATTEMPTS,
    limit_shards: int | None = None,
    sleep=time.sleep,
    source=None,
):
    """Yield one validated batch per shard as it is downloaded.

    Ingestion should consume this rather than ``load_jobs`` so only one shard's
    rows are in memory at a time, and so a database write can commit per batch.

    ``source`` is an optional provider (``feed_source.PublicSource`` or
    ``PrivateSource``). Supplying one changes only where the bytes come from:
    the same manifest validation, shard verification and row checks run for
    both, so a private generation cannot skip a gate.
    """
    if source is not None:
        manifest = parse_manifest(source.manifest())
    else:
        manifest = parse_manifest(download(manifest_url, fetch=fetch, attempts=attempts,
                                           sleep=sleep, transient_not_found=True))
    shards = manifest["shards"][:limit_shards] if limit_shards else manifest["shards"]

    for shard in shards:
        if source is not None:
            raw = source.shard(shard)
        else:
            raw = download(shard_url(shard["path"]), fetch=fetch, attempts=attempts,
                           sleep=sleep)
        content = decompress_shard(raw, shard["path"])
        verify_shard(raw, content, shard)
        jobs, rejected, reasons = [], 0, {}
        row_count = 0
        for row in iter_shard_rows(content, shard["path"]):
            row_count += 1
            job = normalize_row(row)
            reason = invalid_reason(job)
            if reason:
                rejected += 1
                reasons[reason] = reasons.get(reason, 0) + 1
                continue
            jobs.append(job)
        if shard["rows"] and row_count != shard["rows"]:
            raise FeedError(f"shard {shard['path']} has {row_count} rows, manifest says {shard['rows']}")
        yield {
            "manifest": manifest,
            "shard": shard["path"],
            "rows": row_count,
            "jobs": jobs,
            "rejected": rejected,
            "reasons": reasons,
        }


def load_jobs(
    fetch=http_get,
    manifest_url: str = MANIFEST_URL,
    attempts: int = DEFAULT_ATTEMPTS,
    limit_shards: int | None = None,
    sleep=time.sleep,
    source=None,
) -> dict:
    """Download and validate the whole feed into memory.

    Returns ``{"manifest", "jobs", "rejected", "reasons", "row_counts"}``.
    Raises ``FeedError`` if any shard is unavailable, truncated, or has the
    wrong checksum — a partial feed is never returned as if it were whole.

    For 144,000 rows use ``iter_batches``: it keeps one shard in memory instead
    of the whole feed.
    """
    jobs, rejected, reasons, counts = [], 0, {}, {}
    manifest = None
    for batch in iter_batches(
        fetch=fetch, manifest_url=manifest_url, attempts=attempts, limit_shards=limit_shards,
        sleep=sleep, source=source,
    ):
        manifest = batch["manifest"]
        jobs.extend(batch["jobs"])
        rejected += batch["rejected"]
        for reason, count in batch["reasons"].items():
            reasons[reason] = reasons.get(reason, 0) + count
        counts[batch["shard"]] = batch["rows"]
    if manifest is None:
        if source is not None:
            manifest = parse_manifest(source.manifest())
        else:
            manifest = parse_manifest(download(manifest_url, fetch=fetch, attempts=attempts,
                                               sleep=sleep, transient_not_found=True))
    return {
        "manifest": manifest,
        "jobs": jobs,
        "rejected": rejected,
        "reasons": reasons,
        "row_counts": counts,
    }
