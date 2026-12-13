# read_db.py
import psycopg2
import psycopg2.extras
import psycopg2.pool as pgpool
import json
import hashlib
import re
import secrets
import os
from threading import Lock
from time import time
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL")

_cache: list | None = None
_cache_time: float = 0
_CACHE_TTL = 3300  # 55 minutes (refresh before the hourly scrape)
_cache_lock = Lock()
# has_overview lets the feed decide whether an expansion control is worth
# showing without shipping the description text itself (rows average a few KB).
_JOB_LIST_COLUMNS = (
    "id, company, role, location, date, link, type, season, ats, category, visa_sponsor, last_seen_at, "
    "(description IS NOT NULL AND btrim(description) <> '') AS has_overview"
)
# date is a TEXT column holding days-ago, so a plain ORDER BY sorts it as text
# ("10" before "2"). Cast so newest really is first. Every stored value is
# numeric — scraper.sort_date() drops anything it cannot parse.
_ORDER_BY_FRESHNESS = "ORDER BY date::numeric"

_agent_tables_ready = False
_agent_tables_checked_at = 0.0
_AGENT_TABLES_RECHECK_S = 600

_pool: pgpool.ThreadedConnectionPool | None = None
_pool_init_lock = Lock()

# The scrape path owns the schema (scraper.py). A DB read before the first
# scrape would otherwise hit UndefinedColumn on `category`, so ensure the
# column once here too — every reader routes through get_conn().
_job_columns_ready = False
_job_columns_lock = Lock()

def _get_pool():
    global _pool
    if _pool is None:
        with _pool_init_lock:
            if _pool is None:
                # Reuse connections across requests: the DB is remote, and a
                # fresh TLS handshake per query chain is what dominates latency.
                _pool = pgpool.ThreadedConnectionPool(1, 8, DATABASE_URL)
    return _pool

class _PooledConn:
    __slots__ = ("_conn", "_returned")

    def __init__(self, conn):
        self._conn = conn
        self._returned = False

    def cursor(self, *a, **k):
        return self._conn.cursor(*a, **k)

    def commit(self):
        if not self._returned:
            self._conn.commit()

    def rollback(self):
        if not self._returned:
            self._conn.rollback()

    def close(self):
        if not self._returned:
            self._returned = True
            _get_pool().putconn(self._conn)

    # Most call sites do `conn = get_conn()` ... `conn.close()` with nothing in
    # between, so a query that raises leaks the pooled connection. The pool is
    # capped at 8, and enough leaks take every DB endpoint down until restart.
    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._conn, name)

def now():
    return datetime.now(timezone.utc)

def _ensure_job_columns(conn):
    global _job_columns_ready
    if _job_columns_ready:
        return
    with _job_columns_lock:
        if _job_columns_ready:
            return
        try:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS category TEXT")
                cur.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS visa_sponsor BOOLEAN DEFAULT FALSE")
                conn.commit()
            _job_columns_ready = True
        except Exception:
            # Missing table just means no scrape has run yet; leave the flag
            # unset so we retry after the scrape creates it.
            conn.rollback()


def get_conn():
    conn = _PooledConn(_get_pool().getconn())
    _ensure_job_columns(conn)
    return conn


def invalidate_cache():
    global _cache, _cache_time
    with _cache_lock:
        _cache = None
        _cache_time = 0


def cache_stamp() -> float:
    """Marker for the current listing cache, 0 when it was invalidated.

    Serialized response snapshots (dataset_payload) rebuild when this changes,
    so one scrape produces one serialization instead of one per request.
    """
    return _cache_time


# Get all internships ordered by date (cached in memory)
def recent_internships():
    global _cache, _cache_time
    now = time()
    with _cache_lock:
        if _cache is not None and now - _cache_time < _CACHE_TTL:
            return _cache
    # Query outside the lock: holding it across a remote round trip serialised
    # every reader behind the slowest one. Racing readers is harmless, last
    # writer wins and they all see the same rows.
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SELECT {_JOB_LIST_COLUMNS} FROM internships {_ORDER_BY_FRESHNESS}")
            rows = cur.fetchall()
    except psycopg2.errors.UndefinedTable:
        conn.rollback()
        rows = []
    finally:
        conn.close()
    fresh = [dict(row) for row in rows]
    with _cache_lock:
        _cache = fresh
        _cache_time = now
    return fresh


