"""Tests for the category review sheet and its precision arithmetic."""

import csv
import tempfile
import unittest

import category_review


def row(role, company="Acme"):
    return {"company": company, "role": role, "location": "Austin, TX"}


class SampleTests(unittest.TestCase):
    def test_sample_is_deterministic_and_covers_blank_roles(self):
        rows = [row("Software Engineer Intern") for _ in range(10)] + [row("Business Analyst Intern") for _ in range(10)]
        first = category_review.stratified_sample(rows, 6, seed=3)
        second = category_review.stratified_sample(rows, 6, seed=3)
        self.assertEqual([r["role"] for r in first], [r["role"] for r in second])
        self.assertEqual({category_review.inferred(r) for r in first}, {"Software Engineering", ""})


class ScoreTests(unittest.TestCase):
    def test_precision_counts_only_reviewed_rows(self):
        rows = [
            {"role": "a", "inferred": "Data/ML/AI", "verdict": "correct"},
            {"role": "b", "inferred": "Data/ML/AI", "verdict": "wrong"},
            {"role": "c", "inferred": "", "verdict": "blank-correct"},
            {"role": "d", "inferred": "", "verdict": "blank-wrong"},
            {"role": "e", "inferred": "Software Engineering", "verdict": ""},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["company", "role", "location", "inferred", "verdict", "notes"])
            writer.writeheader()
            writer.writerows(rows)
            path = handle.name
        result = category_review.score_sheet(path)
        self.assertEqual(result["reviewed"], 4)
        self.assertEqual(result["precision"], 0.5)
        self.assertEqual(result["false_positives"], 1)
        self.assertEqual(result["false_negatives"], 1)


if __name__ == "__main__":
    unittest.main()
