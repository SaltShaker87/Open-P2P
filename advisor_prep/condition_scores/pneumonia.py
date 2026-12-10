"""Pneumonia: CURB-65 (Lim 2003; BTS 2009) and the Pneumonia Severity Index / PORT (Fine 1997; IDSA/ATS 2019)."""

from __future__ import annotations

import re

from advisor_prep.condition_scores.base import (
    CANCER_TERMS,
    DOC_ROLES_FOR_HISTORY,
    HF_TERMS,
    Card,
    ConditionScore,
    Window,
    arterial_ph,
    bun_mg_dl,
    docs,
    documented,
    effusion_comp,
    finish,
    glucose_mg_dl,
    hematocrit,
    history_comp,
    mental_status,
    note_comp,
    sentences,
    threshold_comp,
    unknown,
)
from advisor_prep.models import ChartBundle
from advisor_prep.scores import ScoreComponent, _fmt, _pao2

TERMS = ["pneumonia", "aspiration pneumonia", "community acquired pneumonia", "hospital acquired pneumonia"]

PSI_HISTORY = {
    "Neoplastic disease": (CANCER_TERMS, 30),
    "Liver disease": (["cirrhosis", "chronic liver disease", "chronic hepatitis"], 20),
    "Congestive heart failure": (HF_TERMS, 10),
    "Cerebrovascular disease": (
        ["stroke", "cva", "tia", "transient ischemic attack", "cerebrovascular disease", "cerebrovascular accident"],
        10,
    ),
    "Renal disease": (
        [
            "chronic kidney disease", "ckd", "esrd", "end-stage renal disease", "end stage renal disease",
            "chronic renal insufficiency", "chronic renal failure", "on dialysis", "hemodialysis",
            "peritoneal dialysis",
        ],
        10,
    ),
}  # fmt: skip
NURSING_HOME_RE = re.compile(
    r"\b(from|resident of|resides (in|at)|lives (in|at)|living (in|at)|admitted from)\s+(a|an|the|her|his)?\s*"
    r"(nursing home|nursing facility|skilled nursing( facility)?|long[- ]term care( facility)?|snf|ltc)\b"
    r"|\bnursing home resident\b",
    re.I,
)


def curb65_band(total: int) -> str:
    if total <= 1:
        return "low (0-1)"
    if total == 2:
        return "moderate (2)"
    return "high (3-5)"


def low_bp(win: Window) -> ScoreComponent:
    """CURB-65 'B': SBP < 90 or DBP <= 60. With only one side charted and normal, the other is unknown."""
    name = "SBP < 90 or DBP ≤ 60"
    sbp = threshold_comp(name, win.vital("sbp"), lambda v: v < 90, 1, lambda v: f"SBP {_fmt(v)}", lambda r: -r[1])
    dbp = threshold_comp(name, win.vital("dbp"), lambda v: v <= 60, 1, lambda v: f"DBP {_fmt(v)}", lambda r: -r[1])
    for c in (sbp, dbp):
        if c.points == 1:
            return c
    if sbp.points == 0 and dbp.points == 0:
        return sbp.model_copy(update={"value": f"{sbp.value}, {dbp.value}"})
    shown = next((c.value for c in (sbp, dbp) if c.points == 0), None)
    return unknown(name, f"{shown}; other pressure not charted" if shown else "not charted")


def age_comp(win: Window, name: str, points: int, cutoff: int) -> ScoreComponent:
    age = win.age()
    if age is None:
        return unknown(name, "not recorded")
    return ScoreComponent(name=name, value=f"{age} years", points=points if age >= cutoff else 0)


