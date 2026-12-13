"""Pre-serialized listing snapshots for the browser dataset.

/recent rebuilt its whole body (``json.dumps``) and its ETag (md5 of that body)
on every request, and GZipMiddleware compressed it again per request. At 79,601
rows that is ~34 MB of JSON and ~250 ms of CPU *per request*, including the 304
responses that exist to avoid sending the body at all.

Both endpoints now build their bytes once per ``read_db`` cache generation and
serve them from memory, so a request costs a dict lookup and a copy:

- ``legacy_artifact()``  the unchanged /recent payload (same JSON, same ETag).
- ``compact_artifact()`` the same listings as rows of arrays, without the two
  fields the frontend never reads, gzipped once for /dataset.

Nothing here touches the database directly; ``read_db.recent_internships()``
is still the only source, and ``cache_stamp()`` decides when to rebuild.
"""

import gzip
import hashlib
import json
import threading

import read_db

# Order matters: the frontend decoder maps by position, and the field list is
# shipped in the payload so a decoder never has to guess.
COMPACT_FIELDS = (
    "id",
    "company",
    "role",
    "location",
    "date",
    "link",
    "type",
    "season",
    "category",
    "visa_sponsor",
    "has_overview",
)

# gzip level 6: 4.44 MB vs 4.47 MB at level 9 for 2x the CPU. Built once per
# generation, so the cost is amortized, but there is no size win worth taking.
GZIP_LEVEL = 6

_lock = threading.Lock()
_legacy = None
_compact = None


def _etag(body: bytes) -> str:
    return '"' + hashlib.md5(body).hexdigest() + '"'


def compact_rows(rows) -> list:
    """Rows of arrays in COMPACT_FIELDS order.

    Drops ``last_seen_at`` (never read by the frontend) and ``ats`` (only the
    job detail response uses it, and that comes from /jobs/<id>). ``season``
    stays: /jobs renders it for non-"searchtern" listings.
    """
    out = []
    for r in rows:
        out.append([
            r.get("id"),
            r.get("company") or "",
            r.get("role") or "",
            r.get("location") or "",
            str(r.get("date") or ""),
            r.get("link") or "",
            r.get("type") or "",
            r.get("season") or "",
            r.get("category") or "",
            1 if r.get("visa_sponsor") is True else 0,
            1 if r.get("has_overview") else 0,
        ])
    return out


def _build_compact(rows) -> dict:
    payload = {
        "fields": list(COMPACT_FIELDS),
        "count": len(rows),
        "rows": compact_rows(rows),
    }
    body = json.dumps(payload, separators=(",", ":"), default=str).encode()
    return {
        "raw": body,
        "gzip": gzip.compress(body, GZIP_LEVEL),
        "etag": _etag(body),
        "count": payload["count"],
    }


def _build_legacy(rows) -> dict:
    body = json.dumps({"result": rows}, default=str).encode()
    return {"raw": body, "etag": _etag(body), "count": len(rows)}


def _artifact(kind: str):
    global _legacy, _compact
    cached = _legacy if kind == "legacy" else _compact
    stamp = read_db.cache_stamp()
    # stamp 0 means the cache was invalidated (or never filled): rebuild.
    if cached is not None and stamp and cached["stamp"] == stamp:
        return cached
    with _lock:
        cached = _legacy if kind == "legacy" else _compact
        stamp = read_db.cache_stamp()
        if cached is not None and stamp and cached["stamp"] == stamp:
            return cached
        rows = read_db.recent_internships()
        built = _build_legacy(rows) if kind == "legacy" else _build_compact(rows)
        built["stamp"] = read_db.cache_stamp()
        built["version"] = built["etag"].strip('"')[:16]
        if kind == "legacy":
            _legacy = built
        else:
            _compact = built
        return built


def legacy_artifact() -> dict:
    """Unchanged /recent body, serialized once per cache generation."""
    return _artifact("legacy")


def compact_artifact() -> dict:
    """Compact /dataset body, serialized and gzipped once per generation."""
    return _artifact("compact")


def reset() -> None:
    """Drop the cached artifacts (tests and explicit invalidations)."""
    global _legacy, _compact
    with _lock:
        _legacy = None
        _compact = None
