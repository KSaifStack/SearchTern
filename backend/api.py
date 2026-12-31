from contextlib import asynccontextmanager
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Header, Response, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
import threading
import hmac
import hashlib
import ipaddress
import time
import sys
import logging
import re
import base64
import requests
from pathlib import Path
from urllib.parse import quote_plus, quote

import feed_source

sys.path.insert(0, str(Path(__file__).parent))
import scraper
import ingest
import read_db
import foryou
import broadcast
import catalog
import catalog_repo
import catalog_store
import os

# Checks for api key
load_dotenv()
API_KEY = os.environ.get("API_KEY")
if not API_KEY:
    raise RuntimeError("API_KEY not set in environment")
DIGEST_TRIGGER_SECRET = os.environ.get("DIGEST_TRIGGER_SECRET") or ""
OG_PROXY_SECRET = (os.environ.get("OG_PROXY_SECRET") or "").strip()
# Server-only keys for licensed paid API subscribers (never shipped in Vite).
DATA_API_KEYS = frozenset(k.strip() for k in (os.environ.get("DATA_API_KEY") or "").split(",") if k.strip())
REQUIRE_DATA_TOKEN = (os.environ.get("REQUIRE_DATA_TOKEN") or "0").strip() == "1"
_DATA_TOKEN_TTL_SECONDS = 900
_DATA_TOKEN_SECRET = (
    (os.environ.get("DATA_TOKEN_SECRET") or "").strip().encode()
    or hmac.new(API_KEY.encode(), b"searchtern-data-token-v1", hashlib.sha256).digest()
)

# Optional — lets agents READ the user's tracker via Supabase (tracked_jobs table).
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

RESUME_BUCKET = "resumes"
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9 ._\-'()&+,]+$")

def _supabase_configured():
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)

def _storage_headers():
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    }

# Short-TTL cache for session verification so each unique token is checked
# against GoTrue at most once per window instead of on every agent call.
_SIGNIN_CACHE: dict = {}
_SIGNIN_CACHE_LOCK = threading.Lock()
_SIGNIN_CACHE_OK_TTL = 60.0
_SIGNIN_CACHE_BAD_TTL = 10.0
_SIGNIN_CACHE_MAX = 512

