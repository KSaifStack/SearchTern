import requests
from bs4 import BeautifulSoup
import re
import psycopg2
from psycopg2.extras import execute_values
import os
from dotenv import load_dotenv
from datetime import datetime, timezone
from threading import Lock

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL")

SIMPLIFY_SOURCES = [
    {
        "name": "SimplifyJobs — Summer 2027 Internships",
        "url": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/README.md",
        "type": "internship",
        "season": "2027",
    },
    {
        "name": "SimplifyJobs — Off-Season",
        "url": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/README-Off-Season.md",
        "type": "internship",
        "season": "offseason",
    },
    {
        "name": "SimplifyJobs — New Grad 2027",
        "url": "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
        "type": "newgrad",
        "season": "2027",
    },
]

MARKDOWN_SOURCES = [
    {
        "name": "vanshb03 — Summer 2027 Internships",
        "url": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/README.md",
        "type": "internship",
        "season": "2027",
    },
    {
        "name": "vanshb03 — Off-Season",
        "url": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/OFFSEASON_README.md",
        "type": "internship",
        "season": "offseason",
    },
    {
        "name": "speedyapply — 2027 SWE College Jobs (Internships)",
        "url": "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md",
        "type": "internship",
        "season": "2027",
    },
    {
        "name": "speedyapply — 2027 SWE New Grad USA",
        "url": "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/NEW_GRAD_USA.md",
        "type": "newgrad",
        "season": "2027",
    },
]

# The full listings copy carries the per-listing `category` (the "group" shown
# in the app) and includes every role type, not just the CS/tech subset that
# pages/listings.json is filtered down to.
SEARCHTERN_LISTINGS_URL = "https://raw.githubusercontent.com/KSaifStack/SearchTern-Listings/main/pages/searchtern.json"

SEARCHTERN_SOURCE = {
    "name": "SearchTern-Listings",
    "url": SEARCHTERN_LISTINGS_URL,
    "type": "internship/newgrad",
    "season": "searchtern",
}

# All sources the scraper pulls from, in scrape order. Used by the
# /sources endpoint and the frontend "Data Sources" panel.
ALL_SOURCES = [
    *SIMPLIFY_SOURCES,
    *MARKDOWN_SOURCES,
    SEARCHTERN_SOURCE,
]

# Listings older than this many days are dropped on every scrape run.
# Tune via SCRAPER_MAX_AGE_DAYS env var; defaults to 90 days.
MAX_AGE_DAYS = int(os.environ.get("SCRAPER_MAX_AGE_DAYS", "90"))
_update_lock = Lock()
_SCRAPE_ADVISORY_LOCK_ID = 742031

# A scrape runs hourly and most rows are unchanged. Updating every row (and the
# indexed last_seen_at) rewrites the table and its indexes each hour, which
# burns Supabase disk IO even when nothing changed. Only touch rows whose
# visible fields differ; the temp scrape_seen table handles closures without a
# per-row write.
_UPSERT_SQL = """
    INSERT INTO internships (company, role, location, date, link, type, season, ats, description, category, visa_sponsor, last_seen_at)
    VALUES %s
    ON CONFLICT (company, role, location, link)
    DO UPDATE SET
        date = EXCLUDED.date,
        type = EXCLUDED.type,
        season = EXCLUDED.season,
        ats = EXCLUDED.ats,
        description = EXCLUDED.description,
        category = EXCLUDED.category,
        visa_sponsor = EXCLUDED.visa_sponsor,
        last_seen_at = EXCLUDED.last_seen_at
    WHERE (
        internships.date,
        internships.type,
        internships.season,
        internships.ats,
        internships.description,
        internships.category,
        internships.visa_sponsor
    ) IS DISTINCT FROM (
        EXCLUDED.date,
        EXCLUDED.type,
        EXCLUDED.season,
        EXCLUDED.ats,
        EXCLUDED.description,
        EXCLUDED.category,
        EXCLUDED.visa_sponsor
    )
"""