# Get a single internship by id (for the public job detail pages)
def get_internship(job_id):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM internships WHERE id = %s", (job_id,))
        row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def job_pruned(job_id):
    """True if this id used to be a live listing and was deliberately removed."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pruned_job_ids WHERE id = %s", (job_id,))
            found = cur.fetchone() is not None
    except psycopg2.errors.UndefinedTable:
        # Table is created by the scraper; a fresh deploy can serve a 404 before
        # the first run of the hour creates it.
        conn.rollback()
        found = False
    conn.close()
    return found


# When the scraper last completed. The run marker is the source of truth;
# max(last_seen_at) is only a fallback for databases created before the marker
# existed. /health reports it because the scheduler's next_run_time looks
# healthy even when the process has been dead for days.
def last_scrape_at():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT max(ran_at) FROM scrape_runs")
                row = cur.fetchone()
                if row and row[0] is not None:
                    return row[0]
            except psycopg2.errors.UndefinedTable:
                conn.rollback()

            cur.execute("SELECT max(last_seen_at) FROM internships")
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


# The API being up says nothing about the pipeline. A process can serve fine
# for weeks while the feed is dead, which is exactly what /health used to hide
# with a hardcoded "Active". This threshold is how old data may get before the
# pipeline is reported stale.
MAX_DATA_AGE_HOURS = float(os.environ.get("SCRAPER_MAX_AGE_HOURS", "6"))
STAGING_STALE_HOURS = 3


def _safe_error(text):
    """Errors reach a public endpoint, so no DSNs or newlines."""
    if not text:
        return None
    cleaned = " ".join(str(text).split())
    cleaned = re.sub(r"postgres(?:ql)?://\S+", "<redacted-dsn>", cleaned)
    return cleaned[:300]


def health_unavailable() -> dict:
    """Shape-compatible answer when the database itself cannot be read.

    /health must stay answerable while the database is down, and it must not
    echo the driver's exception: that can include the DSN.
    """
    return {
        "status": "failed",
        "last_attempt": None,
        "last_success": None,
        "last_publication": None,
        "last_manifest_id": None,
        "last_run_status": None,
        "last_row_count": None,
        "last_error": "database unavailable",
        "data_age_hours": None,
        "max_age_hours": MAX_DATA_AGE_HOURS,
    }


def pipeline_health(max_age_hours: float | None = None) -> dict:
    """Freshness of the listings pipeline, not just liveness of the API.

    Returns a flat, public-safe snapshot. ``status`` is one of healthy, running,
    degraded, stale, failed, or never, so a working API cannot imply a working
    pipeline.
    """
    max_age_hours = MAX_DATA_AGE_HOURS if max_age_hours is None else max_age_hours
    now_utc = datetime.now(timezone.utc)
    snapshot = {
        "status": "never",
        "last_attempt": None,
        "last_success": None,
        "last_publication": None,
        "last_manifest_id": None,
        "last_run_status": None,
        "last_row_count": None,
        "last_error": None,
        "data_age_hours": None,
        "max_age_hours": max_age_hours,
    }

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            run = None
            try:
                cur.execute(
                    "SELECT id, manifest_id, status, started_at, finished_at, published_at, "
                    "rows_unique, error FROM listing_feed_runs ORDER BY id DESC LIMIT 1"
                )
                run = cur.fetchone()
                cur.execute("SELECT max(published_at) FROM listing_feed_runs WHERE status = 'published'")
                last_publish = cur.fetchone()["max"]
            except psycopg2.errors.UndefinedTable:
                # A database published by the legacy scraper has no run table;
                # fall back to its scrape marker rather than claiming "never".
                conn.rollback()
                last_publish = last_scrape_at()
    finally:
        # End the read transaction before the connection goes back to the pool;
        # an idle-in-transaction connection keeps ACCESS SHARE locks that block
        # maintenance (and test fixtures) indefinitely.
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()

    if last_publish is not None and last_publish.tzinfo is None:
        last_publish = last_publish.replace(tzinfo=timezone.utc)
    age = (now_utc - last_publish).total_seconds() / 3600 if last_publish else None

    if run is not None:
        started = run["started_at"]
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        snapshot.update({
            "last_attempt": run["started_at"],
            "last_run_status": run["status"],
            "last_manifest_id": (run["manifest_id"] or "")[:12] or None,
            "last_row_count": run["rows_unique"],
            "last_error": _safe_error(run["error"]),
        })
        if run["published_at"] is not None:
            snapshot["last_publication"] = run["published_at"]
        running = (
            run["status"] == "staging"
            and started is not None
            and (now_utc - started).total_seconds() < STAGING_STALE_HOURS * 3600
        )
        if running:
            snapshot["status"] = "running"

    snapshot["last_success"] = last_publish
    snapshot["data_age_hours"] = round(age, 1) if age is not None else None
    if snapshot["status"] == "running":
        return snapshot

    recent = age is not None and age <= max_age_hours
    broken = run is not None and run["status"] in ("failed", "abandoned")
    if broken and not recent:
        snapshot["status"] = "failed"
    elif broken and recent:
        snapshot["status"] = "degraded"
    elif recent:
        snapshot["status"] = "healthy"
    elif last_publish is not None:
        snapshot["status"] = "stale"
    else:
        snapshot["status"] = "never"
    return snapshot


# Search by location
def search_location(x):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"SELECT {_JOB_LIST_COLUMNS} FROM internships WHERE location ILIKE %s {_ORDER_BY_FRESHNESS}",
            (f"%{x}%",)
        )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


# Search by role keywords
def find_keywords(x):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"SELECT {_JOB_LIST_COLUMNS} FROM internships WHERE role ILIKE %s {_ORDER_BY_FRESHNESS}",
            (f"%{x}%",)
        )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


# All open roles at a company (for the job detail "more from this company" panel)
def search_company(x):
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            f"SELECT {_JOB_LIST_COLUMNS} FROM internships WHERE company ILIKE %s {_ORDER_BY_FRESHNESS}",
            (f"%{x}%",)
        )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ── Agent approval bridge ─────────────────────────────────────────────────────
# Agents never mutate the tracker directly. They POST proposals that a human
# reviews in the SearchTern UI and approves/rejects before anything executes.

AGENT_STATUSES = ("pending", "approved", "rejected", "cancelled")
# The only actions an agent may propose. `apply` used to be here; it was removed
# because submitting an application is the user's job, not the agent's. Rows of
# that kind can still exist from before the change, so they are named separately
# and are refused by every write path instead of being deleted.
AGENT_TOOLS = ("add_to_tracker", "update_status")
AGENT_LEGACY_TOOLS = ("apply",)

# An agent key is considered "connected" if it was seen within this window.
# Beyond that it's "disconnected"; if never seen it's "not connected".
AGENT_CONNECTED_SECONDS = 90

def ensure_agent_tables():
    global _agent_tables_ready, _agent_tables_checked_at
    if _agent_tables_ready and time() - _agent_tables_checked_at < _AGENT_TABLES_RECHECK_S:
        return
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_proposals (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                tool TEXT NOT NULL,
                payload JSONB NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT,
                answers JSONB,
                answered_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                decided_at TIMESTAMPTZ
            )
        """)
        cur.execute("ALTER TABLE agent_proposals ADD COLUMN IF NOT EXISTS answers JSONB")
        cur.execute("ALTER TABLE agent_proposals ADD COLUMN IF NOT EXISTS answered_at TIMESTAMPTZ")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_proposals_user ON agent_proposals (user_id, status)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_keys (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT 'default',
                key_sha256 TEXT NOT NULL UNIQUE,
                key_prefix TEXT NOT NULL,
                active BOOLEAN NOT NULL DEFAULT true,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                last_used_at TIMESTAMPTZ
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_keys_user ON agent_keys (user_id)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_settings (
                user_id TEXT PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT true,
                show_tracker_tab BOOLEAN NOT NULL DEFAULT false,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute(
            "ALTER TABLE agent_settings ADD COLUMN IF NOT EXISTS show_tracker_tab BOOLEAN NOT NULL DEFAULT false"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_policies (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                tool TEXT NOT NULL,
                action TEXT NOT NULL,
                match JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_policies_user ON agent_policies (user_id)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_health (
                user_id TEXT PRIMARY KEY,
                last_seen_at TIMESTAMPTZ,
                last_action TEXT,
                last_search_at TIMESTAMPTZ,
                last_search_count INT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # Agent data is managed exclusively by the backend through its DB
        # connection (the table owner, which bypasses RLS unless FORCE is set).
        # The browser never reads/writes these tables directly, so we enable RLS
        # with no policies: anon/authenticated (PostgREST) are denied entirely.
        # IMPORTANT: this runs on every agent request, so the checks below must
        # stay lock-free (plain SELECTs). ALTER TABLE takes ACCESS EXCLUSIVE
        # locks and would deadlock under the frontend's parallel agent calls,
        # so it only runs while RLS is actually off.
        for t in ("agent_proposals", "agent_keys", "agent_settings", "agent_policies", "agent_health"):
            cur.execute(
                "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = %s",
                (t,),
            )
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        # Defense in depth: drop any direct grants to Supabase roles so PostgREST
        # does not even expose these tables. No-op on non-Supabase databases.
        # Guarded by a privilege check so it also stops locking once done.
        cur.execute("""
            DO $$
            DECLARE r text;
            BEGIN
                FOREACH r IN ARRAY ARRAY['anon', 'authenticated']
                LOOP
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r)
                       AND EXISTS (
                           SELECT 1 FROM information_schema.role_table_grants
                           WHERE grantee = r
                             AND table_name IN ('agent_proposals','agent_keys','agent_settings','agent_policies','agent_health')
                       ) THEN
                        EXECUTE format(
                            'REVOKE ALL PRIVILEGES ON agent_proposals, agent_keys, agent_settings, agent_policies, agent_health FROM %I',
                            r
                        );
                    END IF;
                END LOOP;
            END $$;
        """)
    conn.commit()
    conn.close()
    _agent_tables_ready = True
    _agent_tables_checked_at = time()


def create_agent_proposal(user_id, tool, payload, note=None, status="pending"):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_proposals (user_id, tool, payload, note, status, decided_at) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (user_id, tool, json.dumps(payload), note, status, now() if status != "pending" else None),
        )
        proposal_id = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return proposal_id


def list_agent_proposals(user_id, status=None, limit=50):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if status:
            cur.execute(
                "SELECT * FROM agent_proposals WHERE user_id = %s AND status = %s ORDER BY created_at DESC LIMIT %s",
                (user_id, status, limit),
            )
        else:
            cur.execute(
                "SELECT * FROM agent_proposals WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
                (user_id, limit),
            )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_agent_proposal(proposal_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM agent_proposals WHERE id = %s", (proposal_id,))
        row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def decide_agent_proposal(proposal_id, status):
    if status not in AGENT_STATUSES:
        raise ValueError(f"invalid status: {status}")
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_proposals SET status = %s, decided_at = now() WHERE id = %s RETURNING id",
            (status, proposal_id),
        )
        updated = cur.fetchone()
    conn.commit()
    conn.close()
    return updated is not None


# ── Per-user agent keys ────────────────────────────────────────────────────────
# Users generate their own agent API key from Settings. Only the SHA-256 of the
# key is stored; the raw key is shown to the user exactly once at creation.

def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()

def generate_agent_key(user_id, name="agent"):
    ensure_agent_tables()
    raw = "st_" + secrets.token_urlsafe(32)
    digest = _hash_key(raw)
    prefix = raw[:9]
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_keys (user_id, name, key_sha256, key_prefix) VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, name or "agent", digest, prefix),
        )
        key_id = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return {"id": key_id, "user_id": user_id, "name": name or "agent", "key": raw, "key_prefix": prefix}


def list_agent_keys(user_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT id, name, key_prefix, active, created_at, last_used_at FROM agent_keys "
            "WHERE user_id = %s ORDER BY created_at DESC",
            (user_id,),
        )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_active_agent_key(raw_authorization):
    """Resolve a Bearer token to its owner. Returns row or None. Never leaks the raw key."""
    if not raw_authorization or not raw_authorization.startswith("Bearer "):
        return None
    digest = _hash_key(raw_authorization[len("Bearer "):])
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT id, user_id, name FROM agent_keys WHERE key_sha256 = %s AND active = true",
            (digest,),
        )
        row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def touch_agent_key(key_id):
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("UPDATE agent_keys SET last_used_at = now() WHERE id = %s", (key_id,))
    conn.commit()
    conn.close()


def revoke_agent_key(user_id, key_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE agent_keys SET active = false WHERE id = %s AND user_id = %s AND active = true RETURNING id",
            (key_id, user_id),
        )
        updated = cur.fetchone()
    conn.commit()
    conn.close()
    return updated is not None


def get_agent_settings(user_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT enabled, show_tracker_tab FROM agent_settings WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    conn.close()
    if row:
        return {"enabled": bool(row[0]), "show_tracker_tab": bool(row[1])}
    return {"enabled": True, "show_tracker_tab": False}


# ── Agent health / liveness ──────────────────────────────────────────────────
# Every call made with a user's agent key bumps last_seen_at. This lets the UI
# show whether an agent is connected, disconnected, or never connected, plus
# the last thing it did (e.g. an active search).

def touch_agent_health(user_id, action=None, search_at=None, search_count=None):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_health (user_id, last_seen_at, last_action, last_search_at, last_search_count, updated_at) "
            "VALUES (%s, now(), %s, %s, %s, now()) "
            "ON CONFLICT (user_id) DO UPDATE SET "
            "  last_seen_at = now(), "
            "  last_action = COALESCE(EXCLUDED.last_action, agent_health.last_action), "
            "  last_search_at = COALESCE(EXCLUDED.last_search_at, agent_health.last_search_at), "
            "  last_search_count = COALESCE(EXCLUDED.last_search_count, agent_health.last_search_count), "
            "  updated_at = now()",
            (user_id, action, search_at, search_count),
        )
    conn.commit()
    conn.close()


def get_agent_health(user_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT last_seen_at, last_action, last_search_at, last_search_count FROM agent_health WHERE user_id = %s",
            (user_id,),
        )
        row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def set_agent_settings(user_id, enabled=None, show_tracker_tab=None):
    """Partial update; None leaves a field unchanged. Returns the saved settings."""
    ensure_agent_tables()
    prev = get_agent_settings(user_id)
    new_enabled = bool(enabled) if enabled is not None else prev["enabled"]
    new_show = bool(show_tracker_tab) if show_tracker_tab is not None else prev["show_tracker_tab"]
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_settings (user_id, enabled, show_tracker_tab) "
            "VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id) DO UPDATE SET "
            "enabled = excluded.enabled, "
            "show_tracker_tab = excluded.show_tracker_tab, "
            "updated_at = now()",
            (user_id, new_enabled, new_show),
        )
    conn.commit()
    conn.close()
    return get_agent_settings(user_id)


