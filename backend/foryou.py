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
from email.utils import formatdate, make_msgid, parseaddr
from threading import Lock
from time import sleep, time

import psycopg2.extras
import requests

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

# A user is due again once this long has passed. Weekly for now: one email
# every 7 days. DIGEST_INTERVAL can still override it.
_RESEND_AFTER = os.environ.get("DIGEST_INTERVAL") or "7 days"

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
DAILY_MAX = 14
DAILY_DEFAULT = 5
# Never put three roles from the same company in one email when other
# companies are available. A second role is allowed only to fill leftover slots.
_MAX_PER_COMPANY = 2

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
        # Weekly only for now; keep the key so stored prefs stay compatible.
        "cadence": "weekly",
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


_CORP_SUFFIXES = ("incorporated", "corporation", "corp", "inc", "llc", "ltd", "limited")


def _company_key(company):
    key = re.sub(r"[^a-z0-9]", "", str(company or "").lower())
    for suffix in _CORP_SUFFIXES:
        if key.endswith(suffix) and len(key) - len(suffix) >= 3:
            return key[: -len(suffix)]
    return key


def best_matches(jobs, prefs, exclude=frozenset(), limit=DAILY_DEFAULT, with_total=False):
    """Up to `limit` unsent matches, best first — the drawer's order.

    Ranked by score then by how recently the listing was posted, deduped by
    fingerprint, and diverse by company: one role per company first, then a
    second role only if slots remain, and never a third (`_MAX_PER_COMPANY`).
    Pass with_total=True to also get the count of all available matches.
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
    pairs = [(job, reasons) for _, job, reasons in ranked]
    order = {fingerprint(job): i for i, (job, _) in enumerate(pairs)}
    picked = []
    picked_fps = set()
    company_counts = {}
    # First pass: one role per company, in rank order.
    for job, reasons in pairs:
        if len(picked) >= limit:
            break
        key = _company_key(job.get("company")) or fingerprint(job)
        if company_counts.get(key, 0):
            continue
        picked.append((job, reasons))
        picked_fps.add(fingerprint(job))
        company_counts[key] = 1
    # Second pass: fill remaining slots with other roles, capping each company.
    for job, reasons in pairs:
        if len(picked) >= limit:
            break
        fp = fingerprint(job)
        if fp in picked_fps:
            continue
        key = _company_key(job.get("company")) or fp
        if company_counts.get(key, 0) >= _MAX_PER_COMPANY:
            continue
        picked.append((job, reasons))
        picked_fps.add(fp)
        company_counts[key] = company_counts.get(key, 0) + 1
    picked.sort(key=lambda pair: order[fingerprint(pair[0])])
    if with_total:
        return picked, len(pairs)
    return picked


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


_PREFS_ROLE_SHORT = {
    "swe": "SWE", "ai": "AI/ML", "data": "Data", "security": "Security",
    "devops": "DevOps", "hardware": "Hardware", "product": "Product",
    "quant": "Quant", "research": "Research", "business": "Business",
}
_PREFS_TYPE_SHORT = {
    "summer": "Summer", "fall": "Fall", "spring": "Spring",
    "winter": "Winter", "coop": "Co-op", "newgrad": "New Grad",
}
_ROLE_SHORT = {
    "Software Engineering": "SWE",
    "Data/ML/AI": "AI / ML",
    "Business/Analytics": "Data / Analytics",
    "Cybersecurity": "Security",
    "DevOps/SRE": "DevOps",
    "Hardware/Embedded": "Hardware",
    "Product/Design": "Product",
    "Finance/Quant": "Quant",
    "Accounting": "Accounting",
    "Research/Science": "Research",
    "Operations/Supply": "Operations",
    "Sales/Business Dev": "Business",
    "Marketing/Comms": "Marketing",
}
_REASON_ROLE_SHORT = {
    "Software Development": "SWE",
    "AI / Machine Learning": "AI / ML",
    "Data Analysis / Science": "Data / Analytics",
    "Cybersecurity": "Security",
    "DevOps / Cloud / SRE": "DevOps",
    "Hardware / Embedded": "Hardware",
    "Product / Design": "Product",
    "Quant / Finance": "Quant",
    "Research / Science": "Research",
    "Business / Operations": "Business",
}
_SHORT_TYPE = {
    "newgrad": "New grad", "summer": "Summer", "fall": "Fall",
    "spring": "Spring", "winter": "Winter", "coop": "Co-op",
}
_LOGO_PALETTE = (
    ("#dcfce7", "#166534"), ("#dbeafe", "#1e40af"), ("#ede9fe", "#5b21b6"),
    ("#fef3c7", "#92400e"), ("#fce7f3", "#9d174d"), ("#e2e8f0", "#334155"),
)


def _summer_year(now=None):
    now = now or datetime.now(timezone.utc)
    return now.year if now.month <= 8 else now.year + 1


def _role_short(job):
    label = _ROLE_SHORT.get(job.get("category") or "")
    if label:
        return label
    role = job.get("role") or ""
    for key, rx in ROLE_RE.items():
        if rx.search(role):
            return _REASON_ROLE_SHORT.get(ROLE_LABELS[key], "")
    return ""


def _type_label(job):
    t = job.get("type") or ""
    role = job.get("role") or ""
    season = str(job.get("season") or "").strip()
    if t == "newgrad":
        year = re.search(r"(20\d{2})", role) or re.search(r"(20\d{2})", season)
        return f"New grad {year.group(1)}" if year else "New grad"
    base = _SHORT_TYPE.get(t)
    if not base and t in ("internship", "intern", "co-op", "coop", ""):
        base = "Internship"
    if not base:
        return ""
    explicit = next((k for k, rx in SEASON_RE.items() if rx.search(role)), None)
    if explicit == "coop":
        return "Co-op"
    if explicit:
        label = _SHORT_TYPE.get(explicit, explicit.title())
        year = re.search(r"(20\d{2})", role) or re.search(r"(20\d{2})", season)
        return f"{label} {year.group(1)}" if year else label
    if re.fullmatch(r"\d{4}", season):
        return f"{base} {season}"
    if season and len(season) <= 20 and re.search(
        r"(?i)summer|fall|spring|winter|co-?op|new grad", season
    ):
        return season
    return base


def _summary_type(job):
    if job.get("type") == "newgrad":
        return "New Grad"
    return _type_label(job) or "Internship"


_US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}
_STATE_CODES = set(_US_STATES.values())
_COUNTRY_TOKENS = {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"}
_KEEP_UPPER = {
    "IBM", "AWS", "AMD", "SAP", "HP", "HPE", "GE", "EY", "UBS", "PNC", "GM",
    "NASA", "NIST", "MIT", "UCLA", "NYU", "CMU", "JPM", "KPMG", "PWC", "TSMC",
    "ASML", "ARM", "BP", "3M", "DHL", "UPS", "CVS", "AIG", "BNY", "ADP",
}


def _normalize_company(name):
    """Title-case ALL-CAPS/all-lowercase scraped names while keeping brands/acronyms."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    if not raw:
        return ""
    # Strip noisy legal suffix only if duplicated? Keep real company name intact.
    if raw.upper() in _KEEP_UPPER:
        return raw.upper()
    if raw.isupper() or raw.islower():
        words = []
        for word in raw.split(" "):
            if word.upper() in _KEEP_UPPER:
                words.append(word.upper())
            elif len(word) <= 2 and word.isalpha():
                words.append(word.upper() if word.upper() in _KEEP_UPPER else word.title())
            else:
                words.append(word.title())
        return " ".join(words)
    return raw