_PRUNE_MISSING_SQL = """
    WITH gone AS (
        DELETE FROM internships AS i
        WHERE NOT EXISTS (
            SELECT 1 FROM scrape_seen AS s
            WHERE s.company = i.company
              AND s.role = i.role
              AND s.location = i.location
              AND s.link = i.link
        )
        RETURNING i.id
    )
    INSERT INTO pruned_job_ids (id) SELECT id FROM gone
    ON CONFLICT (id) DO NOTHING
"""


def clean_text(text):
    text = text.replace("\u21b3", "")
    text = re.sub(r"\*+|`+|~+", "", text)
    text = re.sub(r'[^\x00-\x7F]+', "", text)
    return re.sub(r"\s+", " ", text).strip()


_BULLET_CHARS_RE = re.compile(r"[\u2022\u25aa\u25cf\u2023\u25e6\u00b7\u2219]")


def clean_description(text):
    """Like clean_text, but keeps line breaks and bullet structure instead of
    collapsing everything to one run-on line \u2014 the frontend's inline preview
    relies on paragraph/bullet boundaries to split descriptions into sections."""
    if not text:
        return None
    text = text.replace("\u21b3", "")
    text = re.sub(r"\*+|`+|~+", "", text)
    text = _BULLET_CHARS_RE.sub("\n- ", text)
    # Normalize smart punctuation before the ASCII strip below drops it \u2014
    # otherwise "you're"/"don't" silently lose their apostrophe entirely.
    text = (text.replace("\u2018", "'").replace("\u2019", "'")
                .replace("\u201c", '"').replace("\u201d", '"')
                .replace("\u2013", "-").replace("\u2014", "-"))
    text = re.sub(r'[^\x00-\x7F\n]+', "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() or None


_UUID_RE = re.compile(
    r"(?i)(?<![0-9a-f])[0-9a-f]{8}(?:[-\s]?[0-9a-f]{4}){3}[-\s]?[0-9a-f]{12}(?![0-9a-f])"
)
_HEX_ID_RE = re.compile(r"(?i)[0-9a-f]{4,12}")
_LONG_ID_RE = re.compile(r"\b\d{6,}\b")


def clean_company(company) -> str:
    """Drop scraper IDs that leak into company names from ATS feeds."""
    name = _UUID_RE.sub(" ", clean_text(str(company or "")))

    # Some feeds truncate the trailing UUID group, e.g.
    # "The Bay Church Db67e457 8c9f 44bf 8798 30d9f9a7a".
    tokens = name.split()
    start = len(tokens)
    while start > 0 and _HEX_ID_RE.fullmatch(tokens[start - 1]):
        start -= 1
    tail = tokens[start:]
    if len(tail) >= 2 and any(len(token) >= 8 for token in tail):
        name = " ".join(tokens[:start])

    name = _LONG_ID_RE.sub(" ", name)
    return re.sub(r"\s+", " ", name).strip(" -|")


MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


# Sorts last in every days-ago comparison, and _update_database drops these
# rows rather than storing a date it had to invent.
UNKNOWN_DAYS = "999"

def sort_date(date: str) -> str:
    """Normalize any source date into 'days ago' as a string, or UNKNOWN_DAYS."""
    date = str(date).strip(" '\"").strip()
    if not date:
        return UNKNOWN_DAYS

    # Already a plain day count
    if date.isdigit():
        return date

    # ISO dates/timestamps e.g. 2026-07-31T00:00:00+00:00 / ...Z / 2026-07-31
    if re.match(r"^\d{4}-\d{2}-\d{2}", date):
        try:
            dt = datetime.fromisoformat(date.replace("Z", "+00:00"))
            now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
            return str(max(0, (now - dt).days))
        except ValueError:
            pass

    # Relative ages e.g. 3d, 21d, 7mo, 2w
    match = re.fullmatch(r"(\d+)\s*([a-z]+)", date.lower())
    if match:
        val, unit = int(match.group(1)), match.group(2)
        if unit.startswith("d"):
            return str(val)
        if unit.startswith("w"):
            return str(val * 7)
        if unit.startswith("m"):
            return str(val * 30)
        if unit.startswith("h"):
            return "0"
        return UNKNOWN_DAYS

    # Month-day without year e.g. Jul 24 / Sept 03 — infer the year.
    # If it lands more than a week in the future it belongs to last year's cycle.
    match = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})", date)
    if match:
        month = MONTHS.get(match.group(1).lower())
        day = int(match.group(2))
        if month:
            try:
                today = datetime.now()
                dt = datetime(today.year, month, day)
                if (dt - today).days > 7:
                    dt = datetime(today.year - 1, month, day)
                return str(max(0, (today - dt).days))
            except ValueError:
                pass

    return UNKNOWN_DAYS


