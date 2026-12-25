"""Tag each fact against the hospital-only care list (spec section 9, pipeline step 5)."""

from __future__ import annotations

import functools
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from advisor_prep.config import care_items
from advisor_prep.models import Direction, Fact, Strength
from advisor_prep.textutil import prefix_match


def _fact_text(f: Fact) -> str:
    return " ".join([f.statement, f.quote, str(f.exact_value.get("medication", ""))])


def _own_text(f: Fact) -> str:
    """The fact itself, without the rest of its quoted sentence (which may mention other drugs)."""
    keys = ("medication", "fluid", "device", "waiting_for", "safety", "symptom", "finding", "diagnosis")
    return " ".join([f.statement, *(str(f.exact_value.get(k, "")) for k in keys)])


def _value_match(f: Fact, want: dict[str, Any]) -> bool:
    return all(f.exact_value.get(k) == v for k, v in want.items())


def _matches(item: dict[str, Any], f: Fact, case_has: Callable[[tuple[str, ...]], bool]) -> bool:
    if f.category.value not in item.get("categories", []):
        return False
    if "route" in item and str(f.exact_value.get("route", "")).upper() != str(item["route"]).upper():
        return False
    if "continuous" in item and bool(f.exact_value.get("continuous")) != bool(item["continuous"]):
        return False
    if "value" in item and not _value_match(f, item["value"]):
        return False
    terms = item.get("terms")
    if terms and not prefix_match(_own_text(f), [str(t) for t in terms]):
        return False
    req = item.get("requires_case_terms")
    return not (req and not case_has(tuple(str(t) for t in req)))


def classify_facts(
    facts: list[Fact],
    items: list[dict[str, Any]] | None = None,
    doc_text_by_day: dict[int, str] | None = None,
) -> list[Fact]:
    """doc_text_by_day: full note text per hospital day, so context words that are not facts themselves
    (for example "candidate for OPAT") still count for the context rules."""
    items = items if items is not None else care_items()
    doc_text_by_day = doc_text_by_day or {}
    case_text = (" ".join(_fact_text(f) for f in facts) + " " + " ".join(doc_text_by_day.values())).lower()
    by_day: dict[int, list[str]] = defaultdict(list)
    for f in facts:
        by_day[f.hospital_day].append(_fact_text(f).lower())
    for d, t in doc_text_by_day.items():
        by_day[d].append(t.lower())

    # Many facts ask the same question of the same long text, so remember the answers (not the text).
    @functools.cache
    def case_has(terms: tuple[str, ...]) -> bool:
        return prefix_match(case_text, terms)

    @functools.cache
    def seen_through(day: int, terms: tuple[str, ...]) -> bool:
        return prefix_match(" ".join(t for d, ts in by_day.items() if d <= day for t in ts), terms)

    out = []
    for f in facts:
        f = f.model_copy()
        f.loc_link = f.loc_label = f.challenge = f.note = None
        f.strength, f.direction = Strength.NONE, Direction.NEUTRAL
        for item in items:
            if not _matches(item, f, case_has):
                continue
            strength = item.get("strength", "none")
            if strength == "lower":
                f.strength, f.direction = Strength.NONE, Direction.LOWER
            else:
                f.strength = Strength(strength)
                if item.get("strong_if_value") and _value_match(f, item["strong_if_value"]):
                    f.strength = Strength.STRONG
                elif item.get("weak_unless_value") and not _value_match(f, item["weak_unless_value"]):
                    f.strength = Strength.WEAK
                weaken = item.get("weak_if_terms_on_or_before_day")
                if weaken and f.strength != Strength.WEAK and seen_through(f.hospital_day, tuple(weaken)):
                    f.strength = Strength.WEAK
                f.direction = Direction.INPATIENT
            f.loc_link = item["id"]
            f.loc_label = item.get("label", item["id"])
            f.challenge = item.get("challenge")
            f.note = item.get("note")
            break
        out.append(f)
    return out
