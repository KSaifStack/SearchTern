# foryou.py — "For You" match email.
#
# The frontend stores the full onboarding profile in Supabase user_metadata and
# only sends the matching fields here (roles, job types, metros, remote, work
# auth, match count). Every 72 hours, each opted-in user gets their top unsent
# matches — 1 to 5, chosen by the user, 5 by default.
#
# Delivery is claimed in Postgres (foryou_digest_claims) rather than in process
# memory, so two backend replicas running the job at the same time send one
# email for a user, not two.
#
# ROLE_OPTIONS / METROS / score_job mirror frontend/src/utils/forYou.ts.
# Keep them in sync so the email picks what the For You page ranks first.
import html
import logging
import os
import re
import secrets
import smtplib
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from email.message import EmailMessage
from threading import Lock
from time import time

import psycopg2.extras

import catalog_repo
import read_db

logger = logging.getLogger(__name__)

SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT") or 587)
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
DIGEST_FROM = os.environ.get("DIGEST_FROM") or SMTP_USER
# Replies go to a real inbox, not the sending subdomain.
REPLY_TO = os.environ.get("DIGEST_REPLY_TO") or "support@searchtern.net"
SITE_URL = (os.environ.get("PUBLIC_SITE_URL") or "https://searchtern.net").rstrip("/")
API_URL = (os.environ.get("PUBLIC_API_URL") or "https://api.searchtern.net").rstrip("/")

# A user is due again once this long has passed. Three days, not one: a daily
# send rarely had more than one or two unsent matches in it. 68 hours (not 72)
# keeps the daily 14:20 UTC run from skipping a day when the last send landed a
# few minutes earlier, which turned a 3-day cadence into a 4-day one.
_RESEND_AFTER = os.environ.get("DIGEST_INTERVAL") or "68 hours"

# Send and claim rows older than this are pruned on each run. Listings are only
# ingested while they are under 90 days old, so a `foryou_sent` row that old can
# never block a listing that is still in the feed.
_RETENTION = os.environ.get("DIGEST_RETENTION") or "90 days"

# A worker that dies mid-send leaves its claim in `sending`. Another worker may
# take the claim over after this long, which is also the window in which a crash
# right after the provider accepted the message could repeat one email.
_CLAIM_LEASE = os.environ.get("DIGEST_CLAIM_LEASE") or "1 hour"

# Sentinel period for a user who has never been sent a digest. It is a real
# timestamp so it can be part of the claims primary key.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Matches per email. The user picks a number in this range; the profile
# stores it, and it is re-clamped here because the value comes from the browser.
DAILY_MIN = 1
DAILY_MAX = 5
DAILY_DEFAULT = 5

ROLE_OPTIONS = {
    "swe": (["Software Engineering"], r"\b(software|swe|developer|full[- ]?stack|front[- ]?end|back[- ]?end|mobile|ios|android|web)\b"),
    "ai": (["Data/ML/AI"], r"\b(machine learning|ml|ai|artificial intelligence|deep learning|llm|nlp|computer vision)\b"),
    "data": (["Data/ML/AI", "Business/Analytics"], r"\b(data|analytics|analyst|business intelligence|bi)\b"),
    "security": (["Cybersecurity"], r"\b(security|cyber|infosec|soc)\b"),
    "devops": (["DevOps/SRE"], r"\b(devops|sre|site reliability|cloud|infrastructure|platform)\b"),
    "hardware": (["Hardware/Embedded"], r"\b(hardware|embedded|firmware|electrical|fpga|asic|robotics)\b"),
    "product": (["Product/Design"], r"\b(product|ux|ui|designer|design)\b"),
    "quant": (["Finance/Quant", "Accounting"], r"\b(quant|quantitative|trading|finance|financial|investment)\b"),
    "research": (["Research/Science"], r"\b(research|scientist|r&d)\b"),
    "business": (["Operations/Supply", "Sales/Business Dev", "Marketing/Comms"], r"\b(operations|business|marketing|sales|consult)\b"),
}
ROLE_RE = {k: re.compile(v[1], re.I) for k, v in ROLE_OPTIONS.items()}

