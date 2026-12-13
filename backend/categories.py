"""Conservative category inference for listings whose feed carries none.

The published feed has no `category` column, so every listing would show a
blank tag. Guessing loosely is worse than showing nothing: a wrong department
label misleads people who filter on it. So a row is only classified when its
role title matches exactly one known family, and ambiguous titles stay blank.

Inferred labels are always reported as inferred — the caller stores them apart
from source-provided categories, never overwriting real data with a guess.
"""

from __future__ import annotations

import re

# Strong, unambiguous signals only. A title has to hit one family to be labelled.
RULES = {
    "Software Engineering": re.compile(
        r"\b(software|swe|sde|full[- ]?stack|front[- ]?end|back[- ]?end|"
        r"android|ios|mobile|web|platform|api|distributed systems|compiler|"
        r"gameplay|graphics)\b",
        re.I,
    ),
    # Bare "ai" was too loose: it labelled "AI Growth Ops Intern" as Data/ML/AI.
    # A review sample caught it, so the token now needs a technical noun.
    "Data/ML/AI": re.compile(
        r"\b(machine learning|deep learning|ml|genai|artificial intelligence|llm|"
        r"ai (?:engineer|engineering|researcher|research|scientist|intern|developer|specialist)|"
        r"nlp|computer vision|data scien\w*|data engineer\w*|data analy\w*|"
        r"data and analy\w*|analytics engineer|business intelligence)\b",
        re.I,
    ),
    "Cybersecurity": re.compile(
        r"\b(cyber\w*|security|infosec|soc analyst|penetration|appsec|"
        r"threat|vulnerability)\b",
        re.I,
    ),
    "DevOps/SRE": re.compile(
        r"\b(devops|sre|site reliability|infrastructure|cloud engineer|"
        r"kubernetes|observability)\b",
        re.I,
    ),
    "Hardware/Embedded": re.compile(
        r"\b(embedded|firmware|hardware|fpga|asic|electrical|mechatron\w*|"
        r"robotics|semiconductor|rf engineer)\b",
        re.I,
    ),
    "Product/Design": re.compile(
        r"\b(product manager|product owner|product design\w*|ux|ui|"
        r"user experience|interaction design\w*|graphic design\w*)\b",
        re.I,
    ),
    "Finance/Quant": re.compile(
        r"\b(quant\w*|trading|trader|investment banking|equity research|"
        r"finance|financial analyst|actuar\w*)\b",
        re.I,
    ),
    # Bare "scientist" is deliberately absent: "Data Scientist" already belongs
    # to Data/ML/AI, and matching both families would blank a clear title.
    "Research/Science": re.compile(
        r"\b(research scientist|research engineer|research intern|research|"
        r"postdoc\w*|laborator\w*)\b",
        re.I,
    ),
    "Operations/Supply": re.compile(
        r"\b(supply chain|logistics|operations analyst|operations intern|"
        r"warehouse|procurement|manufacturing engineer)\b",
        re.I,
    ),
    "Sales/Business Dev": re.compile(
        r"\b(sales|business development|account executive|account manager|"
        r"partner manager)\b",
        re.I,
    ),
    "Marketing/Comms": re.compile(
        r"\b(marketing|communications|content|brand|social media|copywrit\w*|"
        r"public relations)\b",
        re.I,
    ),
    "Accounting": re.compile(r"\b(accounting|accountant|auditor|audit|tax)\b", re.I),
}

# A label also needs the title to name the discipline, not just brush past a
# keyword. "Analytics Intern" and "Operations Associate" are too vague to place,
# so they stay blank rather than being filed into a department they may not
# belong to.
SPECIFIC = {
    "Software Engineering": r"\b(software|swe|sde|full[- ]?stack|front[- ]?end|back[- ]?end|android|ios|mobile|web|platform|api|compiler|graphics|gameplay)\b",
    "Data/ML/AI": r"\b(machine learning|deep learning|data scien\w*|data engineer\w*|data analy\w*|data|analytics|ai|ml|llm|nlp|computer vision|business intelligence)\b",
    "Cybersecurity": r"\b(cyber\w*|security)\b",
    "DevOps/SRE": r"\b(devops|sre|site reliability|infrastructure|cloud)\b",
    "Hardware/Embedded": r"\b(embedded|firmware|hardware|fpga|asic|electrical|robotics)\b",
    "Product/Design": r"\b(product|ux|user experience|design)\b",
    "Finance/Quant": r"\b(quant\w*|trading|finance|financial|investment|actuar\w*)\b",
    "Research/Science": r"\b(research|postdoc\w*)\b",
    "Operations/Supply": r"\b(supply chain|logistics|operations|warehouse|procurement)\b",
    "Sales/Business Dev": r"\b(sales|business development|account executive)\b",
    "Marketing/Comms": r"\b(marketing|communications|brand|content|social media|public relations)\b",
    "Accounting": r"\b(accounting|auditor|tax)\b",
}


def infer_category(role: str, description: str = "") -> tuple[str, str] | None:
    """Return ``(category, confidence)`` or ``None`` when nothing certain fits.

    Only the role title is used. Descriptions are generated marketing blurbs in
    this feed ("Internship opening: ..."), so matching on them classifies the
    template, not the job.
    """
    title = re.sub(r"\s+", " ", str(role or "")).strip()
    if not title:
        return None

    matches = [category for category, pattern in RULES.items() if pattern.search(title)]
    if len(matches) != 1:
        return None

    category = matches[0]
    if not re.search(SPECIFIC[category], title, re.I):
        return None
    return category, "medium"


def coverage(rows) -> dict:
    """Measure how many rows can be labelled, without inventing labels."""
    labelled = unlabelled = 0
    for row in rows:
        if infer_category(row.get("role", "")):
            labelled += 1
        else:
            unlabelled += 1
    total = labelled + unlabelled
    return {
        "rows": total,
        "labelled": labelled,
        "unlabelled": unlabelled,
        "coverage": round(labelled / total, 4) if total else 0.0,
    }
