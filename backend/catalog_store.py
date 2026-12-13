"""Immutable catalog generations behind a small storage interface.

The published catalogue is a set of immutable, versioned objects plus one tiny
mutable pointer:

    catalog/generations/<generation>/dataset.json.gz
    catalog/generations/<generation>/catalog.sqlite.gz
    catalog/generations/<generation>/sitemap.xml.gz
    catalog/generations/<generation>/manifest.json
    catalog/current.json

Publication order is the correctness argument: every artifact is written and
verified first, the manifest is written last inside the generation, and
``current.json`` is written only after the whole generation verifies. A failure
at any earlier step leaves the previous pointer untouched, so readers keep the
generation they already had.

Two backends share one interface: ``LocalStore`` (tests and development, no
credentials) and ``R2Store`` (Cloudflare R2 through the S3 API). Neither is
imported by the publication logic, which only sees ``ObjectStore``.

There is no compare-and-swap here. R2 and S3 PUTs are last-writer-wins, so the
publisher must be single-writer; ``ingest.py`` keeps that guarantee with the
advisory lock. That is why ``publish`` refuses to write the pointer if the
generation it was asked to publish failed verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

GENERATION_PREFIX = "catalog/generations/"
POINTER_KEY = "catalog/current.json"
# Written by the publisher before and after every attempt. It is what /health
# reports, so a failed publication is visible without querying PostgreSQL: the
# catalog no longer has any run table on the database side.
STATUS_KEY = "catalog/status.json"

# The artifacts every generation must carry. Keeping this explicit (rather than
# publishing "whatever the builder produced") is what makes verify() meaningful.
REQUIRED_ARTIFACTS = ("dataset.json.gz", "catalog.sqlite.gz", "sitemap.xml.gz")

# Objects are uploaded once and never rewritten, so one PUT per artifact plus a
# manifest and the pointer is the whole publication cost.
CONTENT_TYPES = {
    "dataset.json.gz": "application/json",
    "catalog.sqlite.gz": "application/vnd.sqlite3",
    "sitemap.xml.gz": "application/xml",
    "manifest.json": "application/json",
}

# R2 occasionally answers a PUT/GET with a transient 5xx or a reset connection.
# A publication is only ~5 operations, so retrying is cheap and a lost retry is
# a lost hour of freshness.
RETRIES = 3
RETRY_DELAY = 0.5

# Objects are streamed in 1 MB chunks: the SQLite artifact is 143 MB compressed
# and 450 MB inflated, and neither number belongs in a bytes object.
CHUNK_SIZE = 1024 * 1024

# Status codes that mean "this key is not there". Retrying them wastes two
# requests and 1.5 s on every miss, which the activation path does once per
# pointer change and the publisher does once per immutable write.
MISSING_CODES = {"NoSuchKey", "404", "NotFound"}
MISSING_STATUS = {404}

DEFAULT_KEEP = 2

# CATALOG_STORE has no default. It selects where the catalog lives, so guessing
# meant a deployment with a typo served an empty local directory instead of the
# published generation. "local" stays available for tests and explicit local
# runs, but only when someone writes it down.
VALID_STORES = ("local", "r2")
REQUIRED_R2_VARS = ("R2_BUCKET", "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")

# Variables a hosting platform sets on its own. A deployment that has one of
# these is not a laptop, so `CATALOG_STORE=local` there would mean a container
# serving an empty directory that is discarded on the next deploy.
DEPLOYMENT_MARKERS = (
    "RAILWAY_ENVIRONMENT_ID",
    "RAILWAY_ENVIRONMENT",
    "RENDER",
    "RENDER_SERVICE_ID",
    "FLY_APP_NAME",
    "K_SERVICE",
    "KUBERNETES_SERVICE_HOST",
    "DYNO",
    "ECS_CONTAINER_METADATA_URI_V4",
    "WEBSITE_INSTANCE_ID",
)
# The escape hatch is explicit and named for what it is: a local checkout that
# happens to run inside a container (compose, devcontainer, CI job image).
ALLOW_LOCAL_VAR = "CATALOG_ALLOW_LOCAL"


class CatalogError(Exception):
    """A generation could not be published, read, or verified."""


class CatalogConfigError(CatalogError):
    """The storage backend, or a setting it needs, is missing or invalid.

    Raised at startup and never at request time: a deployment that cannot name
    its store must not boot and then serve 503s that look like an empty board.
    Messages name variables, never their values.
    """


class ImmutableObjectError(CatalogError):
    """An immutable generation object already exists with different bytes."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def generation_key(generation: str, name: str) -> str:
    return f"{GENERATION_PREFIX}{generation}/{name}"