JOB_TYPES = ("summer", "fall", "spring", "winter", "coop", "newgrad")
SEASON_RE = {
    "summer": re.compile(r"\bsummer\b", re.I),
    "fall": re.compile(r"\b(fall|autumn)\b", re.I),
    "spring": re.compile(r"\bspring\b", re.I),
    "winter": re.compile(r"\bwinter\b", re.I),
    "coop": re.compile(r"\bco-?op\b", re.I),
}
SPONSOR_AUTH = {"f1_opt", "h1b", "other_sponsor"}
WORK_AUTH = {"citizen", "permanent_resident"} | SPONSOR_AUTH

METROS = {
    "New York City, NY": ["new york", "nyc", "brooklyn", "manhattan", "jersey city", "hoboken", "newark", "stamford"],
    "San Francisco Bay Area, CA": ["san francisco", "san jose", "palo alto", "mountain view", "sunnyvale", "menlo park", "santa clara", "cupertino", "redwood city", "oakland", "fremont", "san mateo", "foster city", "milpitas", "berkeley", "south san francisco"],
    "Seattle, WA": ["seattle", "bellevue", "redmond", "kirkland", "tacoma", "bothell"],
    "Los Angeles, CA": ["los angeles", "santa monica", "irvine", "pasadena", "culver city", "el segundo", "long beach", "burbank", "torrance", "hawthorne"],
    "San Diego, CA": ["san diego", "la jolla", "carlsbad"],
    "Boston, MA": ["boston", "cambridge", "waltham", "somerville", "burlington, ma", "lexington, ma"],
    "Chicago, IL": ["chicago", "evanston", "naperville", "schaumburg"],
    "Austin, TX": ["austin", "round rock"],
    "Dallas-Fort Worth, TX": ["dallas", "fort worth", "plano", "irving", "richardson", "frisco", "arlington, tx"],
    "Houston, TX": ["houston", "the woodlands", "sugar land"],
    "Washington, DC Metro": ["washington, dc", "washington dc", "washington, d.c.", "arlington, va", "mclean", "reston", "herndon", "tysons", "alexandria", "bethesda", "rockville", "chantilly", "fairfax"],
    "Atlanta, GA": ["atlanta", "alpharetta", "marietta"],
    "Denver / Boulder, CO": ["denver", "boulder", "englewood", "aurora, co", "colorado springs"],
    "Philadelphia, PA": ["philadelphia", "king of prussia", "conshohocken"],
    "Pittsburgh, PA": ["pittsburgh"],
    "Raleigh-Durham, NC": ["raleigh", "durham", "chapel hill", "cary", "morrisville", "research triangle"],
    "Charlotte, NC": ["charlotte"],
    "Miami, FL": ["miami", "fort lauderdale", "boca raton"],
    "Orlando / Tampa, FL": ["orlando", "tampa", "st. petersburg"],
    "Phoenix, AZ": ["phoenix", "tempe", "scottsdale", "chandler", "mesa"],
    "Salt Lake City, UT": ["salt lake city", "lehi", "provo", "draper", "south jordan"],
    "Portland, OR": ["portland, or", "hillsboro", "beaverton"],
    "Minneapolis-St. Paul, MN": ["minneapolis", "st. paul", "saint paul", "eden prairie"],
    "Detroit / Ann Arbor, MI": ["detroit", "ann arbor", "dearborn", "troy, mi"],
    "Columbus, OH": ["columbus"],
    "Nashville, TN": ["nashville", "franklin, tn"],
    "St. Louis, MO": ["st. louis", "st louis", "saint louis"],
    "Kansas City, MO": ["kansas city", "overland park"],
    "Baltimore, MD": ["baltimore", "columbia, md", "annapolis", "laurel, md"],
    "Huntsville, AL": ["huntsville"],
}
ROLE_LABELS = {
    "swe": "Software Development", "ai": "AI / Machine Learning", "data": "Data Analysis / Science",
    "security": "Cybersecurity", "devops": "DevOps / Cloud / SRE", "hardware": "Hardware / Embedded",
    "product": "Product / Design", "quant": "Quant / Finance", "research": "Research / Science",
    "business": "Business / Operations",
}
TYPE_LABELS = {
    "summer": "Summer internship", "fall": "Fall internship", "spring": "Spring internship",
    "winter": "Winter internship", "coop": "Co-op", "newgrad": "New grad (full-time)",
}


