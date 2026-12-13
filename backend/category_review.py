"""Build a review sheet for inferred categories, then score it.

Coverage alone is not evidence. This samples listings across every inferred
label (and the blank bucket), writes a CSV for a human to mark, and scores the
verdicts. The reviewer must be someone other than the rule author for the
precision number to count as independent validation.

    python category_review.py --feed /tmp/shard0.gz --out /tmp/review.csv
    # fill the verdict column: correct | wrong | blank-correct | blank-wrong
    python category_review.py --score /tmp/review.csv --json
"""

from __future__ import annotations

import argparse
import csv
import json
import random

import categories
from quality_report import read_rows

VERDICTS = ("correct", "wrong", "blank-correct", "blank-wrong")


def inferred(row: dict) -> str:
    result = categories.infer_category(str(row.get("role", "")))
    return result[0] if result else ""


def stratified_sample(rows: list[dict], size: int = 60, seed: int = 7) -> list[dict]:
    """Proportional sample over inferred labels plus the blank bucket."""
    buckets: dict[str, list[dict]] = {}
    for row in rows:
        buckets.setdefault(inferred(row), []).append(row)
    rng = random.Random(seed)
    picks: list[dict] = []
    total = len(rows) or 1
    for label in sorted(buckets):
        bucket = buckets[label]
        share = max(1, round(size * len(bucket) / total))
        picks.extend(rng.sample(bucket, min(share, len(bucket))))
    rng.shuffle(picks)
    return picks[:size]


def write_sheet(rows: list[dict], path: str) -> int:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["company", "role", "location", "inferred", "verdict", "notes"])
        for row in rows:
            writer.writerow([
                row.get("company", ""),
                row.get("role", ""),
                row.get("location", ""),
                inferred(row),
                "",
                "",
            ])
    return len(rows)


def score_sheet(path: str) -> dict:
    """Precision over reviewed rows. Recall needs a complete gold set."""
    reviewed = labelled_correct = labelled_wrong = blank_correct = blank_wrong = 0
    errors = []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            verdict = (row.get("verdict") or "").strip().lower()
            if verdict not in VERDICTS:
                continue
            reviewed += 1
            label = (row.get("inferred") or "").strip()
            if label and verdict == "correct":
                labelled_correct += 1
            elif label and verdict == "wrong":
                labelled_wrong += 1
            elif not label and verdict == "blank-correct":
                blank_correct += 1
            else:
                blank_wrong += 1
                errors.append({"role": row.get("role"), "inferred": label, "verdict": verdict})
    labelled = labelled_correct + labelled_wrong
    return {
        "reviewed": reviewed,
        "labelled": labelled,
        "blank": blank_correct + blank_wrong,
        "precision": round(labelled_correct / labelled, 4) if labelled else None,
        "false_positives": labelled_wrong,
        "false_negatives": blank_wrong,
        "errors": errors,
        "note": "precision only; recall requires a fully labelled gold set",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--feed", help="feed file to sample")
    parser.add_argument("--out", help="write the review sheet here")
    parser.add_argument("--score", help="score a filled-in review sheet")
    parser.add_argument("--size", type=int, default=60)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.score:
        result = score_sheet(args.score)
        print(json.dumps(result, indent=2) if args.json else result)
        return 0
    if not (args.feed and args.out):
        parser.error("--feed and --out are required unless --score is used")
    rows = stratified_sample(read_rows(args.feed), args.size, args.seed)
    count = write_sheet(rows, args.out)
    print(f"wrote {count} rows to {args.out}")
    if not args.json:
        print("fill the verdict column with: " + ", ".join(VERDICTS))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