def enforce_signin(request: Request, user_id: str):
    """Signed-in gate for agent management.

    When Supabase is configured we require the caller to present a valid
    Supabase session token whose sub matches the claimed user_id. Without
    Supabase (local dev only) this is a no-op so the app keeps working.
    This stops someone with the public SDK key from minting agent keys for
    arbitrary user_ids in production.

    Returns the session's verified account email (None in local dev)."""
    if not _supabase_configured():
        return None
    token = (request.headers.get("X-Supabase-Token") or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required to manage agents.")
    now = time.monotonic()
    with _SIGNIN_CACHE_LOCK:
        hit = _SIGNIN_CACHE.get(token)
        sub, email = (hit[1], hit[2]) if hit and hit[0] > now else (None, None)
    if sub is not None:
        if str(sub) != str(user_id):
            raise HTTPException(status_code=403, detail="Session does not match this user.")
        return email
    url = f"{SUPABASE_URL.rstrip('/')}/auth/v1/user"
    resp = None
    try:
        resp = requests.get(
            url,
            headers={"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {token}"},
            timeout=10,
        )
        body = (resp.json() or {}) if resp.status_code == 200 else {}
        sub = body.get("id")
        email = body.get("email") if body.get("email_confirmed_at") else None
    except requests.RequestException:
        sub, email = None, None
    with _SIGNIN_CACHE_LOCK:
        if len(_SIGNIN_CACHE) >= _SIGNIN_CACHE_MAX:
            _SIGNIN_CACHE.clear()
        _SIGNIN_CACHE[token] = (now + (_SIGNIN_CACHE_OK_TTL if sub else _SIGNIN_CACHE_BAD_TTL), sub, email)
    if sub is None:
        logging.warning(
            "Session verification failed for user_id=%s against %s (HTTP %s)",
            user_id, SUPABASE_URL.rstrip("/"), getattr(resp, "status_code", None),
        )
        raise HTTPException(status_code=401, detail=f"Session invalid (HTTP {getattr(resp, 'status_code', 'error')}).")
    if str(sub) != str(user_id):
        raise HTTPException(status_code=403, detail="Session does not match this user.")
    return email

def agent_resume_list(user_id):
    """List files in resumes/{user_id}/. Returns (rows, note)."""
    url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/list/{RESUME_BUCKET}"
    try:
        resp = requests.post(
            url,
            json={"prefix": user_id, "limit": 100, "offset": 0, "sortBy": {"column": "name", "order": "asc"}},
            headers=_storage_headers(),
            timeout=15,
        )
    except requests.RequestException as e:
        return [], f"Resume list failed: {e}"
    if resp.status_code != 200:
        return [], f"Resume list failed: HTTP {resp.status_code}"
    return [r for r in resp.json() if r.get("name")], ""

def agent_resume_fetch(user_id, name):
    """Download resumes/{user_id}/{name}. Returns (bytes, content_type) or (None, note)."""
    path = quote(f"{user_id}/{name}", safe="/")
    url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/{RESUME_BUCKET}/{path}"
    try:
        resp = requests.get(url, headers=_storage_headers(), timeout=30)
    except requests.RequestException as e:
        return None, f"Resume fetch failed: {e}"
    if resp.status_code != 200:
        return None, f"Resume fetch failed: HTTP {resp.status_code}"
    return resp.content, resp.headers.get("content-type", "application/octet-stream")

def _active_resume_name(user_id):
    """Name in the {user_id}/_active marker file, or None."""
    data, note = agent_resume_fetch(user_id, "_active")
    if data is None:
        return None
    name = data.decode("utf-8", errors="replace").strip()
    if not _SAFE_PATH_RE.fullmatch(name) or name in (".", ".."):
        return None
    return name

def verify_key(x_api_key: str = Header(...)):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")


def _digest_trigger_authorized(request: Request) -> bool:
    """Manual digest triggers need a server-only secret, not the public API key."""
    supplied = (request.headers.get("X-Digest-Secret") or "").strip()
    if not DIGEST_TRIGGER_SECRET or not supplied:
        return False
    return hmac.compare_digest(supplied.encode(), DIGEST_TRIGGER_SECRET.encode())

def get_agent_identity(authorization: str = Header(None)):
    """Resolve a user's personal agent key (Bearer token) to their user_id."""
    row = read_db.get_active_agent_key(authorization)
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or revoked agent key.")
    read_db.touch_agent_key(row["id"])
    read_db.touch_agent_health(row["user_id"])
    return row["user_id"]

logger = logging.getLogger(__name__)

def run_ingest() -> dict:
    """The one publication path: download, stage, gate, build, publish.

    Shared by the hourly scheduler, POST /update and the CLI so none of them can
    reach the legacy scraper, which wrote into ``internships`` directly and
    recorded no publication — the reason a dead pipeline could still look like a
    working one.

    Raises ``ingest.IngestBusy`` when another process holds the advisory lock
    and ``ingest.IngestError`` when the feed fails a gate or cannot be read.
    """
    if SERVE_ONLY:
        raise ingest.IngestError("catalog role is serve: this process must not publish")
    # Same source selection the publisher CLI uses. Without this the web process
    # always read the public release feed, so SEARCHTERN_FEED_SOURCE=private
    # changed nothing about what production ingested.
    return ingest.ingest(publish=True, source=feed_source.open_source())

def refresh_after_publication() -> None:
    """Swap this worker to the generation that was just published.

    Other workers pick it up from ``catalog/current.json`` on their own refresh
    loop (``CATALOG_REFRESH_SECONDS``, 60s by default) without a restart.
    """
    try:
        catalog_repo.repo().refresh()
    except Exception as exc:  # noqa: BLE001 - the pointer may not be visible yet
        logger.error(f"catalog: refresh after publication failed — {exc}")

def _catalog_refresh_loop(repository, stop: threading.Event) -> None:
    """Poll the generation pointer so a publication reaches every worker."""
    while not stop.wait(catalog.DEFAULT_REFRESH_SECONDS):
        try:
            state = repository.poll()
        except Exception as exc:  # pragma: no cover - poll already catches
            logger.error(f"catalog: refresh loop error — {exc}")
            continue
        if state == "activated":
            logger.info("catalog: activated %s", repository.generation())
        elif state == "failed":
            logger.warning("catalog: refresh failed, keeping the loaded generation: %s",
                           repository.active.last_error)

def scheduled_ingest():
    try:
        report = run_ingest()
    except ingest.IngestBusy:
        # Another worker, instance, or a manual /update already holds the lock.
        # This used to be silent, so a schedule that never won the lock looked
        # identical to one that never fired. Record it for /health.
        logger.warning("Scheduler: an ingestion run is already in progress; contention recorded")
        ingest.note_contention()
        return
    except Exception as e:
        # Never fall back to the legacy scraper: an unsafe feed must stay a
        # failed run in listing_feed_runs and in /health, not a silent success.
        logger.error(f"Scheduler: ingestion failed — {e}", exc_info=True)
        return
    if report.get("status") != "published":
        logger.info(f"Scheduler: nothing published ({report.get('status')})")
        return
    refresh_after_publication()
    logger.info(
        f"Scheduler: published {report.get('published')} listings "
        f"(generation {report.get('generation')})"
    )

def scheduled_digest():
    try:
        foryou.send_daily_digests()
    except Exception as e:
        logger.error(f"Scheduler: For You digest failed — {e}")

scheduler = BackgroundScheduler()

# A serving process reads the catalog and never writes it. Publishing needs the
# R2 write token, so it runs as its own deployment (CATALOG_ROLE=publish); the
# default keeps a single-service deployment behaving as before.
CATALOG_ROLE = (os.environ.get("CATALOG_ROLE") or "publish").strip().lower()
SERVE_ONLY = CATALOG_ROLE == "serve"


def register_jobs(publish: bool = True) -> None:
    """Attach the periodic jobs once, before the scheduler starts.

    ``replace_existing`` only replaces a job already in a jobstore, and a
    scheduler that has not started parks new jobs in a pending list, so
    registering twice would otherwise run ingestion twice per hour. Checking
    the ids first makes the call idempotent, including after a shutdown that
    emptied the jobstore.
    """
    existing = {job.id for job in scheduler.get_jobs()}
    if publish and "ingest" not in existing:
        scheduler.add_job(scheduled_ingest, CronTrigger(minute=0), id="ingest")
    if "digest" not in existing:
        # Every 15 minutes. A user is still due only once per 68 hours; this
        # tick spreads a signup spike over runs and sends first emails fast.
        scheduler.add_job(scheduled_digest, CronTrigger(minute="*/15"), id="digest")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast on an unusable feed selection. This validates configuration only
    # (it never contacts the provider), so a remote API outage cannot stop the
    # API from booting and serving the catalog it already has.
    import feed_source
    try:
        feed_source.validate_config()
    except feed_source.SourceConfigError as exc:
        logger.error("feed configuration is invalid: %s", exc)
        raise

    # Jobs are registered only here, so imports and restarts cannot fire a
    # publication before the app is ready to serve the dataset it produces.
    register_jobs(publish=not SERVE_ONLY)
    if not scheduler.running:
        scheduler.start()

    # The catalog is loaded before the first request and kept current by a
    # pointer poll. Startup does not fail when no generation is available yet:
    # the API answers 503 for catalog endpoints and /health says so, which is
    # better than refusing to boot and losing the health endpoint too.
    repository = catalog_repo.configure(
        store=catalog_store.open_store(read_only=SERVE_ONLY)
    )
    if repository.load():
        logger.info("catalog: generation %s loaded (%s rows)",
                    repository.generation(), repository.status()["rows"])
    else:
        logger.warning("catalog: no generation available at startup")
    stop = threading.Event()
    refresher = threading.Thread(
        target=_catalog_refresh_loop, args=(repository, stop), name="catalog-refresh", daemon=True
    )
    refresher.start()
    try:
        yield
    finally:
        stop.set()
        refresher.join(timeout=2)
        scheduler.shutdown()

def _client_ip(request: Request) -> str:
    """Resolve the caller's IP behind Cloudflare + Railway so rate limits isolate each client."""
    cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip:
        try:
            return str(ipaddress.ip_address(cf_ip))
        except ValueError:
            pass
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if xff:
        try:
            return str(ipaddress.ip_address(xff))
        except ValueError:
            pass
    return get_remote_address(request)


# This connects the backend to the frontend using FastAPI
# http://localhost:8000/ by default
# to run/test the server run uvicorn backend.api:app --reload
limiter = Limiter(key_func=_client_ip)
app = FastAPI(lifespan=lifespan)
app.state.limiter = limiter

_DATA_API_URL = "https://searchtern.net/api"
_SCRAPER_UA_RE = re.compile(
    r"(headlesschrome|phantomjs|playwright|puppeteer|selenium|scrapy|"
    r"python-requests|python-urllib|curl/|wget/|go-http-client|httpx|aiohttp)",
    re.IGNORECASE,
)


def _scraper_forbidden(reason: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail=(
            f"{reason} For reliable, licensed JSON API access, visit {_DATA_API_URL} "
            "or email support@searchtern.net. "
            f"如需稳定的商业 API 数据访问，请访问 {_DATA_API_URL}。"
        ),
        headers={
            "X-Data-API": _DATA_API_URL,
            "Cache-Control": "no-store",
        },
    )


def _is_valid_data_api_key(value: str) -> bool:
    return bool(value and DATA_API_KEYS) and any(
        hmac.compare_digest(value.encode(), k.encode()) for k in DATA_API_KEYS
    )


def _is_valid_og_secret(value: str) -> bool:
    return bool(OG_PROXY_SECRET and value) and hmac.compare_digest(value.encode(), OG_PROXY_SECRET.encode())


def _ua_fingerprint(request: Request) -> str:
    ua = (request.headers.get("user-agent") or "").strip()
    return hashlib.sha256(ua.encode("utf-8", "ignore")).hexdigest()[:16]


def _issue_data_token(request: Request) -> str:
    exp = int(time.time()) + _DATA_TOKEN_TTL_SECONDS
    payload = f"{exp}|{_client_ip(request)}|{_ua_fingerprint(request)}"
    sig = hmac.new(_DATA_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode()).decode().rstrip("=")


def _verify_data_token(request: Request, token: str) -> bool:
    if not token:
        return False
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        exp_s, ip, uafp, sig = raw.split("|", 3)
        exp = int(exp_s)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    if ip != _client_ip(request) or not hmac.compare_digest(uafp, _ua_fingerprint(request)):
        return False
    payload = f"{exp_s}|{ip}|{uafp}"
    expected = hmac.new(_DATA_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected)


def _has_allowed_browser_origin(request: Request) -> bool:
    allowed = {o.rstrip("/").lower() for o in _cors_origins()}
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    if origin and origin in allowed:
        return True
    referer = (request.headers.get("referer") or "").strip().lower()
    if referer and any(referer.startswith(f"{a}/") or referer == a for a in allowed):
        return True
    sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
    return sfs in ("same-site", "same-origin")


def _guard_public_data(request: Request, *, allow_og_proxy: bool = False) -> None:
    """Block direct automated scraping on public data routes while keeping SPA, SEO OG, and /agent/* working.

    Never accepts the public Vite bundle API_KEY — only server-only DATA_API_KEY
    values bypass these checks, so extracting VITE_API_KEY from JS gives no bulk access.
    """
    if _is_valid_data_api_key((request.headers.get("x-api-key") or "").strip()):
        return
    if allow_og_proxy and _is_valid_og_secret((request.headers.get("x-og-secret") or "").strip()):
        return
    ua = (request.headers.get("user-agent") or "").strip()
    if allow_og_proxy and not OG_PROXY_SECRET and ua.startswith("Vercel Edge"):
        return
    accept_lang = (request.headers.get("accept-language") or "").lower()
    if ua and _SCRAPER_UA_RE.search(ua):
        raise _scraper_forbidden("Automated access is not permitted.")
    browser_origin = _has_allowed_browser_origin(request)
    # Real zh-CN visitors come from the site's own origin; direct zh-CN calls are the scraper.
    if "zh-cn" in accept_lang and not browser_origin:
        raise _scraper_forbidden("Automated access is not permitted.")
    if not browser_origin:
        raise _scraper_forbidden("Direct API access requires a SearchTern session or API key.")
    supplied_token = (request.headers.get("x-data-token") or "").strip()
    if supplied_token:
        if not _verify_data_token(request, supplied_token):
            raise _scraper_forbidden("Invalid or expired data session token.")
    elif REQUIRE_DATA_TOKEN:
        raise _scraper_forbidden("A short-lived data session token is required.")


@app.get("/data-token")
@limiter.limit("30/minute")
def issue_data_token(request: Request, response: Response):
    """Issue a short-lived HMAC token bound to caller IP + User-Agent for SPA data requests."""
    accept_lang = (request.headers.get("accept-language") or "").lower()
    ua = (request.headers.get("user-agent") or "").strip()
    browser_origin = _has_allowed_browser_origin(request)
    if (
        ("zh-cn" in accept_lang and not browser_origin)
        or (ua and _SCRAPER_UA_RE.search(ua))
        or not browser_origin
    ):
        raise _scraper_forbidden("Direct API access requires a SearchTern session or API key.")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Data-API"] = _DATA_API_URL
    return {"token": _issue_data_token(request), "expires_in": _DATA_TOKEN_TTL_SECONDS}


def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> Response:
    return JSONResponse(
        status_code=429,
        content={
            "detail": (
                f"Rate limit exceeded. Need reliable bulk or commercial API access? "
                f"Visit {_DATA_API_URL} or email support@searchtern.net."
            ),
            "api_url": _DATA_API_URL,
        },
        headers={
            "Retry-After": "60",
            "X-Data-API": _DATA_API_URL,
        },
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)

def _cors_origins():
    raw = os.environ.get("CORS_ORIGINS") or (
        "https://searchtern.net,https://www.searchtern.net,"
        "http://localhost:5173,http://127.0.0.1:5173"
    )
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


#Allows backend to work with vite 
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=os.environ.get("CORS_ORIGIN_REGEX") or None,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # The frontend runs on a different origin (Vercel → api.searchtern.net), and
    # ETag is not a CORS-safelisted response header. Without this, fetch() sees
    # no ETag and the conditional /dataset and /recent requests can never 304.
    expose_headers=["ETag", "X-Dataset-Version", "X-Dataset-Count", "X-Catalog-Generation"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


def _catalog_unavailable(request: Request, exc: Exception) -> Response:
    """A missing or unloadable catalog is a 503, never an empty success.

    /health already reports the same condition; a request that would otherwise
    look like "the board is empty" must not be cacheable or look healthy.
    """
    return Response(
        content='{"detail":"Catalog is not available."}',
        status_code=503,
        media_type="application/json",
        headers={"Retry-After": "60", "Cache-Control": "no-store"},
    )


app.add_exception_handler(catalog.CatalogUnavailable, _catalog_unavailable)

#Checks health. "status" is the pipeline's freshness (healthy/running/
#degraded/stale/failed/never), never a hardcoded "Active": the API can answer
#requests for weeks after the last successful scrape, which is how the dead
#feed went unnoticed.
def health():
    next_run = scheduler.get_jobs()[0].next_run_time if scheduler.get_jobs() else None
    try:
        pipeline = catalog_repo.repo().health()
    except Exception:
        # A health check that 500s is unusable during the incident it exists
        # for. Report the catalog as failed without echoing the driver error.
        logger.warning("health: catalog status unavailable", exc_info=True)
        pipeline = catalog_repo.unavailable_health()
    # Provenance of the catalog that is actually being served, read from the
    # publisher's status object (written on success, not on a failed attempt).
    status = {}
    try:
        status = catalog_store.read_status(catalog_repo.repo().store) or {}
    except Exception:  # noqa: BLE001 - health must answer during an incident
        status = {}
    return {
        **pipeline,
        "service": "ok",
        # Public summary: no generation id, no API URL, no token, no signed URL.
        "feed": {
            "source": status.get("last_feed_source"),
            "generated_at": status.get("last_feed_generated_at"),
            "ingested_at": status.get("last_success_at"),
        },
        "next_scrape": str(next_run) if next_run else "unknown",
        # Kept for older clients; same value as last_success.
        "last_scrape": str(pipeline["last_success"]) if pipeline["last_success"] else "never",
    }


@app.get("/health")
@app.head("/health")
def health_endpoint():
    """The body above, with a status a load balancer can act on.

    No activated generation means no catalog endpoint can succeed, so the
    instance is not ready: 503, not 200 with ``status: never``. An instance
    that has a generation keeps 200 while storage is temporarily unreachable
    (``catalog_state`` goes degraded), because it is still serving.
    """
    body = health()
    return JSONResponse(
        status_code=200 if body.get("catalog_loaded") else 503,
        content=body,
    )


@app.get("/livez")
@app.head("/livez")
def livez():
    """Liveness only: this process answers requests.

    No catalog, no storage, no database. A liveness probe that fails here should
    restart the process; nothing else should.
    """
    return {"status": "alive"}


@app.get("/readyz")
@app.head("/readyz")
def readyz():
    """Readiness: a generation is activated locally, so reads can be served.

    Reads only the in-process activation state -- no network -- so a probe every
    few seconds costs nothing. A storage outage does not make an instance
    unready: it keeps serving the generation it already has, and /health reports
    the degraded state with detail.
    """
    try:
        state = catalog_repo.repo().status()
    except Exception:  # noqa: BLE001 - an unconfigured repository is simply not ready
        state = {}
    ready = state.get("generation") is not None
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "ready": ready,
            "catalog_generation": state.get("generation"),
            "catalog_state": state.get("state"),
        },
    )