def _state_abbr(token):
    t = token.strip()
    if t.upper() in _STATE_CODES:
        return t.upper()
    return _US_STATES.get(t.lower())


def _clean_location(location):
    """Normalize messy scraped locations: 'US, CA, Santa Clara' -> 'Santa Clara, CA'."""
    loc = re.sub(r"\s+", " ", str(location or "")).strip()
    if not loc:
        return ""
    if re.fullmatch(r"(?i)remote(?:\s*[-,/(]\s*(?:us|usa|united states)\s*\)?)?", loc):
        return "Remote"
    # Handle semicolon-separated multi-location strings first.
    if ";" in loc:
        chunks = [c.strip() for c in loc.split(";") if c.strip()]
        if len(chunks) > 1:
            first = _clean_location(chunks[0])
            return f"{first} (+{len(chunks) - 1})"
    if re.fullmatch(r"(?i)washington\s*,?\s*d\.?c\.?", loc):
        return "Washington, DC"
    # Handle reversed "State City" like "California San Francisco".
    m_state_city = re.match(
        r"^(?P<state>" + "|".join(sorted(_US_STATES, key=len, reverse=True)) + r")\s+(?P<city>.+)$",
        loc,
        re.IGNORECASE,
    )
    if m_state_city and "," not in loc:
        state_name = m_state_city.group("state").lower()
        city = m_state_city.group("city").strip()
        # "New York City" is a city, not the state of New York.
        if not (state_name == "new york" and city.lower() == "city"):
            return f"{city}, {_US_STATES[state_name]}"

    parts = [p.strip() for p in loc.split(",") if p.strip()]
    parts = [p for p in parts if p.lower() not in _COUNTRY_TOKENS]
    if not parts:
        return "United States"
    # Deduplicate while preserving order. A repeated two-part string such as
    # "New York, New York" is city + state, so keep both parts.
    if len(parts) > 2:
        parts = list(dict.fromkeys(parts))
    if len(parts) == 1:
        out = parts[0]
        return out if len(out) <= 44 else out[:41].rstrip() + "…"
    # Pattern: "CA, Santa Clara" (after US was stripped from "US, CA, Santa Clara").
    # Check the state column first so a city named after a state ("New York",
    # "Washington") keeps its name; only the state part gets abbreviated.
    if len(parts) == 2:
        st0 = _state_abbr(parts[0])
        st1 = _state_abbr(parts[1])
        if st1:
            out = f"{parts[0]}, {st1}"
        elif st0:
            out = f"{parts[1]}, {st0}"
        else:
            out = f"{parts[0]}, {parts[1]}"
        return out if len(out) <= 44 else out[:41].rstrip() + "…"
    # Pattern: "City, ST, City, ST, City, ST" -> "City, ST (+2)".
    if len(parts) >= 4:
        pairs = []
        i = 0
        while i < len(parts):
            if i + 1 < len(parts):
                st = _state_abbr(parts[i + 1])
                if st:
                    pairs.append(f"{parts[i]}, {st}")
                    i += 2
                    continue
            pairs.append(parts[i])
            i += 1
        if len(pairs) >= 3:
            out = f"{pairs[0]} (+{len(pairs) - 1})"
        else:
            out = " · ".join(pairs)
        return out if len(out) <= 44 else out[:41].rstrip() + "…"
    # Three parts: keep the leading city/area and abbreviate a trailing state.
    st_last = _state_abbr(parts[-1])
    if st_last:
        out = f"{', '.join(parts[:-1])}, {st_last}"
    else:
        normalized = [(_state_abbr(p) or p) for p in parts]
        out = ", ".join(dict.fromkeys(normalized))
    return out if len(out) <= 44 else out[:41].rstrip() + "…"