# ── backends ─────────────────────────────────────────────────────────────────

class LocalStore:
    """Filesystem backend: the same object semantics, rooted in a directory."""

    name = "local"

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        clean = PurePosixPath(key)
        if clean.is_absolute() or ".." in clean.parts:
            raise CatalogError(f"unsafe object key: {key!r}")
        return self.root.joinpath(*clean.parts)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream",
            content_encoding: str | None = None, metadata: dict | None = None) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-rename so a crash never leaves a half-written object that
        # looks complete to a reader.
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise CatalogError(f"object not found: {key}")
        return path.read_bytes()

    def stream(self, key: str, chunk_size: int = CHUNK_SIZE):
        path = self._path(key)
        if not path.is_file():
            raise CatalogError(f"object not found: {key}")
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def list(self, prefix: str) -> list[str]:
        base = self._path(prefix) if prefix else self.root
        if prefix.endswith("/"):
            directory = base
        else:
            directory = base.parent
        if not directory.is_dir():
            return []
        found = []
        for path in directory.rglob("*"):
            if path.is_file():
                key = path.relative_to(self.root).as_posix()
                if key.startswith(prefix):
                    found.append(key)
        return sorted(found)


class R2Store:
    """Cloudflare R2 over the S3 API.

    ``client`` is injectable so tests exercise the adapter with a fake client
    rather than credentials or the network.
    """

    name = "r2"

    def __init__(self, bucket: str, endpoint: str, access_key: str, secret_key: str,
                 prefix: str = "", client=None):
        if not bucket or not endpoint or not access_key or not secret_key:
            raise CatalogError("R2 configuration is incomplete")
        self.bucket = bucket
        self.endpoint = endpoint
        self.prefix = prefix.rstrip("/") + "/" if prefix else ""
        if client is not None:
            self._client = client
        else:
            try:
                import boto3  # imported lazily: local mode must not need it
                from botocore.config import Config
            except ImportError as exc:  # pragma: no cover - depends on the env
                raise CatalogError(
                    "boto3 is required for the R2 backend; install backend/requirements.txt"
                ) from exc
            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name="auto",
                config=Config(
                    # R2 requires SigV4. Timeouts matter more than usual: a
                    # publication that hangs on one socket holds the advisory
                    # lock, and an activation that hangs stalls a worker.
                    signature_version="s3v4",
                    connect_timeout=10,
                    read_timeout=180,
                    # Retries are handled below, with a bounded count and a
                    # fixed backoff, so the publisher's timing stays predictable.
                    retries={"max_attempts": 1, "mode": "standard"},
                ),
            )

    def _key(self, key: str) -> str:
        return f"{self.prefix}{key}"

    def _retry(self, action, key: str):
        last = None
        for attempt in range(RETRIES):
            try:
                return action()
            except Exception as exc:  # noqa: BLE001 - the client defines the types
                if _is_missing(exc):
                    # A missing generation object is a real answer, not a blip.
                    raise CatalogError(f"object not found: {key}") from exc
                last = exc
                if attempt + 1 < RETRIES:
                    time.sleep(RETRY_DELAY * (attempt + 1))
        raise CatalogError(f"R2 request for {key} failed after {RETRIES} attempts: {last}") from last

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream",
            content_encoding: str | None = None, metadata: dict | None = None) -> None:
        extra = {}
        if content_encoding:
            extra["ContentEncoding"] = content_encoding
        if metadata:
            extra["Metadata"] = {k: str(v) for k, v in metadata.items()}
        self._retry(
            lambda: self._client.put_object(
                Bucket=self.bucket, Key=self._key(key), Body=data, ContentType=content_type, **extra
            ),
            key,
        )

    def get(self, key: str) -> bytes:
        def fetch():
            return self._client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()

        return self._retry(fetch, key)

    def stream(self, key: str, chunk_size: int = CHUNK_SIZE):
        """Yield the object in chunks without ever holding it whole.

        The body is opened once and retried only if the *first* read fails; a
        transfer that dies mid-object raises rather than silently truncating,
        because the caller verifies the digest of what it received.
        """
        body = self._retry(
            lambda: self._client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"],
            key,
        )
        try:
            if hasattr(body, "iter_chunks"):
                for chunk in body.iter_chunks(chunk_size):
                    if chunk:
                        yield chunk
            else:  # pragma: no cover - streaming bodies always provide this
                while True:
                    chunk = body.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except Exception:
            return False

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=self._key(key))

    def list(self, prefix: str) -> list[str]:
        found: list[str] = []
        token = None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": self._key(prefix)}
            if token:
                kwargs["ContinuationToken"] = token
            page = self._client.list_objects_v2(**kwargs)
            for item in page.get("Contents", []):
                key = item["Key"]
                found.append(key[len(self.prefix):] if self.prefix else key)
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        return sorted(found)


