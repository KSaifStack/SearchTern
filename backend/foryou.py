# foryou.py — "For You" match email.
#
# The frontend stores the full onboarding profile in Supabase user_metadata and
# only sends the matching fields here (roles, job types, metros, remote, work
# auth, match count). About every 3 days, each opted-in user gets their top
# unsent matches — 1 to 5, chosen by the user, 5 by default.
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
from time import sleep, time

import psycopg2.extras

import catalog_repo
import email_schema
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
# keeps the scheduled run from skipping a day when the last send landed a few
# minutes earlier, which turned a 3-day cadence into a 4-day one.
_RESEND_AFTER = os.environ.get("DIGEST_INTERVAL") or "68 hours"

# Safety rails for a signup spike. A run checks at most _MAX_PER_RUN users,
# sends at most one email every 1/_RATE_PER_SEC seconds, stops after
# _MAX_SECONDS, and stops once _DAILY_CAP send attempts (sent or failed)
# happened in the last 24 hours across all workers. Users left over stay due:
# the scheduler runs the job every 15 minutes and the Postgres claims stop any
# user from getting two emails.


def _env_positive(name, default, cast):
    try:
        value = cast(os.environ.get(name) or default)
    except (TypeError, ValueError):
        logger.warning("For You digest: invalid %s, using %s", name, default)
        return cast(default)
    if value <= 0:
        logger.warning("For You digest: %s must be positive, using %s", name, default)
        return cast(default)
    return value


_ENABLED = (os.environ.get("DIGEST_ENABLED") or "1").strip().lower() not in (
    "0", "false", "no", "off",
)
_RATE_PER_SEC = _env_positive("DIGEST_RATE_PER_SEC", "1", float)
_MAX_PER_RUN = _env_positive("DIGEST_MAX_PER_RUN", "300", int)
_DAILY_CAP = _env_positive("DIGEST_DAILY_CAP", "200", int)
_MAX_SECONDS = _env_positive("DIGEST_MAX_SECONDS", "600", int)
# Stop a run after this many failed sends in a row (bad credentials, provider
# outage, throttling). The rest wait for the next run.
_FAILURE_STOP = 5
# A failed send is not retried until this long has passed, so one bad address
# cannot be retried every 15 minutes and burn the daily cap. The wait grows for
# each failed attempt and the claim is marked exhausted at _MAX_ATTEMPTS.
_FAILED_RETRY = os.environ.get("DIGEST_FAILED_RETRY") or "6 hours"
_MAX_ATTEMPTS = _env_positive("DIGEST_MAX_ATTEMPTS", "3", int)
# Retention cleanup runs at most this often, and never on the single-user path.
_PRUNE_EVERY_SECONDS = 3600
_last_prune = 0.0

