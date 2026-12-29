"""Throttled, resumable broadcast email for SearchTern announcements.

Broadcast / marketing mail must go through a provider that permits bulk mail.
Do NOT point this at a transactional-only provider (Cloudflare Email Service
forbids bulk campaigns). Amazon SES SMTP is the intended backend; any SMTP
relay that allows bulk mail works.

Usage (dry run by default):

    python backend/broadcast.py --campaign 2026-12-update \\
        --subject "SearchTern update" --text-file body.txt --html-file body.html \\
        [--limit 50] [--apply]

Without --apply it only reports how many recipients are eligible. With --apply
it sends at most BROADCAST_RATE_PER_SEC emails per second and stops at
BROADCAST_DAILY_CAP sends per rolling 24 hours. Progress is stored in
broadcast_deliveries, so a re-run resumes without sending twice.

Recipients come from Supabase Auth (confirmed emails only) unless --recipients
is given (one email per line). Unsubscribed addresses are kept in
email_suppressions and skipped. Templates may contain {{UNSUBSCRIBE_URL}}; if
missing, an unsubscribe footer is appended automatically.
"""

import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import smtplib
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import requests

import read_db

logger = logging.getLogger(__name__)

SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT") or 587)
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
BROADCAST_FROM = os.environ.get("BROADCAST_FROM")
BROADCAST_POSTAL_ADDRESS = os.environ.get("BROADCAST_POSTAL_ADDRESS") or ""
REPLY_TO = os.environ.get("DIGEST_REPLY_TO") or "support@searchtern.net"
API_URL = (os.environ.get("PUBLIC_API_URL") or "https://api.searchtern.net").rstrip("/")
UNSUBSCRIBE_SECRET = os.environ.get("UNSUBSCRIBE_SECRET") or ""
BROADCAST_RATE_PER_SEC = float(os.environ.get("BROADCAST_RATE_PER_SEC") or "1")
BROADCAST_DAILY_CAP = int(os.environ.get("BROADCAST_DAILY_CAP") or "200")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")


# ── Unsubscribe tokens ───────────────────────────────────────────────────────

def _secret(secret=None):
    return secret if secret is not None else UNSUBSCRIBE_SECRET


