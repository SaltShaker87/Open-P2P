"""GI bleeding: Glasgow-Blatchford (upper; Blatchford 2000) and the Oakland score (lower; Oakland 2017)."""

from __future__ import annotations

import re

from advisor_prep.condition_scores.base import (
    DOC_ROLES_FOR_EXAM,
    DOC_ROLES_FOR_HISTORY,
    HF_TERMS,
    LIVER_TERMS,
    Card,
    ConditionScore,
    Window,
    banded_comp,
    bun_mg_dl,
    docs,
    documented,
    finish,
    history_comp,
    mention_comp,
    note_comp,
    pattern_comp,
    sentences,
    threshold_comp,
    unknown,
)
from advisor_prep.models import ChartBundle
from advisor_prep.scores import ScoreComponent, _fmt

UPPER = [
    "upper gi bleed",
    "upper gi bleeding",
    "upper gastrointestinal bleed",
    "upper gastrointestinal bleeding",
    "ugib",
]
LOWER = [
    "lower gi bleed", "lower gi bleeding", "lower gastrointestinal bleed", "lower gastrointestinal bleeding", "lgib",
    "diverticular bleed", "diverticular bleeding",
]  # fmt: skip
GENERIC = [
    "gi bleed",
    "gi bleeding",
    "gastrointestinal bleed",
    "gastrointestinal bleeding",
    "gastrointestinal hemorrhage",
]

MELENA = ["melena", "melaena", "black tarry stool", "black tarry stools", "tarry stools", "black stools"]
SYNCOPE = ["syncope", "syncopal", "passed out", "fainted", "loss of consciousness"]
PRIOR_LGIB_RE = re.compile(
    r"\b(prior|previous|history of|h/o|recurrent)\s+(\w+\s+){0,3}"
    r"(lower gi|lgib|diverticular|rectal) (bleed|hemorrhage)",
    re.I,
)
DRE_RE = re.compile(r"\b(rectal exam|digital rectal|\bdre\b)", re.I)
DRE_BLOOD_RE = re.compile(
    r"\b(blood|bloody|maroon|bright red|melena|clots?|guaiac positive|heme positive|fobt positive)\b", re.I
)
DRE_CLEAN_RE = re.compile(r"\b(no blood|guaiac negative|heme negative|brown stool|no melena|without blood)\b", re.I)


def _urea(bun: float) -> float:
    return bun / 2.8


def gbs_bun_points(bun: float) -> int:
    u = _urea(bun)
    if u < 6.5:
        return 0
    if u < 8:
        return 2
    if u < 10:
        return 3
    return 4 if u <= 25 else 6


def gbs_hgb_points(hgb: float, sex: str) -> int:
    if sex == "male":
        return 0 if hgb >= 13 else 1 if hgb >= 12 else 3 if hgb >= 10 else 6
    return 0 if hgb >= 12 else 1 if hgb >= 10 else 6


def gbs_sbp_points(sbp: float) -> int:
    return 0 if sbp >= 110 else 1 if sbp >= 100 else 2 if sbp >= 90 else 3


def gbs_band(total: int) -> str:
    return "very low risk (0-1)" if total <= 1 else "not very low risk (2 or more)"


def glasgow_blatchford(bundle: ChartBundle, win: Window, dx: tuple, note: str | None) -> ConditionScore:
    card = Card()
    card.add(
        banded_comp(
            "BUN (urea)",
            win.rows(bun_mg_dl),
            gbs_bun_points,
            lambda v: f"{_fmt(v)} mg/dL (urea {_urea(v):.1f} mmol/L)",
            "high",
        ),
        hi=6,
    )
    hgb_rows, sex = win.analyte("hgb"), win.sex()
    if hgb_rows and sex:
        card.add(
            banded_comp(
                f"Hemoglobin ({sex})",
                hgb_rows,
                lambda v: gbs_hgb_points(v, sex),
                lambda v: f"{_fmt(v)} g/dL",
                "low",
            ),
            hi=6,
        )
    else:
        card.add(unknown("Hemoglobin", "not charted" if not hgb_rows else "sex not recorded"), hi=6)
    card.add(banded_comp("Systolic BP", win.vital("sbp"), gbs_sbp_points, _fmt, "low"), hi=3)
    card.add(threshold_comp("Pulse ≥ 100", win.vital("hr"), lambda v: v >= 100, 1, _fmt, lambda r: r[1]), hi=1)
    exam = win.docs(DOC_ROLES_FOR_EXAM)
    for name, terms, pts in (("Melena", MELENA, 1), ("Presented with syncope", SYNCOPE, 2)):
        card.add(mention_comp(exam, name, terms, pts, "not documented in the first 24 h"), hi=pts)
    card.add(history_comp(bundle, "Hepatic disease", LIVER_TERMS, 2), hi=2)
    card.add(history_comp(bundle, "Cardiac failure", HF_TERMS, 2), hi=2)
    return finish(
        card,
        kind="gbs",
        name="Glasgow-Blatchford score",
        short="Glasgow-Blatchford",
        condition="GI bleeding",
        dx=dx,
        basis="Blatchford et al. 2000 (Lancet); ACG 2021 and ESGE 2021: a score of 0-1 identifies very-low-risk "
        "patients who may be managed as outpatients.",
        band=gbs_band,
        lowest=None,
        range_band=lambda lo, hi: gbs_band(lo) if gbs_band(lo) == gbs_band(hi) else None,
        note=note,
    )


