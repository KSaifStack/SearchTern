"""Immutable generation identity, recomputed from the manifest.

A private generation is identified by ``gen1-`` followed by the full SHA-256 of
a canonical descriptor. The descriptor is exactly::

    {
      "schema_version": 1,
      "generated_at": "<ISO-8601 with offset>",
      "rows": <int>,
      "shards": [
        {"path": ..., "rows": ..., "bytes": ..., "sha256": ...}, ...
      ]
    }

with shards sorted by ``path`` and no ``generation_id`` field. Nothing about
the descriptor depends on a timestamp being unique: a different artifact,
size, digest, row count or schema version yields a different id even when two
producers reuse the same ``generated_at``.

The canonical JSON rules are the ones in ``searchtern-api``'s
``docs/generation-identity.md``: sorted object keys, no whitespace, arrays in
order, UTF-8, no trailing newline.

The public GitHub release does not carry a generation id; it keeps using
``generated_at`` for ordering. This module is only used for the opt-in private
provider and never weakens public manifest validation.
"""

from __future__ import annotations

import hashlib
import json
import re

PREFIX = "gen1-"
GENERATION_ID_RE = re.compile(r"^gen1-[0-9a-f]{64}$")

DESCRIPTOR_KEYS = ("schema_version", "generated_at", "rows", "shards")
SHARD_KEYS = ("path", "rows", "bytes", "sha256")


class IdentityError(Exception):
    """The manifest does not carry a verifiable generation identity."""


def is_generation_id(value) -> bool:
    return isinstance(value, str) and bool(GENERATION_ID_RE.match(value))


def canonical_json(value) -> bytes:
    """The single serialization shared with the producer.

    ``ensure_ascii=False`` matters: the producer encodes UTF-8 directly, so
    escaping non-ASCII here would produce a different digest for the same
    descriptor.
    """
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def descriptor(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise IdentityError("manifest is not an object")
    try:
        rows = manifest["rows"]
        generated_at = manifest["generated_at"]
        shards = manifest["shards"]
    except KeyError as exc:
        raise IdentityError(f"manifest is missing {exc.args[0]}") from exc
    if not isinstance(shards, list):
        raise IdentityError("manifest shards is not a list")
    normalized = []
    for shard in shards:
        if not isinstance(shard, dict):
            raise IdentityError("manifest shard is not an object")
        missing = [key for key in SHARD_KEYS if key not in shard]
        if missing:
            raise IdentityError(f"shard {manifest!r:.40} is missing {missing[0]}")
        normalized.append({
            "path": shard["path"],
            "rows": shard["rows"],
            "bytes": shard["bytes"],
            "sha256": str(shard["sha256"]).lower(),
        })
    normalized.sort(key=lambda item: item["path"])
    return {
        "schema_version": manifest.get("schema_version", 1),
        "generated_at": generated_at,
        "rows": rows,
        "shards": normalized,
    }


def generation_id(manifest: dict) -> str:
    return PREFIX + hashlib.sha256(canonical_json(descriptor(manifest))).hexdigest()


def verify(manifest: dict, claimed: str) -> str:
    """Recompute and compare. Returns the id, or raises ``IdentityError``."""
    if not is_generation_id(claimed):
        raise IdentityError(f"generation id {claimed!r} is not a gen1 SHA-256 identity")
    if not isinstance(manifest, dict):
        raise IdentityError("manifest is not an object")
    embedded = manifest.get("generation_id")
    if embedded != claimed:
        raise IdentityError(
            "the manifest does not identify the generation the API returned"
        )
    computed = generation_id(manifest)
    if computed != claimed:
        raise IdentityError(
            f"generation id {claimed} does not match the manifest contents ({computed})"
        )
    return computed