_REQ_PREFIX_RE = re.compile(
    r"^(?:\[[^\]]{2,20}\]\s*|\d{4,}(?:[-_]\d+)+\s*[:\-–]\s*|req[-_\s]*\d+\s*[:\-–]\s*)",
    re.IGNORECASE,
)

_COMPANY_DOMAINS = {
    "nvidia": "nvidia.com", "lyft": "lyft.com", "meta": "meta.com", "stripe": "stripe.com",
    "ibm": "ibm.com", "google": "google.com", "microsoft": "microsoft.com", "amazon": "amazon.com",
    "apple": "apple.com", "salesforce": "salesforce.com", "openai": "openai.com",
    "anthropic": "anthropic.com", "databricks": "databricks.com", "uber": "uber.com",
    "airbnb": "airbnb.com", "figma": "figma.com", "notion": "notion.so", "plaid": "plaid.com",
    "roblox": "roblox.com", "spotify": "spotify.com", "netflix": "netflix.com",
    "cloudflare": "cloudflare.com", "adobe": "adobe.com", "oracle": "oracle.com",
    "cisco": "cisco.com", "intel": "intel.com", "amd": "amd.com", "qualcomm": "qualcomm.com",
    "tesla": "tesla.com", "capital one": "capitalone.com", "jpmorgan": "jpmorgan.com",
    "goldman sachs": "goldmansachs.com", "bloomberg": "bloomberg.com", "citadel": "citadel.com",
    "jane street": "janestreet.com", "palantir": "palantir.com", "snowflake": "snowflake.com",
    "mongodb": "mongodb.com", "datadog": "datadoghq.com", "atlassian": "atlassian.com",
    "shopify": "shopify.com", "coinbase": "coinbase.com", "robinhood": "robinhood.com",
    "doordash": "doordash.com", "instacart": "instacart.com", "ramp": "ramp.com",
    "rippling": "rippling.com", "scale ai": "scale.com", "vercel": "vercel.com",
    "linear": "linear.app", "siemens": "siemens.com", "teradyne": "teradyne.com",
    "aecom": "aecom.com", "engie": "engie.com", "palantir technologies": "palantir.com",
}

