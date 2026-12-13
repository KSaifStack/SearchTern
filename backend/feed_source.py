"""Where a feed generation is read from.

The public GitHub release stays the default and keeps its existing behaviour.
The future private data platform is a separate, explicitly selected source that
speaks the same feed contract: a manifest plus content-addressed shards whose
``sha256_16`` covers the *uncompressed* payload.

The private source is deliberately fail-closed. Selecting it without every
required setting raises ``SourceConfigError`` at startup, and a response that is
incomplete, from another generation, or served over anything other than HTTPS
raises ``FeedError`` before a single row is staged. Tokens are only ever sent to
the API, never to a signed download URL, and never appear in an error message.

See ``docs/feed-contract.md`` for the versioned producer contract and
``docs/private-feed-api.md`` for the API that returns these manifests.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import feed_identity
import release_feed

PUBLIC = "public"
PRIVATE = "private"

SELECTOR = "SEARCHTERN_FEED_SOURCE"
PRIVATE_URL_VAR = "SEARCHTERN_PRIVATE_FEED_URL"
PRIVATE_TOKEN_VAR = "SEARCHTERN_PRIVATE_FEED_TOKEN"
PRIVATE_GENERATION_VAR = "SEARCHTERN_PRIVATE_FEED_GENERATION"
PRIVATE_HOSTS_VAR = "SEARCHTERN_PRIVATE_FEED_DOWNLOAD_HOSTS"

# The private API wrapper has its own version. The manifest inside it follows
# the producer contract, where a missing ``schema_version`` means version 1 so
# that the existing public release stays readable.
SUPPORTED_API_SCHEMA = 1
API_FEED_CURRENT = "/v1/feed/current"
API_FEED_GENERATION = "/v1/feed/{generation}"

# A signed URL that has expired is refreshed, not retried forever. Two
# refreshes covers a clock skew and a rotated signing key; a third failure is a
# real error.
DEFAULT_REFRESHES = 2


class SourceConfigError(Exception):
    """The requested feed source is not configured completely or correctly.

    Raised at startup. Messages name variables, never their values, so a
    misconfiguration can be reported in logs without leaking a token.
    """


@dataclass(frozen=True)
class PublicSource:
    """The existing GitHub release feed. Unchanged behaviour, unchanged URLs."""

    manifest_url: str = release_feed.MANIFEST_URL
    fetch: object = release_feed.http_get
    attempts: int = release_feed.DEFAULT_ATTEMPTS
    sleep: object = time.sleep

    name = PUBLIC

    def manifest(self) -> bytes:
        return release_feed.download(
            self.manifest_url, fetch=self.fetch, attempts=self.attempts,
            sleep=self.sleep, transient_not_found=True,
        )

    def shard(self, shard: dict) -> bytes:
        # Shards live next to the manifest. The default is the production
        # release URL, but an overridden manifest URL (staging, an isolated
        # bucket, a local harness) must not silently fetch shards from
        # production.
        base = self.manifest_url.rsplit("/", 1)[0] + "/"
        return release_feed.download(
            release_feed.shard_url(shard["path"], base=base), fetch=self.fetch,
            attempts=self.attempts, sleep=self.sleep,
        )


def _require_https(url: str, what: str) -> str:
    parsed = urlsplit(str(url or ""))
    if parsed.scheme != "https" or not parsed.netloc:
        # The URL itself is safe to omit: a signed URL contains its signature.
        raise release_feed.FeedError(f"{what} must be an absolute https URL")
    return parsed.hostname or ""


def _default_api_get(url: str, headers: dict) -> bytes:
    """GET the private API. Patched out in tests, exactly like ``http_get``."""
    import requests  # imported here so importing this module needs no network stack

    response = requests.get(url, timeout=release_feed.DEFAULT_TIMEOUT, headers=headers)
    if response.status_code == 429:
        # Throttled, not broken: the transport retries after the declared wait.
        raise release_feed.RateLimited(
            f"HTTP 429 for {url}",
            release_feed.parse_retry_after(response.headers.get("Retry-After")),
        )
    if response.status_code != 200:
        raise release_feed.FeedError(f"HTTP {response.status_code} for {url}")
    release_feed.check_body_length(response.content, response.headers, url)
    return response.content


def _default_signed_get(url: str) -> bytes:
    """GET a short-lived signed URL without sending the API bearer token."""
    import requests

    response = requests.get(
        url, timeout=release_feed.DEFAULT_TIMEOUT, headers={"Accept-Encoding": "identity"}
    )
    if response.status_code == 429:
        raise release_feed.RateLimited(
            "HTTP 429 for signed download",
            release_feed.parse_retry_after(response.headers.get("Retry-After")),
        )
    if response.status_code != 200:
        # No URL in the message: the query string is the signature.
        raise release_feed.FeedError(f"HTTP {response.status_code} for signed download")
    release_feed.check_body_length(
        response.content, response.headers, "signed download"
    )
    return response.content


@dataclass
class PrivateSource:
    """Read a generation from the private SearchTern Data API.

    The API returns metadata plus short-lived download URLs; the bytes still
    come straight from object storage. This class never holds R2 credentials.
    """

    api_url: str
    token: str
    generation: str | None = None
    allowed_hosts: frozenset[str] = field(default_factory=frozenset)
    api_get: object = _default_api_get
    signed_get: object = _default_signed_get
    attempts: int = release_feed.DEFAULT_ATTEMPTS
    refreshes: int = DEFAULT_REFRESHES
    sleep: object = time.sleep

    name = PRIVATE

    def __post_init__(self):
        self.api_url = str(self.api_url).rstrip("/")
        host = _require_https(self.api_url, "private feed API URL")
        hosts = {host.lower()} | {h.lower() for h in self.allowed_hosts if h}
        self.allowed_hosts = frozenset(hosts)
        self._generation_id: str | None = None
        self._downloads: dict[str, str] = {}

    # ── API ──────────────────────────────────────────────────────────────────
    def _api_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def _endpoint(self) -> str:
        if self.generation:
            # A generation id is opaque (`gen1-<sha256>`), so it is quoted as a
            # single path segment rather than trusted.
            return self.api_url + API_FEED_GENERATION.format(
                generation=quote(str(self.generation), safe="")
            )
        return self.api_url + API_FEED_CURRENT

    def _load(self) -> None:
        """Fetch and validate the generation envelope, then its download map."""
        raw = release_feed.download(
            self._endpoint(),
            fetch=lambda url: self.api_get(url, self._api_headers()),
            attempts=self.attempts, sleep=self.sleep,
        )
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise release_feed.FeedError(f"private feed response is not JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise release_feed.FeedError("private feed response is not an object")
        if payload.get("schema_version") != SUPPORTED_API_SCHEMA:
            raise release_feed.FeedError(
                "private feed response has an unsupported schema_version "
                f"({payload.get('schema_version')!r}); this consumer speaks "
                f"{SUPPORTED_API_SCHEMA}"
            )
        if payload.get("complete") is not True:
            # A generation that is still being written must not be consumed.
            raise release_feed.FeedError(
                "private feed generation is not complete; refusing a partial feed"
            )
        generation = payload.get("generation_id")
        if not isinstance(generation, str) or not generation.strip():
            raise release_feed.FeedError("private feed response has no generation_id")
        if self.generation and generation != self.generation:
            # Asking for one retained generation must never silently return
            # another one.
            raise release_feed.FeedError(
                "private feed response returned a different generation than requested"
            )
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            raise release_feed.FeedError("private feed response has no manifest object")

        # Shape first, then identity: the digest covers the manifest's own
        # fields, so a structurally invalid manifest cannot be trusted even if
        # its id happens to match.
        parsed = release_feed.parse_manifest(manifest)
        try:
            feed_identity.verify(manifest, generation)
        except feed_identity.IdentityError as exc:
            raise release_feed.FeedError(str(exc)) from exc

        downloads = payload.get("downloads")
        if not isinstance(downloads, dict):
            raise release_feed.FeedError("private feed response has no downloads map")
        resolved: dict[str, str] = {}
        for shard in parsed["shards"]:
            entry = downloads.get(shard["path"])
            if not isinstance(entry, dict) or not entry.get("url"):
                raise release_feed.FeedError(
                    f"private feed response has no download URL for {shard['path']}"
                )
            if entry.get("generation_id") != generation:
                # Every download record must name the generation it belongs to;
                # otherwise a mixed map could assemble a feed from two
                # generations that happen to share shard paths.
                raise release_feed.FeedError(
                    f"download for {shard['path']} does not belong to generation "
                    f"{generation}"
                )
            resolved[shard["path"]] = str(entry["url"])

        self._generation_id = generation
        self._parsed_manifest = manifest
        self._downloads = resolved

    # ── source protocol ──────────────────────────────────────────────────────
    def manifest(self) -> bytes:
        self._load()
        # Re-serialize the manifest that was validated above, so the caller
        # parses exactly the generation the download URLs belong to.
        return json.dumps(self._parsed_manifest).encode("utf-8")

    def shard(self, shard: dict) -> bytes:
        path = shard["path"]
        if not self._downloads:
            self._load()
        refreshed = 0
        while True:
            url = self._downloads.get(path)
            if not url:
                raise release_feed.FeedError(f"private feed has no URL for {path}")
            self._check_download_url(url, path)
            try:
                return release_feed.download(
                    f"signed download for {path}",
                    fetch=lambda _label, target=url: self.signed_get(target),
                    attempts=self.attempts, sleep=self.sleep,
                )
            except release_feed.FeedError as exc:
                text = str(exc)
                if "HTTP 401" not in text and "HTTP 403" not in text:
                    raise
                if refreshed >= self.refreshes:
                    raise release_feed.FeedError(
                        f"download authorization for {path} expired and could not be "
                        f"refreshed after {self.refreshes} attempts"
                    ) from exc
                before = self._generation_id
                self._load()
                if self._generation_id != before:
                    # Mixing shards from two generations is never acceptable;
                    # ingestion must restart against the new manifest.
                    raise release_feed.FeedError(
                        f"feed generation changed while downloading {path}"
                    )
                refreshed += 1

    @property
    def generation_id(self) -> str | None:
        """The upstream generation this source is pinned to.

        The manifest inside a private envelope need not repeat the id, so
        provenance reads it from here once the envelope has been loaded.
        """
        return self._generation_id or self.generation

    def _check_download_url(self, url: str, path: str) -> None:
        host = _require_https(url, f"download URL for {path}")
        allowed = self.allowed_hosts
        if not any(host == item or host.endswith("." + item) for item in allowed):
            raise release_feed.FeedError(
                f"download URL for {path} points at an untrusted host {host!r}; "
                f"add it to {PRIVATE_HOSTS_VAR} only after verifying it"
            )


def _parse_hosts(value) -> frozenset[str]:
    return frozenset(
        part.strip().lower()
        for part in str(value or "").replace(";", ",").split(",")
        if part.strip()
    )


def validate_config(env=None) -> str:
    """Validate the selected feed source at startup; return its name.

    Configuration only: this never contacts the provider, so a remote outage
    cannot stop the API from booting and serving the catalog it already has.
    Raises ``SourceConfigError`` with the offending variable names, never their
    values, so a misconfigured deployment fails before the first scheduled run.
    """
    return open_source(env=env).name


def open_source(env=None, fetch=None, signed_get=None, sleep=time.sleep):
    """Return the configured source, failing closed on incomplete settings.

    ``SEARCHTERN_FEED_SOURCE`` defaults to ``public``. Only the literal value
    ``private`` selects the private API; an unknown value is a configuration
    error rather than a silent fallback, because a typo must not change which
    feed production ingests.
    """
    import os

    env = os.environ if env is None else env
    choice = str(env.get(SELECTOR) or PUBLIC).strip().lower()
    if choice == PUBLIC:
        return PublicSource(
            manifest_url=str(env.get("SEARCHTERN_FEED_MANIFEST_URL") or release_feed.MANIFEST_URL),
            fetch=fetch or release_feed.http_get,
            sleep=sleep,
        )
    if choice != PRIVATE:
        raise SourceConfigError(
            f"{SELECTOR}={choice!r} is not a known source; expected {PUBLIC!r} or {PRIVATE!r}"
        )

    api_url = str(env.get(PRIVATE_URL_VAR) or "").strip()
    token = str(env.get(PRIVATE_TOKEN_VAR) or "").strip()
    missing = [
        name for name, value in ((PRIVATE_URL_VAR, api_url), (PRIVATE_TOKEN_VAR, token))
        if not value
    ]
    if missing:
        raise SourceConfigError(
            f"{SELECTOR}=private requires {PRIVATE_URL_VAR} and {PRIVATE_TOKEN_VAR}; "
            f"missing or empty: {', '.join(missing)}"
        )
    try:
        _require_https(api_url, PRIVATE_URL_VAR)
    except release_feed.FeedError as exc:
        raise SourceConfigError(f"{PRIVATE_URL_VAR} is not an absolute https URL") from exc

    generation = str(env.get(PRIVATE_GENERATION_VAR) or "").strip() or None
    hosts = _parse_hosts(env.get(PRIVATE_HOSTS_VAR))
    return PrivateSource(
        api_url=api_url,
        token=token,
        generation=generation,
        allowed_hosts=hosts,
        api_get=fetch or _default_api_get,
        signed_get=signed_get or _default_signed_get,
        sleep=sleep,
    )
