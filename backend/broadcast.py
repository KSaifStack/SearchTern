"""Throttled, resumable broadcast email for SearchTern announcements.

Broadcast / marketing mail is completely separate from transactional mail (the
For You digest in foryou.py). This module reads only BROADCAST_* and BREVO_*
env vars, never the digest's SMTP_* variables.

Providers (BROADCAST_PROVIDER):
  brevo (default) - Brevo transactional HTTP API, authenticated by BREVO_API_KEY.
  smtp            - any bulk-permitted SMTP relay, e.g. Brevo SMTP relay or
                    Amazon SES SMTP, configured with BROADCAST_SMTP_*.

To add a provider later, subclass BroadcastProvider, implement problem() and
send(), and register it in PROVIDERS. The queue, caps, retries, unsubscribe
tokens, headers and webhook handling stay unchanged.

Recipients must be confirmed Supabase Auth emails (or --recipients) AND must
have explicit marketing consent (email_marketing_consents.opted_in = true).
Suppressed addresses (unsubscribe, hard bounce, complaint, blocked) are kept in
email_suppressions and never sent to.

Usage (dry run by default):

    python backend/broadcast.py --campaign 2026-12-update \\
        --subject "SearchTern update" --text-file body.txt --html-file body.html \\
        [--limit 50] [--provider brevo] [--apply]

Without --apply it only reports how many recipients are eligible. With --apply
it sends at most BROADCAST_RATE_PER_SEC emails per second and stops at
BROADCAST_DAILY_CAP sends per rolling 24 hours. Progress is stored in
broadcast_deliveries, so a re-run resumes without sending twice. Templates may
contain {{UNSUBSCRIBE_URL}}; if missing, an unsubscribe footer is appended.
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
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

import psycopg2
import requests

import email_schema
import read_db

logger = logging.getLogger(__name__)

# Broadcast-only configuration. Do not reuse the digest's SMTP_* / DIGEST_*.
BROADCAST_PROVIDER = (os.environ.get("BROADCAST_PROVIDER") or "brevo").strip().lower()
BREVO_API_KEY = os.environ.get("BREVO_API_KEY") or ""
BREVO_API_URL = (os.environ.get("BREVO_API_URL") or "https://api.brevo.com/v3/smtp/email").strip()
BROADCAST_SMTP_HOST = os.environ.get("BROADCAST_SMTP_HOST")
BROADCAST_SMTP_PORT = int(os.environ.get("BROADCAST_SMTP_PORT") or 587)
BROADCAST_SMTP_USER = os.environ.get("BROADCAST_SMTP_USER")
BROADCAST_SMTP_PASSWORD = os.environ.get("BROADCAST_SMTP_PASSWORD")
BROADCAST_FROM = os.environ.get("BROADCAST_FROM")
BROADCAST_REPLY_TO = os.environ.get("BROADCAST_REPLY_TO") or "support@searchtern.net"
BROADCAST_POSTAL_ADDRESS = os.environ.get("BROADCAST_POSTAL_ADDRESS") or ""
BROADCAST_WEBHOOK_SECRET = os.environ.get("BROADCAST_WEBHOOK_SECRET") or ""
API_URL = (os.environ.get("PUBLIC_API_URL") or "https://api.searchtern.net").rstrip("/")
UNSUBSCRIBE_SECRET = os.environ.get("UNSUBSCRIBE_SECRET") or ""
BROADCAST_RATE_PER_SEC = float(os.environ.get("BROADCAST_RATE_PER_SEC") or "1")
BROADCAST_DAILY_CAP = int(os.environ.get("BROADCAST_DAILY_CAP") or "200")
BROADCAST_RETRY_MAX = int(os.environ.get("BROADCAST_RETRY_MAX") or "2")
BROADCAST_RETRY_BACKOFF_SEC = float(os.environ.get("BROADCAST_RETRY_BACKOFF_SEC") or "2")
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
_EVENT_RETENTION = os.environ.get("BROADCAST_RETENTION") or "90 days"
_CONSENT_RETENTION = os.environ.get("BROADCAST_CONSENT_RETENTION") or "30 days"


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


def verify_webhook_token(token):
    """Constant-time check of a provider webhook secret."""
    if not BROADCAST_WEBHOOK_SECRET or not token:
        return False
    try:
        return hmac.compare_digest(str(token).encode(), BROADCAST_WEBHOOK_SECRET.encode())
    except Exception:
        return False


def verify_webhook_request(headers):
    """Verify webhook credentials from headers only; query secrets are gone."""
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    auth = str(auth).strip()
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not token:
        token = headers.get("x-webhook-secret") or headers.get("X-Webhook-Secret") or ""
    return verify_webhook_token(str(token).strip())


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


def _broadcast_headers(unsub_url):
    return {
        "List-Unsubscribe": f"<{unsub_url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def build_message(to, subject, text, body, unsub_url, from_addr=None):
    sender = from_addr or BROADCAST_FROM
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Reply-To"] = BROADCAST_REPLY_TO
    msg["Subject"] = subject
    for name, value in _broadcast_headers(unsub_url).items():
        msg[name] = value
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(idstring="searchtern")
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    return msg


def redact(text):
    """Strip anything credential-shaped before logging or storing an error."""
    out = str(text or "")
    for secret in (
        BROADCAST_SMTP_PASSWORD,
        BREVO_API_KEY,
        BROADCAST_WEBHOOK_SECRET,
        UNSUBSCRIBE_SECRET,
    ):
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    out = re.sub(r"(?i)\b(pass(?:word|wd)?)\s*[=:]\s*\S+", r"\1=***", out)
    return re.sub(r"(?i)\b(api[-_]?key|x-smtp-key)\s*[=:]\s*\S+", r"\1=***", out)


def _normalize_message_id(value):
    text = str(value or "").strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    return text


# ── Providers ────────────────────────────────────────────────────────────────

class BroadcastError(Exception):
    """Provider failure. retryable = try again; fatal = stop the whole run."""

    def __init__(self, message, *, retryable=False, fatal=False):
        super().__init__(message)
        self.retryable = retryable
        self.fatal = fatal


class BroadcastProvider:
    name = ""

    def problem(self):
        """Return why this provider cannot send now, or '' when ready."""
        return ""

    def send(self, *, to, subject, text, body, unsub_url, from_addr=None):
        """Send one message. Return the provider message id (or '')."""
        raise NotImplementedError

    def close(self):
        pass


class BrevoProvider(BroadcastProvider):
    """Brevo transactional email API. Same code path as their SMTP relay,
    but the API response gives us the message id to match delivery webhooks."""

    name = "brevo"

    def problem(self):
        if not BREVO_API_KEY:
            return "BREVO_API_KEY is not set"
        if not BROADCAST_FROM:
            return "BROADCAST_FROM is not set"
        if not BROADCAST_POSTAL_ADDRESS:
            return "BROADCAST_POSTAL_ADDRESS is not set (CAN-SPAM requires a physical address)"
        return ""

    def send(self, *, to, subject, text, body, unsub_url, from_addr=None):
        sender_name, sender_email = parseaddr(from_addr or BROADCAST_FROM)
        if not sender_email or "@" not in sender_email:
            raise BroadcastError("BROADCAST_FROM is not a valid address", fatal=True)
        _, reply_email = parseaddr(BROADCAST_REPLY_TO)
        sender = {"email": sender_email}
        if sender_name:
            sender["name"] = sender_name
        payload = {
            "sender": sender,
            "to": [{"email": to}],
            "replyTo": {"email": reply_email or BROADCAST_REPLY_TO},
            "subject": subject,
            "htmlContent": body,
            "textContent": text,
            "headers": _broadcast_headers(unsub_url),
        }
        try:
            resp = requests.post(
                BREVO_API_URL,
                headers={
                    "api-key": BREVO_API_KEY,
                    "accept": "application/json",
                    "content-type": "application/json",
                },
                json=payload,
                timeout=30,
            )
        except requests.RequestException as exc:
            raise BroadcastError(redact(exc), retryable=True)
        if resp.status_code >= 400:
            detail = redact(f"Brevo HTTP {resp.status_code}: {resp.text[:300]}")
            raise BroadcastError(
                detail,
                retryable=resp.status_code in (408, 425, 429) or resp.status_code >= 500,
                fatal=resp.status_code in (401, 403),
            )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        message_id = data.get("messageId") if isinstance(data, dict) else ""
        return str(message_id or "")


class SMTPProvider(BroadcastProvider):
    """SMTP relay provider (Brevo SMTP relay, Amazon SES SMTP, any bulk relay)."""

    name = "smtp"

    def __init__(self):
        self.server = None

    def problem(self):
        if not BROADCAST_SMTP_HOST:
            return "BROADCAST_SMTP_HOST is not set"
        if not BROADCAST_FROM:
            return "BROADCAST_FROM is not set"
        if BROADCAST_SMTP_USER and not BROADCAST_SMTP_PASSWORD:
            return "BROADCAST_SMTP_PASSWORD is not set"
        if not BROADCAST_POSTAL_ADDRESS:
            return "BROADCAST_POSTAL_ADDRESS is not set (CAN-SPAM requires a physical address)"
        return ""

    def _connect(self):
        problem = self.problem()
        if problem:
            raise RuntimeError(f"SMTP not configured: {problem}")
        if BROADCAST_SMTP_PORT == 465:
            server = smtplib.SMTP_SSL(BROADCAST_SMTP_HOST, BROADCAST_SMTP_PORT, timeout=30)
        else:
            server = smtplib.SMTP(BROADCAST_SMTP_HOST, BROADCAST_SMTP_PORT, timeout=30)
            server.starttls()
        if BROADCAST_SMTP_USER:
            server.login(BROADCAST_SMTP_USER, BROADCAST_SMTP_PASSWORD or "")
        return server

    def send(self, *, to, subject, text, body, unsub_url, from_addr=None):
        msg = build_message(to, subject, text, body, unsub_url, from_addr=from_addr)
        if self.server is None:
            try:
                self.server = self._connect()
            except BroadcastError:
                raise
            except Exception as exc:
                raise BroadcastError(redact(exc), retryable=True, fatal=True)
        try:
            self.server.send_message(msg)
        except smtplib.SMTPResponseException as exc:
            detail = redact(exc)
            retryable = exc.smtp_code in (421, 429, 450, 451, 452)
            if retryable:
                self.close()
            raise BroadcastError(detail, retryable=retryable)
        except Exception as exc:
            self.close()
            raise BroadcastError(redact(exc), retryable=True)
        return msg["Message-ID"]

    def close(self):
        if self.server is not None:
            try:
                self.server.quit()
            except Exception:
                try:
                    self.server.close()
                except Exception:
                    pass
            self.server = None


PROVIDERS = {
    "brevo": BrevoProvider,
    "smtp": SMTPProvider,
}


def provider_name(name=None):
    return (name or BROADCAST_PROVIDER or "brevo").strip().lower()


def provider_problem(name=None):
    key = provider_name(name)
    cls = PROVIDERS.get(key)
    if cls is None:
        return f"unknown BROADCAST_PROVIDER: {key}"
    return cls().problem()


def get_provider(name=None):
    key = provider_name(name)
    cls = PROVIDERS.get(key)
    if cls is None:
        raise RuntimeError(f"unknown BROADCAST_PROVIDER: {key}")
    return cls()


def smtp_problem():
    """Kept for callers of the original SMTP-only API."""
    return SMTPProvider().problem()


# ── Storage ──────────────────────────────────────────────────────────────────

_tables_ready = False
_tables_checked_at = 0.0
_TABLES_RECHECK_S = 600
_tables_lock = threading.Lock()


def ensure_tables(conn):
    global _tables_ready, _tables_checked_at
    if _tables_ready and time.monotonic() - _tables_checked_at < _TABLES_RECHECK_S:
        return
    with _tables_lock:
        if _tables_ready and time.monotonic() - _tables_checked_at < _TABLES_RECHECK_S:
            return
        _create_tables(conn)
        _tables_ready = True
        _tables_checked_at = time.monotonic()


def _create_tables(conn):
    email_schema.ensure_email_tables(conn)
    conn.commit()


def cleanup_retention(conn=None):
    """Prune old provider events, deliveries, and opted-out consents.

    Suppressions are intentionally kept so a bounced/complained/unsubscribed
    address is never emailed again. Opted-out profiles are deleted immediately;
    this cleanup handles legacy rows and retained email logs.
    """
    own = conn is None
    if own:
        conn = read_db.get_conn()
        ensure_tables(conn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM broadcast_events WHERE received_at < now() - %s::interval",
                (_EVENT_RETENTION,),
            )
            events_deleted = cur.rowcount
            cur.execute(
                "DELETE FROM broadcast_deliveries WHERE sent_at < now() - %s::interval",
                (_EVENT_RETENTION,),
            )
            deliveries_deleted = cur.rowcount
            cur.execute(
                "DELETE FROM email_marketing_consents "
                "WHERE opted_in = false AND updated_at < now() - %s::interval",
                (_CONSENT_RETENTION,),
            )
            consents_deleted = cur.rowcount
        conn.commit()
        return {
            "events": events_deleted,
            "deliveries": deliveries_deleted,
            "consents": consents_deleted,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def can_send(conn, email):
    """Re-check consent and suppression right before one send."""
    addr = str(email or "").strip().lower()
    if not addr:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM email_marketing_consents "
            "WHERE email = %s AND opted_in = true) "
            "AND NOT EXISTS (SELECT 1 FROM email_suppressions WHERE email = %s)",
            (addr, addr),
        )
        row = cur.fetchone()
    return bool(row and row[0])


def record_marketing_consent(email, opted_in, user_id=None, source=None):
    """Store explicit marketing-email consent for one address."""
    addr = str(email or "").strip().lower()
    if not addr or "@" not in addr:
        return False
    conn = read_db.get_conn()
    try:
        ensure_tables(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO email_marketing_consents (email, user_id, opted_in, source, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (email) DO UPDATE SET
                    user_id = COALESCE(EXCLUDED.user_id, email_marketing_consents.user_id),
                    opted_in = EXCLUDED.opted_in,
                    source = COALESCE(EXCLUDED.source, email_marketing_consents.source),
                    updated_at = now()
                """,
                (addr, user_id, bool(opted_in), source),
            )
            if opted_in:
                cur.execute(
                    "DELETE FROM email_suppressions "
                    "WHERE email = %s AND reason = 'unsubscribe'",
                    (addr,),
                )
        conn.commit()
        return True
    finally:
        conn.close()


