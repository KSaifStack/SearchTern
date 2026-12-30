"""Read the active catalog generation from its SQLite artifact.

A backend instance keeps one active generation. Refresh is an atomic swap:

    read pointer -> fetch + verify every artifact -> inflate catalog to a temp
    file -> PRAGMA integrity_check -> open read-only -> check schema version and
    row count -> swap the in-memory reference -> retire the previous generation

Nothing is swapped until every check passes, so a corrupt or half-downloaded
candidate leaves the last known good generation serving traffic. A stale but
complete catalog is always preferred to an empty one.

A request takes a *lease* on the generation it starts with (``ActiveCatalog.lease``)
and keeps it for the whole request. A refresh closes the previous database only
when its last lease is released, so one request can never read job metadata from
generation A and keyword data from generation B, and never sees a file unlinked
out from under it.

The database file is opened with ``mode=ro`` so an API request can never write
to it, and each generation gets its own file: two generations can never end up
sharing one database.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import catalog_build
import catalog_store

# Columns the old SQL query returned, in the same order the API serialises them.
JOB_COLUMNS = (
    "id", "company", "role", "location", "date", "link", "type", "season",
    "ats", "category", "visa_sponsor", "last_seen_at", "has_overview",
)
_SELECT = ", ".join(JOB_COLUMNS)

# How often a worker re-reads the pointer. It is a ~120 byte object, so polling
# it is cheap; the 93 MB catalog is only downloaded when the generation changes.
DEFAULT_POINTER_TTL = float(os.environ.get("CATALOG_POINTER_TTL_SECONDS", "30"))
DEFAULT_REFRESH_SECONDS = float(os.environ.get("CATALOG_REFRESH_SECONDS", "60"))


class CatalogUnavailable(Exception):
    """No verified generation could be activated."""


# Two activations of the same generation share one cached file, so the file is
# refcounted: the first snapshot to open it does not own it exclusively, and the
# last one to close is the one that removes it.
_PATH_USERS: dict[str, int] = {}
_PATH_LOCK = threading.Lock()


def _claim_path(path: Path) -> None:
    with _PATH_LOCK:
        _PATH_USERS[str(path)] = _PATH_USERS.get(str(path), 0) + 1


def _release_path(path: Path) -> None:
    with _PATH_LOCK:
        remaining = _PATH_USERS.get(str(path), 0) - 1
        if remaining > 0:
            _PATH_USERS[str(path)] = remaining
            return
        _PATH_USERS.pop(str(path), None)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class Snapshot:
    """One verified generation, opened read-only.

    Requests use it through ``lease()``; the object itself is never closed while
    a lease is open.
    """

    def __init__(self, generation: str, path: Path, manifest: dict, artifacts: dict[str, bytes]):
        self.generation = generation
        self.path = path
        self.manifest = manifest
        self.rows = int(manifest.get("rows") or 0)
        self.dataset_gzip: bytes = artifacts["dataset.json.gz"]
        self.sitemap_gzip: bytes = artifacts["sitemap.xml.gz"]
        self.published_at = manifest.get("published_at") or manifest.get("source_generated_at")
        self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        _claim_path(path)
        # One connection is shared by every request thread, so queries are
        # serialised. They are millisecond reads; correctness is worth more.
        self._lock = threading.Lock()
        self._leases = 0
        self._retired = False
        self._closed = False
        self._recent: dict | None = None
        self._dataset: dict | None = None
        self._sitemap: bytes | None = None
        self._sitemap_parts: tuple[bytes, list[bytes]] | None = None
        self._cache_lock = threading.Lock()

    # ── lifetime ─────────────────────────────────────────────────────────────

    def acquire(self) -> "Snapshot":
        with self._lock:
            self._leases += 1
        return self

    def release(self) -> None:
        with self._lock:
            self._leases = max(0, self._leases - 1)
            last = self._leases == 0 and self._retired
        if last:
            self._close()

    def retire(self) -> None:
        """Mark for closure. Closes now if nothing is reading it."""
        with self._lock:
            self._retired = True
            last = self._leases == 0
        if last:
            self._close()

    def _close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._conn.close()
        except sqlite3.Error:
            pass
        _release_path(self.path)

    def close(self) -> None:
        self._close()

    # ── queries ──────────────────────────────────────────────────────────────

    def _all(self, sql: str, params=()) -> list[dict]:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            return [_as_dict(row) for row in cursor.fetchall()]

    def _one(self, sql: str, params=()) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return _as_dict(row) if row else None

    def count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT count(*) FROM jobs").fetchone()[0]

    def job(self, job_id: int) -> dict | None:
        """Full row, including the fields /jobs/<id> has always returned."""
        row = self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not row:
            return None
        row["visa_sponsor"] = bool(row.get("visa_sponsor"))
        row["has_overview"] = bool(row.get("has_overview"))
        row.pop("date_num", None)
        row.pop("fingerprint", None)
        return row

    def job_by_fingerprint(self, fingerprint: str) -> dict | None:
        row = self._one(
            f"SELECT {_SELECT} FROM jobs WHERE fingerprint = ? ORDER BY date_num, id LIMIT 1",
            (fingerprint,),
        )
        return row

    def all_rows(self) -> list[dict]:
        """All listings in the order the API serves them (newest first)."""
        return self._all(f"SELECT {_SELECT} FROM jobs ORDER BY date_num, id")

    def iter_rows(self, chunk: int = 2000):
        """Stream listings for ranking without materialising 79k dicts."""
        offset = 0
        while True:
            rows = self._all(
                f"SELECT {_SELECT} FROM jobs ORDER BY date_num, id LIMIT ? OFFSET ?",
                (chunk, offset),
            )
            if not rows:
                return
            yield from rows
            if len(rows) < chunk:
                return
            offset += chunk

    def iter_full_rows(self, chunk: int = 2000):
        """Stream complete rows, including description. Used by parity tooling."""
        offset = 0
        while True:
            rows = self._all(
                "SELECT * FROM jobs ORDER BY date_num, id LIMIT ? OFFSET ?", (chunk, offset)
            )
            if not rows:
                return
            for row in rows:
                row.pop("date_num", None)
                row.pop("fingerprint", None)
                yield row
            if len(rows) < chunk:
                return
            offset += chunk

    def find(self, company: str = "", role: str = "", location: str = "") -> list[dict]:
        clauses, values = [], []
        for column, value in (("company", company), ("role", role), ("location", location)):
            if value:
                clauses.append(f"{column} = ?")
                values.append(value)
        if not clauses:
            return []
        return self._all(
            f"SELECT {_SELECT} FROM jobs WHERE {' AND '.join(clauses)} ORDER BY date_num, id",
            values,
        )

    def _contains(self, column: str, term: str, limit: int | None = None) -> list[dict]:
        """Case-insensitive substring match, the SQLite equivalent of ILIKE.

        SQLite's lower() folds ASCII only, so a non-ASCII needle matches
        case-sensitively. Every producers' spelling in the feed is ASCII, and a
        miss degrades to a smaller result set, never to a wrong one.
        """
        term = (term or "").strip()
        if not term:
            return []
        sql = (f"SELECT {_SELECT} FROM jobs WHERE lower({column}) LIKE lower(?) "
               "ORDER BY date_num, id")
        params: tuple = (f"%{term}%",)
        if limit:
            sql += " LIMIT ?"
            params += (limit,)
        return self._all(sql, params)

    def by_location(self, term: str, limit: int | None = None) -> list[dict]:
        return self._contains("location", term, limit)

    def by_company(self, term: str, limit: int | None = None) -> list[dict]:
        return self._contains("company", term, limit)

    def by_role(self, term: str, limit: int | None = None) -> list[dict]:
        return self._contains("role", term, limit)

    def search(self, term: str, limit: int = 100) -> list[dict]:
        """Keyword search over company/role/location.

        FTS5 when the build has it, LIKE when the local SQLite does not. The
        fallback matches the same columns, so results stay a superset rather
        than silently returning nothing.
        """
        term = (term or "").strip()
        if not term:
            return []
        try:
            with self._lock:
                cursor = self._conn.execute(
                    f"SELECT {', '.join('j.' + c for c in JOB_COLUMNS)} "
                    "FROM jobs_fts f JOIN jobs j ON j.id = f.rowid "
                    "WHERE jobs_fts MATCH ? ORDER BY j.date_num, j.id LIMIT ?",
                    (f"{term}*", limit),
                )
                return [_as_dict(row) for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            like = f"%{term}%"
            return self._all(
                f"SELECT {_SELECT} FROM jobs "
                "WHERE company LIKE ? OR role LIKE ? OR location LIKE ? "
                "ORDER BY date_num, id LIMIT ?",
                (like, like, like, limit),
            )

    # ── prebuilt response bodies ─────────────────────────────────────────────

    def dataset(self) -> dict:
        """``/dataset`` body. Decompressed once per generation, not per request."""
        with self._cache_lock:
            if self._dataset is None:
                raw = gzip.decompress(self.dataset_gzip)
                self._dataset = {
                    "raw": raw,
                    "gzip": self.dataset_gzip,
                    "etag": self.manifest.get("dataset_etag") or _etag(raw),
                    "version": self.manifest.get("dataset_version") or _etag(raw).strip('"')[:16],
                    "count": self.rows,
                }
            return self._dataset

    def recent(self) -> dict:
        """``/recent`` body, serialized once per generation."""
        with self._cache_lock:
            if self._recent is None:
                raw = json.dumps({"result": self.all_rows()}, default=str).encode()
                self._recent = {"raw": raw, "etag": _etag(raw), "count": self.rows}
            return self._recent

    def sitemap(self) -> bytes:
        with self._cache_lock:
            if self._sitemap is None:
                self._sitemap = gzip.decompress(self.sitemap_gzip)
            return self._sitemap

    def sitemap_document(self, part: int = 0) -> bytes | None:
        """Sitemap index/chunk document. Large catalogs split at 50,000 URLs."""
        with self._cache_lock:
            if self._sitemap_parts is None:
                if self._sitemap is None:
                    self._sitemap = gzip.decompress(self.sitemap_gzip)
                self._sitemap_parts = _split_sitemap(self._sitemap)
            index, chunks = self._sitemap_parts
        if not chunks:
            return index if part == 0 else None
        if part == 0:
            return index
        if 1 <= part <= len(chunks):
            return chunks[part - 1]
        return None


def _split_sitemap(full: bytes) -> tuple[bytes, list[bytes]]:
    """Keep small sitemaps as one file; split larger ones into an index + chunks."""
    text = full.decode()
    entries = re.findall(r"  <url>.*?</url>", text)
    max_urls = 50000
    if len(entries) <= max_urls:
        return full, []
    chunks = [entries[i:i + max_urls] for i in range(0, len(entries), max_urls)]
    header = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    docs = [(header + "\n".join(chunk) + "\n</urlset>\n").encode() for chunk in chunks]
    index = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(
            f"  <sitemap><loc>{catalog_build.SITE}/sitemap.xml?part={i}</loc></sitemap>"
            for i in range(1, len(docs) + 1)
        )
        + "\n</sitemapindex>\n"
    ).encode()
    return index, docs


def _etag(body: bytes) -> str:
    return '"' + hashlib.md5(body).hexdigest() + '"'


def _as_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    # Match the JSON the API produced from PostgreSQL: booleans, not 0/1.
    data["visa_sponsor"] = bool(data.get("visa_sponsor"))
    data["has_overview"] = bool(data.get("has_overview"))
    return data


class _VerifiedStream:
    """File-like over a chunk stream that hashes what it hands to the parser."""

    def __init__(self, chunks, meta: dict):
        self._chunks = iter(chunks)
        self._meta = meta
        self._buffer = b""
        self._digest = hashlib.sha256()
        self._total = 0
        self._empty = False

    def _pull(self) -> bool:
        if self._empty:
            return False
        try:
            chunk = next(self._chunks)
        except StopIteration:
            self._empty = True
            return False
        self._digest.update(chunk)
        self._total += len(chunk)
        self._buffer += chunk
        return True

    def read(self, size: int = -1) -> bytes:
        while not self._empty and (size < 0 or len(self._buffer) < size):
            if not self._pull():
                break
        if size < 0:
            out, self._buffer = self._buffer, b""
            return out
        out, self._buffer = self._buffer[:size], self._buffer[size:]
        return out

    def drain(self) -> None:
        while self._pull():
            self._buffer = b""

    def check(self) -> None:
        declared_bytes = self._meta.get("bytes")
        if declared_bytes is not None and self._total != declared_bytes:
            raise catalog_store.CatalogError(
                f"catalog.sqlite.gz is {self._total} bytes, manifest says {declared_bytes}"
            )
        if self._digest.hexdigest() != self._meta.get("sha256"):
            raise catalog_store.CatalogError(
                "catalog.sqlite.gz checksum does not match the manifest"
            )


def activate(store, cache_dir: str | Path, generation: str | None = None) -> Snapshot:
    """Download, verify, and open a generation. Raises ``CatalogUnavailable``.

    ``generation`` defaults to the pointer's current generation, which is what
    normal startup and refresh use.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)

    if generation is None:
        try:
            pointer = catalog_store.read_pointer(store)
        except catalog_store.CatalogError as exc:
            raise CatalogUnavailable(str(exc)) from exc
        if not pointer:
            raise CatalogUnavailable("no catalog has been published yet")
        generation = pointer["generation"]

    try:
        # Only the small artifacts are held in memory; the database streams.
        manifest, blobs = catalog_store.fetch_verified(
            store, generation, names=("dataset.json.gz", "sitemap.xml.gz")
        )
    except catalog_store.CatalogError as exc:
        raise CatalogUnavailable(str(exc)) from exc
    version = manifest.get("schema_version")
    if version != catalog_build.SCHEMA_VERSION:
        raise CatalogUnavailable(
            f"generation {generation} has schema version {version}, "
            f"this build expects {catalog_build.SCHEMA_VERSION}"
        )

    # Inflate straight to disk in chunks. The uncompressed catalog is several
    # hundred megabytes; holding it in memory on every worker is exactly the
    # kind of thing that turns a refresh into an OOM kill.
    target = cache_dir / f"catalog-{generation}.sqlite"
    expected_bytes = int(manifest.get("sqlite_raw_bytes") or 0)
    if not target.exists() or (expected_bytes and target.stat().st_size != expected_bytes):
        with tempfile.NamedTemporaryFile(dir=cache_dir, delete=False, suffix=".sqlite") as handle:
            temp_path = Path(handle.name)
            # Stream the compressed artifact through the hasher and the inflater
            # at once: a 143 MB bytes object per activation is exactly what the
            # old in-memory path did, and R2 egress makes re-downloading to
            # verify twice worse still.
            source = _VerifiedStream(
                store.stream(catalog_store.generation_key(generation, "catalog.sqlite.gz")),
                manifest["artifacts"]["catalog.sqlite.gz"],
            )
            try:
                with gzip.GzipFile(fileobj=source) as inflated:
                    shutil.copyfileobj(inflated, handle, 1024 * 1024)
                source.drain()
                source.check()
            except (OSError, EOFError, catalog_store.CatalogError) as exc:
                handle.close()
                temp_path.unlink(missing_ok=True)
                raise CatalogUnavailable(
                    f"generation {generation} could not be read: {exc}"
                ) from exc
        # Rename only after the whole file is on disk: a crash leaves a .sqlite
        # temp file, never a truncated catalog under the final name.
        temp_path.replace(target)

    try:
        probe = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            check = probe.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise CatalogUnavailable(f"generation {generation} failed integrity check: {check}")
            found = probe.execute("SELECT count(*) FROM jobs").fetchone()[0]
            probe.execute("SELECT id, company FROM jobs LIMIT 1").fetchall()
        finally:
            probe.close()
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        raise CatalogUnavailable(f"generation {generation} is not a usable catalog: {exc}") from exc

    expected = int(manifest.get("rows") or 0)
    if expected and found != expected:
        target.unlink(missing_ok=True)
        raise CatalogUnavailable(
            f"generation {generation} has {found} rows, manifest says {expected}"
        )

    snapshot = Snapshot(generation, target, manifest, blobs)
    # One real query through the object that will serve traffic, so a catalog
    # that opens but cannot answer is rejected here rather than on a request.
    try:
        if snapshot.count() != found:
            raise CatalogUnavailable(f"generation {generation} row count changed after open")
    except sqlite3.Error as exc:
        snapshot.close()
        raise CatalogUnavailable(f"generation {generation} failed its probe query: {exc}") from exc
    return snapshot