#Lists the data sources the Listing feed pulls from (fetched from the
#SearchTern-Listings sources manifest; falls back to local source list).
SOURCES_MANIFEST_URL = "https://raw.githubusercontent.com/KSaifStack/SearchTern-Listings/main/pages/sources.json"
_sources_cache: dict = {}


@app.get("/feed/provenance")
def feed_provenance(verified=Depends(verify_key)):
    """Authenticated diagnostics: which feed produced the served catalog.

    Distinguishes the generation being served from the latest attempt: a failed
    ingestion updates ``last_error`` but never these success fields, so an
    operator never sees a half-ingested generation reported as live.
    """
    try:
        repository = catalog_repo.repo()
        status = catalog_store.read_status(repository.store) or {}
        serving = repository.status()
    except Exception:  # noqa: BLE001 - diagnostics must answer when the catalog is gone
        status, serving = {}, {}
    return {
        "feed_source": status.get("last_feed_source") or "unknown",
        "feed_generation_id": status.get("last_feed_generation"),
        "feed_generated_at": status.get("last_feed_generated_at"),
        "ingested_at": status.get("last_success_at"),
        "manifest_id": status.get("last_manifest_id"),
        "catalog_generation": serving.get("generation"),
        "catalog_rows": serving.get("rows"),
    }