def sanitize_prefs(raw):
    """Keep only known values; the body comes from the browser."""
    raw = raw if isinstance(raw, dict) else {}

    def pick(key, allowed):
        vals = raw.get(key)
        return [v for v in dict.fromkeys(vals) if v in allowed] if isinstance(vals, list) else []

    auth = raw.get("workAuth")
    try:
        daily = int(raw.get("dailyCount"))
    except (TypeError, ValueError):
        daily = DAILY_DEFAULT
    return {
        "roles": pick("roles", ROLE_OPTIONS),
        "jobTypes": pick("jobTypes", JOB_TYPES),
        "metros": pick("metros", METROS),
        "remoteOk": raw.get("remoteOk") is not False,
        "workAuth": auth if auth in WORK_AUTH else "",
        "dailyCount": max(DAILY_MIN, min(daily, DAILY_MAX)),
    }


def score_job(job, p):
    """(score, reasons) or None when the job is excluded by a preference."""
    reasons = []
    score = 0
    role_text = job.get("role") or ""

    if p["roles"]:
        hit = next(
            (k for k in p["roles"]
             if job.get("category") in ROLE_OPTIONS[k][0] or ROLE_RE[k].search(role_text)),
            None,
        )
        if not hit:
            return None
        score += 3
        reasons.append(ROLE_LABELS[hit])

    types = p["jobTypes"]
    if types:
        if job.get("type") == "newgrad":
            if "newgrad" not in types:
                return None
            score += 2
            reasons.append("New grad")
        else:
            intern = [t for t in types if t != "newgrad"]
            if not intern:
                return None
            explicit = [k for k, rx in SEASON_RE.items() if rx.search(role_text)]
            if re.fullmatch(r"\d{4}", job.get("season") or "") and not explicit:
                explicit.append("summer")
            if explicit:
                hit = next((k for k in explicit if k in intern), None)
                if not hit:
                    return None
                score += 2
                reasons.append(TYPE_LABELS[hit])

    loc = (job.get("location") or "").lower()
    metro = next((m for m in p["metros"] if any(c in loc for c in METROS[m])), None)
    if metro:
        score += 2
        reasons.append(metro.split(",")[0])
    elif p["remoteOk"] and re.search(r"\bremote\b", loc):
        score += 1
        reasons.append("Remote")
    elif p["metros"]:
        return None

    if p["workAuth"] in SPONSOR_AUTH and job.get("visa_sponsor") is True:
        score += 2
        reasons.append("Sponsors H-1B")

    try:
        days = float(job.get("date"))
    except (TypeError, ValueError):
        days = None
    if days is not None:
        if days <= 1:
            score += 2
            reasons.append("New today")
        elif days <= 7:
            score += 1
            reasons.append("This week")
    return score, reasons


def fingerprint(job):
    def norm(s):
        s = re.sub(r"[^a-z0-9\s]", "", (s or "").lower())
        return re.sub(r"\s+", " ", s).strip()
    return f"{norm(job.get('company'))}|{norm(job.get('role'))}|{norm(job.get('location'))}"


def best_matches(jobs, prefs, exclude=frozenset(), limit=DAILY_DEFAULT):
    """Up to `limit` unsent matches, best first — the drawer's order.

    Ranked by score then by how recently the listing was posted, and deduped by
    fingerprint so the same job never fills two places in one email.
    """
    ranked = []
    seen = set(exclude)
    for job in jobs:
        scored = score_job(job, prefs)
        if not scored:
            continue
        fp = fingerprint(job)
        if fp in seen:
            continue
        seen.add(fp)
        ranked.append(((scored[0], -_days(job)), job, scored[1]))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return [(job, reasons) for _, job, reasons in ranked[:limit]]


def _days(job):
    try:
        return float(job.get("date"))
    except (TypeError, ValueError):
        return 9999.0


# ── Storage ──────────────────────────────────────────────────────────────────

_tables_ready = False
_tables_lock = Lock()
_tables_checked_at = 0.0