_ATS_HOSTS = (
    ("greenhouse.io", "Greenhouse"),
    ("lever.co", "Lever"),
    ("ashbyhq.com", "Ashby"),
    ("myworkdayjobs.com", "Workday"),
    ("smartrecruiters.com", "SmartRecruiters"),
    ("eightfold.ai", "Eightfold"),
    ("rippling.com", "Rippling"),
    ("oraclecloud.com", "Oracle"),
    ("icims.com", "iCIMS"),
    ("jobvite.com", "Jobvite"),
    ("bamboohr.com", "BambooHR"),
    ("workable.com", "Workable"),
    ("breezy.hr", "Breezy"),
)


def _clean_role(role):
    """Strip noisy ATS req-ID prefixes like '815003-105:Summer Intern'."""
    text = re.sub(r"\s+", " ", str(role or "")).strip()
    cleaned = _REQ_PREFIX_RE.sub("", text).strip()
    return cleaned or text


def _company_logo_url(company):
    raw = str(company or "").strip().lower()
    domain = _COMPANY_DOMAINS.get(raw)
    if not domain:
        slug = re.sub(r"[^a-z0-9]", "", raw)
        domain = f"{slug}.com" if slug else ""
    if not domain:
        return ""
    return f"https://www.google.com/s2/favicons?domain={domain}&sz=128"


def _ats_label(job):
    src = str(job.get("source") or "").strip()
    if src and len(src) <= 20:
        return src
    link = str(job.get("link") or "").lower()
    host = urlsplit(link).hostname or ""
    for needle, label in _ATS_HOSTS:
        if needle in host:
            return label
    return "Direct"


def _freshness_label(job):
    days = _days(job)
    if days <= 0:
        return "Posted today"
    if days == 1:
        return "Posted 1d ago"
    if days <= 30:
        return f"Posted {int(days)}d ago"
    return ""


def _is_new_today(job):
    return _days(job) <= 0


def _intro_line(matches, cadence="weekly"):
    """Personalized 1-line headline naming match count and how many were posted today."""
    del cadence
    count = len(matches)
    today = sum(1 for job, _ in matches if _is_new_today(job))
    if count == 1:
        return "1 new job match for you. Posted today." if today else "1 new job match for you."
    if today == 1:
        return f"{count} new job matches for you. 1 was posted today."
    if today > 1:
        return f"{count} new job matches for you. {today} were posted today."
    return f"{count} new job matches for you."


_REASON_PHRASE = {
    "New grad": "new-graduate",
    "Summer internship": "summer internship",
    "Fall internship": "fall internship",
    "Spring internship": "spring internship",
    "Winter internship": "winter internship",
    "Co-op": "co-op",
    "Sponsors H-1B": "H-1B sponsorship",
    "Remote": "remote",
}
_NON_PREF_REASONS = {"New today", "This week"}