# Send and claim rows older than this are pruned on each run. Listings are only
# ingested while they are under 90 days old, so a `foryou_sent` row that old can
# never block a listing that is still in the feed.
_RETENTION = os.environ.get("DIGEST_RETENTION") or "90 days"
_OPTED_OUT_RETENTION = os.environ.get("DIGEST_OPTED_OUT_RETENTION") or "30 days"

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
            email_schema.ensure_email_tables(conn)
            conn.commit()
            _tables_ready = True
            _tables_checked_at = time()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def upsert_profile(user_id, email, prefs, opt_in):
    email = str(email or "").strip().lower()
    ensure_tables()
    conn = read_db.get_conn()
    try:
        with conn.cursor() as cur:
            if not opt_in:
                # Opting out is a deletion: do not keep the email, preferences,
                # send history, or claim rows for a non-opted-in profile.
                cur.execute("DELETE FROM foryou_profiles WHERE user_id = %s", (user_id,))
                cur.execute("DELETE FROM foryou_digest_claims WHERE user_id = %s", (user_id,))
                cur.execute("DELETE FROM foryou_digest_attempts WHERE user_id = %s", (user_id,))
                cur.execute("DELETE FROM foryou_sent WHERE user_id = %s", (user_id,))
            else:
                cur.execute(
                    """
                    INSERT INTO foryou_profiles (user_id, email, prefs, opt_in, unsubscribe_token)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        email = EXCLUDED.email, prefs = EXCLUDED.prefs,
                        opt_in = EXCLUDED.opt_in, updated_at = now()
                    """,
                    (user_id, email, psycopg2.extras.Json(prefs), True, secrets.token_urlsafe(24)),
                )
                # Explicit opt-in clears a voluntary unsubscribe suppression;
                # hard bounces, complaints and blocks stay suppressed.
                cur.execute(
                    "DELETE FROM email_suppressions "
                    "WHERE email = lower(%s) AND reason = 'unsubscribe'",
                    (email,),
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
                "DELETE FROM foryou_profiles WHERE unsubscribe_token = %s RETURNING user_id, email",
                (token,),
            )
            row = cur.fetchone()
            if not row:
                conn.commit()
                return False
            user_id, email = row[0], str(row[1] or "").strip().lower()
            cur.execute("DELETE FROM foryou_digest_claims WHERE user_id = %s", (user_id,))
            cur.execute("DELETE FROM foryou_digest_attempts WHERE user_id = %s", (user_id,))
            cur.execute("DELETE FROM foryou_sent WHERE user_id = %s", (user_id,))
            # Digest unsubscribe is a global email suppression: broadcasts and
            # other mail must honor it too.
            cur.execute(
                "INSERT INTO email_suppressions (email, reason) VALUES (%s, 'unsubscribe') "
                "ON CONFLICT (email) DO NOTHING",
                (email,),
            )
            cur.execute(
                "UPDATE email_marketing_consents SET opted_in = false, updated_at = now() "
                "WHERE email = %s",
                (email,),
            )
        conn.commit()
        return True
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


def digest_enabled():
    return _ENABLED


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
    logo_url = f"{SITE_URL}/favicon.png"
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
  <div style="margin:16px 0">
    <img src="{e(logo_url)}" width="36" height="36" alt="SearchTern" style="vertical-align:middle;border:0;width:36px;height:36px;margin-right:10px" />
    <span style="font-weight:800;font-size:20px;vertical-align:middle">Search<span style="color:#2d7a4f">Tern</span></span>
  </div>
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
    INSERT INTO foryou_digest_claims (user_id, period_start, status, claim_token, attempts)
    VALUES (%s, %s, 'sending', %s, 1)
    ON CONFLICT (user_id, period_start) DO UPDATE SET
        attempts = CASE
            WHEN foryou_digest_claims.status = 'failed'
            THEN foryou_digest_claims.attempts + 1
            ELSE foryou_digest_claims.attempts
        END,
        status = 'sending',
        claim_token = EXCLUDED.claim_token,
        claimed_at = now(),
        finished_at = NULL,
        error = NULL
    WHERE foryou_digest_claims.status = 'skipped'
       OR (foryou_digest_claims.status = 'failed'
           AND foryou_digest_claims.attempts < %s
           AND foryou_digest_claims.finished_at < now()
               - (%s::interval * GREATEST(foryou_digest_claims.attempts, 1)))
       OR (foryou_digest_claims.status = 'sending'
           AND foryou_digest_claims.claimed_at < now() - %s::interval)
    RETURNING user_id
"""

# Users whose current window is sent/exhausted, active, in failure backoff, or
# whose address is globally suppressed are excluded here.
_DUE_SQL = """
    SELECT p.user_id, p.email, p.prefs, p.unsubscribe_token, p.last_sent_at
    FROM foryou_profiles p
    WHERE p.opt_in
      AND (p.last_sent_at IS NULL OR p.last_sent_at < now() - %s::interval)
      AND NOT EXISTS (
          SELECT 1 FROM email_suppressions s
          WHERE s.email = lower(p.email)
      )
      AND NOT EXISTS (
          SELECT 1 FROM foryou_digest_claims c
          WHERE c.user_id = p.user_id
            AND c.period_start = COALESCE(p.last_sent_at, 'epoch'::timestamptz)
            AND (c.status IN ('sent', 'exhausted')
                 OR (c.status = 'sending' AND c.claimed_at >= now() - %s::interval)
                 OR (c.status = 'failed' AND c.finished_at >= now()
                     - (%s::interval * GREATEST(c.attempts, 1)))
                 OR (c.status = 'skipped'
                     AND c.claimed_at >= now() - interval '1 hour'))
      )