def ensure_tables():
    global _tables_ready, _tables_checked_at
    if _tables_ready and time() - _tables_checked_at < 600:
        return
    with _tables_lock:
        if _tables_ready and time() - _tables_checked_at < 600:
            return
        conn = read_db.get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS foryou_profiles (
                        user_id TEXT PRIMARY KEY,
                        email TEXT NOT NULL,
                        prefs JSONB NOT NULL DEFAULT '{}'::jsonb,
                        opt_in BOOLEAN NOT NULL DEFAULT false,
                        unsubscribe_token TEXT NOT NULL UNIQUE,
                        last_sent_at TIMESTAMPTZ,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS foryou_sent (
                        user_id TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        PRIMARY KEY (user_id, fingerprint)
                    )
                """)
                # One row per user per digest window. The primary key is what
                # makes delivery single-winner across replicas; `sending` is a
                # lease that a crashed worker eventually loses.
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS foryou_digest_claims (
                        user_id TEXT NOT NULL,
                        period_start TIMESTAMPTZ NOT NULL,
                        status TEXT NOT NULL DEFAULT 'sending',
                        claim_token TEXT NOT NULL,
                        error TEXT,
                        claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        finished_at TIMESTAMPTZ,
                        PRIMARY KEY (user_id, period_start)
                    )
                """)
                # Backend-only tables: RLS on with no policies keeps PostgREST
                # (anon/authenticated) out, same as the agent tables.
                for t in ("foryou_profiles", "foryou_sent", "foryou_digest_claims"):
                    cur.execute(
                        "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = %s",
                        (t,),
                    )
                    row = cur.fetchone()
                    if row and not row[0]:
                        cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
            conn.commit()
            _tables_ready = True
            _tables_checked_at = time()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def upsert_profile(user_id, email, prefs, opt_in):
    ensure_tables()
    conn = read_db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO foryou_profiles (user_id, email, prefs, opt_in, unsubscribe_token)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET
                    email = EXCLUDED.email, prefs = EXCLUDED.prefs,
                    opt_in = EXCLUDED.opt_in, updated_at = now()
                """,
                (user_id, email, psycopg2.extras.Json(prefs), bool(opt_in), secrets.token_urlsafe(24)),
            )
        conn.commit()
    finally:
        conn.close()


def unsubscribe(token):
    ensure_tables()
    conn = read_db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE foryou_profiles SET opt_in = false, updated_at = now() WHERE unsubscribe_token = %s",
                (token,),
            )
            hit = cur.rowcount > 0
        conn.commit()
        return hit
    finally:
        conn.close()


# ── Sending ──────────────────────────────────────────────────────────────────

def smtp_problem():
    """Why mail cannot be delivered right now, or "" when it can."""
    if not SMTP_HOST:
        return "SMTP_HOST is not set"
    if not DIGEST_FROM:
        return "DIGEST_FROM is not set"
    if SMTP_USER and not SMTP_PASSWORD:
        return "SMTP_PASSWORD is not set"
    return ""


def smtp_configured():
    return not smtp_problem()


def _redact(text):
    """Strip anything credential-shaped before it reaches a log line."""
    text = str(text or "")
    if SMTP_PASSWORD and len(SMTP_PASSWORD) >= 4:
        text = text.replace(SMTP_PASSWORD, "***")
    return re.sub(r"(?i)\b(pass(?:word|wd)?)\s*[=:]\s*\S+", r"\1=***", text)


# Marks visits that came from a match email so PostHog can attribute returns.
_UTM = "utm_source=searchtern_email&utm_medium=email&utm_campaign=foryou_digest"


def _with_utm(url):
    if not url:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    present = {k for k, _ in query}
    for pair in _UTM.split("&"):
        key, value = pair.split("=", 1)
        if key not in present:
            query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _job_url(job):
    if job.get("id"):
        return _with_utm(f"{SITE_URL}/jobs/{job.get('id')}")
    return _with_utm(job.get("link"))


def render_email(matches, unsubscribe_token):
    """One email listing every match the user asked for, best first."""
    e = html.escape
    unsub_url = f"{API_URL}/foryou/unsubscribe?token={unsubscribe_token}"
    prefs_url = _with_utm(f"{SITE_URL}/for-you")
    count = len(matches)
    subject = (
        f"New SearchTern match: {matches[0][0].get('company')}"
        if count == 1
        else f"{count} new SearchTern matches for you"
    )
    intro = (
        "Here's the match we found for you this week:"
        if count == 1
        else f"Here are your top {count} matches from the last few days:"
    )
    text_parts = [intro, ""]
    cards = []
    for job, reasons in matches:
        why = " · ".join(reasons)
        job_url = _job_url(job)
        text_parts += [
            f"{job.get('company')}: {job.get('role')}",
            f"{job.get('location') or ''}",
            f"Why: {why}",
            f"View & apply: {job_url}",
            "",
        ]
        cards.append(f"""\
  <div style="border:1px solid #e2e8f0;border-radius:8px;padding:16px;margin-bottom:12px">
    <div style="font-weight:700;font-size:16px">{e(job.get('company') or '')}</div>
    <div>{e(job.get('role') or '')}</div>
    <div style="color:#5e6c84;font-size:13px">{e(job.get('location') or '')}</div>
    <div style="color:#2d7a4f;font-size:13px;margin-top:6px">Why: {e(why)}</div>
    <a href="{e(job_url or '')}" style="display:inline-block;margin-top:12px;padding:8px 14px;border-radius:6px;background:#3aa76d;color:#fff;text-decoration:none;font-weight:600">View &amp; apply</a>
  </div>""")
    text = "\n".join(text_parts + [
        f"Change preferences: {prefs_url}",
        f"Unsubscribe: {unsub_url}",
    ])
    body = f"""\
