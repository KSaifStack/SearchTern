#!/usr/bin/env python3
"""A local stand-in for the parts of Supabase the SearchTern frontend uses.

Why this exists: the authenticated experience (session restore, For You profile,
tracker sync, agent proposals) cannot be tested against production Supabase, and
there is no local Supabase stack in this environment. This server speaks the
same HTTP surface as GoTrue (`/auth/v1/*`) and PostgREST (`/rest/v1/*`) for the
calls the app makes, so the real frontend build can be driven end to end with a
real session, real rows, and real sign-out/refresh behaviour.

It is a test double, not a security model:
  * no RLS — authorization is the frontend's `user_id` filter, exactly as in
    production, where RLS is the backstop this server does not provide;
  * tokens are HS256 JWTs with a real `exp` so the client's refresh logic runs,
    but the signature is a fixed test secret;
  * data lives in memory and disappears on restart.

Failure injection (for session-expiry and network-failure tests) is controlled
by POST /_control or by editing the control file directly:

    {"token_ttl": 3600, "auth_status": 0, "rest_status": 0, "refresh_ok": true}

`token_ttl` seconds until access tokens expire, `auth_status`/`rest_status`
force that HTTP error on every request to that API, `refresh_ok: false` makes
refresh-token grants fail.

Usage:
    python tools/mock_supabase.py --port 8021 [--control /tmp/mock-supabase.json]
    curl -s localhost:8021/_state | python -m json.tool
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

SECRET = b"local-mock-supabase-secret"
DEFAULT_CONTROL = {
    "token_ttl": 3600,
    "auth_status": 0,
    "rest_status": 0,
    "refresh_ok": True,
    "signup_confirm": False,
}
CONTROL_PATH = os.environ.get("MOCK_SUPABASE_CONTROL", "/tmp/mock-supabase-control.json")

LOCK = threading.Lock()
USERS: dict[str, dict] = {}          # user_id -> user record
BY_EMAIL: dict[str, str] = {}        # email -> user_id
PASSWORDS: dict[str, str] = {}       # user_id -> password
ACCESS: dict[str, dict] = {}         # access token -> {user_id, exp}
REFRESH: dict[str, str] = {}         # refresh token -> user_id
TRACKED: dict[tuple[str, str], dict] = {}  # (user_id, fingerprint) -> row
LOG: list[str] = []


def control() -> dict:
    try:
        with open(CONTROL_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return {**DEFAULT_CONTROL, **data}
    except Exception:
        return dict(DEFAULT_CONTROL)


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwt(user_id: str, ttl: int) -> str:
    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    now = int(time.time())
    claims = {"sub": user_id, "aud": "authenticated", "role": "authenticated",
              "iat": now, "exp": now + ttl}
    body = b64(json.dumps(claims).encode())
    sig = b64(hmac.new(SECRET, f"{header}.{body}".encode(), hashlib.sha256).digest())
    return f"{header}.{body}.{sig}"


def session_for(user_id: str, ttl: int) -> dict:
    access = jwt(user_id, ttl)
    refresh = secrets.token_urlsafe(24)
    ACCESS[access] = {"user_id": user_id, "exp": int(time.time()) + ttl}
    REFRESH[refresh] = user_id
    return {
        "access_token": access,
        "token_type": "bearer",
        "expires_in": ttl,
        "expires_at": int(time.time()) + ttl,
        "refresh_token": refresh,
        "user": USERS[user_id],
    }


def user_id_for_token(token: str) -> str | None:
    rec = ACCESS.get(token)
    if not rec or rec["exp"] < int(time.time()):
        return None
    return rec["user_id"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quieter than default, keeps a trace
        LOG.append(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}")
        if len(LOG) > 500:
            del LOG[:250]

    # ── plumbing ────────────────────────────────────────────────────────────
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "*")
        self.send_header("Access-Control-Max-Age", "600")

    def _send(self, status: int, payload=None, headers: dict | None = None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self._cors()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _error(self, status: int, msg: str, code: str = "invalid_request"):
        self._send(status, {"code": status, "error_code": code, "msg": msg})

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    def _token(self) -> str:
        auth = self.headers.get("Authorization") or ""
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ── routing ─────────────────────────────────────────────────────────────
    def do_GET(self):
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)
        if path == "/_state":
            return self._send(200, {
                "users": [{"id": u["id"], "email": u["email"], "metadata": u["user_metadata"]}
                          for u in USERS.values()],
                "tracked_jobs": list(TRACKED.values()),
                "requests": LOG[-40:],
                "control": control(),
            })
        if path.startswith("/auth/v1/"):
            return self._auth("GET", path, query, {})
        if path.startswith("/rest/v1/"):
            return self._rest("GET", path, query, {})
        self._error(404, f"no route {path}")

    def do_POST(self):
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)
        if path == "/_control":
            patch = self._body()
            with LOCK:
                cur = control()
                cur.update(patch)
                with open(CONTROL_PATH, "w", encoding="utf-8") as fh:
                    json.dump(cur, fh)
            return self._send(200, cur)
        if path == "/_reset":
            with LOCK:
                USERS.clear(), BY_EMAIL.clear(), PASSWORDS.clear()
                ACCESS.clear(), REFRESH.clear(), TRACKED.clear()
                LOG.clear()
            return self._send(200, {"ok": True})
        if path.startswith("/auth/v1/"):
            return self._auth("POST", path, query, self._body())
        if path.startswith("/rest/v1/"):
            return self._rest("POST", path, query, self._body())
        self._error(404, f"no route {path}")

    def do_PATCH(self):
        url = urlparse(self.path)
        if url.path.startswith("/rest/v1/"):
            return self._rest("PATCH", url.path, parse_qs(url.query), self._body())
        self._error(404, "no route")

    def do_PUT(self):
        url = urlparse(self.path)
        if url.path.startswith("/auth/v1/user"):
            return self._auth("PUT", url.path, parse_qs(url.query), self._body())
        self._error(404, "no route")

    def do_DELETE(self):
        url = urlparse(self.path)
        if url.path.startswith("/rest/v1/"):
            return self._rest("DELETE", url.path, parse_qs(url.query), self._body())
        self._error(404, "no route")

    # ── GoTrue ──────────────────────────────────────────────────────────────
    def _auth(self, method, path, query, body):
        cfg = control()
        if cfg["auth_status"]:
            return self._error(int(cfg["auth_status"]), "injected auth failure")
        route = path[len("/auth/v1"):]

        if route == "/signup" and method == "POST":
            email = (body.get("email") or "").strip().lower()
            password = body.get("password") or ""
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                return self._error(400, "Unable to validate email address: invalid format")
            if len(password) < 6:
                return self._error(400, "Password should be at least 6 characters.")
            with LOCK:
                if email in BY_EMAIL:
                    return self._error(422, "User already registered", "user_already_exists")
                uid = str(secrets.token_hex(8))
                user = {"id": uid, "aud": "authenticated", "role": "authenticated",
                        "email": email, "email_confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "app_metadata": {"provider": "email", "providers": ["email"]},
                        "user_metadata": body.get("data") or {}}
                USERS[uid], BY_EMAIL[email], PASSWORDS[uid] = user, uid, password
            if cfg["signup_confirm"]:
                return self._send(200, {"id": uid, "email": email, "confirmation_sent_at": None})
            return self._send(200, session_for(uid, cfg["token_ttl"]))

        if route == "/token" and method == "POST":
            grant = (query.get("grant_type") or [""])[0]
            if grant == "password":
                email = (body.get("email") or "").strip().lower()
                uid = BY_EMAIL.get(email)
                if not uid or PASSWORDS.get(uid) != (body.get("password") or ""):
                    return self._error(400, "Invalid login credentials", "invalid_credentials")
                return self._send(200, session_for(uid, cfg["token_ttl"]))
            if grant == "refresh_token":
                if not cfg["refresh_ok"]:
                    return self._error(400, "Invalid Refresh Token: Refresh Token Not Found",
                                       "refresh_token_not_found")
                uid = REFRESH.get(body.get("refresh_token") or "")
                if not uid:
                    return self._error(400, "Invalid Refresh Token: Refresh Token Not Found",
                                       "refresh_token_not_found")
                REFRESH.pop(body.get("refresh_token"), None)
                return self._send(200, session_for(uid, cfg["token_ttl"]))
            return self._error(400, f"unsupported grant {grant}")

        if route == "/user" and method == "GET":
            uid = user_id_for_token(self._token())
            if not uid:
                return self._error(401, "invalid JWT: unable to parse or verify signature",
                                   "bad_jwt")
            return self._send(200, USERS[uid])

        if route == "/user" and method == "PUT":
            uid = user_id_for_token(self._token())
            if not uid:
                return self._error(401, "invalid JWT", "bad_jwt")
            with LOCK:
                meta = dict(USERS[uid].get("user_metadata") or {})
                meta.update(body.get("data") or {})
                USERS[uid]["user_metadata"] = meta
                USERS[uid]["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ")
                user = dict(USERS[uid])
            return self._send(200, user)

        if route == "/logout" and method == "POST":
            ACCESS.pop(self._token(), None)
            return self._send(204)

        self._error(404, f"no auth route {route}")

    # ── PostgREST subset ────────────────────────────────────────────────────
    def _rest(self, method, path, query, body):
        cfg = control()
        if cfg["rest_status"]:
            return self._error(int(cfg["rest_status"]), "injected rest failure")
        table = path[len("/rest/v1/"):].split("/")[0]
        if table != "tracked_jobs":
            return self._error(404, f"relation {table} does not exist")

        def val(field):
            got = (query.get(field) or [""])[0]
            return got[3:] if got.startswith("eq.") else got

        uid = val("user_id")
        fp = val("fingerprint")
        want_user = uid or None
        select = (query.get("select") or ["*"])[0]
        order = (query.get("order") or [""])[0]

        with LOCK:
            rows = [dict(r) for (u, _f), r in TRACKED.items()
                    if want_user is None or u == want_user]
            if fp:
                rows = [r for r in rows if r["fingerprint"] == fp]

            if method == "GET":
                if order.startswith("date_added"):
                    rows.sort(key=lambda r: r.get("date_added") or "", reverse="desc" in order)
                if select != "*":
                    cols = [c.strip() for c in select.split(",")]
                    rows = [{c: r.get(c) for c in cols} for r in rows]
                return self._send(200, rows)

            if method == "POST":
                items = body if isinstance(body, list) else [body]
                prefer = (self.headers.get("Prefer") or "").lower()
                out = []
                for item in items:
                    key = (item.get("user_id"), item.get("fingerprint"))
                    if not all(key):
                        return self._error(400, "null value in column violates not-null constraint")
                    if key in TRACKED and "merge-duplicates" in prefer:
                        TRACKED[key].update(item)
                    elif key in TRACKED:
                        return self._error(409, "duplicate key value violates unique constraint",
                                           "23505")
                    else:
                        TRACKED[key] = dict(item)
                    out.append(dict(TRACKED[key]))
                if "return=minimal" in prefer:
                    return self._send(201, None)
                return self._send(201, out)

            if method == "PATCH":
                updated = []
                for key, row in TRACKED.items():
                    if want_user and key[0] != want_user:
                        continue
                    if fp and key[1] != fp:
                        continue
                    row.update(body)
                    updated.append(dict(row))
                if "return=minimal" in (self.headers.get("Prefer") or "").lower():
                    return self._send(204, None)
                return self._send(200, updated)

            if method == "DELETE":
                doomed = [k for k in TRACKED
                          if (not want_user or k[0] == want_user) and (not fp or k[1] == fp)]
                for k in doomed:
                    del TRACKED[k]
                return self._send(204, None)

        self._error(405, f"{method} not supported on {table}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8021)
    args = parser.parse_args()
    with open(CONTROL_PATH, "w", encoding="utf-8") as fh:
        json.dump(DEFAULT_CONTROL, fh)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock supabase on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