def record_unsubscribe(email, reason="unsubscribe"):
    addr = str(email or "").strip().lower()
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
            cur.execute(
                "UPDATE email_marketing_consents SET opted_in = false, updated_at = now() "
                "WHERE email = %s",
                (addr,),
            )
        conn.commit()
        return True
    finally:
        conn.close()


SUPPRESSING_EVENTS = {
    "hard_bounce": "hard_bounce",
    "hardbounce": "hard_bounce",
    "invalid_email": "invalid_email",
    "complaint": "complaint",
    "spam": "complaint",
    "unsubscribed": "unsubscribe",
    "unsubscribe": "unsubscribe",
    "blocked": "blocked",
}

DELIVERY_EVENT_STATUS = {
    "delivered": "delivered",
    "hard_bounce": "bounced",
    "hardbounce": "bounced",
    "invalid_email": "bounced",
    "soft_bounce": "soft_bounce",
    "deferred": "deferred",
    "blocked": "blocked",
    "complaint": "complaint",
    "spam": "complaint",
    "unsubscribed": "unsubscribed",
    "unsubscribe": "unsubscribed",
    "error": "error",
    "request": "request",
}

TERMINAL_DELIVERY_STATUSES = ("bounced", "complaint", "unsubscribed", "blocked")


def parse_brevo_event(event):
    """Normalize one Brevo transactional webhook event."""
    return {
        "event": str(event.get("event") or event.get("type") or "").strip().lower(),
        "email": str(event.get("email") or "").strip().lower(),
        "message_id": _normalize_message_id(event.get("message-id") or event.get("messageId")),
        "reason": str(event.get("reason") or "").strip()[:500] or None,
        "event_time": str(event.get("ts") or event.get("date") or ""),
    }