<div style="font-family:Arial,Helvetica,sans-serif;max-width:520px;margin:0 auto;color:#172b4d">
  <div style="font-weight:800;font-size:20px;margin:16px 0">Search<span style="color:#2d7a4f">Tern</span></div>
  <p>{intro}</p>
{chr(10).join(cards)}
  <p style="font-size:12px;color:#5e6c84;margin-top:20px">
    You're getting this because you turned on match emails (about every 3 days).
    <a href="{e(prefs_url)}" style="color:#2d7a4f">Change preferences</a> ·
    <a href="{e(unsub_url)}" style="color:#2d7a4f">Unsubscribe</a>
  </p>
</div>"""
    return subject, text, body, unsub_url


def _send(to, subject, text, body, unsub_url):
    problem = smtp_problem()
    if problem:
        # Never fall back to an unauthenticated relay. Raising keeps the user due
        # so the next run retries once the configuration is fixed.
        raise RuntimeError(f"SMTP not configured: {problem}")
    msg = EmailMessage()
    msg["From"] = DIGEST_FROM
    msg["To"] = to
    msg["Reply-To"] = REPLY_TO
    msg["Subject"] = subject
    msg["List-Unsubscribe"] = f"<{unsub_url}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    # 465 is implicit TLS; 587 (and anything else) upgrades with STARTTLS.
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as s:
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASSWORD or "")
            s.send_message(msg)
        return
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASSWORD or "")
        s.send_message(msg)


# ── Cross-replica delivery claims ────────────────────────────────────────────

# Insert-or-take-over in one statement. A second worker in the same window gets
# no row back (the WHERE clause fails) and therefore skips the user.
#
# `skipped` must be reclaimable: it means "checked this window, had nothing worth
# sending". Without that clause a user who had no matches once would hold a
# non-reclaimable claim keyed on their unchanged last_sent_at and stay blocked
# until retention pruned it, even after new matches appeared.
_CLAIM_SQL = """
    INSERT INTO foryou_digest_claims (user_id, period_start, status, claim_token)
    VALUES (%s, %s, 'sending', %s)
    ON CONFLICT (user_id, period_start) DO UPDATE SET
        status = 'sending',
        claim_token = EXCLUDED.claim_token,
        claimed_at = now(),
        finished_at = NULL,
        error = NULL
    WHERE foryou_digest_claims.status IN ('failed', 'skipped')
       OR (foryou_digest_claims.status = 'sending'
           AND foryou_digest_claims.claimed_at < now() - %s::interval)
    RETURNING user_id
"""

_DUE_SQL = """
    SELECT user_id, email, prefs, unsubscribe_token, last_sent_at
    FROM foryou_profiles
    WHERE opt_in AND (last_sent_at IS NULL OR last_sent_at < now() - %s::interval)
"""


def claim_digest(conn, user_id, period_start, claim_token):
    """Atomically claim one user's digest window. True for exactly one worker.

    `period_start` is the profile's `last_sent_at`, so every worker that reads
    the same due user derives the same key; the primary key lets one through.
    """
    with conn.cursor() as cur:
        cur.execute(_CLAIM_SQL, (user_id, period_start, claim_token, _CLAIM_LEASE))
        won = cur.fetchone() is not None
    conn.commit()
    return won


def finish_claim(conn, user_id, period_start, claim_token, status, error=None):
    """Close a claim. Only the worker holding the token can close it."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE foryou_digest_claims SET status = %s, finished_at = now(), error = %s "
            "WHERE user_id = %s AND period_start = %s AND claim_token = %s",
            (status, (error or "")[:500] or None, user_id, period_start, claim_token),
        )
    conn.commit()