def oakland_band(total: int) -> str:
    return "8 or less (low risk)" if total <= 8 else "more than 8"


def _dre(win: Window) -> ScoreComponent:
    name = "Rectal exam: blood"
    for d, s in sentences(win.docs(DOC_ROLES_FOR_EXAM)):
        if not DRE_RE.search(s):
            continue
        if DRE_CLEAN_RE.search(s):
            return note_comp(name, (d, s), 0)
        if DRE_BLOOD_RE.search(s):
            return note_comp(name, (d, s), 1)
    return unknown(name, "rectal exam not documented in the first 24 h")


def oakland(bundle: ChartBundle, win: Window, dx: tuple, note: str | None) -> ConditionScore:
    card = Card()
    age = win.age()
    card.add(
        ScoreComponent(name="Age", value=f"{age} years", points=0 if age < 40 else 1 if age < 70 else 2)
        if age is not None
        else unknown("Age", "not recorded"),
        hi=2,
    )
    sex = win.sex()
    card.add(
        ScoreComponent(name="Sex", value=sex, points=1 if sex == "male" else 0)
        if sex
        else unknown("Sex", "not recorded"),
        hi=1,
    )
    card.add(
        pattern_comp(
            docs(bundle, DOC_ROLES_FOR_HISTORY),
            "Previous lower GI bleeding admission",
            PRIOR_LGIB_RE,
            1,
            "not found in the gathered notes",
        ),
        hi=1,
    )
    card.add(_dre(win), hi=1)
    card.add(
        banded_comp(
            "Heart rate", win.vital("hr"), lambda v: 0 if v < 70 else 1 if v < 90 else 2 if v < 110 else 3, _fmt, "high"
        ),
        hi=3,
    )
    card.add(
        banded_comp(
            "Systolic BP",
            win.vital("sbp"),
            lambda v: 5 if v < 90 else 4 if v < 120 else 3 if v < 130 else 2 if v < 160 else 0,
            _fmt,
            "low",
        ),
        hi=5,
    )
    card.add(
        banded_comp(
            "Hemoglobin",
            win.analyte("hgb"),
            lambda v: 22 if v < 7 else 17 if v < 9 else 13 if v < 11 else 8 if v < 13 else 4 if v < 16 else 0,
            lambda v: f"{_fmt(v)} g/dL",
            "low",
        ),
        hi=22,
    )
    return finish(
        card,
        kind="oakland",
        name="Oakland score",
        short="Oakland",
        condition="GI bleeding",
        dx=dx,
        basis="Oakland et al. 2017 (Lancet Gastroenterol Hepatol); BSG 2019: a score of 8 or less in lower GI "
        "bleeding identifies patients who can be discharged for outpatient investigation.",
        band=oakland_band,
        lowest=None,
        range_band=lambda lo, hi: oakland_band(lo) if oakland_band(lo) == oakland_band(hi) else None,
        note=note,
    )


def scores(bundle: ChartBundle) -> list[ConditionScore]:
    upper, lower = documented(bundle, UPPER), documented(bundle, LOWER)
    win = Window(bundle)
    if upper or lower:
        out = []
        if upper:
            out.append(glasgow_blatchford(bundle, win, upper, None))
        if lower:
            out.append(oakland(bundle, win, lower, None))
        return out
    generic = documented(bundle, GENERIC)
    if not generic:
        return []
    note = (
        "Bleeding site not stated in the physician diagnosis: both the upper (Glasgow-Blatchford) and lower "
        "(Oakland) GI bleeding scores are shown."
    )
    return [glasgow_blatchford(bundle, win, generic, note), oakland(bundle, win, generic, note)]