def _relevance_line(reasons):
    """Natural one-line explanation of why this role matched the user's preferences."""
    items = []
    for raw in reasons or ():
        r = str(raw or "").strip()
        if not r or r in _NON_PREF_REASONS:
            continue
        phrase = _REASON_PHRASE.get(r, r)
        if phrase not in items:
            items.append(phrase)
    if not items:
        return ""
    if len(items) == 1:
        return f"Matches your {items[0]} preference."
    if len(items) == 2:
        return f"Matches your {items[0]} and {items[1]} preferences."
    return f"Matches your {', '.join(items[:-1])}, and {items[-1]} preferences."


def _signal_tags(job):
    """High-signal tags: freshness, level/season, track, remote, sponsorship, pay."""
    tags = []
    if _is_new_today(job):
        tags.append("New today")
    season = _type_label(job)
    if season and season not in ("Internship",):
        tags.append(season)
    role_short = _role_short(job)
    if role_short:
        tags.append(role_short)
    loc = str(job.get("location") or "").lower()
    if "remote" in loc and _clean_location(job.get("location")) != "Remote":
        tags.append("Remote")
    if job.get("visa_sponsor") is True:
        tags.append("H-1B")
    comp = str(job.get("compensation") or job.get("salary") or "").strip()
    if comp:
        tags.append(comp)
    return " · ".join(tags)


def _date_label():
    now = datetime.now(timezone.utc)
    return f"{now.strftime('%b')} {now.day}"