def cleanup_retention(conn=None):
    """Prune old send and claim rows. Safe to run repeatedly, from any worker.

    Active (`sending`) claims are never deleted, so cleanup cannot free a window
    that another worker is delivering right now.
    """
    own = conn is None
    if own:
        ensure_tables()
        conn = read_db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM foryou_sent WHERE sent_at < now() - %s::interval", (_RETENTION,))
            sent_deleted = cur.rowcount
            cur.execute(
                "DELETE FROM foryou_digest_claims WHERE status <> 'sending' "
                "AND claimed_at < now() - %s::interval",
                (_RETENTION,),
            )
            claims_deleted = cur.rowcount
        conn.commit()
        return {"sent": sent_deleted, "claims": claims_deleted}
    finally:
        if own:
            conn.close()


_run_lock = Lock()


def _deliver_one(row, jobs):
    """Claim and send one user's digest. Returns sent | no_match | failed |
    claimed_elsewhere."""
    conn = read_db.get_conn()
    try:
        period = row["last_sent_at"] or _EPOCH
        token = secrets.token_hex(8)
        if not claim_digest(conn, row["user_id"], period, token):
            return "claimed_elsewhere"
        with conn.cursor() as cur:
            cur.execute("SELECT fingerprint FROM foryou_sent WHERE user_id = %s", (row["user_id"],))
            already = {r[0] for r in cur.fetchall()}
        prefs = sanitize_prefs(row["prefs"])
        matches = best_matches(jobs, prefs, already, prefs["dailyCount"])
        if not matches:
            finish_claim(conn, row["user_id"], period, token, "skipped")
            return "no_match"
        try:
            _send(row["email"], *render_email(matches, row["unsubscribe_token"]))
        except Exception as e:
            detail = _redact(e)
            logger.error("For You digest: send to user %s failed: %s", row["user_id"], detail)
            # last_sent_at is untouched, so the user stays due and retries later.
            finish_claim(conn, row["user_id"], period, token, "failed", detail)
            return "failed"
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO foryou_sent (user_id, fingerprint) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                [(row["user_id"], fingerprint(job)) for job, _ in matches],
            )
            cur.execute("UPDATE foryou_profiles SET last_sent_at = now() WHERE user_id = %s", (row["user_id"],))
            cur.execute(
                "UPDATE foryou_digest_claims SET status = 'sent', finished_at = now() "
                "WHERE user_id = %s AND period_start = %s AND claim_token = %s",
                (row["user_id"], period, token),
            )
        conn.commit()
        return "sent"
    finally:
        conn.close()


class _CatalogCandidates:
    """Re-iterable view of the catalog for ranking.

    Each pass takes its own lease on the active generation and streams rows, so
    every due user is ranked against one complete, current catalog without
    loading 79k listings into memory for the whole run.
    """

    def __iter__(self):
        with catalog_repo.repo().candidate_rows() as rows:
            yield from rows

    def __len__(self):
        return catalog_repo.repo().count()


def send_daily_digests(only_user_id=None):
    """Email every due, opted-in user their top unsent matches.

    Each user is due once 68 hours have passed since their last successful send.
    Pass only_user_id to check just one user (e.g. right after they opt in).
    """
    if not smtp_configured():
        reason = smtp_problem()
        logger.info("For You digest: SMTP not configured (%s), skipping", reason)
        return {"skipped": "smtp not configured", "reason": reason}
    if not _run_lock.acquire(blocking=False):
        # Cheap guard for this process; correctness comes from the DB claims.
        return {"skipped": "already running"}
    try:
        ensure_tables()
        pruned = cleanup_retention()
        conn = read_db.get_conn()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if only_user_id:
                    cur.execute(_DUE_SQL + " AND user_id = %s", (_RESEND_AFTER, only_user_id))
                else:
                    cur.execute(_DUE_SQL, (_RESEND_AFTER,))
                due = cur.fetchall()
        finally:
            conn.close()

        jobs = _CatalogCandidates()
        counts = {"sent": 0, "no_match": 0, "failed": 0, "claimed_elsewhere": 0}
        for row in due:
            try:
                counts[_deliver_one(row, jobs)] += 1
            except Exception as e:
                counts["failed"] += 1
                logger.error("For You digest: user %s errored: %s", row.get("user_id"), _redact(e))
        summary = {"due": len(due), **counts, "pruned": pruned}
        logger.info(f"For You digest: {summary}")
        return summary
    finally:
        _run_lock.release()
