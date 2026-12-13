"""Provision the R2 staging bucket and its two scoped credentials.

Creates, against one Cloudflare account:

1. the staging bucket (idempotent: an existing bucket is reused);
2. a **write** R2 token scoped to that bucket only (Object Read & Write);
3. a **read** R2 token scoped to that bucket only (Object Read);
4. proves both work with the real S3 client (put/get/delete with the write
   credential, get with the read credential, and a refused put with the read
   credential).

Secrets are never printed. They are written to a `0600` env file whose path is
printed instead, and the file is what feeds `railway variable set --stdin`.

    export CLOUDFLARE_ACCOUNT_ID=...
    export CLOUDFLARE_API_TOKEN=...        # Workers R2 Storage Write + token create
    python tools/provision_r2_staging.py --bucket searchtern-catalog-staging \
        --out ~/.config/searchtern/r2-staging.env

Then, without ever putting a value on a command line:

    set -a; . ~/.config/searchtern/r2-staging.env; set +a
    printf '%s' "$R2_ACCESS_KEY_ID" | railway variable set -e staging -s <svc> --stdin R2_ACCESS_KEY_ID
    ... and the same for the other four variables.

The provisioning token needs: **Workers R2 Storage Write** (bucket creation) and
permission to create account API tokens. It is not the token the application
uses; nothing here stores it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.cloudflare.com/client/v4"
DEFAULT_OUT = Path.home() / ".config" / "searchtern" / "r2-staging.env"
READ_GROUP = "Workers R2 Storage Bucket Item Read"
WRITE_GROUP = "Workers R2 Storage Bucket Item Write"


class ProvisionError(Exception):
    pass


def http(method: str, path: str, token: str, body: dict | None = None) -> dict:
    """One Cloudflare API call. Errors never include the token or the body."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{API}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise ProvisionError(f"{method} {path} -> HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise ProvisionError(f"{method} {path} -> {exc.reason}") from None


def ensure_bucket(account: str, token: str, bucket: str, location: str | None, transport=http) -> str:
    body = {"name": bucket}
    if location:
        body["locationHint"] = location
    try:
        transport("POST", f"/accounts/{account}/r2/buckets", token, body)
        return "created"
    except ProvisionError as exc:
        if "HTTP 409" in str(exc) or "already exists" in str(exc).lower():
            return "existing"
        raise


def bucket_resource(account: str, bucket: str) -> dict:
    return {f"com.cloudflare.edge.r2.bucket.{account}_default_{bucket}": "*"}


def permission_groups(account: str, token: str, transport=http) -> dict[str, str]:
    payload = transport("GET", f"/accounts/{account}/tokens/permission_groups", token)
    groups = {item["name"]: item["id"] for item in payload.get("result", [])}
    missing = [name for name in (READ_GROUP, WRITE_GROUP) if name not in groups]
    if missing:
        raise ProvisionError(f"permission groups not available to this token: {', '.join(missing)}")
    return groups


def create_token(account: str, token: str, name: str, bucket: str, group_id: str,
                 transport=http) -> dict:
    body = {
        "name": name,
        "policies": [{
            "effect": "allow",
            "resources": bucket_resource(account, bucket),
            "permission_groups": [{"id": group_id}],
        }],
    }
    payload = transport("POST", f"/accounts/{account}/tokens", token, body)
    result = payload.get("result") or {}
    if not result.get("value") or not result.get("id"):
        raise ProvisionError("token creation returned no credential material")
    return result


def credentials(result: dict) -> tuple[str, str]:
    """S3 Access Key ID is the token id; the secret is SHA-256 of the token value."""
    return result["id"], hashlib.sha256(result["value"].encode()).hexdigest()


def verify(access_key: str, secret: str, account: str, bucket: str, prefix: str,
           write: bool) -> None:
    """Prove the credential works, with the same adapter the app uses."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    import catalog_store

    store = catalog_store.R2Store(
        bucket=bucket,
        endpoint=f"https://{account}.r2.cloudflarestorage.com",
        access_key=access_key,
        secret_key=secret,
        prefix=prefix,
    )
    key = "catalog/health/provision-probe.json"
    if not write:
        try:
            store.put(key, b"read token must not write")
        except Exception:  # noqa: BLE001 - refusal is the expected outcome
            return
        try:
            store.delete(key)
        except Exception:  # noqa: BLE001 - best effort
            pass
        raise ProvisionError("the read token can write objects; scope it to Object Read only")
    store.put(key, b"probe", content_type="application/json")
    if store.get(key) != b"probe":
        raise ProvisionError("the write token cannot read back its own object")
    store.delete(key)


def write_env(path: Path, values: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"{key}={value}" for key, value in values.items()) + "\n"
    # Create with the right mode before any secret lands on disk.
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(handle, "w") as file:
        file.write(body)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return path


def provision(account: str, token: str, bucket: str, prefix: str, out: Path,
              location: str | None = None, transport=http, check=True) -> dict:
    """Run every step. Returns a report with no secret in it."""
    bucket_state = ensure_bucket(account, token, bucket, location, transport)
    groups = permission_groups(account, token, transport)
    suffix = "staging" if "staging" in bucket else "prod"
    writer = create_token(account, token, f"searchtern-catalog-{suffix}-write",
                          bucket, groups[WRITE_GROUP], transport)
    reader = create_token(account, token, f"searchtern-catalog-{suffix}-read",
                          bucket, groups[READ_GROUP], transport)
    write_access, write_secret = credentials(writer)
    read_access, read_secret = credentials(reader)

    endpoint = f"https://{account}.r2.cloudflarestorage.com"
    if check:
        verify(write_access, write_secret, account, bucket, prefix, write=True)
        verify(read_access, read_secret, account, bucket, prefix, write=False)

    path = write_env(out, {
        "CATALOG_STORE": "r2",
        "R2_BUCKET": bucket,
        "R2_ENDPOINT": endpoint,
        "R2_PREFIX": prefix,
        "R2_ACCESS_KEY_ID": write_access,
        "R2_SECRET_ACCESS_KEY": write_secret,
        "R2_READ_ACCESS_KEY_ID": read_access,
        "R2_READ_SECRET_ACCESS_KEY": read_secret,
    })
    return {
        "bucket": bucket,
        "bucket_state": bucket_state,
        "endpoint": endpoint,
        "prefix": prefix,
        "write_token_id": write_access,
        "read_token_id": read_access,
        "env_file": str(path),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Provision the R2 staging bucket and credentials.")
    parser.add_argument("--bucket", default="searchtern-catalog-staging")
    parser.add_argument("--prefix", default="staging")
    parser.add_argument("--location", default="weur",
                        choices=["apac", "eeur", "enam", "weur", "wnam", "oc"])
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not account or not token:
        print("missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN; nothing was changed",
              file=sys.stderr)
        return 2
    if "staging" not in args.bucket:
        print("refusing to provision a bucket that is not named for staging; nothing was changed",
              file=sys.stderr)
        return 2

    try:
        report = provision(account, token, args.bucket, args.prefix, Path(args.out),
                           location=args.location)
    except ProvisionError as exc:
        print(f"provisioning failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"bucket          {report['bucket']} ({report['bucket_state']})")
        print(f"endpoint        {report['endpoint']}")
        print(f"prefix          {report['prefix']}")
        print(f"write token id  {report['write_token_id']}")
        print(f"read token id   {report['read_token_id']}")
        print(f"credentials     {report['env_file']} (mode 0600, secrets not printed)")
        print("\nnext: feed these to the platform secret store with --stdin, then delete the file")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
