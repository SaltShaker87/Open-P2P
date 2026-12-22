"""Read a sentence and its source the same way before the draft checker compares them.

"twenty grams", "1,500 mg", "q8h" and "6:30 PM" are rewritten to one plain form on both sides, so a
faithful sentence is not refused for its style and a false number cannot hide by being spelled out.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from advisor_prep.extract.heuristic import ALL_MEDS, ANTIBIOTICS, DIURETICS
from advisor_prep.extract.structured import PRESSORS
from advisor_prep.textutil import contains_any, found_terms

# ---------------------------------------------------------------- characters


def clean(text: str) -> str:
    """Drop invisible characters and fold look-alike forms such as full-width letters."""
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")


def odd_letters(text: str) -> str:
    """Letters from another alphabet, which can make a word look right and read as something else."""
    return "".join(c for c in text if c.isalpha() and c not in "μ" and not unicodedata.name(c, "").startswith("LATIN"))


# ---------------------------------------------------------------- numbers

_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
    "ninth": 9, "tenth": 10,
}  # fmt: skip
_N = "|".join(sorted(_WORDS, key=len, reverse=True))
_DAY_ORDINAL = re.compile(rf"\b({'|'.join(_ORDINALS)}|\d+(?:st|nd|rd|th))\s+(?:hospital\s+)?day\b", re.I)
_DAY_WORD = re.compile(rf"\b(hospital\s+day|day)\s+({_N})\b", re.I)
_HUNDRED = re.compile(rf"\b({_N}|\d+)\s+hundred\b", re.I)
_TENS = re.compile(r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)[- ](one|two|three|four|five|six|seven|eight|nine)\b", re.I)  # fmt: skip  # noqa: E501
_WORD = re.compile(rf"\b({_N})\b(?![- ]midnight)", re.I)
# "one" is mostly not a number ("one of", "no one"), so it only counts in front of a unit.
_UNIT_NEXT = re.compile(r"[- ](?:liters?|litres?|grams?|milligrams?|micrograms?|l|ml|mg|mcg|g|doses?|units?|times?)\b", re.I)  # fmt: skip  # noqa: E501
_DAY_LIST = re.compile(r"\bdays\s+(\d+(?:\s*(?:,\s*and|,|and|&|to|through|-|–)\s*\d+)+)\b", re.I)
_MIDNIGHT_DIGIT = re.compile(r"\b2(?=[- ]midnight)")
_PM = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap])\.?m\b\.?", re.I)


def plain(text: str) -> str:
    """One way to write numbers, day names, times and dosing intervals."""
    t = clean(text)
    t = _DAY_ORDINAL.sub(lambda m: f"day {_ORDINALS.get(m.group(1).lower()) or re.sub(r'[a-z]+', '', m.group(1))}", t)
    t = _DAY_WORD.sub(lambda m: f"{m.group(1)} {_WORDS[m.group(2).lower()]}", t)
    t = _HUNDRED.sub(lambda m: str(100 * (_WORDS.get(m.group(1).lower()) or int(m.group(1)))), t)
    t = _TENS.sub(lambda m: str(_WORDS[m.group(1).lower()] + _WORDS[m.group(2).lower()]), t)
    t = _WORD.sub(lambda m: _word(m, t), t)
    t = _DAY_LIST.sub(_each_day, t)
    t = _MIDNIGHT_DIGIT.sub("two", t)
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)
    t = re.sub(r"(?<![\w.])\.(?=\d)", "0.", t)
    t = re.sub(r"\bq\s*(\d+)\s*(?:h|hr|hrs|hours?)\b", r"every \1 hours", t, flags=re.I)
    return _PM.sub(_clock24, t)


def _word(m: re.Match[str], text: str) -> str:
    if m.group(1).lower() == "one" and not _UNIT_NEXT.match(text, m.end()):
        return m.group(0)
    return str(_WORDS[m.group(1).lower()])


def _each_day(m: re.Match[str]) -> str:
    """ "days 2-4" becomes "day 2, day 3, day 4"."""
    days = [int(n) for n in re.findall(r"\d+", m.group(1))]
    if re.search(r"to|through|-|–", m.group(1)) and len(days) == 2 and 0 < days[1] - days[0] < 60:
        days = list(range(days[0], days[1] + 1))
    return ", ".join(f"day {d}" for d in days)


def _clock24(m: re.Match[str]) -> str:
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
    return f"{hour:02d}:{m.group(2)}"


# ---------------------------------------------------------------- doses

_AMOUNT = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(mcg|micrograms?|mg|milligrams?|g|grams?|ml|milliliters?|l|liters?|litres?)\b"
    r"(?!\s*/|\s*(?:of\s+)?(?:nasal|nc\b|o2\b|oxygen|supplemental|per\b|via\b|by\b))",
    re.I,
)
_SCALE = {"mc": ("mass", 1), "mi": ("mass", 1), "mg": ("mass", 1000), "g": ("mass", 1_000_000), "gr": ("mass", 1_000_000)}  # fmt: skip  # noqa: E501


def amounts(text: str) -> dict[str, dict[float, str]]:
    """Drug and fluid amounts in one unit each, so 1 g equals 1000 mg and 2 g does not equal 2 mg."""
    out: dict[str, dict[float, str]] = {"mass": {}, "volume": {}}
    for m in _AMOUNT.finditer(text):
        unit = m.group(2).lower()
        if unit.startswith(("ml", "millil")):
            kind, scale = "volume", 1
        elif unit.startswith("l"):
            kind, scale = "volume", 1000
        elif unit.startswith("millig"):
            kind, scale = "mass", 1000
        else:
            kind, scale = _SCALE[unit[:2]]
        out[kind][round(float(m.group(1)) * scale, 3)] = m.group(0)
    return out


def equal_amounts(text: str) -> str:
    """The same amounts in the other usual unit, for the plain number comparison."""
    found = amounts(text)
    out = []
    for value in found["mass"]:
        out += [f"{value:g}", f"{value / 1000:.10g}", f"{value / 1_000_000:.10g}"]
    for value in found["volume"]:
        out += [f"{value:.10g}", f"{value / 1000:.10g}"]
    return " ".join(out)


_PER_DAY = (
    (re.compile(r"\b(?:once|1 times?)[- ](?:a |per )?(?:day|daily)\b|\bqd\b", re.I), 1.0),
    (re.compile(r"\b(?:twice|2 times)[- ](?:a |per )?(?:day|daily)\b|\bbid\b", re.I), 2.0),
    (re.compile(r"\b3 times (?:a |per )?(?:day|daily)\b|\btid\b", re.I), 3.0),
    (re.compile(r"\b4 times (?:a |per )?(?:day|daily)\b|\bqid\b", re.I), 4.0),
)
_EVERY = re.compile(r"\bevery (\d+) h(?:ou)?rs?\b", re.I)


def drop_schedule(text: str) -> str:
    """Take out "every 8 hours" and "3 times a day", whose numbers times_a_day has already compared."""
    for pat in (_EVERY, *(p for p, _ in _PER_DAY)):
        text = pat.sub(" ", text)
    return text


def times_a_day(text: str) -> set[float]:
    out = {n for pat, n in _PER_DAY if pat.search(text)}
    return out | {round(24 / int(m.group(1)), 2) for m in _EVERY.finditer(text) if int(m.group(1))}


# ---------------------------------------------------------------- treatments

_DRUGS = {d.lower() for d in ALL_MEDS} | {
    "albuterol", "apixaban", "bumetanide", "cefuroxime", "clindamycin", "dobutamine", "enoxaparin", "fluconazole",
    "hydrocortisone", "ipratropium", "lisinopril", "midodrine", "milrinone", "moxifloxacin", "tobramycin", "warfarin",
}  # fmt: skip
_STEROIDS = ["methylprednisolone", "solu-medrol", "prednisone", "dexamethasone", "hydrocortisone"]
_O2 = ["oxygen", "o2", "nasal cannula", "nc", "l/min", "bipap", "high-flow", "high flow", "non-rebreather", "still on oxygen"]  # fmt: skip  # noqa: E501
_PRESSORS = [*PRESSORS, "levophed"]
_ABX = [a.lower() for a in ANTIBIOTICS]
_DIURETICS = [d.lower() for d in DIURETICS]


@dataclass(frozen=True)
class Care:
    """A treatment word, and what in the source counts as showing it."""

    said: list[str]
    shown_by: list[str]


_CARE = (
    Care(["oxygen", "o2", "nasal cannula"], _O2),
    Care(["room air"], ["room air"]),
    Care(["bipap"], ["bipap"]),
    Care(["high-flow", "high flow"], ["high-flow", "high flow", "hfnc"]),
    Care(["ventilator", "intubated", "intubation"], ["ventilator", "ventilated", "intubated", "intubation"]),
    Care(["telemetry"], ["telemetry", "tele"]),
    Care(["bolus", "boluses"], ["bolus", "boluses", "bolused"]),
    Care(["transfusion", "transfused"], ["transfusion", "transfused"]),
    Care(["dialysis"], ["dialysis", "hemodialysis"]),
    Care(["vasopressor", "vasopressors", "pressor", "pressors"], ["vasopressor", "pressor", "pressors", *_PRESSORS]),
    Care(["antibiotic", "antibiotics"], ["antibiotic", "antibiotics", *_ABX]),
    Care(["steroid", "steroids"], ["steroid", "steroids", *_STEROIDS]),
    Care(["diuretic", "diuretics", "diuresis"], ["diuretic", "diuretics", "diuresis", *_DIURETICS]),
    Care(["iv", "intravenous"], ["iv", "ivp", "ivpb", "intravenous", "infusion", "drip", "bolus"]),
    Care(["oral antibiotics"], ["po", "oral", "orally", "by mouth", "took"]),
    Care(["oral", "orally", "by mouth"], ["po", "oral", "orally", "by mouth", "took", "tablet", "tablets"]),
)
_NOT = ["no", "not", "without", "off", "never", "none", "denies", "stopped", "no longer"]
_ENDED = re.compile(r"\b(?:off|stop\w*|wean\w*|discontinu\w*|no longer|until|came off|held)\b", re.I)
_OFF_O2 = re.compile(
    r"\b(?<!come )(?:off|no|without|not on|not need\w*|no longer (?:on|need\w*|requir\w*)|(?:came|weaned) (?:off|from))"
    r"\s+(?:supplemental\s+)?(?:oxygen|o2)\b",
    re.I,
)
_NO_WEAN = re.compile(r"\b(?:unable to|could not|cannot|failed to)\s+(?:be\s+)?(?:wean\w*|come off)\b[^.;,]*", re.I)
_PLAN = re.compile(
    r"\b(?:plan(?:s|ned|ning)?|if|consider\w*|will|would|tomorrow|expect\w*|anticipat\w*|pending)\b", re.I
)


# Brand names read as the generic, on both sides.
_BRANDS = {
    "ativan": "lorazepam", "bactrim": "trimethoprim-sulfamethoxazole", "dilaudid": "hydromorphone",
    "lasix": "furosemide", "levophed": "norepinephrine", "rocephin": "ceftriaxone",
    "solu-medrol": "methylprednisolone", "zithromax": "azithromycin", "zosyn": "piperacillin-tazobactam",
}  # fmt: skip
_BRAND = re.compile(rf"\b({'|'.join(_BRANDS)})\b", re.I)
_DENIED = (
    r"(?:\bno|\bnever|\bwithout"
    r"|\bnot (?:on|given|placed on|put on|started on|need|require|receive|have|get|in))\s+(?:\w+\s+){0,2}"
)


def denies(text: str, terms: Iterable[str]) -> bool:
    """ "did not need BiPAP", but not "did not improve on BiPAP"."""
    return any(re.search(_DENIED + rf"{re.escape(t)}\b", text, re.I) for t in terms)


def _care_text(text: str) -> str:
    text = _BRAND.sub(lambda m: _BRANDS[m.group(1).lower()], text)
    return _OFF_O2.sub(" room air ", _NO_WEAN.sub(" still on oxygen ", text))


def care_words(patient_drugs: Iterable[str]) -> tuple[Care, ...]:
    return (*_CARE, *(Care([d], [d]) for d in sorted(_DRUGS | set(patient_drugs))))


@dataclass
class CareCheck:
    missing: list[str]  # said, and nowhere in the source
    opposite: list[str]  # said as given and the source says not, or the other way round
    planned: list[str]  # said as done, and the source only says it was planned


def compare_care(text: str, sources: list[str], care: Iterable[Care], allow_absent: bool) -> CareCheck:
    """allow_absent: "no IV treatment" needs no source that names IV treatment (used for weak points)."""
    said = _care_text(re.sub(r"\boral (?=intake|diet|temp)", "", text, flags=re.I))
    clauses = [c for s in sources for c in re.split(r"(?<!\d)[.;\n]|[.;\n](?!\d)", _care_text(s)) if c.strip()]
    done = [c for c in clauses if not _PLAN.search(c)]
    out = CareCheck([], [], [])
    for item in care:
        if not contains_any(said, item.said):
            continue
        given = bool(found_terms(said, item.said, _NOT))
        if not given and allow_absent:
            continue
        name = next(w for w in item.said if contains_any(said, [w]))
        shown = [c for c in clauses if contains_any(c, item.shown_by)]
        if not shown:
            out.missing.append(name)
        elif _ENDED.search(said):
            continue
        elif not given:
            if denies(said, item.said) and any(found_terms(c, item.shown_by, _NOT) for c in done):
                out.opposite.append(name)
        elif not any(found_terms(c, item.shown_by, _NOT) for c in shown):
            out.opposite.append(name)
        elif not _PLAN.search(said) and not any(contains_any(c, item.shown_by) for c in done):
            out.planned.append(name)
    return out


# ---------------------------------------------------------------- diagnoses

# A short or general name is fine when a physician wrote the longer one.
_HF = ["heart failure", "acute on chronic systolic heart failure", "acute on chronic diastolic heart failure"]
_SAME_DX = {
    "sepsis": ["septic shock", "severe sepsis"],
    "aki": ["acute kidney injury"],
    "acute kidney injury": ["aki"],
    "chf": _HF,
    "heart failure": ["chf"],
    "acute on chronic heart failure": _HF[1:],
    "uti": ["urinary tract infection"],
    "urinary tract infection": ["uti"],
    "gi bleed": ["gastrointestinal bleed"],
    "gastrointestinal bleed": ["gi bleed"],
    "dka": ["diabetic ketoacidosis"],
    "diabetic ketoacidosis": ["dka"],
}


def undocumented(terms: set[str], physician_terms: set[str]) -> set[str]:
    return {t for t in terms if t not in physician_terms and not physician_terms & set(_SAME_DX.get(t, []))}