@app.get("/sources")
@limiter.limit("60/minute")
def sources(request: Request):
    now_ts = time.time()
    if cached := _sources_cache.get("data"):
        if now_ts - _sources_cache.get("fetched_at", 0) < 300:
            return cached
    try:
        resp = requests.get(SOURCES_MANIFEST_URL, timeout=10)
        resp.raise_for_status()
        body = resp.json()
        sources_out = [
            {
                "name": s["name"],
                "url": s.get("url", ""),
                "type": s.get("type", ""),
                "season": s.get("season", ""),
                "count": int(s.get("count", 0)),
            }
            for s in sorted(body.get("sources", []), key=lambda s: s.get("count", 0), reverse=True)
        ]
        result = {"count": len(sources_out), "sources": sources_out}
    except Exception as e:
        print(f"  /sources manifest fetch failed: {e}")
        result = {
            "count": len(scraper.ALL_SOURCES),
            "sources": [
                {
                    "name": s["name"],
                    "url": s["url"],
                    "type": s["type"],
                    "season": s["season"],
                    "count": 0,
                }
                for s in scraper.ALL_SOURCES
            ],
        }
    _sources_cache["data"] = result
    _sources_cache["fetched_at"] = now_ts
    return result

#Update DataBase
# Same canonical pipeline as the scheduler. The response shape is unchanged for
# the deployed frontend; a run that is already in flight answers 409 instead of
# queueing a second publication behind it.
@app.post("/update")
@limiter.limit("5/minute")
def update_base(request: Request, verified=Depends(verify_key)):
    if SERVE_ONLY:
        raise HTTPException(
            status_code=409,
            detail="This service does not publish the catalog; use the publisher service.",
        )
    try:
        report = run_ingest()
    except ingest.IngestBusy as exc:
        raise HTTPException(status_code=409, detail="An update is already running.") from exc
    except Exception as exc:
        logger.error(f"update: ingestion failed — {exc}")
        raise HTTPException(status_code=500, detail="Scrape failed.") from exc
    if report.get("status") == "published":
        refresh_after_publication()
    return {"result": catalog_repo.repo().recent()}

#Search recent internships
# The body and ETag are precomputed per cache generation (dataset_payload):
# serializing 79k rows per request made even a 304 cost ~250 ms of CPU.
@app.get("/recent")
@limiter.limit("5/minute")
def pull_recent(request: Request, response: Response):
    _guard_public_data(request)
    art = catalog_repo.repo().recent_artifact()
    headers = {
        "ETag": art["etag"],
        "Cache-Control": "public, max-age=300, must-revalidate",
        "X-Data-API": _DATA_API_URL,
    }
    if request.headers.get("If-None-Match") == art["etag"]:
        return Response(status_code=304, headers=headers)
    return Response(content=art["raw"], media_type="application/json", headers=headers)


# Compact listing snapshot for the browser's local dataset.
# Same rows as /recent as arrays, without the fields the listings UI never reads,
# gzipped once per scrape instead of per request. The frontend keeps it in
# IndexedDB and revalidates with If-None-Match, so a repeat visit is one 304 and
# no download. /recent stays in place for existing clients.
@app.get("/dataset")
@limiter.limit("10/minute")
def dataset(request: Request, response: Response, v: str = ""):
    _guard_public_data(request)
    # Served straight from the generation artifact: the same bytes the
    # publisher uploaded, with the ETag/version computed when it was built.
    art = catalog_repo.repo().dataset()
    headers = {
        "ETag": art["etag"],
        # Versioned by ETag only: there is one artifact per scrape, so a client
        # can never mix two datasets. Short max-age keeps browsers revalidating
        # often enough to pick up the hourly feed without polling.
        "Cache-Control": "public, max-age=300, s-maxage=3600, must-revalidate",
        "X-Dataset-Version": art["version"],
        "X-Dataset-Count": str(art["count"]),
        "X-Catalog-Generation": art.get("generation") or "unknown",
        "X-Data-API": _DATA_API_URL,
        "Vary": "Accept-Encoding",
    }
    # Two validators: the standard If-None-Match, and ?v=<version> because the
    # browser cannot send If-None-Match without a CORS preflight (it is not a
    # safelisted header), which made every revalidation two round trips.
    if request.headers.get("If-None-Match") == art["etag"] or (v and v == art["version"]):
        return Response(status_code=304, headers=headers)
    if "gzip" in (request.headers.get("accept-encoding") or "").lower():
        headers["Content-Encoding"] = "gzip"
        return Response(content=art["gzip"], media_type="application/json", headers=headers)
    return Response(content=art["raw"], media_type="application/json", headers=headers)