class Lease:
    """A request-scoped hold on one generation."""

    __slots__ = ("snapshot", "_closed")

    def __init__(self, snapshot: Snapshot):
        self.snapshot = snapshot.acquire()
        self._closed = False

    def __enter__(self) -> Snapshot:
        return self.snapshot

    def __exit__(self, *exc) -> None:
        self.release()

    def release(self) -> None:
        if not self._closed:
            self._closed = True
            self.snapshot.release()


class ActiveCatalog:
    """Holds the one active generation and swaps it atomically."""

    def __init__(self, store, cache_dir: str | Path, pointer_ttl: float | None = None):
        self.store = store
        self.cache_dir = Path(cache_dir)
        self.pointer_ttl = DEFAULT_POINTER_TTL if pointer_ttl is None else pointer_ttl
        self._snapshot: Snapshot | None = None
        self._retiring: list[Snapshot] = []
        self._lock = threading.Lock()
        self._pointer: dict | None = None
        self._pointer_at = 0.0
        self.status: str = "unloaded"
        self.last_error: str | None = None
        self.last_refresh_at: float | None = None

    def current(self) -> Snapshot | None:
        return self._snapshot

    def require(self) -> Snapshot:
        snapshot = self._snapshot
        if snapshot is None:
            raise CatalogUnavailable("catalog is not loaded")
        return snapshot

    @contextmanager
    def lease(self):
        """A consistent generation for the duration of one request.

        Raises ``CatalogUnavailable`` when no generation is loaded; callers map
        that to a 503 rather than to an empty catalog.
        """
        snapshot = self.require().acquire()
        try:
            yield snapshot
        finally:
            snapshot.release()

    def pointer(self, force: bool = False) -> dict | None:
        """Cached pointer read. One small GET per worker per ``pointer_ttl``."""
        now = time.monotonic()
        if not force and self._pointer is not None and now - self._pointer_at < self.pointer_ttl:
            return self._pointer
        pointer = catalog_store.read_pointer(self.store)
        self._pointer = pointer
        self._pointer_at = now
        return pointer

    def refresh(self, force: bool = True) -> Snapshot:
        """Activate the pointer's generation.

        On failure the previous snapshot stays active and the error propagates;
        ``poll`` decides whether that is fatal. The old database file is closed
        and removed only after the swap and only once its readers are done.
        """
        with self._lock:
            try:
                pointer = self.pointer(force=force)
            except catalog_store.CatalogError as exc:
                self.status = "degraded" if self._snapshot is not None else "unavailable"
                raise CatalogUnavailable(str(exc)) from exc
            if not pointer:
                self.status = "missing"
                raise CatalogUnavailable("no catalog has been published yet")
            generation = pointer["generation"]
            if self._snapshot is not None and self._snapshot.generation == generation:
                self.status = "ready"
                return self._snapshot
            candidate = activate(self.store, self.cache_dir, generation)
            previous = self._snapshot
            self._snapshot = candidate
            self.status = "ready"
            self.last_error = None
            self.last_refresh_at = time.time()
            if previous is not None:
                # The file is unlinked by the snapshot itself once the last
                # request using it releases its lease.
                self._retiring.append(previous)
                previous.retire()
            self._sweep()
            return candidate

    def _sweep(self) -> None:
        """Delete cached databases no snapshot owns (e.g. a crash leftover).

        A retiring snapshot may still have the file open; unlinking it here is
        safe because the open descriptor keeps working, and it is what stops a
        crashed worker from leaving 93 MB per generation behind.
        """
        keep = {self._snapshot.path} if self._snapshot else set()
        self._retiring = [snapshot for snapshot in self._retiring if not snapshot._closed]
        keep |= {snapshot.path for snapshot in self._retiring}
        with _PATH_LOCK:
            keep |= {Path(path) for path in _PATH_USERS}
        for stale in self.cache_dir.glob("catalog-*.sqlite"):
            if stale not in keep:
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass

    def poll(self) -> str:
        """Cheap refresh used by the background loop.

        Returns ``activated``, ``unchanged`` or ``failed``. A failure never
        replaces a working catalog: the old snapshot keeps serving and the
        status says ``degraded`` so /health can say the data may be stale.
        """
        try:
            pointer = self.pointer()
            if pointer is None:
                if self._snapshot is None:
                    self.status = "missing"
                    return "failed"
                self.status = "degraded"
                return "failed"
            if self._snapshot is not None and pointer["generation"] == self._snapshot.generation:
                if self.status != "degraded":
                    self.status = "ready"
                return "unchanged"
            self.refresh(force=True)
            return "activated"
        except Exception as exc:  # noqa: BLE001 - never kill the refresh loop
            self.last_error = str(exc)
            self.status = "degraded" if self._snapshot is not None else "unavailable"
            return "failed"


def load_manifest(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())