US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "DC": "District of Columbia",
}
US_STATE_NAMES = {name.lower(): abbr for abbr, name in US_STATES.items()}
US_STATE_ABBR = set(US_STATES.keys())


def _dedupe_location(location):
    """Comparison key for a location string.

    The same listing arrives from two feeds with the location spelled
    differently — "Moses Lake, WA" vs "Moses Lake, Washington", "Cary, NC" vs
    "Cary HQ, NC, States". Deduping on the raw text kept both copies, and only
    the full listings feed carries `category`, so the copy that survived
    untagged looked like a clone of the row above it.
    """
    parts = []
    for i, part in enumerate(re.split(r"[,/]", (location or "").lower())):
        text = re.sub(r"[^a-z0-9\s]", "", part).strip()
        text = re.sub(r"\b(hq|united states|usa|us|america|states)\b", "", text).strip()
        text = re.sub(r"\s+", " ", text)
        if not text:
            continue
        if i and text in US_STATE_NAMES:
            text = US_STATE_NAMES[text].lower()
        parts.append(text)
    return " ".join(parts)

CITY_TO_STATE = {
    "nyc": "NY", "new york": "NY", "sf": "CA", "san francisco": "CA", "la": "CA",
    "los angeles": "CA", "philly": "PA", "washington dc": "DC", "washington d.c.": "DC",
    "st louis": "MO", "new orleans": "LA", "silicon valley": "CA",
}

NON_US_COUNTRIES = [
    ("United Kingdom", ["united kingdom", "uk", "england", "scotland", "wales", "britain", "london", "edinburgh", "manchester", "birmingham"]),
    ("Canada", ["canada", "toronto", "vancouver", "montreal", "ottawa", "calgary", "ontario", "quebec"]),
    ("Germany", ["germany", "berlin", "munich", "hamburg", "stuttgart"]),
    ("India", ["india", "bangalore", "bengaluru", "hyderabad", "mumbai", "pune", "chennai", "gurgaon"]),
    ("Singapore", ["singapore"]),
    ("France", ["france", "paris"]),
    ("Netherlands", ["netherlands", "amsterdam"]),
    ("Switzerland", ["switzerland", "zurich", "geneva"]),
    ("Ireland", ["ireland", "dublin"]),
    ("Australia", ["australia", "sydney", "melbourne", "canberra", "perth"]),
    ("Japan", ["japan", "tokyo", "osaka"]),
    ("Mexico", ["mexico", "mexico city"]),
    ("China", ["china", "hong kong", "shanghai", "beijing", "shenzhen"]),
    ("UAE", ["uae", "dubai", "abu dhabi"]),
    ("Brazil", ["brazil", "sao paulo", "são paulo"]),
    ("Spain", ["spain", "madrid", "barcelona"]),
    ("Italy", ["italy", "milan", "rome"]),
    ("Poland", ["poland", "warsaw", "krakow"]),
    ("Sweden", ["sweden", "stockholm"]),
    ("South Korea", ["south korea", "seoul"]),
    ("Israel", ["israel", "tel aviv"]),
]