def curb65(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    card.add(mental_status(win, "Confusion", 1), hi=1)
    card.add(
        threshold_comp(
            "BUN > 19 mg/dL (urea > 7 mmol/L)",
            win.rows(bun_mg_dl),
            lambda v: v > 19,
            1,
            lambda v: f"{_fmt(v)} mg/dL",
            lambda r: r[1],
        ),
        hi=1,
    )
    card.add(
        threshold_comp("RR ≥ 30", win.vital("rr"), lambda v: v >= 30, 1, lambda v: f"{_fmt(v)}/min", lambda r: r[1]),
        hi=1,
    )
    card.add(low_bp(win), hi=1)
    card.add(age_comp(win, "Age ≥ 65", 1, 65), hi=1)
    return finish(
        card,
        kind="curb65",
        name="CURB-65",
        short="CURB-65",
        condition="pneumonia",
        dx=dx,
        basis="Lim et al. 2003 (Thorax); BTS 2009: 0-1 consider home treatment, 2 consider a short inpatient "
        "stay or hospital-supervised outpatient treatment, 3-5 manage in hospital as severe pneumonia.",
        band=curb65_band,
        lowest="low (0-1)",
    )


def psi_class(points: int) -> str:
    """Risk class from the point total. Class I (under 50, no risk factors) is not assigned: absence of
    comorbid illness cannot be confirmed from notes, so 70 or fewer points shows as class II."""
    if points <= 70:
        return "II"
    if points <= 90:
        return "III"
    if points <= 130:
        return "IV"
    return "V"


def _psi_range_band(lo: int, hi: int) -> str | None:
    a, b = psi_class(lo), psi_class(hi)
    if a == b:
        return f"class {a}"
    return None if a == "II" else f"class {a} or higher"


def psi(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    age, sex = win.age(), win.sex()
    if age is None or sex is None:
        card.add(unknown("Age (women: age - 10)", "age or sex not recorded"), hi=110)
    else:
        card.add(
            ScoreComponent(
                name="Age (women: age - 10)",
                value=f"{age} years, {sex}",
                points=age - 10 if sex == "female" else age,
            )
        )
    nh = next(((d, s) for d, s in sentences(docs(bundle, DOC_ROLES_FOR_HISTORY)) if NURSING_HOME_RE.search(s)), None)
    card.add(
        note_comp("Nursing home resident", nh, 10)
        if nh
        else unknown("Nursing home resident", "not found in the gathered notes"),
        hi=10,
    )
    for name, (terms, pts) in PSI_HISTORY.items():
        card.add(history_comp(bundle, name, terms, pts), hi=pts)
    card.add(mental_status(win, "Altered mental status", 20), hi=20)
    card.add(
        threshold_comp("RR ≥ 30", win.vital("rr"), lambda v: v >= 30, 20, lambda v: f"{_fmt(v)}/min", lambda r: r[1]),
        hi=20,
    )
    card.add(threshold_comp("SBP < 90", win.vital("sbp"), lambda v: v < 90, 20, _fmt, lambda r: -r[1]), hi=20)
    card.add(
        threshold_comp(
            "Temp < 35 or ≥ 40 C",
            win.vital("temp"),
            lambda v: v < 35 or v >= 40,
            15,
            lambda v: f"{_fmt(v)} C",
            lambda r: abs(r[1] - 37.0),
        ),
        hi=15,
    )
    card.add(threshold_comp("Pulse ≥ 125", win.vital("hr"), lambda v: v >= 125, 10, _fmt, lambda r: r[1]), hi=10)
    card.add(
        threshold_comp("Arterial pH < 7.35", win.rows(arterial_ph), lambda v: v < 7.35, 30, _fmt, lambda r: -r[1]),
        hi=30,
    )
    card.add(
        threshold_comp(
            "BUN ≥ 30 mg/dL", win.rows(bun_mg_dl), lambda v: v >= 30, 20, lambda v: f"{_fmt(v)} mg/dL", lambda r: r[1]
        ),
        hi=20,
    )
    card.add(
        threshold_comp(
            "Sodium < 130", win.analyte("sodium"), lambda v: v < 130, 20, lambda v: f"{_fmt(v)} mmol/L", lambda r: -r[1]
        ),
        hi=20,
    )
    card.add(
        threshold_comp(
            "Glucose ≥ 250 mg/dL",
            win.rows(glucose_mg_dl),
            lambda v: v >= 250,
            10,
            lambda v: f"{_fmt(v)} mg/dL",
            lambda r: r[1],
        ),
        hi=10,
    )
    card.add(
        threshold_comp(
            "Hematocrit < 30%", win.rows(hematocrit), lambda v: v < 30, 10, lambda v: f"{_fmt(v)}%", lambda r: -r[1]
        ),
        hi=10,
    )
    oxy_name = "PaO2 < 60 or SpO2 < 90%"
    oxy = threshold_comp(oxy_name, win.rows(_pao2), lambda v: v < 60, 10, lambda v: f"PaO2 {_fmt(v)}", lambda r: -r[1])
    if oxy.points != 10:
        spo2 = threshold_comp(
            oxy_name, win.vital("spo2"), lambda v: v < 90, 10, lambda v: f"SpO2 {_fmt(v)}%", lambda r: -r[1]
        )
        if spo2.points == 10 or oxy.points is None:
            oxy = spo2
    card.add(oxy, hi=10)
    card.add(effusion_comp(win, 10), hi=10)
    return finish(
        card,
        kind="psi",
        name="Pneumonia Severity Index (PORT)",
        short="PSI",
        condition="pneumonia",
        dx=dx,
        window="worst values in the first 24 hours after arrival; history from physician notes",
        basis="Fine et al. 1997 (NEJM); IDSA/ATS 2019 prefers PSI for site of care: classes I-II outpatient, "
        "III outpatient or brief inpatient observation, IV-V inpatient, always with clinical judgment.",
        band=lambda t: f"class {psi_class(t)}",
        lowest=None,
        range_band=_psi_range_band,
    )


def scores(bundle: ChartBundle) -> list[ConditionScore]:
    dx = documented(bundle, TERMS)
    if not dx:
        return []
    win = Window(bundle)
    return [curb65(bundle, win, dx), psi(bundle, win, dx)]
