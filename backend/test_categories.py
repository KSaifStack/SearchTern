"""Tests for conservative category inference. Blank beats wrong."""

import unittest

import categories


class InferCategoryTests(unittest.TestCase):
    def test_clear_software_titles(self):
        for role in ("Software Engineer Intern", "Full Stack Developer", "iOS Engineer, New Grad"):
            self.assertEqual(categories.infer_category(role)[0], "Software Engineering", role)

    def test_clear_data_titles(self):
        for role in ("Machine Learning Intern", "Data Scientist, New Grad", "NLP Engineer"):
            self.assertEqual(categories.infer_category(role)[0], "Data/ML/AI", role)

    def test_security_title(self):
        self.assertEqual(categories.infer_category("Cyber Security Intern")[0], "Cybersecurity")

    def test_ambiguous_title_stays_blank(self):
        # Matches both the data and the security families: no honest answer.
        self.assertIsNone(categories.infer_category("ML Security Intern"))

    def test_generic_title_without_a_discipline_stays_blank(self):
        self.assertIsNone(categories.infer_category("Business Analyst Intern"))
        self.assertIsNone(categories.infer_category("Operations Associate"))
        self.assertIsNone(categories.infer_category("Analytics Intern"))

    def test_unknown_and_empty_titles_stay_blank(self):
        self.assertIsNone(categories.infer_category("Office Team Member"))
        self.assertIsNone(categories.infer_category(""))
        self.assertIsNone(categories.infer_category("   "))

    def test_warehouse_role_is_operations(self):
        self.assertEqual(categories.infer_category("Warehouse Team Member")[0], "Operations/Supply")

    def test_category_strings_match_the_app_vocabulary(self):
        known = {
            "Software Engineering", "Data/ML/AI", "Cybersecurity", "DevOps/SRE",
            "Hardware/Embedded", "Product/Design", "Finance/Quant", "Research/Science",
            "Operations/Supply", "Sales/Business Dev", "Marketing/Comms", "Accounting",
        }
        self.assertEqual(set(categories.RULES), known)

    def test_reviewed_roles(self):
        # Cases called out for review. "None" is a deliberate answer, not a gap:
        # a wrong department label is worse than no label.
        expected = {
            "ML Security Intern": None,
            "Analytics Intern": None,
            "Business Analyst Intern": None,
            "Data Scientist": "Data/ML/AI",
            "Research Scientist": "Research/Science",
            "Software Engineer": "Software Engineering",
            "Hardware Engineer": "Hardware/Embedded",
            "Product Manager": "Product/Design",
            "Cybersecurity Analyst": "Cybersecurity",
            "Finance Analyst": "Finance/Quant",
            "Operations Intern": "Operations/Supply",
            "Mechanical Engineer": None,
        }
        for role, category in expected.items():
            result = categories.infer_category(role)
            self.assertEqual(result[0] if result else None, category, role)

    def test_discovered_review_errors(self):
        # Found in the stratified review sheet: a plain data-and-analytics
        # title was left blank. Ambiguous engineering mixes stay blank on
        # purpose, so the case is pinned here rather than silently widened.
        self.assertEqual(categories.infer_category("Business New Grad - Data and Analytics")[0], "Data/ML/AI")
        self.assertIsNone(categories.infer_category("Software Engineer Intern, Embedded Systems"))
        self.assertIsNone(categories.infer_category("Arch Intern, CPU - 2027"))

    def test_bare_ai_does_not_capture_non_technical_roles(self):
        self.assertIsNone(categories.infer_category("AI Growth Ops Intern"))
        self.assertEqual(categories.infer_category("AI Engineer Intern")[0], "Data/ML/AI")

    def test_coverage_counts_both_sides(self):
        rows = [
            {"role": "Software Engineer Intern"},
            {"role": "Warehouse Team Member"},
            {"role": ""},
        ]
        result = categories.coverage(rows)
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["labelled"], 2)
        self.assertEqual(result["unlabelled"], 1)
        self.assertAlmostEqual(result["coverage"], 0.6667, places=4)


if __name__ == "__main__":
    unittest.main()