US_MARKERS = ["united states", "usa", "u.s.a.", "america", "states"]

#: Cheap ATS guess from the apply URL, so agent feeds know the adapter without
#: resolving the link again. Mirrors the agent's applier/detect.py URL patterns.
ATS_URL_PATTERNS = (
    ("greenhouse", r"greenhouse\.io|gh_jid="),
    ("lever", r"jobs\.lever\.co"),
    ("ashby", r"jobs\.ashbyhq\.com"),
    ("workday", r"myworkdayjobs|workday\.com"),
    ("workable", r"apply\.workable\.com"),
    ("icims", r"icims\.com"),
    ("smartrecruiters", r"smartrecruiters\.com"),
    ("recruitee", r"recruitee\.com"),
    ("teamtailor", r"teamtailor\.com"),
    ("bamboohr", r"bamboohr\.com"),
    ("successfactors", r"successfactors|sap\.cloud"),
    ("avature", r"avature\.net"),
    ("tal", r"tal\.net"),
)


def ats_of(url):
    for ats_id, pat in ATS_URL_PATTERNS:
        if re.search(pat, url, re.I):
            return ats_id
    return ""


def is_us_only(location: str) -> bool:
    lower = (location or "").strip().lower()
    if not lower:
        return True

    for _, keywords in NON_US_COUNTRIES:
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", lower):
                return False

    for marker in US_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", lower):
            return True

    tokens = re.split(r"[;,\n/\-]", lower)
    for token in tokens:
        token = token.strip()
        if token.upper() in US_STATE_ABBR or token in US_STATE_NAMES or token in CITY_TO_STATE:
            return True

    return True


def scrape_simplify_readme(url, job_type, season):
    response = requests.get(url, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} while fetching {url}")

    soup = BeautifulSoup(response.text, "html.parser")
    jobs = []
    last_company = ""

    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if not cells:
                continue
            raw_company = clean_text(cells[0].get_text(strip=True))
            company = clean_company(raw_company)
            if raw_company == "":
                company = last_company
            elif company:
                last_company = company
            if not company:
                continue

            jobs.append({
                "company":  company,
                "role":     clean_text(cells[1].get_text(strip=True)),
                "location": clean_text(cells[2].get_text(separator=", ", strip=True)),
                "date":     clean_text(cells[-1].get_text(strip=True)),
                "link":     cells[-2].find("a")["href"] if cells[-2].find("a") else "N/A",
                "type":     job_type,
                "season":   season,
                "ats":      ats_of(cells[-2].find("a")["href"]) if cells[-2].find("a") else "",
            })

    if not jobs:
        raise RuntimeError(f"No rows found in {url}")
    print(f"  {len(jobs)} rows from {job_type} ({season})")
    return jobs


