"""Instant call-screen search over the checked fact base. No AI (spec 5 and 12c)."""

from __future__ import annotations

import re
import time

from pydantic import BaseModel

from advisor_prep.models import Fact, Strength

SYNONYMS: dict[str, list[str]] = {
    "oxygen": [
        "oxygen",
        "o2",
        "nasal cannula",
        "nc",
        "room air",
        "high-flow",
        "high flow",
        "bipap",
        "l/min",
        "spo2",
        "saturation",
        "desat",
        "hfnc",
    ],
    "o2": ["oxygen", "o2", "nasal cannula", "room air", "l/min", "spo2"],
    "pt": ["pt", "physical therapy", "ot", "occupational therapy", "assist", "function"],
    "ot": ["ot", "occupational therapy", "assist", "function"],
    "therapy": ["pt", "ot", "physical therapy", "occupational therapy", "assist"],
    "discharge": ["discharge", "discharged", "disposition", "snf", "rehab", "placement", "home", "barrier"],
    "dispo": ["discharge", "disposition", "snf", "rehab", "placement"],
    "diuresis": ["furosemide", "lasix", "bumetanide", "bumex", "torsemide", "diuretic"],
    "diuretic": ["furosemide", "lasix", "bumetanide", "bumex", "torsemide", "diuretic"],
    "lasix": ["furosemide", "lasix"],
    "antibiotic": [
        "ceftriaxone",
        "cefepime",
        "cefazolin",
        "piperacillin",
        "zosyn",
        "vancomycin",
        "meropenem",
        "ampicillin",
        "unasyn",
        "azithromycin",
        "levofloxacin",
        "metronidazole",
        "antibiotic",
        "cephalexin",
        "amoxicillin",
        "doxycycline",
        "ciprofloxacin",
        "nafcillin",
        "daptomycin",
    ],
    "antibiotics": ["antibiotic"],
    "fluids": ["saline", "lactated", "fluid", "bolus", "ml/hr", "ivf", "d5"],
    "fluid": ["fluids"],
    "eat": ["oral intake", "npo", "tolerating", "diet", "nausea", "vomit"],
    "po": ["oral intake", "npo", "tolerating", "diet", "po"],
    "npo": ["npo", "oral intake", "tolerating"],
    "fever": ["fever", "febrile", "temperature"],
    "culture": ["culture", "cultures"],
    "cultures": ["culture"],
    "lab": ["lab", "potassium", "sodium", "hemoglobin", "creatinine", "magnesium", "glucose"],
    "labs": ["lab"],
    "vitals": ["vital", "bp", "heart rate", "spo2", "temperature", "hypotension", "tachycardia"],
    "drip": ["infusion", "drip"],
    "midnight": ["two-midnight", "midnight", "expected length of stay"],
    "diagnosis": ["physician documented", "diagnosis"],
    "dx": ["physician documented", "diagnosis"],
}

_DAY_Q = re.compile(r"\b(?:hospital\s+)?(?:day|d|hd)\s*#?\s*(\d+)\b", re.I)


class SearchHit(BaseModel):
    fact: Fact
    score: float


class SearchResult(BaseModel):
    query: str
    day: int | None
    hits: list[SearchHit]
    elapsed_ms: float


def _expand(word: str, depth: int = 0) -> set[str]:
    out = {word}
    if depth < 2:
        for syn in SYNONYMS.get(word, []):
            out |= _expand(syn, depth + 1)
    return out


def _haystack(f: Fact) -> str:
    return " ".join(
        [
            f.statement,
            f.quote,
            f.loc_label or "",
            f.category.value,
            f.source.label,
            " ".join(str(v) for v in f.exact_value.values()),
        ]
    ).lower()


_BONUS = {Strength.STRONG: 0.3, Strength.DEPENDS: 0.2, Strength.WEAK: 0.1, Strength.NONE: 0.0}


def search(facts: list[Fact], query: str, limit: int = 25) -> SearchResult:
    t0 = time.perf_counter()
    q = query.strip().lower()
    day = None
    m = _DAY_Q.search(q)
    if m:
        day = int(m.group(1))
        q = (q[: m.start()] + " " + q[m.end() :]).strip()
    words = [w for w in re.split(r"[^a-z0-9/:.\-]+", q) if w]
    groups = [_expand(w) for w in words]
    hits: list[SearchHit] = []
    for f in facts:
        if day is not None and f.hospital_day != day:
            continue
        hay = _haystack(f)
        score = 0.0
        ok = True
        for g in groups:
            best = 0.0
            for term in g:
                pat = r"(?<![a-z0-9])" + re.escape(term)
                if re.search(pat, f.statement.lower()):
                    best = max(best, 2.0)
                elif re.search(pat, hay):
                    best = max(best, 1.0)
            if best == 0:
                ok = False
                break
            score += best
        if not ok:
            continue
        if not groups and day is None:
            continue
        hits.append(SearchHit(fact=f, score=score + _BONUS[f.strength]))
    hits.sort(key=lambda h: (-h.score, h.fact.hospital_day, h.fact.datetime))
    return SearchResult(query=query, day=day, hits=hits[:limit], elapsed_ms=round((time.perf_counter() - t0) * 1000, 2))