def render_email(matches, unsubscribe_token, cadence="weekly", prefs=None, total_matches=None):
    """Minimal editorial digest: 540px warm off-white, green borders, Lexend, hairline rows."""
    del prefs, total_matches  # intentionally unused: never leak giant unfiltered counts
    e = html.escape
    font = "'Lexend',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif"
    count = len(matches)
    unsub_url = f"{API_URL}/foryou/unsubscribe?token={unsubscribe_token}"
    prefs_url = _with_utm(f"{SITE_URL}/for-you")
    site_url = _with_utm(f"{SITE_URL}/")
    logo_url = f"{SITE_URL}/favicon.png"
    lead_job = matches[0][0]
    lead_company = _normalize_company(lead_job.get("company")) or "SearchTern"
    lead_role = _clean_role(lead_job.get("role")) or "New role"
    if count == 1:
        subject = f"{lead_role} at {lead_company} — new match on SearchTern"
    else:
        subject = f"{lead_role} at {lead_company} + {count - 1} more"
    intro = _intro_line(matches, cadence)
    header_meta = f"{_date_label()} · weekly"
    freq_html = '<span class="st-title" style="color:#111827;font-weight:600;">Weekly</span>'
    freq_text = "Weekly"
    preheader = intro
    cta_text = "Explore all your matches"
    text_parts = [intro, ""]
    rows = []
    for job, reasons in matches:
        company = _normalize_company(job.get("company"))
        role = _clean_role(job.get("role"))
        location = _clean_location(job.get("location"))
        job_url = _job_url(job) or ""
        tags = _signal_tags(job)
        relevance = _relevance_line(reasons)
        company_loc = " · ".join(part for part in (company, location) if part)
        tags_html = (
            f'<div class="st-tag" style="margin-top:4px;font-family:{font};'
            f'font-size:12px;line-height:1.4;color:#2F6B4F;font-weight:500;">{e(tags)}</div>'
            if tags else ""
        )
        relevance_html = (
            f'<div class="st-muted" style="margin-top:3px;font-family:{font};'
            f'font-size:12px;line-height:1.4;color:#5B6472;font-weight:400;">{e(relevance)}</div>'
            if relevance else ""
        )
        logo_src = _company_logo_url(company)
        job_logo_html = (
            f'<td width="34" valign="middle" style="width:34px;padding-right:12px;">'
            f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td class="st-logo-box" width="34" height="34" align="center" valign="middle" style="width:34px;height:34px;background:#ffffff;border:1px solid #cbe6d6;border-radius:8px;">'
            f'<img src="{e(logo_src)}" width="20" height="20" alt="" style="display:block;width:20px;height:20px;border:0;">'
            f'</td></tr></table></td>'
            if logo_src else ""
        )
        rows.append(f"""\
        <tr>
          <td class="st-row" style="padding:14px 0;border-top:1px solid #cbe6d6;">
            <a href="{e(job_url)}" style="display:block;text-decoration:none;color:inherit;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  {job_logo_html}
                  <td valign="middle" style="padding-right:16px;">
                    <div class="st-title" style="font-family:{font};font-size:15px;font-weight:600;line-height:1.35;color:#111827;">{e(role)}</div>
                    <div class="st-muted" style="margin-top:2px;font-family:{font};font-size:13px;line-height:1.4;color:#5B6472;">{e(company_loc)}</div>
                    {tags_html}
                    {relevance_html}
                  </td>
                  <td valign="middle" align="right" width="60" style="width:60px;white-space:nowrap;font-family:{font};font-size:13px;font-weight:600;">
                    <span class="st-apply" style="color:#2F6B4F;">View &rarr;</span>
                  </td>
                </tr>
              </table>
            </a>
          </td>
        </tr>""")
        line_meta = " — ".join(part for part in (company_loc, tags) if part)
        text_parts += [role, line_meta]
        if relevance:
            text_parts.append(relevance)
        text_parts += [
            f"View: {job_url}" if job_url else "View on SearchTern",
            "",
        ]
    text_parts += [
        f"{cta_text} →: {prefs_url}",
        "",
        "You're receiving this because you enabled For You job-match emails.",
        f"Edit preferences: {prefs_url}",
        freq_text,
        f"Unsubscribe: {unsub_url}",
        "SearchTern · searchtern.net",
    ]
    text = "\n".join(text_parts)
    body = f"""\
<!doctype html>
<html xmlns="http://www.w3.org/1999/xhtml" lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>{e(subject)}</title>
<!--[if !mso]><!--><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Lexend:wght@400;500;600;700;800&display=swap"><!--<![endif]-->
<style>
  @media (prefers-color-scheme: dark) {{
    body, .st-canvas {{ background:#0f1419 !important; }}
    .st-box {{ background:#111916 !important; border-color:#3aa76d !important; }}
    .st-title {{ color:#f1f5f9 !important; }}
    .st-muted {{ color:#94a3b8 !important; }}
    .st-row, .st-footer {{ border-top-color:#264d3b !important; }}
    .st-logo-box {{ border-color:#264d3b !important; }}
    .st-tag, .st-apply, .st-link, .st-brand-accent {{ color:#4ade80 !important; }}
    .st-cta {{ background:#2F6B4F !important; color:#f8fafc !important; }}
    .st-domain, .st-domain a {{ color:#64748b !important; }}
  }}
</style>
</head>
<body class="st-canvas" style="margin:0;padding:0;background:#FAFAF8;color:#111827;color-scheme:light dark;font-family:{font};">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">{e(preheader)}</div>
  <table role="presentation" class="st-canvas" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#FAFAF8;">
    <tr>
      <td align="center" style="padding:28px 16px;">
        <table role="presentation" class="st-box" width="540" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:540px;background:#FAFAF8;border:2px solid #3a9e6e;border-radius:12px;text-align:left;">
          <tr>
            <td style="padding:26px 26px 18px 26px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td valign="middle" style="font-family:{font};">
                    <img src="{e(logo_url)}" width="28" height="28" alt="SearchTern" style="vertical-align:middle;border:0;width:28px;height:28px;margin-right:9px;">
                    <span class="st-title" style="font-size:24px;font-weight:700;line-height:1.2;color:#111827;vertical-align:middle;letter-spacing:-0.02em;">Search<span class="st-brand-accent" style="color:#2d7a4f;">Tern</span></span>
                  </td>
                  <td class="st-muted" align="right" valign="middle" style="font-family:{font};font-size:12px;color:#6B7280;white-space:nowrap;">{e(header_meta)}</td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:0 26px 20px 26px;">
              <p class="st-title" style="margin:0;font-family:{font};font-size:16px;line-height:1.5;font-weight:500;color:#1C2434;">{e(intro)}</p>
            </td>
          </tr>
          <tr>
            <td style="padding:0 26px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
{chr(10).join(rows)}
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:0 26px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="padding:22px 0 24px 0;border-top:1px solid #cbe6d6;" class="st-row">
                    <a class="st-cta" href="{e(prefs_url)}" style="display:inline-block;padding:10px 18px;border-radius:6px;background:#2F6B4F;color:#FAFAF8;font-family:{font};font-size:14px;font-weight:600;text-decoration:none;">{e(cta_text)} &rarr;</a>
                  </td>
                </tr>
                <tr>
                  <td class="st-footer" style="padding:16px 0 24px 0;border-top:1px solid #cbe6d6;">
                    <p class="st-muted" style="margin:0 0 6px 0;font-family:{font};font-size:12px;line-height:1.5;color:#6B7280;">You're receiving this because you enabled For You job-match emails.</p>
                    <p class="st-muted" style="margin:0 0 6px 0;font-family:{font};font-size:12px;line-height:1.5;color:#6B7280;">
                      <a class="st-link" href="{e(prefs_url)}" style="color:#6B7280;text-decoration:underline;">Edit preferences</a> &middot;
                      {freq_html} &middot;
                      <a class="st-link" href="{e(unsub_url)}" style="color:#6B7280;text-decoration:underline;">Unsubscribe</a>
                    </p>
                    <p class="st-domain" style="margin:0;font-family:{font};font-size:12px;line-height:1.5;color:#9CA3AF;">
                      <a href="{e(site_url)}" style="color:#9CA3AF;text-decoration:none;">SearchTern</a> &middot; <a href="{e(site_url)}" style="color:#9CA3AF;text-decoration:none;">searchtern.net</a>
                    </p>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
    return subject, text, body, unsub_url


def _resend_api_key():
    """Resend's SMTP password is the API key (starts with re_). Use the HTTPS
    API for Resend so the digest does not depend on outbound SMTP ports, which
    hosts such as Railway block."""
    if (SMTP_HOST or "").strip().lower() != "smtp.resend.com":
        return ""
    key = (SMTP_PASSWORD or "").strip()
    return key if key.startswith("re_") else ""


def _send_via_resend(to, subject, text, body, unsub_url):
    resp = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {_resend_api_key()}",
            "Content-Type": "application/json",
        },
        json={
            "from": DIGEST_FROM,
            "to": [to],
            "reply_to": REPLY_TO,
            "subject": subject,
            "text": text,
            "html": body,
            "headers": {
                "List-Unsubscribe": f"<{unsub_url}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        },
        timeout=30,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Resend API {resp.status_code}: {_redact(resp.text[:200])}")
    return resp


def _send(to, subject, text, body, unsub_url):
    problem = smtp_problem()
    if problem:
        # Never fall back to an unauthenticated relay. Raising keeps the user due
        # so the next run retries once the configuration is fixed.
        raise RuntimeError(f"SMTP not configured: {problem}")
    if _resend_api_key():
        _send_via_resend(to, subject, text, body, unsub_url)
        return
    msg = EmailMessage()
    msg["From"] = DIGEST_FROM
    msg["To"] = to
    msg["Reply-To"] = REPLY_TO
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    sender_domain = parseaddr(DIGEST_FROM)[1].partition("@")[2] or "searchtern.net"
    msg["Message-ID"] = make_msgid(domain=sender_domain)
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
      AND (p.last_sent_at IS NULL OR
          p.last_sent_at < now() - %s::interval)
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
        matches, total_matches = best_matches(
            jobs, prefs, already, prefs["dailyCount"], with_total=True
        )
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
            _send(
                row["email"],
                *render_email(
                    matches,
                    row["unsubscribe_token"],
                    "weekly",
                    prefs=prefs,
                    total_matches=total_matches,
                ),
            )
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

    Each user is due once the weekly interval (7 days) has passed since their
    last successful send.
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