# ── Agent policies ────────────────────────────────────────────────────────────
# Policies decide what an agent may do BEFORE its action is even offered for
# approval. Actions are 'ask' (default: unknown), 'allow' (auto-approve), or
# 'block'. They are enforced server-side at /agent/propose, so they hold for any
# agent client. An empty match applies to every proposal of that tool.

AGENT_POLICY_ACTIONS = ("allow", "ask", "block")


def list_agent_policies(user_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT id, tool, action, match FROM agent_policies "
            "WHERE user_id = %s ORDER BY created_at DESC",
            (user_id,),
        )
        rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def upsert_agent_policy(user_id, tool, action, match=None):
    """Create or update a policy for exactly this (tool, match) pair.
    'ask' means "no policy" so it removes any existing empty-match rule."""
    if action not in AGENT_POLICY_ACTIONS:
        raise ValueError(f"action must be one of {AGENT_POLICY_ACTIONS}")
    match = match or {}
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if action == "ask" and not match:
            cur.execute(
                "DELETE FROM agent_policies WHERE user_id = %s AND tool = %s AND match = '{}'::jsonb RETURNING id",
                (user_id, tool),
            )
            deleted = cur.fetchone()
            conn.commit()
            conn.close()
            return {"id": deleted["id"] if deleted else None, "tool": tool, "action": "ask", "match": {}}
        cur.execute(
            "SELECT * FROM agent_policies WHERE user_id = %s AND tool = %s AND match = %s::jsonb",
            (user_id, tool, json.dumps(match)),
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                "UPDATE agent_policies SET action = %s WHERE id = %s RETURNING id, tool, action, match",
                (action, existing["id"]),
            )
        else:
            cur.execute(
                "INSERT INTO agent_policies (user_id, tool, action, match) VALUES (%s, %s, %s, %s::jsonb) "
                "RETURNING id, tool, action, match",
                (user_id, tool, action, json.dumps(match)),
            )
        row = cur.fetchone()
    conn.commit()
    conn.close()
    return dict(row)


def delete_agent_policy(policy_id, user_id):
    ensure_agent_tables()
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM agent_policies WHERE id = %s AND user_id = %s RETURNING id",
            (policy_id, user_id),
        )
        deleted = cur.fetchone()
    conn.commit()
    conn.close()
    return deleted is not None


def _policy_matches(match, payload):
    match = match or {}
    if not match:
        return True
    location = (payload.get("location") or "").lower()
    role = (payload.get("role") or "").lower()
    company = (payload.get("company") or "").lower()
    if "location_contains" in match and match["location_contains"] not in location:
        return False
    if "role_contains" in match and match["role_contains"] not in role:
        return False
    if "company_eq" in match and match["company_eq"] != company:
        return False
    return True


def evaluate_agent_proposal(user_id, tool, payload):
    """block beats allow beats ask. Returns (action, policy_or_None)."""
    policies = list_agent_policies(user_id)
    for p in policies:
        if p["tool"] == tool and _policy_matches(p["match"], payload):
            if p["action"] == "block":
                return "block", p
    for p in policies:
        if p["tool"] == tool and _policy_matches(p["match"], payload):
            if p["action"] == "allow":
                return "allow", p
    return "ask", None