def sign_email(email, secret=None):
    """Signed token for one address. Lowercased so case does not matter."""
    key = _secret(secret)
    if not key:
        raise RuntimeError("UNSUBSCRIBE_SECRET is not set")
    addr = email.strip().lower()
    raw = base64.urlsafe_b64encode(addr.encode()).rstrip(b"=").decode()
    sig = hmac.new(key.encode(), addr.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{sig}"


def verify_unsubscribe_token(token, secret=None):
    """Return the email address for a valid token, else None."""
    key = _secret(secret)
    if not token or "." not in token or not key:
        return None
    raw, sig = token.rsplit(".", 1)
    try:
        pad = "=" * (-len(raw) % 4)
        addr = base64.urlsafe_b64decode(raw + pad).decode().strip().lower()
    except Exception:
        return None
    expected = hmac.new(key.encode(), addr.encode(), hashlib.sha256).hexdigest()[:32]
    if not sig.isascii():
        return None
    return addr if hmac.compare_digest(sig, expected) else None


def unsubscribe_url(email):
    return f"{API_URL}/email/unsubscribe?token={sign_email(email)}"


# ── Message building ─────────────────────────────────────────────────────────

def render_broadcast(text_tpl, html_tpl, unsub_url, postal_address=None):
    """Fill the unsubscribe placeholder, or append a footer if absent."""
    address = BROADCAST_POSTAL_ADDRESS if postal_address is None else postal_address
    safe_url = html.escape(unsub_url, quote=True)
    if "{{UNSUBSCRIBE_URL}}" in text_tpl:
        text = text_tpl.replace("{{UNSUBSCRIBE_URL}}", unsub_url)
    else:
        text = f"{text_tpl.rstrip()}\n\nUnsubscribe: {unsub_url}\n"
    if "{{UNSUBSCRIBE_URL}}" in html_tpl:
        body = html_tpl.replace("{{UNSUBSCRIBE_URL}}", safe_url)
    else:
        body = f'{html_tpl}\n<p style="font-size:12px">Unsubscribe: <a href="{safe_url}">click here</a></p>'
    if address:
        if address not in text:
            text = f"{text.rstrip()}\n\n{address}\n"
        if html.escape(address) not in body:
            body = f'{body}\n<p style="font-size:12px;color:#5e6c84">{html.escape(address)}</p>'
    return text, body


def build_message(to, subject, text, body, unsub_url, from_addr=None):
    sender = from_addr or BROADCAST_FROM
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Reply-To"] = REPLY_TO
    msg["Subject"] = subject
    msg["List-Unsubscribe"] = f"<{unsub_url}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(idstring="searchtern")
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    return msg


def redact(text):
    """Strip anything credential-shaped before logging or storing an error."""
    out = str(text or "")
    if SMTP_PASSWORD and len(SMTP_PASSWORD) >= 4:
        out = out.replace(SMTP_PASSWORD, "***")
    return re.sub(r"(?i)\b(pass(?:word|wd)?)\s*[=:]\s*\S+", r"\1=***", out)


# ── Storage ──────────────────────────────────────────────────────────────────

def ensure_tables(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS email_suppressions (
                email TEXT PRIMARY KEY,
                reason TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS broadcast_deliveries (
                campaign TEXT NOT NULL,
                email TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (campaign, email)
            )
            """
        )
        # Supabase exposes public tables through PostgREST; RLS with no
        # policies keeps email addresses and SMTP errors server-only.
        cur = conn.cursor()
        cur.execute("ALTER TABLE email_suppressions ENABLE ROW LEVEL SECURITY")
        cur.execute("ALTER TABLE broadcast_deliveries ENABLE ROW LEVEL SECURITY")
        cur.close()
    conn.commit()


def record_unsubscribe(email, reason="unsubscribe"):
    addr = email.strip().lower()
    if not addr:
        return False
    conn = read_db.get_conn()
    try:
        ensure_tables(conn)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO email_suppressions (email, reason) VALUES (%s, %s) "
                "ON CONFLICT (email) DO NOTHING",
                (addr, reason),
            )
        conn.commit()
        return True
    finally:
        conn.close()


# ── Recipients ───────────────────────────────────────────────────────────────

def pending_recipients(recipients, suppressed, delivered):
    """Deduplicated, lowercased addresses that are not suppressed or sent."""
    blocked = {str(x).strip().lower() for x in suppressed}
    blocked |= {str(x).strip().lower() for x in delivered}
    seen = set()
    out = []
    for raw in recipients:
        addr = str(raw or "").strip().lower()
        if not addr or "@" not in addr or addr in seen or addr in blocked:
            continue
        seen.add(addr)
        out.append(addr)
    return out


def read_recipients_file(path):
    with open(path, encoding="utf-8") as fh:
        return [line.strip() for line in fh if line.strip() and not line.lstrip().startswith("#")]


def fetch_supabase_recipients():
    """Confirmed Supabase Auth emails (paginated admin API)."""
    if not (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY):
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required")
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    }
    out = []
    page = 1
    while True:
        resp = requests.get(
            f"{SUPABASE_URL.rstrip('/')}/auth/v1/admin/users",
            params={"page": page, "per_page": 1000},
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        users = data.get("users", []) if isinstance(data, dict) else data
        if not users:
            break
        for user in users:
            addr = str(user.get("email") or "").strip().lower()
            if addr and user.get("email_confirmed_at"):
                out.append(addr)
        if len(users) < 1000:
            break
        page += 1
    return out


def load_delivery_state(conn, campaign):
    with conn.cursor() as cur:
        cur.execute("SELECT email FROM email_suppressions")
        suppressed = {r[0] for r in cur.fetchall()}
        cur.execute(
            "SELECT email FROM broadcast_deliveries WHERE campaign = %s AND status = 'sent'",
            (campaign,),
        )
        delivered = {r[0] for r in cur.fetchall()}
        cur.execute(
            "SELECT count(*) FROM broadcast_deliveries "
            "WHERE status = 'sent' AND sent_at > now() - interval '24 hours'"
        )
        sent_24h = int(cur.fetchone()[0])
    return suppressed, delivered, sent_24h


# ── Sending ──────────────────────────────────────────────────────────────────

def smtp_problem():
    if not SMTP_HOST:
        return "SMTP_HOST is not set"
    if not BROADCAST_FROM:
        return "BROADCAST_FROM is not set"
    if SMTP_USER and not SMTP_PASSWORD:
        return "SMTP_PASSWORD is not set"
    if not BROADCAST_POSTAL_ADDRESS:
        return "BROADCAST_POSTAL_ADDRESS is not set (CAN-SPAM requires a physical address)"
    return ""


def _connect_smtp():
    problem = smtp_problem()
    if problem:
        raise RuntimeError(f"SMTP not configured: {problem}")
    if SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
        server.starttls()
    if SMTP_USER:
        server.login(SMTP_USER, SMTP_PASSWORD or "")
    return server


def _close_server(server):
    try:
        server.quit()
    except Exception:
        try:
            server.close()
        except Exception:
            pass


def _record_delivery(campaign, email, status, error=None):
    # Short connection per write: no idle Postgres connection across the
    # sleep + SMTP loop, and a dropped connection cannot strand the run.
    conn = read_db.get_conn()
    try:
        ensure_tables(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO broadcast_deliveries (campaign, email, status, error, sent_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (campaign, email) DO UPDATE SET
                    status = EXCLUDED.status,
                    error = EXCLUDED.error,
                    sent_at = now()
                """,
                (campaign, email, status, (error or "")[:500] or None),
            )
        conn.commit()
    finally:
        conn.close()


def send_broadcast(campaign, subject, text_tpl, html_tpl, *, apply=False, limit=None,
                   rate=None, daily_cap=None, recipients=None, from_addr=None):
    """Send (or count) one campaign. Returns a small summary dict."""
    if not campaign or not subject:
        raise ValueError("campaign and subject are required")
    config_problems = []
    if not UNSUBSCRIBE_SECRET:
        config_problems.append("UNSUBSCRIBE_SECRET is not set")
    smtp_issue = smtp_problem()
    if smtp_issue:
        config_problems.append(smtp_issue)
    if apply and config_problems:
        raise RuntimeError("Broadcast config incomplete: " + "; ".join(config_problems))

    # One apply run at a time, across processes sharing the database.
    lock_conn = None
    if apply:
        lock_conn = read_db.get_conn()
        try:
            with lock_conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(hashtext('searchtern_broadcast'))")
                got = cur.fetchone()[0]
            if not got:
                raise RuntimeError("another broadcast is already running")
        except Exception:
            lock_conn.close()
            raise

    try:
        recipients = list(recipients) if recipients is not None else fetch_supabase_recipients()
        conn = read_db.get_conn()
        try:
            ensure_tables(conn)
            suppressed, delivered, sent_24h = load_delivery_state(conn, campaign)
        finally:
            conn.close()

        pending = pending_recipients(recipients, suppressed, delivered)
        if limit is not None:
            pending = pending[:max(0, int(limit))]
        cap = BROADCAST_DAILY_CAP if daily_cap is None else int(daily_cap)
        room = max(0, cap - sent_24h)
        batch = pending[:room]
        summary = {
            "campaign": campaign,
            "eligible": len(pending),
            "will_send": len(batch),
            "deferred_daily_cap": len(pending) - len(batch),
            "sent": 0,
            "failed": 0,
            "dry_run": not apply,
            "config_problems": config_problems,
        }
        if not apply or not batch:
            return summary

        sender = from_addr or BROADCAST_FROM
        delay = 1.0 / max(0.01, (BROADCAST_RATE_PER_SEC if rate is None else float(rate)))
        server = None
        first = True
        try:
            for addr in batch:
                if not first and delay > 0:
                    time.sleep(delay)
                first = False
                unsub_url = unsubscribe_url(addr)
                text, body = render_broadcast(text_tpl, html_tpl, unsub_url)
                msg = build_message(addr, subject, text, body, unsub_url, from_addr=sender)
                if server is None:
                    try:
                        server = _connect_smtp()
                    except Exception as exc:
                        detail = redact(exc)
                        logger.error("Broadcast %s: SMTP connect failed: %s", campaign, detail)
                        _record_delivery(campaign, addr, "failed", detail)
                        summary["failed"] += 1
                        summary["stopped_early"] = detail[:200]
                        break
                try:
                    server.send_message(msg)
                except smtplib.SMTPResponseException as exc:
                    detail = redact(exc)
                    logger.error("Broadcast %s: send to %s failed: %s", campaign, addr, detail)
                    _record_delivery(campaign, addr, "failed", detail)
                    summary["failed"] += 1
                    # Throttling / daily-limit replies mean the rest should wait.
                    if exc.smtp_code in (421, 429, 450, 451, 452):
                        summary["stopped_early"] = detail[:200]
                        break
                    continue
                except Exception as exc:
                    detail = redact(exc)
                    logger.error("Broadcast %s: send to %s failed: %s", campaign, addr, detail)
                    _record_delivery(campaign, addr, "failed", detail)
                    summary["failed"] += 1
                    # Likely a dropped connection: reconnect for the next address.
                    _close_server(server)
                    server = None
                    continue
                _record_delivery(campaign, addr, "sent")
                summary["sent"] += 1
        finally:
            if server is not None:
                _close_server(server)
        return summary
    finally:
        if lock_conn is not None:
            lock_conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send a throttled SearchTern broadcast email")
    parser.add_argument("--campaign", required=True, help="stable campaign id (resume key)")
    parser.add_argument("--subject", required=True)
    parser.add_argument("--text-file", required=True)
    parser.add_argument("--html-file", required=True)
    parser.add_argument("--from", dest="from_addr", default=None, help="override BROADCAST_FROM")
    parser.add_argument("--recipients", default=None, help="optional file with one email per line")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--apply", action="store_true", help="actually send (default is a dry run)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(args.text_file, encoding="utf-8") as fh:
        text_tpl = fh.read()
    with open(args.html_file, encoding="utf-8") as fh:
        html_tpl = fh.read()
    recipients = read_recipients_file(args.recipients) if args.recipients else None
    summary = send_broadcast(
        args.campaign,
        args.subject,
        text_tpl,
        html_tpl,
        apply=args.apply,
        limit=args.limit,
        recipients=recipients,
        from_addr=args.from_addr,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