# Sitemap, served from the generation's prebuilt artifact. It used to be a
# deploy-time file, which froze it: after a day of scraping, a third of its URLs
# were deleted jobs and half the live feed had no URL at all.
@app.get("/sitemap.xml")
@limiter.limit("5/minute")
def sitemap(request: Request, part: int = 0):
    # The published artifact, built from the same rows as every other artifact,
    # so the sitemap cannot list a job the dataset does not have. Over 50,000
    # URLs, part=0 is a sitemap index and part=1..N are the chunks.
    if part < 0:
        raise HTTPException(status_code=404, detail="Not found")
    repo = catalog_repo.repo()
    getter = getattr(repo, "sitemap_document", None)
    if getter is not None:
        body = getter(part)
    else:
        body = repo.sitemap() if part == 0 else None
    if body is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=body, media_type="application/xml",
                    headers={"Cache-Control": "public, max-age=300, s-maxage=3600, must-revalidate"})

#Live listing count — powers the counter shown on job detail pages
@app.get("/count")
@limiter.limit("30/minute")
def listing_count(request: Request, response: Response):
    # The count and the generation come from one lease, so the number is always
    # attributable to the generation /dataset is serving. The body stays the
    # same shape older clients read.
    count, generation = catalog_repo.repo().count_and_generation()
    if generation:
        response.headers["X-Catalog-Generation"] = generation
    return {"result": count}

#Live registered user count — private stat for the Discord status counter
_users_count_cache: dict = {"value": None, "at": 0.0}
_users_count_lock = threading.Lock()
_USERS_COUNT_TTL = 60.0


def _registered_users_count():
    now_ts = time.time()
    with _users_count_lock:
        cached = _users_count_cache.get("value")
        if cached is not None and now_ts - _users_count_cache.get("at", 0) < _USERS_COUNT_TTL:
            return cached
    conn = read_db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM auth.users")
            row = cur.fetchone()
        count = int(row[0]) if row else 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    with _users_count_lock:
        _users_count_cache["value"] = count
        _users_count_cache["at"] = now_ts
    return count


# Only the SearchTern Discord bot may read the count.
_STATUS_DISCORD_APP_ID = "1583468080120467498"
_STATUS_AUTH_CACHE: dict = {}
_STATUS_AUTH_LOCK = threading.Lock()
_STATUS_AUTH_OK_TTL = 300.0
_STATUS_AUTH_BAD_TTL = 30.0


def _valid_status_token(token):
    if not token:
        return False
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now_ts = time.time()
    with _STATUS_AUTH_LOCK:
        hit = _STATUS_AUTH_CACHE.get(key)
        if hit and hit[0] > now_ts:
            return hit[1]
    ok = False
    try:
        resp = requests.get(
            "https://discord.com/api/v10/oauth2/applications/@me",
            headers={"Authorization": f"Bot {token}", "User-Agent": "SearchTern-API/1.0"},
            timeout=10,
        )
        ok = resp.status_code == 200 and str((resp.json() or {}).get("id")) == _STATUS_DISCORD_APP_ID
    except Exception:
        ok = False
    with _STATUS_AUTH_LOCK:
        if len(_STATUS_AUTH_CACHE) >= 32:
            _STATUS_AUTH_CACHE.clear()
        _STATUS_AUTH_CACHE[key] = (now_ts + (_STATUS_AUTH_OK_TTL if ok else _STATUS_AUTH_BAD_TTL), ok)
    return ok