"""
# Never-sent (newly opted-in) users go first so a backlog cannot delay their
# first email, then the users sent longest ago.
_DUE_ORDER = " ORDER BY last_sent_at ASC NULLS FIRST"

_ATTEMPTS_24H_SQL = (
    "SELECT count(*) AS n FROM foryou_digest_attempts "
    "WHERE attempted_at > now() - interval '24 hours'"
)


def _lock_connection():
    """A dedicated connection for the run lock.

    Closing it ends the session, which always releases the advisory lock even
    if the unlock call fails. A pooled connection would keep the lock instead.
    Autocommit keeps it out of an idle transaction that a server timeout could
    kill mid-run and silently release the lock.
    """
    conn = psycopg2.connect(read_db.DATABASE_URL, connect_timeout=10)
    conn.autocommit = True
    return conn


def _acquire_db_lock(conn):
    """One digest run at a time, across processes sharing the database."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext('searchtern_digest'))")
        return bool(cur.fetchone()[0])


def _release_db_lock(conn):
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext('searchtern_digest'))")
    except Exception as exc:  # noqa: BLE001 - the connection may already be gone
        logger.warning("For You digest: could not release the run lock (%s)", type(exc).__name__)


def claim_digest(conn, user_id, period_start, claim_token):
    """Atomically claim one user's digest window. True for exactly one worker.

    `period_start` is the profile's `last_sent_at`, so every worker that reads
    the same due user derives the same key; the primary key lets one through.
    """
    with conn.cursor() as cur:
        cur.execute(
            _CLAIM_SQL,
            (user_id, period_start, claim_token, _MAX_ATTEMPTS, _FAILED_RETRY, _CLAIM_LEASE),
        )
        won = cur.fetchone() is not None
    conn.commit()
    return won