def scrape_markdown_readme(url, job_type, season):
    """Parser for repos that use pure Markdown pipe tables (e.g. vanshb03)."""
    response = requests.get(url, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} while fetching {url}")

    jobs = []
    last_company = ""
    in_table = False

    for line in response.text.splitlines():
        stripped = line.strip()

        # Detect table boundaries
        if not stripped.startswith("|"):
            in_table = False
            continue

        # Skip header and separator rows
        if re.match(r"^\|\s*[-:]+\s*\|", stripped) or re.match(r"^\|\s*Company\s*\|", stripped, re.IGNORECASE):
            in_table = True
            continue

        if not in_table and "|" in stripped:
            in_table = True

        cells = [c.strip() for c in stripped.split("|")[1:-1]]
        if len(cells) < 5:
            continue

        # Company — strip HTML tags and emoji flags
        raw_company = clean_text(re.sub(r"<[^>]+>", "", cells[0]).strip())
        company = clean_company(raw_company)
        if not raw_company:
            company = last_company
        elif company:
            last_company = company

        # Role — strip HTML and sponsorship emoji
        raw_role = re.sub(r"<[^>]+>", "", cells[1]).strip()
        role = clean_text(raw_role)

        # Location — normalize <br>/<br/>/</br> variants to ", " first, then drop
        # <details><summary>**N locations**</summary> chips, strip remaining HTML/markdown
        raw_location = re.sub(r"(?i)</?\s*br\s*/?>", ", ", cells[2])
        raw_location = re.sub(r"(?is)<summary>.*?</summary>", "", raw_location)
        raw_location = re.sub(r"<[^>]+>", "", raw_location)
        # Collapse leftover newlines that survived tag stripping
        raw_location = re.sub(r"\s*\n\s*", ", ", raw_location)
        location = clean_text(raw_location)
        location = re.sub(r"\s*,\s*(,\s*)+", ", ", location).strip(" ,")

        # Link — extract href from the last anchor cell (column order varies
        # across sources: vanshb03 = ...|Apply|Date, speedyapply = ...|Salary|Posting|Age)
        link = ""
        for cell in reversed(cells):
            link_match = re.search(r'href="([^"]+)"', cell)
            if link_match:
                link = link_match.group(1)
                break
        if not link:
            # Closed listing (🔒) or no link — skip
            continue

        # Date — last cell, strip HTML
        raw_date = re.sub(r"<[^>]+>", "", cells[-1]).strip()
        date = clean_text(raw_date)

        if not company or not role:
            continue

        jobs.append({
            "company":  company,
            "role":     role,
            "location": location,
            "date":     date,
            "link":     link,
            "type":     job_type,
            "season":   season,
            "ats":      ats_of(link),
        })

    if not jobs:
        raise RuntimeError(f"No rows found in {url}")
    print(f"  {len(jobs)} rows from {job_type} ({season}) [markdown]")
    return jobs


def scrape_searchtern_listings(url):
    response = requests.get(url, timeout=30)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} while fetching {url}")

    listings = response.json()
    jobs = []
    for job in listings:
        company = clean_company(job.get("company", ""))
        if not company:
            continue
        jt = job.get("job_type", "internship")
        if jt in ("new_grad", "new-grad"):
            jt = "newgrad"
        link = job.get("link")
        if not link or not str(link).startswith(("http://", "https://")):
            continue
        description = job.get("description")
        jobs.append({
            "company":  company,
            "role":     clean_text(str(job.get("role", ""))),
            "location": clean_text(str(job.get("location", ""))),
            "date":     str(job.get("date", "")).strip(),
            "link":     link,
            "type":     jt if jt in ("internship", "newgrad") else "internship",
            "season":   "searchtern",
            "ats":      ats_of(link),
            "description": clean_description(str(description)) if description else None,
            "category": clean_text(str(job.get("category", ""))),
            "visa_sponsor": str(job.get("visa_sponsor", "")).strip().lower() == "true",
        })

    if not jobs:
        raise RuntimeError(f"No rows found in {url}")
    print(f"  {len(jobs)} rows from SearchTern-Listings")
    return jobs


def dedupe_jobs(all_jobs):
    """Keep one row per listing, merging what the feeds each know.

    Same role from a CS-only feed and the full listings feed: the location is
    spelled differently often enough that a raw-text key kept both copies, and
    the copy without `category` looked like a clone of the row above it.
    """
    seen = {}
    deduped = []
    for job in all_jobs:
        key = (job["company"].lower(), job["role"].lower(), _dedupe_location(job["location"]))
        existing = seen.get(key)
        if existing is not None:
            # Keep the first row (its link is the canonical one the board shows)
            # but borrow whatever only the duplicate knows, so a merge never
            # loses data: the category, a real date over an unreadable one, the
            # description, or visa sponsorship.
            if job.get("category") and not existing.get("category"):
                existing["category"] = job["category"]
            if job.get("visa_sponsor"):
                existing["visa_sponsor"] = True
            if job.get("description") and not existing.get("description"):
                existing["description"] = job["description"]
            if existing.get("date") in (UNKNOWN_DAYS, "", None) and job.get("date"):
                existing["date"] = sort_date(job["date"])
            continue
        job["date"] = sort_date(job["date"])
        seen[key] = job
        deduped.append(job)
    return deduped