@app.get("/stats/users")
@limiter.limit("60/minute")
def users_count(request: Request, authorization: str = Header(None)):
    token = (authorization or "").strip()
    if token.lower().startswith("bot "):
        token = token[4:].strip()
    elif token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not _valid_status_token(token):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        return {"result": _registered_users_count()}
    except Exception as exc:
        logger.warning("User count query failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="User count unavailable.")

#Resolve a job's current numeric id from its content fingerprint. Tracked jobs
#store fingerprints (stable across rescrapes) but detail links need the live id.
@app.get("/jobs/lookup")
@limiter.limit("30/minute")
def job_lookup(request: Request, response: Response, company: str = "", role: str = "", location: str = ""):
    _guard_public_data(request)
    if not (company or role or location):
        raise HTTPException(status_code=400, detail="company, role, or location required.")
    job = catalog_repo.repo().lookup(company, role, location)
    if job:
        response.headers["X-Data-API"] = _DATA_API_URL
        return {"result": {"id": job.get("id")}}
    raise HTTPException(status_code=404, detail="Job not found.")

#Single internship by id — powers the public /jobs/<id> detail pages
@app.get("/jobs/{job_id}")
@limiter.limit("15/minute")
def job_detail(request: Request, response: Response, job_id: int):
    _guard_public_data(request, allow_og_proxy=True)
    # Ids are derived from the listing's content fingerprint, so a job that left
    # the feed is simply absent: there is no separate tombstone table to consult.
    job = catalog_repo.repo().job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    response.headers["X-Data-API"] = _DATA_API_URL
    return {"result": job}

#Search location
@app.get("/location")
@limiter.limit("10/minute")
def location_base(request: Request, response: Response, searchterm: str):
    _guard_public_data(request)
    response.headers["X-Data-API"] = _DATA_API_URL
    return {"result": catalog_repo.repo().by_location(searchterm)}

#Search internships
@app.get("/keywords")
@limiter.limit("10/minute")
def keyword_base(request: Request, response: Response, searchterm: str):
    _guard_public_data(request)
    response.headers["X-Data-API"] = _DATA_API_URL
    return {"result": catalog_repo.repo().by_keywords(searchterm)}

#All open roles at a given company
@app.get("/company")
@limiter.limit("10/minute")
def company_base(request: Request, response: Response, name: str):
    _guard_public_data(request)
    response.headers["X-Data-API"] = _DATA_API_URL
    return {"result": catalog_repo.repo().by_company(name)}


# ── Agent bridge (Hermes / Claude Code / opencode) ────────────────────────────
# Agents authenticate with the user's PERSONAL key, generated in SearchTern
# Settings:  Authorization: Bearer <user-agent-key>
# The key maps to a user_id server-side, so an agent can never act as another
# user. The agent can READ (search, tracker) and PROPOSE mutations. Every
# mutation becomes a `pending` proposal the user approves in the SearchTern
# overlay before anything touches the tracker.

def resolve_actor(request: Request, user_id_query: str = ""):
    """user_id for /agent/* reads: prefer the agent's key identity, fall back
    to the app key (X-API-Key) with an explicit user_id (the review overlay).

    The app key is shipped in the public frontend bundle, so on its own it
    authenticates the *app*, not a user: without the session check anyone could
    read another account's proposals, settings, policies or health by passing
    their user_id. Agent keys stay session-less (they are a per-user secret)."""
    auth_row = read_db.get_active_agent_key(request.headers.get("Authorization"))
    if auth_row:
        read_db.touch_agent_key(auth_row["id"])
        read_db.touch_agent_health(auth_row["user_id"])
        return auth_row["user_id"]
    if request.headers.get("X-API-Key") == API_KEY and user_id_query.strip():
        enforce_signin(request, user_id_query.strip())
        return user_id_query.strip()
    raise HTTPException(status_code=401, detail="Unauthorized")


@app.get("/agent/search")
@limiter.limit("60/minute")
def agent_search(
    request: Request,
    q: str = "",
    location: str = "",
    limit: int = 25,
    user_id: str = Depends(get_agent_identity),
):
    limit = max(1, min(limit, 100))
    repository = catalog_repo.repo()
    if q.strip():
        jobs = repository.by_keywords(q.strip())
    elif location.strip():
        jobs = repository.by_location(location.strip())
    else:
        # No filter: only the first `limit` rows are read, not all 79k.
        with repository.candidate_rows(limit) as rows:
            jobs = list(rows)
    read_db.touch_agent_health(user_id, action="search", search_at=read_db.now(), search_count=len(jobs))
    return {
        "query": {"q": q, "location": location},
        "count": min(len(jobs), limit),
        "total": len(jobs),
        "result": jobs[:limit],
    }


@app.get("/agent/health")
@limiter.limit("60/minute")
def agent_health_get(request: Request, user_id: str = ""):
    """Liveness for a user's agent(s): connected / disconnected / never."""
    actor = resolve_actor(request, user_id)
    health = read_db.get_agent_health(actor)
    settings = read_db.get_agent_settings(actor)
    status = "never"
    seconds_since = None
    if health and health.get("last_seen_at"):
        seconds_since = int((read_db.now() - health["last_seen_at"]).total_seconds())
        status = "connected" if seconds_since <= read_db.AGENT_CONNECTED_SECONDS else "disconnected"
    return {
        "user_id": actor,
        "status": status,
        "enabled": settings["enabled"],
        "seconds_since_last_seen": seconds_since,
        "last_seen_at": health["last_seen_at"] if health else None,
        "last_action": health["last_action"] if health else None,
        "last_search_at": health["last_search_at"] if health else None,
        "last_search_count": health["last_search_count"] if health else None,
    }


@app.get("/agent/tracker")
@limiter.limit("30/minute")
def agent_tracker(
    request: Request,
    user_id: str = Depends(get_agent_identity),
):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return {
            "jobs": [],
            "note": "Tracker reads require SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY in backend/.env.",
        }
    url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/tracked_jobs?user_id=eq.{quote_plus(user_id)}&select=*&order=date_added.desc"
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            return {"jobs": [], "note": f"Tracker read failed: HTTP {resp.status_code}"}
        return {"jobs": resp.json(), "note": ""}
    except requests.RequestException as e:
        return {"jobs": [], "note": f"Tracker read failed: {e}"}


_TRACKER_STATUSES = ("Saved", "Applied", "OA", "Interview", "Offer", "Rejected", "Ghosted", "Withdrawn")

def _job_fingerprint(company, role, location):
    """Content-based fingerprint matching the frontend makeJobFingerprint().

    Stable across id changes so the tracker row keys line up between the UI and
    the agent proposals. The catalog builder uses the same function."""
    return catalog_repo.job_fingerprint(company, role, location)


def _execute_tracker_mutation(user_id, tool, body):
    """Apply an auto-approved tracker mutation to Supabase `tracked_jobs`.

    Mirrors the frontend addJob()/updateJobStatus() writes so an `allow`
    policy actually keeps the tracker in sync (the review overlay only runs
    `pending` proposals). No-op when Supabase isn't configured."""
    if not _supabase_configured():
        return "skipped: SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY not set in backend/.env"
    base = f"{SUPABASE_URL.rstrip('/')}/rest/v1/tracked_jobs"
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    company = body.get("company", "")
    role = body.get("role", "")
    location = body.get("location") or ""
    link = body.get("link") or None
    fingerprint = _job_fingerprint(company, role, location)

    try:
        if tool == "update_status":
            status = body.get("status")
            if status not in _TRACKER_STATUSES:
                return f"skipped: invalid status {status!r}"
            url = f"{base}?user_id=eq.{quote_plus(user_id)}&fingerprint=eq.{quote_plus(fingerprint)}"
            resp = requests.patch(
                url,
                headers=headers,
                json={"status": status, "date_applied": read_db.now().isoformat() if status == "Applied" else None},
                timeout=15,
            )
        elif tool == "add_to_tracker":
            row = {
                "user_id": user_id,
                "fingerprint": fingerprint,
                "company": company,
                "role": role,
                "location": location,
                "link": link,
                "status": body.get("status") if body.get("status") in _TRACKER_STATUSES else "Saved",
                "date_added": body.get("date_added") or read_db.now().isoformat(),
                "date_applied": body.get("date_applied") or None,
                "notes": body.get("notes") or None,
            }
            resp = requests.post(
                f"{base}?on_conflict=user_id,fingerprint",
                headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                json=[row],
                timeout=15,
            )
        else:
            return "skipped: apply is a browser action, no tracker write"
        if resp.status_code not in (200, 201, 204):
            return f"tracker write failed: HTTP {resp.status_code} {resp.text[:200]}"
        return "ok"
    except requests.RequestException as e:
        return f"tracker write failed: {e}"


@app.get("/agent/resume")
@limiter.limit("30/minute")
def agent_resume_get(request: Request, name: str = "", user_id: str = Depends(get_agent_identity)):
    """Agents can read the user's resumes (mirrors what the UI uploads).

    Without ?name it lists the user's synced resumes and the "active" one
    (the resume the user selected agents should use). With ?name=file.pdf it
    returns the file's bytes (base64) plus decoded text when it is textual.
    Only reads resumes stored in the `resumes` bucket under {user_id}/."""
    if not _supabase_configured():
        return {
            "resumes": [],
            "resume": None,
            "note": "Resume access requires SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY in backend/.env, and a resume synced to your account.",
        }
    name = name.strip()
    if name:
        if not _SAFE_PATH_RE.fullmatch(name) or name in (".", ".."):
            raise HTTPException(status_code=400, detail="Invalid resume name.")
        data, ct = agent_resume_fetch(user_id, name)
        if data is None:
            return {"resumes": [], "resume": None, "note": ct}
        text = None
        if ("text" in ct or ct in ("application/json",)) and len(data) < 2_000_000:
            text = data.decode("utf-8", errors="replace")
        return {
            "resumes": [],
            "resume": {
                "name": name,
                "content_type": ct,
                "size": len(data),
                "content_base64": base64.b64encode(data).decode(),
                "content_text": text,
            },
            "note": "",
        }
    rows, note = agent_resume_list(user_id)
    active = _active_resume_name(user_id)
    rows = [r for r in rows if not (r.get("name") or "").startswith("_")]
    return {"resumes": rows, "active": active, "resume": None, "note": note}


@app.post("/agent/artifacts")
@limiter.limit("60/minute")
def agent_artifact_upload(
    request: Request,
    payload: dict = Body(...),
    user_id: str = Depends(get_agent_identity),
):
    """Agent posts a small file (e.g. a dry-run screenshot PNG, base64) into
    Supabase storage so the Agent hub can thumbnail it next to a proposal."""
    name = str(payload.get("name") or "").strip()
    data_b64 = str(payload.get("data_base64") or "").strip()
    if not name or not data_b64:
        raise HTTPException(status_code=400, detail="name and data_base64 are required.")
    name = re.sub(r"[^A-Za-z0-9._\-]+", "-", name)[:120]
    try:
        data = base64.b64decode(data_b64)
    except Exception:
        raise HTTPException(status_code=400, detail="data_base64 is not valid base64.")
    if len(data) > 4_000_000:
        raise HTTPException(status_code=400, detail="artifact too large (4MB max).")
    if not _supabase_configured():
        return {"url": None, "name": name, "note": "Uploads require SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY in backend/.env."}
    path = f"{user_id}/{int(time.time())}-{name}"
    url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/artifacts/{quote(path, safe='/')}"
    try:
        resp = requests.post(
            url,
            headers={**_storage_headers(), "Content-Type": "image/png", "x-upsert": "true"},
            data=data,
            timeout=30,
        )
    except requests.RequestException as e:
        return {"url": None, "name": name, "note": f"Upload failed: {e}"}
    if resp.status_code not in (200, 201):
        return {"url": None, "name": name, "note": f"Upload failed: HTTP {resp.status_code} {resp.text[:200]}"}
    public_url = f"{SUPABASE_URL.rstrip('/')}/storage/v1/object/public/artifacts/{quote(path, safe='/')}"
    return {"url": public_url, "name": name, "note": ""}


@app.post("/agent/propose")
@limiter.limit("30/minute")
def agent_propose(
    request: Request,
    payload: dict = Body(...),
    user_id: str = Depends(get_agent_identity),
):
    if not read_db.get_agent_settings(user_id)["enabled"]:
        raise HTTPException(status_code=403, detail="Agent actions are disabled for this account. Enable them in SearchTern → Settings → AI Agents.")
    tool = str(payload.get("tool") or "").strip()
    body = payload.get("payload")
    if tool in read_db.AGENT_LEGACY_TOOLS:
        raise HTTPException(
            status_code=410,
            detail="apply is not an agent action. Agents may only propose add_to_tracker and update_status; "
                   "the user applies from the listing.",
        )
    if tool not in read_db.AGENT_TOOLS:
        raise HTTPException(status_code=400, detail=f"tool must be one of {read_db.AGENT_TOOLS}.")
    if not isinstance(body, dict) or not body.get("company") or not body.get("role"):
        raise HTTPException(status_code=400, detail="payload must include company and role.")
    if tool == "update_status" and body.get("status") not in _TRACKER_STATUSES:
        raise HTTPException(status_code=400, detail=f"payload.status must be one of {'/'.join(_TRACKER_STATUSES)}.")

    policy_action, policy = read_db.evaluate_agent_proposal(user_id, tool, body)
    if policy_action == "block":
        raise HTTPException(status_code=403, detail="This agent action is blocked by your policy.")
    status = "approved" if policy_action == "allow" else "pending"
    note = payload.get("note")
    record_note = note
    if status == "approved":
        exec_result = _execute_tracker_mutation(user_id, tool, body)
        if exec_result != "ok" and record_note is None:
            record_note = f"[auto-execute] {exec_result}"
    proposal_id = read_db.create_agent_proposal(user_id, tool, body, note=record_note, status=status)
    return {
        "proposal_id": proposal_id,
        "status": status,
        "tool": tool,
        "user_id": user_id,
        "policy": policy_action,
        "policy_id": policy["id"] if policy else None,
    }


@app.get("/agent/proposals")
@limiter.limit("60/minute")
def agent_proposals_list(
    request: Request,
    status: str = "",
    user_id: str = "",
):
    actor = resolve_actor(request, user_id)
    status = status.strip() or None
    return {
        "result": read_db.list_agent_proposals(actor, status=status),
    }


@app.post("/agent/proposals/{proposal_id}/decision")
@limiter.limit("30/minute")
def agent_proposal_decision(
    request: Request,
    proposal_id: int,
    payload: dict = Body(...),
    verified=Depends(verify_key),
):
    user_id = str(payload.get("user_id") or "").strip()
    enforce_signin(request, user_id)
    decision = str(payload.get("decision") or "").strip()
    if decision not in ("approved", "rejected", "cancelled"):
        raise HTTPException(status_code=400, detail="decision must be approved, rejected, or cancelled.")
    proposal = read_db.get_agent_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found.")
    if str(payload.get("user_id") or "") != proposal["user_id"]:
        raise HTTPException(status_code=403, detail="Proposal does not belong to this user.")
    if proposal["tool"] not in read_db.AGENT_TOOLS and decision != "cancelled":
        # Legacy rows (the old `apply` tool) stay in history and can be dismissed,
        # but never approved or rejected into an executable state again.
        raise HTTPException(
            status_code=409,
            detail=f"{proposal['tool']} proposals are no longer supported and cannot be approved.",
        )
    if proposal["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Proposal already {proposal['status']}.")
    read_db.decide_agent_proposal(proposal_id, decision)
    return {"proposal_id": proposal_id, "status": decision, "user_id": proposal["user_id"]}





# ── Per-user agent keys & settings (managed from SearchTern) ─────────────────〃

@app.get("/agent/keys")
@limiter.limit("30/minute")
def agent_keys_list(request: Request, user_id: str, verified=Depends(verify_key)):
    enforce_signin(request, user_id)
    return {"result": read_db.list_agent_keys(user_id)}


@app.post("/agent/keys")
@limiter.limit("10/minute")
def agent_keys_create(request: Request, payload: dict = Body(...), verified=Depends(verify_key)):
    user_id = str(payload.get("user_id") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    enforce_signin(request, user_id)
    record = read_db.generate_agent_key(user_id, name=name or "agent")
    return {
        "result": {
            "id": record["id"],
            "name": record["name"],
            "key": record["key"],
            "key_prefix": record["key_prefix"],
        }
    }


@app.post("/agent/keys/{key_id}/revoke")
@limiter.limit("30/minute")
def agent_keys_revoke(request: Request, key_id: int, payload: dict = Body(...), verified=Depends(verify_key)):
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    enforce_signin(request, user_id)
    if not read_db.revoke_agent_key(user_id, key_id):
        raise HTTPException(status_code=404, detail="Key not found or already revoked.")
    return {"key_id": key_id, "active": False}


@app.get("/agent/settings")
@limiter.limit("30/minute")
def agent_settings_get(request: Request, user_id: str = ""):
    """Read agent settings. App key + user_id (hub) OR a user's Bearer key (agent daemon)."""
    actor = resolve_actor(request, user_id)
    return {"user_id": actor, **read_db.get_agent_settings(actor)}


@app.post("/agent/settings")
@limiter.limit("30/minute")
def agent_settings_set(request: Request, payload: dict = Body(...), verified=Depends(verify_key)):
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    enforce_signin(request, user_id)
    show = payload.get("show_tracker_tab", payload.get("showTrackerTab"))
    saved = read_db.set_agent_settings(
        user_id,
        enabled=payload.get("enabled") if "enabled" in payload else None,
        show_tracker_tab=show if show is not None else None,
    )
    return {"user_id": user_id, **saved}


# ── Agent policies (managed from SearchTern) ──────────────────────────────────

@app.get("/agent/policies")
@limiter.limit("30/minute")
def agent_policies_list(request: Request, user_id: str = ""):
    """Read agent policies. App key + user_id (hub) OR a user's Bearer key (agent daemon)."""
    actor = resolve_actor(request, user_id)
    return {"result": read_db.list_agent_policies(actor)}


@app.post("/agent/policies")
@limiter.limit("30/minute")
def agent_policies_upsert(request: Request, payload: dict = Body(...), verified=Depends(verify_key)):
    user_id = str(payload.get("user_id") or "").strip()
    tool = str(payload.get("tool") or "").strip()
    action = str(payload.get("action") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    enforce_signin(request, user_id)
    if tool not in read_db.AGENT_TOOLS:
        raise HTTPException(status_code=400, detail=f"tool must be one of {read_db.AGENT_TOOLS}.")
    if action not in read_db.AGENT_POLICY_ACTIONS:
        raise HTTPException(status_code=400, detail="action must be one of allow/ask/block.")
    match = payload.get("match")
    if match is not None and not isinstance(match, dict):
        raise HTTPException(status_code=400, detail="match must be an object.")
    policy = read_db.upsert_agent_policy(user_id, tool, action, match or {})
    return {"result": policy}


@app.delete("/agent/policies/{policy_id}")
@limiter.limit("30/minute")
def agent_policies_delete(request: Request, policy_id: int, payload: dict = Body(...), verified=Depends(verify_key)):
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    enforce_signin(request, user_id)
    if not read_db.delete_agent_policy(policy_id, user_id):
        raise HTTPException(status_code=404, detail="Policy not found.")
    return {"policy_id": policy_id, "deleted": True}


# ── For You match email (one per user every 72 hours) ────────────────────────
# The frontend keeps the full onboarding profile in Supabase user_metadata and
# only registers the matching fields + opt-in here. With Supabase configured the
# email always goes to the session's verified account address, never to an
# address supplied in the body, so nobody can subscribe someone else.

@app.put("/foryou/profile")
@limiter.limit("20/minute")
def foryou_profile_put(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: dict = Body(...),
    verified=Depends(verify_key),
):
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    verified_email = enforce_signin(request, user_id)
    opt_in = payload.get("opt_in") is True
    email = (verified_email or str(payload.get("email") or "")).strip()
    if opt_in:
        if _supabase_configured() and not verified_email:
            raise HTTPException(status_code=400, detail="Session has no email address.")
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
            raise HTTPException(status_code=400, detail="A valid email is required.")
    prefs = foryou.sanitize_prefs(payload.get("prefs"))
    foryou.upsert_profile(user_id, email, prefs, opt_in)
    # First opt-in should not wait for the 14:20 UTC run. The daily job skips
    # users that are not due, so this is safe to call on every profile save.
    email_ok = foryou.digest_enabled() and foryou.smtp_configured()
    if opt_in and email_ok:
        background_tasks.add_task(foryou.send_daily_digests, only_user_id=user_id)
    return {"ok": True, "opt_in": opt_in, "email_configured": email_ok}


@app.get("/foryou/unsubscribe")
@app.post("/foryou/unsubscribe")
@limiter.limit("120/minute")
def foryou_unsubscribe(request: Request, token: str = ""):
    ok = bool(token) and foryou.unsubscribe(token)
    msg = "You're unsubscribed from SearchTern match emails." if ok else "That unsubscribe link isn't valid."
    page = (
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>SearchTern</title><body style=\"font-family:Arial,sans-serif;max-width:480px;margin:80px auto;padding:0 16px;color:#172b4d\">"
        f"<h2>{msg}</h2><p>You can turn match emails back on from your "
        f"<a href='{foryou.SITE_URL}/for-you' style='color:#2d7a4f'>For You page</a>.</p></body>"
    )
    return Response(content=page, media_type="text/html", status_code=200 if ok else 404)


@app.get("/email/unsubscribe")
@app.post("/email/unsubscribe")
@limiter.limit("120/minute")
def email_unsubscribe(request: Request, token: str = ""):
    """One-click opt-out for broadcast email (GET link and RFC 8058 POST)."""
    email = broadcast.verify_unsubscribe_token(token)
    ok = bool(email) and broadcast.record_unsubscribe(email)
    msg = "You're unsubscribed from SearchTern updates." if ok else "That unsubscribe link isn't valid."
    page = (
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>SearchTern</title><body style=\"font-family:Arial,sans-serif;max-width:480px;margin:80px auto;padding:0 16px;color:#172b4d\">"
        f"<h2>{msg}</h2><p>Questions? Email <a href='mailto:support@searchtern.net'>support@searchtern.net</a>.</p></body>"
    )
    return Response(content=page, media_type="text/html", status_code=200 if ok else 404)


@app.put("/email/marketing-consent")
@limiter.limit("20/minute")
def email_marketing_consent(
    request: Request,
    payload: dict = Body(...),
    verified=Depends(verify_key),
):
    """Record explicit marketing-email consent for the signed-in user."""
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required.")
    verified_email = enforce_signin(request, user_id)
    if _supabase_configured() and not verified_email:
        raise HTTPException(status_code=400, detail="Session has no email address.")
    email = (verified_email or str(payload.get("email") or "")).strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
        raise HTTPException(status_code=400, detail="A valid email is required.")
    opted_in = payload.get("opted_in") is True
    ok = broadcast.record_marketing_consent(email, opted_in, user_id=user_id, source="api")
    return {"ok": ok, "opted_in": opted_in}


@app.post("/email/broadcast/webhook")
@limiter.limit("600/minute")
async def email_broadcast_webhook(request: Request, provider: str = "brevo"):
    """Provider delivery/bounce/complaint/unsubscribe webhook."""
    if not broadcast.verify_webhook_request(request.headers):
        raise HTTPException(status_code=401, detail="invalid webhook credentials")
    if not broadcast.supports_events(provider):
        raise HTTPException(status_code=400, detail="unknown webhook provider")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    return await run_in_threadpool(broadcast.handle_provider_events, payload, provider=provider)


@app.post("/foryou/digest/run")
@limiter.limit("2/minute")
def foryou_digest_run(request: Request):
    """Manual trigger. The scheduler runs in-process every 15 minutes; this
    endpoint needs the server-only DIGEST_TRIGGER_SECRET header."""
    if not _digest_trigger_authorized(request):
        raise HTTPException(status_code=401, detail="valid digest trigger secret required")
    return {"result": foryou.send_daily_digests()}
