"""Read-only data-quality report for a listings feed.

Answers one question before a feed is accepted: how many of these rows could we
actually publish, and what does the rest look like?

    python quality_report.py --feed /path/to/searchtern.json.gz

Reads a local file only. No database connection, no network call, no writes —
so it is safe to run against a freshly downloaded feed before any ingestion.
Exit status is 0 for a successful report; pass --strict to fail when the
publishable count drops below --min-publishable.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import io
import json
import sys
from datetime import datetime, timezone

import categories
from scraper import MAX_AGE_DAYS, UNKNOWN_DAYS, sort_date

REQUIRED = ("company", "role", "location", "link", "date")

# Publication gates. A feed is not accepted just because it parsed: if it lost
# most of its rows, or half of them lost their link, the board would silently
# shrink. These defaults are thresholds to review, not tuned guarantees.
DEFAULT_GATES = {
    "min_unique": 100_000,
    "min_publishable": 10_000,
    "max_missing_link_pct": 15.0,
    "max_expired_pct": 30.0,
}


def evaluate_gates(report: dict, gates: dict | None = None) -> dict:
    """Return whether a report clears the publication gates, and why not."""
    thresholds = {**DEFAULT_GATES, **(gates or {})}
    total = report.get("rows") or 0
    failures = []
    if report.get("unique_rows", 0) < thresholds["min_unique"]:
        failures.append(f"unique rows {report.get('unique_rows')} < {thresholds['min_unique']}")
    if report.get("publishable", 0) < thresholds["min_publishable"]:
        failures.append(f"publishable rows {report.get('publishable')} < {thresholds['min_publishable']}")
    if total:
        missing_link_pct = 100.0 * report.get("missing", {}).get("link", 0) / total
        expired_pct = 100.0 * report.get("expired", 0) / total
        if missing_link_pct > thresholds["max_missing_link_pct"]:
            failures.append(
                f"missing links {missing_link_pct:.1f}% > {thresholds['max_missing_link_pct']}%"
            )
        if expired_pct > thresholds["max_expired_pct"]:
            failures.append(f"expired rows {expired_pct:.1f}% > {thresholds['max_expired_pct']}%")
    return {"passed": not failures, "failures": failures, "thresholds": thresholds}


def compare_rows(rows: list[dict], baseline_rows: list[dict]) -> dict:
    """New / removed / retained listings against an earlier feed file."""
    current = {_key(row) for row in rows}
    baseline = {_key(row) for row in baseline_rows}
    return {
        "baseline_rows": len(baseline_rows),
        "new": len(current - baseline),
        "removed": len(baseline - current),
        "retained": len(current & baseline),
    }


def read_rows(path: str) -> list[dict]:
    """Read gzip-ndjson, ndjson, or a JSON array, whichever the file is."""
    with open(path, "rb") as handle:
        raw = handle.read()
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            raw = gz.read()
    text = raw.decode("utf-8").strip()
    if not text:
        return []
    if text[0] == "[":
        rows = json.loads(text)
        return [row for row in rows if isinstance(row, dict)]
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _key(row: dict) -> tuple:
    return (
        str(row.get("company", "")).strip().lower(),
        str(row.get("role", "")).strip().lower(),
        str(row.get("location", "")).strip().lower(),
        str(row.get("link", "")).strip().lower(),
    )


def _content_key(row: dict) -> tuple:
    """Same listing from two feeds differs only by link and location spelling."""
    return (
        str(row.get("company", "")).strip().lower(),
        str(row.get("role", "")).strip().lower(),
    )


def _is_us(row: dict) -> bool:
    iso = str(row.get("country_iso", "")).strip().upper()
    if iso:
        return iso == "US"
    location = str(row.get("location", "")).lower()
    return bool(location) and not any(
        marker in location
        for marker in ("canada", "united kingdom", "india", "germany", "france", "australia")
    )


def _age_days(row: dict) -> int | None:
    """Days since posting, or None when the date cannot be read."""
    normalized = sort_date(str(row.get("date", "")))
    if normalized == UNKNOWN_DAYS:
        return None
    try:
        return int(normalized)
    except (TypeError, ValueError):
        return None


def build_report(rows: list[dict]) -> dict:
    total = len(rows)
    keys = collections.Counter(_key(row) for row in rows)
    content = collections.Counter(_content_key(row) for row in rows)

    missing = {field: sum(1 for row in rows if not str(row.get(field, "")).strip()) for field in REQUIRED}
    bad_links = sum(1 for row in rows if str(row.get("link", "")).strip() and not str(row["link"]).startswith(("http://", "https://")))

    ages = [_age_days(row) for row in rows]
    unknown_date = sum(1 for age in ages if age is None)
    expired = sum(1 for age in ages if age is not None and age > MAX_AGE_DAYS)

    us_rows = [row for row in rows if _is_us(row)]
    inferable = sum(1 for row in rows if categories.infer_category(str(row.get("role", ""))))

    publishable = 0
    for row, age in zip(rows, ages):
        if not str(row.get("company", "")).strip() or not str(row.get("role", "")).strip():
            continue
        link = str(row.get("link", "")).strip()
        if not link.startswith(("http://", "https://")):
            continue
        if not _is_us(row) or age is None or age > MAX_AGE_DAYS:
            continue
        publishable += 1

    return {
        "rows": total,
        "unique_rows": len(keys),
        "duplicate_rows": sum(count - 1 for count in keys.values() if count > 1),
        "content_groups": len(content),
        "cross_feed_clones": sum(1 for count in content.values() if count > 1),
        "missing": missing,
        "bad_links": bad_links,
        "expired": expired,
        "unknown_date": unknown_date,
        "us_rows": len(us_rows),
        "non_us_rows": total - len(us_rows),
        "category_present": sum(1 for row in rows if str(row.get("category", "")).strip()),
        "category_inferable": inferable,
        "category_blank": total - inferable,
        "publishable": publishable,
        "publishable_share": round(publishable / total, 4) if total else 0.0,
    }


def format_report(report: dict) -> str:
    width = 26
    labels = [
        ("rows", "source rows"),
        ("unique_rows", "unique (company/role/location/link)"),
        ("duplicate_rows", "duplicate rows"),
        ("cross_feed_clones", "same role in >1 row"),
        ("us_rows", "US rows"),
        ("non_us_rows", "non-US rows"),
        ("category_present", "rows with a source category"),
        ("category_inferable", "rows a rule can label"),
        ("category_blank", "rows that stay blank"),
        ("expired", f"older than {MAX_AGE_DAYS} days"),
        ("unknown_date", "unreadable date"),
        ("bad_links", "non-http links"),
        ("publishable", "publishable rows"),
    ]
    lines = ["Listing feed quality report", ""]
    for key, label in labels:
        lines.append(f"  {label:<{width}} {report[key]}")
    lines.append(f"  {'publishable share':<{width}} {report['publishable_share']:.1%}")
    blank = {field: count for field, count in report["missing"].items() if count}
    lines.append("")
    lines.append("  missing required fields: " + (", ".join(f"{k}={v}" for k, v in blank.items()) or "none"))
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--feed", required=True, help="local feed file: .json, .jsonl, or .json.gz")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any publication gate fails")
    parser.add_argument("--compare", help="earlier feed file; adds new/removed/retained counts")
    parser.add_argument("--min-publishable", type=int, default=DEFAULT_GATES["min_publishable"])
    parser.add_argument("--min-unique", type=int, default=DEFAULT_GATES["min_unique"])
    parser.add_argument("--max-missing-link-pct", type=float, default=DEFAULT_GATES["max_missing_link_pct"])
    parser.add_argument("--max-expired-pct", type=float, default=DEFAULT_GATES["max_expired_pct"])
    args = parser.parse_args(argv)

    rows = read_rows(args.feed)
    report = build_report(rows)
    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    if args.compare:
        report["comparison"] = compare_rows(rows, read_rows(args.compare))

    gates = evaluate_gates(report, {
        "min_unique": args.min_unique,
        "min_publishable": args.min_publishable,
        "max_missing_link_pct": args.max_missing_link_pct,
        "max_expired_pct": args.max_expired_pct,
    })
    report["gates"] = gates

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
        if report.get("comparison"):
            comparison = report["comparison"]
            print(
                "  " + ", ".join(f"{key}={comparison[key]}" for key in ("new", "removed", "retained"))
            )
        print("  gates: " + ("pass" if gates["passed"] else "; ".join(gates["failures"])))
    if args.strict and not gates["passed"]:
        print(f"\nFAIL: {', '.join(gates['failures'])}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