def finish_claim(conn, user_id, period_start, claim_token, status, error=None):
    """Close a claim. Only the worker holding the token can close it."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE foryou_digest_claims SET status = CASE "
            "WHEN %s = 'failed' AND attempts >= %s THEN 'exhausted' ELSE %s END, "
            "finished_at = now(), error = %s "
            "WHERE user_id = %s AND period_start = %s AND claim_token = %s",
            (status, _MAX_ATTEMPTS, status, (error or "")[:500] or None,
             user_id, period_start, claim_token),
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
            cur.execute(
                "DELETE FROM foryou_digest_attempts WHERE attempted_at < now() - %s::interval",
                (_RETENTION,),
            )
            attempts_deleted = cur.rowcount
            cur.execute(
                "DELETE FROM foryou_profiles WHERE opt_in = false "
                "AND updated_at < now() - %s::interval",
                (_OPTED_OUT_RETENTION,),
            )
            profiles_deleted = cur.rowcount
        conn.commit()
        return {
            "sent": sent_deleted,
            "claims": claims_deleted,
            "attempts": attempts_deleted,
            "profiles": profiles_deleted,
        }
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
        # The due row was read before this paced run started. Opt-out,
        # unsubscribe, or a bounce can land while earlier recipients are
        # sending, so re-check right before this send.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM foryou_profiles p WHERE p.user_id = %s AND p.opt_in "
                "AND NOT EXISTS (SELECT 1 FROM email_suppressions s "
                "WHERE s.email = lower(p.email))",
                (row["user_id"],),
            )
            still_active = cur.fetchone() is not None
        if not still_active:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM foryou_digest_claims "
                    "WHERE user_id = %s AND period_start = %s AND claim_token = %s",
                    (row["user_id"], period, token),
                )
            conn.commit()
            return "no_match"
        try:
            _send(row["email"], *render_email(matches, row["unsubscribe_token"]))
        except Exception as e:
            detail = _redact(e)
            logger.error("For You digest: send to user %s failed: %s", row["user_id"], detail)
            # last_sent_at is untouched, so the user stays due and retries later.
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO foryou_digest_attempts (user_id) VALUES (%s)",
                    (row["user_id"],),
                )
            finish_claim(conn, row["user_id"], period, token, "failed", detail)
            return "failed"
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO foryou_digest_attempts (user_id) VALUES (%s)",
                (row["user_id"],),
            )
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

    A run is bounded: at most _MAX_PER_RUN users checked, one email per
    1/_RATE_PER_SEC seconds, at most _MAX_SECONDS, at most _DAILY_CAP send
    attempts in any rolling 24h, and it stops after _FAILURE_STOP failed sends
    in a row. Users not reached stay due for the next run (the scheduler ticks
    every 15 minutes).
    """
    global _last_prune
    if not _ENABLED:
        return {"skipped": "digest disabled"}
    if not smtp_configured():
        reason = smtp_problem()
        logger.info("For You digest: SMTP not configured (%s), skipping", reason)
        return {"skipped": "smtp not configured", "reason": reason}
    if not _run_lock.acquire(blocking=False):
        # Cheap guard for this process; the DB lock and claims cover the rest.
        return {"skipped": "already running"}
    lock_conn = None
    db_locked = False
    try:
        lock_conn = _lock_connection()
        db_locked = _acquire_db_lock(lock_conn)
        if not db_locked:
            return {"skipped": "already running"}
        started_at = time()
        ensure_tables()
        pruned = {"sent": 0, "claims": 0}
        if not only_user_id and started_at - _last_prune >= _PRUNE_EVERY_SECONDS:
            pruned = cleanup_retention()
            _last_prune = started_at
        conn = read_db.get_conn()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(_ATTEMPTS_24H_SQL)
                attempts_24h = int((cur.fetchone() or {}).get("n") or 0)
                room = min(_MAX_PER_RUN, max(0, _DAILY_CAP - attempts_24h))
                if room <= 0:
                    logger.info(
                        "For You digest: daily cap reached (%s/%s in 24h), skipping",
                        attempts_24h, _DAILY_CAP,
                    )
                    return {
                        "skipped": "daily cap reached",
                        "attempts_24h": attempts_24h,
                        "daily_cap": _DAILY_CAP,
                    }
                if only_user_id:
                    cur.execute(
                        _DUE_SQL + " AND p.user_id = %s" + _DUE_ORDER,
                        (_RESEND_AFTER, _CLAIM_LEASE, _FAILED_RETRY, only_user_id),
                    )
                else:
                    cur.execute(
                        _DUE_SQL + _DUE_ORDER,
                        (_RESEND_AFTER, _CLAIM_LEASE, _FAILED_RETRY),
                    )
                due = cur.fetchall()
        finally:
            conn.close()

        jobs = _CatalogCandidates()
        counts = {"sent": 0, "no_match": 0, "failed": 0, "claimed_elsewhere": 0}
        attempts = 0
        checked = 0
        consecutive_failures = 0
        need_pace = False
        aborted = None
        for row in due:
            if attempts >= room or checked >= _MAX_PER_RUN:
                break
            if time() - started_at >= _MAX_SECONDS:
                aborted = "time budget"
                break
            if need_pace and _RATE_PER_SEC > 0:
                sleep(1.0 / _RATE_PER_SEC)
            try:
                outcome = _deliver_one(row, jobs)
            except Exception as e:
                outcome = "failed"
                logger.error("For You digest: user %s errored: %s", row.get("user_id"), _redact(e))
            counts[outcome] += 1
            checked += 1
            need_pace = outcome in ("sent", "failed")
            if outcome not in ("sent", "failed"):
                continue
            attempts += 1
            if outcome == "failed":
                consecutive_failures += 1
                if consecutive_failures >= _FAILURE_STOP:
                    aborted = "too many failures"
                    break
            else:
                consecutive_failures = 0
        summary = {
            "due": len(due),
            **counts,
            "attempts": attempts,
            "deferred": len(due) - checked,
            "pruned": pruned,
        }
        if aborted:
            summary["aborted"] = aborted
        logger.info(f"For You digest: {summary}")
        return summary
    finally:
        try:
            if lock_conn is not None:
                if db_locked:
                    _release_db_lock(lock_conn)
                lock_conn.close()
        finally:
            _run_lock.release()