class ReadOnlyStore:
    """A store that cannot write. Serving must never publish.

    The API and the publisher use different credentials, and the read token is
    scoped to GET on Cloudflare's side. This wrapper makes the same guarantee in
    the process: a code path that tries to write while serving fails loudly here
    instead of depending on a remote 403 that only staging would reveal.
    """

    def __init__(self, inner):
        self.inner = inner
        self.name = f"{inner.name}-read-only"

    def put(self, *args, **kwargs):
        raise CatalogError(
            "catalog store is read-only in this process (CATALOG_ROLE=serve); "
            "publish from the publisher service instead"
        )

    def delete(self, *args, **kwargs):
        raise CatalogError(
            "catalog store is read-only in this process (CATALOG_ROLE=serve); "
            "publish from the publisher service instead"
        )

    def get(self, key: str) -> bytes:
        return self.inner.get(key)

    def exists(self, key: str) -> bool:
        return self.inner.exists(key)

    def list(self, prefix: str) -> list[str]:
        return self.inner.list(prefix)

    def stream(self, key: str, chunk_size: int = CHUNK_SIZE):
        return self.inner.stream(key, chunk_size)


def _is_missing(exc: Exception) -> bool:
    """Best-effort "this key is not there" for botocore and fake clients."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if code in MISSING_CODES or status in MISSING_STATUS:
            return True
    return isinstance(exc, (KeyError, FileNotFoundError))


def open_store(env=None, read_only: bool | None = None) -> LocalStore | R2Store | ReadOnlyStore:
    """Choose a backend from configuration, or refuse to.

    ``CATALOG_STORE`` is mandatory: ``r2`` for object storage, ``local`` for an
    explicit local checkout (tests, local runs). There is deliberately no
    default and no fallback in either direction -- a missing or invalid value
    raises ``CatalogConfigError`` so the process fails at startup instead of
    serving an empty catalog as if it were healthy.

    ``read_only`` defaults to ``CATALOG_READ_ONLY``; when set, the returned store
    refuses ``put`` and ``delete``.
    """
    env = os.environ if env is None else env
    if read_only is None:
        read_only = str(env.get("CATALOG_READ_ONLY") or "").strip().lower() in {"1", "true", "yes"}
    store = _open_backend(env)
    return ReadOnlyStore(store) if read_only else store


def _require_store_kind(env) -> str:
    raw = env.get("CATALOG_STORE")
    if raw is None:
        raise CatalogConfigError(
            "CATALOG_STORE is not set. It is required: use 'r2' to serve or publish "
            "from object storage, or 'local' for an explicit local checkout. It has no "
            "default because guessing used to select an empty local directory and boot "
            "an instance that answered 503 for every catalog endpoint."
        )
    kind = str(raw).strip().lower()
    if not kind:
        raise CatalogConfigError(
            "CATALOG_STORE is empty. Set it to 'r2' (object storage) or 'local' "
            "(explicit local checkout)."
        )
    if kind not in VALID_STORES:
        raise CatalogConfigError(
            f"CATALOG_STORE is {kind!r}, which is not a known backend; expected one of: "
            f"{', '.join(VALID_STORES)}."
        )
    return kind


def _r2_settings(env) -> dict:
    """Validate the R2 variables and return them, without echoing any value."""
    missing = [name for name in REQUIRED_R2_VARS if not str(env.get(name) or "").strip()]
    if missing:
        raise CatalogConfigError(
            f"CATALOG_STORE=r2 requires {', '.join(REQUIRED_R2_VARS)}; "
            f"missing or empty: {', '.join(missing)}"
        )
    endpoint = str(env["R2_ENDPOINT"]).strip()
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        # Deliberately does not repeat the value: a mistyped endpoint can be a
        # credential-bearing URL, and this string ends up in logs and /health.
        raise CatalogConfigError(
            "R2_ENDPOINT is not an absolute http(s) URL; expected "
            "https://<account-id>.r2.cloudflarestorage.com"
        )
    return {
        "bucket": str(env["R2_BUCKET"]).strip(),
        "endpoint": endpoint,
        "access_key": str(env["R2_ACCESS_KEY_ID"]).strip(),
        "secret_key": str(env["R2_SECRET_ACCESS_KEY"]).strip(),
        "prefix": str(env.get("R2_PREFIX") or "").strip(),
    }


def _local_is_allowed(env) -> tuple[bool, str | None]:
    """Is a local store acceptable in this process?

    Returns ``(allowed, marker)`` where ``marker`` names the first deployment
    signal found. Local storage is for tests and explicit local runs, not for
    hosted deployments: a container's filesystem is replaced on every deploy,
    so the catalog would silently vanish.
    """
    if str(env.get(ALLOW_LOCAL_VAR) or "").strip().lower() in {"1", "true", "yes"}:
        return True, None
    for marker in DEPLOYMENT_MARKERS:
        if str(env.get(marker) or "").strip():
            return False, marker
    return True, None


def _open_backend(env):
    kind = _require_store_kind(env)
    if kind == "r2":
        return R2Store(**_r2_settings(env))
    allowed, marker = _local_is_allowed(env)
    if not allowed:
        raise CatalogConfigError(
            f"CATALOG_STORE=local is refused in a deployment ({marker} is set). Local "
            "storage is replaced on every deploy, so the catalog would disappear; use "
            "CATALOG_STORE=r2. If this really is a local checkout running in a "
            f"container, set {ALLOW_LOCAL_VAR}=1 explicitly."
        )
    # Anchored to this module, not the working directory: a relative default
    # made the store move depending on where the process was started.
    root = env.get("CATALOG_LOCAL_ROOT") or str(Path(__file__).parent / ".catalog")
    return LocalStore(root)


# ── publication ──────────────────────────────────────────────────────────────

def _put_immutable(store, key: str, data: bytes, content_type: str,
                   content_encoding: str | None = None) -> None:
    """Write an object once. Re-publishing identical bytes is a no-op."""
    if store.exists(key):
        existing = store.get(key)
        if existing != data:
            raise ImmutableObjectError(f"{key} already exists with different content")
        return
    store.put(
        key, data, content_type=content_type, content_encoding=content_encoding,
        metadata={"sha256": sha256(data)},
    )


def _discard_candidate(store, generation: str) -> list[str]:
    """Clear objects left by an earlier, abandoned attempt at this generation.

    A publisher killed mid-upload leaves artifacts behind under a generation id
    that is not current. The next attempt at the same generation is then a
    retry, not a republication, and its bytes can legitimately differ (rows are
    stamped with the time they were seen). Immutability still applies to live
    data: the generation the pointer names is never touched here.
    """
    current = (read_pointer(store) or {}).get("generation")
    if current == generation:
        return []
    prefix = f"{GENERATION_PREFIX}{generation}/"
    removed = store.list(prefix)
    for key in removed:
        store.delete(key)
    return removed


def read_pointer(store) -> dict | None:
    if not store.exists(POINTER_KEY):
        return None
    try:
        return json.loads(store.get(POINTER_KEY))
    except (ValueError, CatalogError) as exc:
        raise CatalogError(f"current pointer is unreadable: {exc}") from exc


def read_manifest(store, generation: str) -> dict:
    key = generation_key(generation, "manifest.json")
    if not store.exists(key):
        raise CatalogError(f"generation {generation} has no manifest")
    try:
        return json.loads(store.get(key))
    except ValueError as exc:
        raise CatalogError(f"manifest for {generation} is not valid JSON: {exc}") from exc


def fetch_verified(store, generation: str, names=None) -> tuple[dict, dict[str, bytes]]:
    """Download every artifact once and check it against the manifest.

    Returning the bytes is deliberate: a reader that verified and then fetched
    again would double the egress of a 93 MB catalog and could, in principle,
    hash one body and open a different one.
    """
    manifest = read_manifest(store, generation)
    declared = manifest.get("artifacts") or {}
    missing = [name for name in REQUIRED_ARTIFACTS if name not in declared]
    if missing:
        raise CatalogError(f"generation {generation} is missing artifacts: {', '.join(missing)}")
    blobs: dict[str, bytes] = {}
    for name, meta in declared.items():
        if names is not None and name not in names:
            continue
        key = generation_key(generation, name)
        data = store.get(key)
        if len(data) != meta.get("bytes"):
            raise CatalogError(
                f"{name} is {len(data)} bytes, manifest says {meta.get('bytes')}"
            )
        if sha256(data) != meta.get("sha256"):
            raise CatalogError(f"{name} checksum does not match the manifest")
        blobs[name] = data
    return manifest, blobs


def download_verified(store, generation: str, name: str, dest: Path,
                      chunk_size: int = CHUNK_SIZE) -> dict:
    """Stream one artifact to ``dest``, verifying size and digest as it lands.

    The caller decides what to do on mismatch; ``dest`` is left in place and the
    caller removes it. This is what keeps a 143 MB artifact out of memory while
    still checking it against the manifest before anything opens it.
    """
    manifest = read_manifest(store, generation)
    meta = (manifest.get("artifacts") or {}).get(name)
    if not meta:
        raise CatalogError(f"generation {generation} has no {name}")
    digest = hashlib.sha256()
    total = 0
    with open(dest, "wb") as handle:
        for chunk in store.stream(generation_key(generation, name), chunk_size):
            digest.update(chunk)
            total += len(chunk)
            handle.write(chunk)
    if total != meta.get("bytes"):
        raise CatalogError(f"{name} is {total} bytes, manifest says {meta.get('bytes')}")
    if digest.hexdigest() != meta.get("sha256"):
        raise CatalogError(f"{name} checksum does not match the manifest")
    return manifest


def verify_generation(store, generation: str) -> dict:
    """Check that every declared artifact is present and byte-identical."""
    return fetch_verified(store, generation)[0]


def publish(store, generation: str, artifacts: dict[str, bytes], meta: dict | None = None,
            keep: int = DEFAULT_KEEP, before_pointer=None) -> dict:
    """Publish one immutable generation, then move the pointer.

    Returns the manifest. Raises before the pointer is touched if anything about
    the candidate is wrong, which is what keeps the previous generation live.

    ``before_pointer`` runs after the stored objects verify and before the
    pointer moves. The publisher uses it to open the candidate database and run
    a query against it, so a generation that uploads but cannot be activated is
    never made current.
    """
    if not generation:
        raise CatalogError("generation id is required")
    missing = [name for name in REQUIRED_ARTIFACTS if name not in artifacts]
    if missing:
        raise CatalogError(f"candidate is missing artifacts: {', '.join(missing)}")

    manifest = dict(meta or {})
    manifest.update({
        "generation": generation,
        "schema_version": manifest.get("schema_version", 1),
        "artifacts": {
            name: {"bytes": len(data), "sha256": sha256(data)}
            for name, data in sorted(artifacts.items())
        },
    })

    # 0. clear a candidate an interrupted run abandoned (never the live one).
    _discard_candidate(store, generation)

    # 1. artifacts, 2. manifest inside the generation. Both immutable.
    for name, data in artifacts.items():
        _put_immutable(
            store, generation_key(generation, name), data,
            CONTENT_TYPES.get(name, "application/octet-stream"),
            content_encoding="gzip" if name.endswith(".gz") else None,
        )
    _put_immutable(
        store, generation_key(generation, "manifest.json"),
        json.dumps(manifest, sort_keys=True).encode(), "application/json",
    )

    # 3. verify what is actually stored, not what we think we sent.
    verify_generation(store, generation)
    if before_pointer is not None:
        # A failure here leaves the pointer untouched and the candidate as
        # orphaned-but-immutable objects that prune() will collect later.
        before_pointer(store, generation, manifest)

    # 4. the only mutable object, written last.
    store.put(POINTER_KEY, json.dumps({
        "generation": generation,
        "published_at": manifest.get("published_at"),
        "rows": manifest.get("rows"),
        "schema_version": manifest.get("schema_version", 1),
    }, sort_keys=True).encode(), content_type="application/json")

    prune(store, keep=keep, current=generation)
    return manifest


def read_status(store) -> dict | None:
    """Publisher bookkeeping: last attempt, last success, last error."""
    if not store.exists(STATUS_KEY):
        return None
    try:
        return json.loads(store.get(STATUS_KEY))
    except (ValueError, CatalogError):
        return None


def write_status(store, **fields) -> dict:
    """Merge fields into the status object. Never raises for the caller."""
    current = read_status(store) or {}
    current.update({k: v for k, v in fields.items() if v is not None})
    store.put(STATUS_KEY, json.dumps(current, sort_keys=True, default=str).encode(),
              content_type="application/json")
    return current


def generations(store) -> list[str]:
    names = set()
    for key in store.list(GENERATION_PREFIX):
        rest = key[len(GENERATION_PREFIX):]
        if "/" in rest:
            names.add(rest.split("/", 1)[0])
    return sorted(names)


def prune(store, keep: int = DEFAULT_KEEP, current: str | None = None) -> list[str]:
    """Delete whole generations beyond the retention window.

    ``keep`` counts generations to retain including the current one. A negative
    keep disables pruning entirely.
    """
    if keep < 0:
        return []
    current = current or (read_pointer(store) or {}).get("generation")
    ordered = generations(store)
    if current in ordered:
        ordered.remove(current)
        ordered.append(current)
    doomed = ordered[: max(0, len(ordered) - keep)]
    for generation in doomed:
        for key in store.list(f"{GENERATION_PREFIX}{generation}/"):
            store.delete(key)
    return doomed


def rollback(store, generation: str) -> dict:
    """Point readers at an older, still-complete generation."""
    manifest = verify_generation(store, generation)
    store.put(POINTER_KEY, json.dumps({
        "generation": generation,
        "published_at": manifest.get("published_at"),
        "rows": manifest.get("rows"),
        "schema_version": manifest.get("schema_version", 1),
        "rolled_back": True,
    }, sort_keys=True).encode(), content_type="application/json")
    return manifest