def update_database():
    if not _update_lock.acquire(blocking=False):
        return None
    lock_conn = None
    try:
        lock_conn = psycopg2.connect(DATABASE_URL, connect_timeout=30)
        lock_cursor = lock_conn.cursor()
        lock_cursor.execute("SELECT pg_try_advisory_lock(%s)", (_SCRAPE_ADVISORY_LOCK_ID,))
        if not lock_cursor.fetchone()[0]:
            return None
        lock_conn.commit()
        return _update_database()
    finally:
        try:
            if lock_conn is not None:
                lock_conn.close()
        finally:
            _update_lock.release()


def _update_database():
    all_jobs = []

    print("Scraping SimplifyJobs READMEs...")
    for source in SIMPLIFY_SOURCES:
        all_jobs.extend(scrape_simplify_readme(source["url"], source["type"], source["season"]))

    print("Scraping Markdown READMEs...")
    for source in MARKDOWN_SOURCES:
        all_jobs.extend(scrape_markdown_readme(source["url"], source["type"], source["season"]))

    print("Scraping SearchTern-Listings...")
    all_jobs.extend(scrape_searchtern_listings(SEARCHTERN_LISTINGS_URL))

    if not all_jobs:
        raise RuntimeError("No listings scraped")

    deduped = dedupe_jobs(all_jobs)

    print(f"Total after dedup: {len(deduped)}")

    valid_link = [job for job in deduped if (l := str(job.get("link") or "").strip()) and not re.match(r"^n/?a$", l, re.I)]
    dropped_links = len(deduped) - len(valid_link)
    if dropped_links:
        print(f"Removed {dropped_links} listings with empty/N/A links")
    print(f"Listings with valid links: {len(valid_link)}")

    us_jobs = [job for job in valid_link if is_us_only(job["location"])]
    filtered = len(valid_link) - len(us_jobs)
    if filtered:
        print(f"Removed {filtered} non-US listings")
    print(f"US-only listings: {len(us_jobs)}")

    in_range = []
    too_old = 0
    undated = 0
    for job in us_jobs:
        if job["date"] == UNKNOWN_DAYS:
            # sort_date could not read the format. Storing the sentinel would
            # create rows the age purge can never retire, so drop them — but
            # count them, or a source quietly changing its date format looks
            # like the whole source going away.
            undated += 1
            continue
        try:
            days = float(job["date"])
        except (TypeError, ValueError):
            days = -1
        if days >= 0 and days > MAX_AGE_DAYS:
            too_old += 1
        else:
            in_range.append(job)
    if too_old:
        print(f"Removed {too_old} listings older than {MAX_AGE_DAYS} days")
    if undated:
        print(f"WARNING: dropped {undated} listings with an unrecognised date format")
    print(f"Listings within {MAX_AGE_DAYS} days: {len(in_range)}")

    conn = psycopg2.connect(DATABASE_URL, connect_timeout=30)
    try:
        cursor = conn.cursor()
        current_run_time = datetime.now(timezone.utc)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS internships (
                id SERIAL PRIMARY KEY,
                company TEXT,
                role TEXT,
                location TEXT,
                date TEXT,
                link TEXT,
                type TEXT,
                season TEXT,
                ats TEXT,
                description TEXT,
                category TEXT,
                visa_sponsor BOOLEAN DEFAULT FALSE,
                last_seen_at TIMESTAMPTZ DEFAULT NOW(),
                CONSTRAINT internships_unique_job UNIQUE (company, role, location, link)
            )
        """)

        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS type TEXT")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS season TEXT")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS ats TEXT")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS description TEXT")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS category TEXT")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS visa_sponsor BOOLEAN DEFAULT FALSE")
        cursor.execute("ALTER TABLE internships ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ DEFAULT NOW()")

        cursor.execute("""
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = %s AND conrelid = 'internships'::regclass
        """, ("internships_unique_job",))
        constraint = cursor.fetchone()
        constraint_sql = re.sub(r"\s+", "", (constraint[0] if constraint else "")).lower()
        if constraint_sql != "unique(company,role,location,link)":
            if constraint:
                cursor.execute("ALTER TABLE internships DROP CONSTRAINT internships_unique_job")
            cursor.execute("""
                DELETE FROM internships a
                USING internships b
                WHERE a.id > b.id
                  AND a.company = b.company AND a.role = b.role
                  AND a.location = b.location AND a.link = b.link
            """)
            cursor.execute("""
                ALTER TABLE internships
                ADD CONSTRAINT internships_unique_job UNIQUE (company, role, location, link)
            """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_last_seen ON internships(last_seen_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_internships_date ON internships(date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_internships_role ON internships(role)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_internships_location ON internships(location)")

        # Health checks need the last successful run, not the last row that
        # happened to change. Keeping this tiny marker avoids touching every
        # listing just to prove the scraper is alive.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS scrape_runs (
                id BIGSERIAL PRIMARY KEY,
                ran_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        listing_count = len(in_range)
        del all_jobs, deduped, valid_link, us_jobs

        # Ids are SERIAL and never reused, so every delete below kills a public
        # /jobs/<id> URL forever. Remember what we removed so the API can answer
        # 410 Gone instead of pretending the id never existed.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS pruned_job_ids (
                id BIGINT PRIMARY KEY,
                pruned_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        # Purge existing rows older than the age cap (numeric dates only)
        cursor.execute(
            r"""
            WITH gone AS (
                DELETE FROM internships
                WHERE date ~ '^[0-9]+(\.[0-9]+)?$' AND date::numeric > %s
                RETURNING id
            )
            INSERT INTO pruned_job_ids (id) SELECT id FROM gone
            ON CONFLICT (id) DO NOTHING
            """,
            (MAX_AGE_DAYS,),
        )

        # The current run's keys, used to close rows that disappeared from
        # every source. This is deliberately separate from last_seen_at, which
        # now changes only when a row actually changes.
        cursor.execute("""
            CREATE TEMP TABLE scrape_seen (
                company TEXT,
                role TEXT,
                location TEXT,
                link TEXT
            ) ON COMMIT DROP
        """)
        execute_values(
            cursor,
            "INSERT INTO scrape_seen (company, role, location, link) VALUES %s",
            (
                (job["company"], job["role"], job["location"], job["link"])
                for job in in_range
            ),
            page_size=1000,
        )
        cursor.execute("ANALYZE scrape_seen")

        execute_values(
            cursor,
            _UPSERT_SQL,
            (
                (job["company"], job["role"], job["location"], job["date"], job["link"], job["type"], job["season"], job.get("ats", ""), job.get("description"), job.get("category"), bool(job.get("visa_sponsor")), current_run_time)
                for job in in_range
            ),
            page_size=1000,
        )
        del in_range

        cursor.execute(_PRUNE_MISSING_SQL)

        cursor.execute("INSERT INTO scrape_runs (ran_at) VALUES (%s)", (current_run_time,))

        # Ids older than the age cap are indistinguishable from ids we never had,
        # so keeping them longer only grows the table.
        cursor.execute("DELETE FROM pruned_job_ids WHERE pruned_at < now() - interval '90 days'")

        conn.commit()
        return f"Done! {listing_count} listings seen."
    finally:
        conn.close()


if __name__ == "__main__":
    print(update_database())