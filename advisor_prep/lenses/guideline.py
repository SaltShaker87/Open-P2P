"""Check the day grid against a payer guideline's wording, pasted by the advisor (spec section 10). No AI."""

from __future__ import annotations

import re

from pydantic import BaseModel

from advisor_prep.models import Category, Direction, Fact

CONCEPTS: list[tuple[str, str, set[str], set[Category]]] = [
    (
        "oxygen",
        r"oxygen|hypox|saturation|spo2|o2\b|respiratory (?:distress|failure|support)|bipap|ventilat",
        {"oxygen", "vital_acted_on"},
        set(),
    ),
    ("IV diuretics", r"diure", {"iv_diuretic"}, set()),
    ("IV antibiotics", r"antibiotic|antimicrobial|infection", {"iv_antibiotics"}, set()),
    (
        "IV medication",
        r"\bintravenous|\biv\b|parenteral",
        {
            "iv_diuretic",
            "iv_antibiotics",
            "iv_electrolytes",
            "iv_opioids",
            "iv_medication_other",
            "titrated_drip",
            "alcohol_withdrawal_iv",
        },
        set(),
    ),
    (
        "oral intake",
        r"oral intake|by mouth|\bpo\b|tolerate|dehydrat|nausea|vomit|hydration|fluids",
        {"no_oral_intake", "maintenance_fluids", "iv_fluid_bolus"},
        set(),
    ),
    (
        "vital signs / hemodynamics",
        r"hemodynamic|hypotens|blood pressure|vital sign|tachycard|unstable|shock",
        {"vital_acted_on", "titrated_drip", "iv_fluid_bolus"},
        set(),
    ),
    ("titrated infusion", r"titrat|infusion|drip|vasopressor|pressor", {"titrated_drip"}, set()),
    (
        "electrolytes / labs",
        r"electrolyte|potassium|sodium|magnesium|laborator|lab ",
        {"iv_electrolytes", "lab_acted_on"},
        set(),
    ),
    ("bleeding / transfusion", r"bleed|transfus|hemoglobin|blood product", {"transfusion"}, set()),
    ("cardiac monitoring", r"telemetry|arrhythm|cardiac monitor", {"telemetry"}, set()),
    ("withdrawal", r"withdrawal", {"alcohol_withdrawal_iv"}, set()),
    ("pain control", r"\bpain\b|analges|opioid", {"iv_opioids"}, set()),
    (
        "mental status / safety",
        r"mental status|delirium|confusion|agitat|restrain|sitter",
        {"sitter_restraints"},
        set(),
    ),
    (
        "function / mobility",
        r"function|mobility|ambulat|physical therapy|assist|transfer|rehab",
        set(),
        {Category.FUNCTION},
    ),
]


class CriterionMatch(BaseModel):
    criterion: str
    concepts: list[str]
    days: list[int]
    fact_ids: list[str]


def split_criteria(text: str) -> list[str]:
    parts = re.split(r"\n\s*(?:[-*•]|\d+[.)]|[a-z][.)])\s*|(?<=[.;])\s+(?=[A-Z])|\n{2,}", text.strip())
    return [re.sub(r"\s+", " ", p).strip(" -•*") for p in parts if p and len(p.strip()) > 8]


def check_guideline(text: str, facts: list[Fact]) -> list[CriterionMatch]:
    out = []
    for crit in split_criteria(text):
        low = crit.lower()
        concepts, links, cats = [], set(), set()
        for name, pat, ls, cs in CONCEPTS:
            if re.search(pat, low):
                concepts.append(name)
                links |= ls
                cats |= cs
        matched = [
            f for f in facts if (f.loc_link in links and f.direction == Direction.INPATIENT) or f.category in cats
        ]
        matched.sort(key=lambda f: (f.hospital_day, f.datetime))
        out.append(
            CriterionMatch(
                criterion=crit,
                concepts=concepts,
                days=sorted({f.hospital_day for f in matched}),
                fact_ids=[f.fact_id for f in matched][:30],
            )
        )
    return out