# Add a normalized event parser here when another provider is wired up.
EVENT_PARSERS = {"brevo": parse_brevo_event}


def supports_events(provider):
    return str(provider or "").strip().lower() in EVENT_PARSERS


def _event_key(provider, parsed, event):
    if parsed["event_time"]:
        raw = "|".join([
            provider,
            parsed["event"],
            parsed["email"],
            parsed["message_id"],
            parsed["event_time"],
            parsed["reason"] or "",
        ])
    else:
        raw = json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{provider}|{raw}".encode()).hexdigest()


def process_provider_event(conn, event, provider="brevo"):
    """Apply one provider webhook event. Returns processed/duplicate/ignored."""
    if not isinstance(event, dict):
        return "ignored"
    provider = str(provider or "").strip().lower()
    parser = EVENT_PARSERS.get(provider)
    if parser is None:
        raise ValueError(f"unknown webhook provider: {provider}")
    parsed = parser(event)
    kind = parsed["event"]
    email = parsed["email"]
    message_id = parsed["message_id"]
    reason = parsed["reason"]
    key = _event_key(provider, parsed, event)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO broadcast_events
                (provider, event_key, event, email, message_id, payload)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (provider, event_key) DO NOTHING
            RETURNING event_key
            """,
            (provider, key, kind, email or None, message_id or None, json.dumps(event)),
        )
        if cur.fetchone() is None:
            return "duplicate"
        if kind in SUPPRESSING_EVENTS and email:
            suppress_reason = SUPPRESSING_EVENTS[kind]
            cur.execute(
                "INSERT INTO email_suppressions (email, reason) VALUES (%s, %s) "
                "ON CONFLICT (email) DO NOTHING",
                (email, suppress_reason),
            )
            # Every suppressing event (bounce, complaint, blocked, unsubscribe)
            # clears marketing consent, not only unsubscribe.
            cur.execute(
                "UPDATE email_marketing_consents SET opted_in = false, updated_at = now() "
                "WHERE email = %s",
                (email,),
            )
        status = DELIVERY_EVENT_STATUS.get(kind)
        if message_id and status:
            # Match the provider message id, or a pre-send row for the same
            # provider/address if the webhook beats the send response. Terminal
            # statuses are never overwritten by later events.
            cur.execute(
                """
                UPDATE broadcast_deliveries
                SET provider_message_id = COALESCE(provider_message_id, %s),
                    delivery_status = CASE
                        WHEN delivery_status IN ('bounced', 'complaint', 'unsubscribed', 'blocked')
                        THEN delivery_status
                        ELSE %s
                    END,
                    delivery_detail = CASE
                        WHEN delivery_status IN ('bounced', 'complaint', 'unsubscribed', 'blocked')
                        THEN delivery_detail
                        ELSE %s
                    END,
                    updated_at = now()
                WHERE (provider_message_id = %s
                       OR (provider_message_id IS NULL
                           AND provider = %s
                           AND lower(email) = %s
                           AND status = 'sending'))
                  AND (delivery_status IS NULL
                       OR delivery_status NOT IN
                           ('bounced', 'complaint', 'unsubscribed', 'blocked'))
                """,
                (message_id, status, reason, message_id, provider, email),
            )
    return "processed"


def handle_provider_events(payload, provider="brevo"):
    """Process a single event or a batch (Brevo sends both shapes)."""
    provider = str(provider or "").strip().lower()
    if not supports_events(provider):
        raise ValueError(f"unknown webhook provider: {provider}")
    events = payload if isinstance(payload, list) else [payload]
    summary = {"processed": 0, "duplicates": 0, "ignored": 0}
    conn = read_db.get_conn()
    try:
        ensure_tables(conn)
        for event in events:
            if not isinstance(event, dict):
                summary["ignored"] += 1
                continue
            result = process_provider_event(conn, event, provider)
            if result == "processed":
                summary["processed"] += 1
            elif result == "duplicate":
                summary["duplicates"] += 1
            else:
                summary["ignored"] += 1
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return summary


# ── Recipients ───────────────────────────────────────────────────────────────

def pending_recipients(recipients, suppressed, delivered, consented=None):
    """Deduplicated, lowercased addresses that are not blocked or sent.

    When `consented` is given, only addresses in that set are eligible.
    """
    blocked = {str(x).strip().lower() for x in suppressed}
    blocked |= {str(x).strip().lower() for x in delivered}
    allowed = None if consented is None else {str(x).strip().lower() for x in consented}
    seen = set()
    out = []
    for raw in recipients:
        addr = str(raw or "").strip().lower()
        if not addr or "@" not in addr or addr in seen or addr in blocked:
            continue
        if allowed is not None and addr not in allowed:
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
        suppressed = {str(r[0]).strip().lower() for r in cur.fetchall()}
        cur.execute(
            "SELECT email FROM broadcast_deliveries WHERE campaign = %s AND status = 'sent'",
            (campaign,),
        )
        delivered = {str(r[0]).strip().lower() for r in cur.fetchall()}
        cur.execute(
            "SELECT count(*) FROM broadcast_deliveries "
            "WHERE status = 'sent' AND sent_at > now() - interval '24 hours'"
        )
        sent_24h = int(cur.fetchone()[0])
        cur.execute("SELECT email FROM email_marketing_consents WHERE opted_in = true")
        consented = {str(r[0]).strip().lower() for r in cur.fetchall()}
    return suppressed, delivered, sent_24h, consented


# ── Sending ──────────────────────────────────────────────────────────────────

def _record_delivery(campaign, email, status, error=None, *, provider=None,
                     provider_message_id=None, delivery_status=None, detail=None):
    # Short connection per write: no idle Postgres connection across the
    # sleep + provider loop, and a dropped connection cannot strand the run.
    conn = read_db.get_conn()
    try:
        ensure_tables(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO broadcast_deliveries
                    (campaign, email, status, error, sent_at, provider,
                     provider_message_id, delivery_status, delivery_detail, updated_at)
                VALUES (%s, %s, %s, %s, now(), %s, %s, %s, %s, now())
                ON CONFLICT (campaign, email) DO UPDATE SET
                    status = EXCLUDED.status,
                    error = EXCLUDED.error,
                    sent_at = now(),
                    provider = COALESCE(EXCLUDED.provider, broadcast_deliveries.provider),
                    provider_message_id = COALESCE(
                        EXCLUDED.provider_message_id, broadcast_deliveries.provider_message_id
                    ),
                    delivery_status = CASE
                        WHEN broadcast_deliveries.delivery_status IN
                             ('bounced', 'complaint', 'unsubscribed', 'blocked')
                        THEN broadcast_deliveries.delivery_status
                        WHEN EXCLUDED.delivery_status = 'accepted'
                             AND broadcast_deliveries.delivery_status IS NOT NULL
                             AND broadcast_deliveries.delivery_status NOT IN ('pending', 'accepted')
                        THEN broadcast_deliveries.delivery_status
                        ELSE COALESCE(
                            EXCLUDED.delivery_status,
                            broadcast_deliveries.delivery_status
                        )
                    END,
                    delivery_detail = CASE
                        WHEN broadcast_deliveries.delivery_status IN
                             ('bounced', 'complaint', 'unsubscribed', 'blocked')
                        THEN broadcast_deliveries.delivery_detail
                        WHEN EXCLUDED.delivery_status = 'accepted'
                             AND broadcast_deliveries.delivery_status IS NOT NULL
                             AND broadcast_deliveries.delivery_status NOT IN ('pending', 'accepted')
                        THEN broadcast_deliveries.delivery_detail
                        ELSE COALESCE(
                            EXCLUDED.delivery_detail,
                            broadcast_deliveries.delivery_detail
                        )
                    END,
                    updated_at = now()
                """,
                (
                    campaign,
                    email,
                    status,
                    (error or "")[:500] or None,
                    provider,
                    _normalize_message_id(provider_message_id) or None,
                    delivery_status,
                    (detail or "")[:500] or None,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _lock_connection():
    """Dedicated autocommit connection for the broadcast run lock."""
    conn = psycopg2.connect(read_db.DATABASE_URL, connect_timeout=10)
    conn.autocommit = True
    return conn


def send_broadcast(campaign, subject, text_tpl, html_tpl, *, apply=False, limit=None,
                   rate=None, daily_cap=None, recipients=None, from_addr=None,
                   provider=None, max_retries=None):
    """Send (or count) one campaign. Returns a small summary dict."""
    if not campaign or not subject:
        raise ValueError("campaign and subject are required")
    provider_key = provider_name(provider)
    config_problems = []
    if not UNSUBSCRIBE_SECRET:
        config_problems.append("UNSUBSCRIBE_SECRET is not set")
    provider_issue = provider_problem(provider_key)
    if provider_issue:
        config_problems.append(provider_issue)
    if not BROADCAST_WEBHOOK_SECRET:
        config_problems.append("BROADCAST_WEBHOOK_SECRET is not set")
    if apply and config_problems:
        raise RuntimeError("Broadcast config incomplete: " + "; ".join(config_problems))

    # One apply run at a time, across processes sharing the database. A
    # dedicated autocommit connection keeps a failed unlock from returning a
    # pooled session that still holds the advisory lock.
    lock_conn = None
    if apply:
        lock_conn = _lock_connection()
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
            if apply:
                cleanup_retention(conn)
            suppressed, delivered, sent_24h, consented = load_delivery_state(conn, campaign)
        finally:
            conn.close()

        valid = pending_recipients(recipients, set(), set())
        no_consent = [addr for addr in valid if addr not in consented]
        pending = pending_recipients(recipients, suppressed, delivered, consented)
        if limit is not None:
            pending = pending[:max(0, int(limit))]
        cap = BROADCAST_DAILY_CAP if daily_cap is None else int(daily_cap)
        room = max(0, cap - sent_24h)
        batch = pending[:room]
        summary = {
            "campaign": campaign,
            "provider": provider_key,
            "eligible": len(pending),
            "skipped_no_consent": len(no_consent),
            "will_send": len(batch),
            "deferred_daily_cap": len(pending) - len(batch),
            "sent": 0,
            "failed": 0,
            "retries": 0,
            "dry_run": not apply,
            "config_problems": config_problems,
        }
        if not apply or not batch:
            return summary

        sender = from_addr or BROADCAST_FROM
        rate_value = BROADCAST_RATE_PER_SEC if rate is None else float(rate)
        delay = 1.0 / max(0.01, rate_value)
        retries_allowed = BROADCAST_RETRY_MAX if max_retries is None else max(0, int(max_retries))
        backoff = max(0.0, BROADCAST_RETRY_BACKOFF_SEC)
        client = get_provider(provider_key)
        first = True
        try:
            for addr in batch:
                # Re-check right before each send so a mid-run unsubscribe or
                # bounce/complaint is honored even during a throttled run.
                check_conn = read_db.get_conn()
                try:
                    allowed_now = can_send(check_conn, addr)
                finally:
                    check_conn.close()
                if not allowed_now:
                    summary["skipped_mid_run"] = summary.get("skipped_mid_run", 0) + 1
                    continue
                # Create the row before the provider call so a webhook that
                # arrives before the send response can still attach to it.
                _record_delivery(
                    campaign,
                    addr,
                    "sending",
                    provider=provider_key,
                    delivery_status="pending",
                )
                if not first and delay > 0:
                    time.sleep(delay)
                first = False
                unsub_url = unsubscribe_url(addr)
                text, body = render_broadcast(text_tpl, html_tpl, unsub_url)
                message_id = ""
                delivered_ok = False
                attempt = 0
                while True:
                    try:
                        message_id = client.send(
                            to=addr,
                            subject=subject,
                            text=text,
                            body=body,
                            unsub_url=unsub_url,
                            from_addr=sender,
                        )
                        delivered_ok = True
                        break
                    except BroadcastError as exc:
                        detail = redact(exc)
                        if exc.retryable and not exc.fatal and attempt < retries_allowed:
                            attempt += 1
                            summary["retries"] += 1
                            if backoff > 0:
                                time.sleep(backoff * attempt)
                            continue
                        logger.error(
                            "Broadcast %s: send to %s failed: %s", campaign, addr, detail
                        )
                        _record_delivery(campaign, addr, "failed", detail, provider=provider_key)
                        summary["failed"] += 1
                        if exc.retryable or exc.fatal:
                            summary["stopped_early"] = detail[:200]
                            return summary
                        break
                    except Exception as exc:
                        detail = redact(exc)
                        logger.error(
                            "Broadcast %s: send to %s failed: %s", campaign, addr, detail
                        )
                        _record_delivery(campaign, addr, "failed", detail, provider=provider_key)
                        summary["failed"] += 1
                        summary["stopped_early"] = detail[:200]
                        return summary
                if not delivered_ok:
                    continue
                _record_delivery(
                    campaign,
                    addr,
                    "sent",
                    provider=provider_key,
                    provider_message_id=message_id,
                    delivery_status="accepted",
                )
                summary["sent"] += 1
        finally:
            client.close()
        return summary
    finally:
        if lock_conn is not None:
            try:
                with lock_conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(hashtext('searchtern_broadcast'))")
            except Exception:
                pass
            lock_conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send a throttled SearchTern broadcast email")
    parser.add_argument("--campaign", required=True, help="stable campaign id (resume key)")
    parser.add_argument("--subject", required=True)
    parser.add_argument("--text-file", required=True)
    parser.add_argument("--html-file", required=True)
    parser.add_argument("--from", dest="from_addr", default=None, help="override BROADCAST_FROM")
    parser.add_argument("--provider", default=None, help="override BROADCAST_PROVIDER")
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
        provider=args.provider,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
