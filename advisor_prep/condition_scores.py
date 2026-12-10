"""Condition-specific severity scores, calculated by code and shown only when a physician documented the diagnosis.

- CURB-65 (Lim et al. 2003; BTS 2009 guideline) for pneumonia.
- Pneumonia Severity Index / PORT (Fine et al. 1997; preferred by the IDSA/ATS 2019 guideline) for pneumonia.

Scores use the worst value in the first 24 hours after arrival (the presentation that drove the admission
decision). Facts that only notes can give (confusion, comorbidities, nursing-home residence, pleural effusion)
are taken from documented, non-negated mentions and cite the note. A history item that is not found counts as
"not found", never as absent, so totals with anything missing are lower bounds ("≥ N").
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from advisor_prep.config import rules_vocab
from advisor_prep.models import ChartBundle, Document, Observation
from advisor_prep.scores import (
    NON_BLOOD,
    ScoreComponent,
    _analyte,
    _canonical,
    _fmt,
    _num,
    _pao2,
    _temp_c,
)
from advisor_prep.textutil import found_terms, split_sentences

PRESENTATION_WINDOW = timedelta(hours=24)
PRE_ARRIVAL_GRACE = timedelta(hours=1)  # triage labs are sometimes timed just before registration
EFFUSION_WINDOW = timedelta(hours=48)
EXCERPT_CHARS = 110

PNEUMONIA_DX = {"pneumonia", "aspiration pneumonia"}

CONFUSION_TERMS = [
    "confused", "confusion", "disoriented", "disorientation", "altered mental status", "ams", "obtunded",
    "stupor", "stuporous", "unresponsive", "delirium", "delirious", "encephalopathy", "encephalopathic",
]  # fmt: skip
ORIENTED_RE = re.compile(
    r"\b(alert and oriented|a\s*&\s*o\s*x?\s*[34]|a\s*/\s*o\s*x?\s*[34]|aox[34]|oriented x\s*[34])\b", re.I
)

HISTORY_TERMS = {
    "Neoplastic disease": [
        "cancer", "malignancy", "carcinoma", "lymphoma", "leukemia", "myeloma", "sarcoma", "melanoma",
        "metastatic", "on chemotherapy", "receiving chemotherapy",
    ],
    "Liver disease": ["cirrhosis", "chronic liver disease", "chronic hepatitis"],
    "Congestive heart failure": ["heart failure", "chf", "hfref", "hfpef", "reduced ejection fraction"],
    "Cerebrovascular disease": [
        "stroke", "cva", "tia", "transient ischemic attack", "cerebrovascular disease", "cerebrovascular accident",
    ],
    "Renal disease": [
        "chronic kidney disease", "ckd", "esrd", "end-stage renal disease", "end stage renal disease",
        "chronic renal insufficiency", "chronic renal failure", "on dialysis", "hemodialysis", "peritoneal dialysis",
    ],
}  # fmt: skip
HISTORY_POINTS = {
    "Neoplastic disease": 30,
    "Liver disease": 20,
    "Congestive heart failure": 10,
    "Cerebrovascular disease": 10,
    "Renal disease": 10,
}
NURSING_HOME_RE = re.compile(
    r"\b(from|resident of|resides (in|at)|lives (in|at)|living (in|at)|admitted from)\s+(a|an|the|her|his)?\s*"
    r"(nursing home|nursing facility|skilled nursing( facility)?|long[- ]term care( facility)?|snf|ltc)\b"
    r"|\bnursing home resident\b",
    re.I,
)
EFFUSION_TERMS = ["pleural effusion", "parapneumonic effusion", "effusion", "empyema"]
DOC_ROLES_FOR_HISTORY = {"physician", "np", "pa"}
DOC_ROLES_FOR_EXAM = {"physician", "np", "pa", "nurse"}
DOC_ROLES_FOR_IMAGING = {"physician", "np", "pa", "radiology"}


class ConditionScore(BaseModel):
    kind: str  # curb65 / psi
    name: str  # "CURB-65"
    condition: str  # "pneumonia"
    dx_doc_id: str | None = None
    dx_quote: str = ""
    value: int  # total points (lower bound if incomplete)
    complete: bool = True
    label: str  # "CURB-65 ≥ 2", "PSI 94, class IV"
    band: str | None = None
    window: str = ""
    basis: str = ""
    components: list[ScoreComponent] = Field(default_factory=list)
    note: str | None = None


# ------------------------------------------------------------------ helpers


def _excerpt(text: str) -> str:
    t = " ".join(text.split())
    return t if len(t) <= EXCERPT_CHARS else t[: EXCERPT_CHARS - 1].rstrip() + "…"


def _negation() -> list[str]:
    return list(rules_vocab().get("negation_cues", []))


def find_mention(
    docs: Iterable[Document], terms: list[str], negation: list[str] | None = None
) -> tuple[Document, str] | None:
    """First non-negated mention of any term, as (document, sentence)."""
    neg = _negation() if negation is None else negation
    for d in sorted(docs, key=lambda d: (d.datetime, d.doc_id)):
        for _, _, sentence in split_sentences(d.text):
            if found_terms(sentence, terms, neg):
                return d, sentence
    return None


def _docs(bundle: ChartBundle, roles: set[str], start: datetime | None = None, end: datetime | None = None):
    return [
        d
        for d in bundle.documents
        if d.author_role in roles and (start is None or d.datetime >= start) and (end is None or d.datetime <= end)
    ]


def _note_comp(name: str, hit: tuple[Document, str], points: int) -> ScoreComponent:
    d, sentence = hit
    return ScoreComponent(name=name, value=f'"{_excerpt(sentence)}" ({d.doc_type})', points=points, doc_id=d.doc_id)


class _Window:
    """Observations in the presentation window, with value readers."""

    def __init__(self, bundle: ChartBundle):
        self.arrival = bundle.encounter.arrival
        start, end = self.arrival - PRE_ARRIVAL_GRACE, self.arrival + PRESENTATION_WINDOW
        self.obs = sorted(
            (o for o in bundle.observations if start <= o.datetime <= end), key=lambda o: (o.datetime, o.obs_id)
        )

    def rows(self, read: Callable[[Observation], float | None]) -> list[tuple[Observation, float]]:
        return [(o, v) for o in self.obs if (v := read(o)) is not None]

    def vital(self, kind: str) -> list[tuple[Observation, float]]:
        if kind == "temp":
            return self.rows(lambda o: _temp_c(o) if o.kind == "temp" else None)
        return self.rows(lambda o: _num(o.value) if o.kind == kind else None)

    def analyte(self, key: str) -> list[tuple[Observation, float]]:
        return self.rows(lambda o: _canonical(key, o) if _analyte(o) == key else None)


def _bun_mg_dl(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or NON_BLOOD.search(n) or "ratio" in n or not re.search(r"\bbun\b|urea", n):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 2.8, 1) if "mmol" in (o.unit or "").lower() else v  # urea mmol/L -> BUN mg/dL


def _glucose_mg_dl(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or "glucose" not in n or NON_BLOOD.search(n) or re.search(r"tolerance|a1c|mean", n):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 18) if "mmol" in (o.unit or "").lower() else v


def _hematocrit(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or not re.search(r"hematocrit|haematocrit|\bhct\b", n) or NON_BLOOD.search(n):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 100, 1) if v <= 1 else v


def _blood_ph(o: Observation) -> float | None:
    if _analyte(o) != "ph" or re.search(r"ven|vbg|mixed|cap", o.name.lower()):
        return None  # PSI uses arterial pH; venous samples are left out
    return _canonical("ph", o)


def _threshold_comp(
    name: str,
    rows: list[tuple[Observation, float]],
    hit: Callable[[float], bool],
    points: int,
    shown: Callable[[float], str],
    extreme: Callable[[tuple[Observation, float]], float],
) -> ScoreComponent:
    """Points if any row in the window crosses the cutoff; the worst row is the cited source either way."""
    if not rows:
        return ScoreComponent(name=name, value="not charted")
    crossing = [r for r in rows if hit(r[1])]
    o, v = max(crossing or rows, key=extreme)
    return ScoreComponent(name=name, value=shown(v), points=points if crossing else 0, obs_id=o.obs_id)


def _mental_status(bundle: ChartBundle, win: _Window, name: str, points: int) -> ScoreComponent:
    """Confusion from an ACVPU row or a documented, non-negated mention in the first 24 h; alert and
    oriented (ACVPU 'A' or 'A&O x3') counts as documented absence."""
    for o in win.obs:
        if o.kind == "avpu" and o.value.strip().lower() not in ("a", "alert"):
            return ScoreComponent(name=name, value=f"ACVPU {o.value}", points=points, obs_id=o.obs_id)
    docs = _docs(bundle, DOC_ROLES_FOR_EXAM, win.arrival - PRE_ARRIVAL_GRACE, win.arrival + PRESENTATION_WINDOW)
    hit = find_mention(docs, CONFUSION_TERMS)
    if hit:
        return _note_comp(name, hit, points)
    for o in win.obs:
        if o.kind == "avpu":
            return ScoreComponent(name=name, value=f"ACVPU {o.value} (alert)", points=0, obs_id=o.obs_id)
    for d in sorted(docs, key=lambda d: d.datetime):
        for _, _, sentence in split_sentences(d.text):
            if ORIENTED_RE.search(sentence):
                return _note_comp(name, (d, sentence), 0)
    return ScoreComponent(name=name, value="not documented in the first 24 h")


def _low_bp(win: _Window) -> ScoreComponent:
    """CURB-65 'B': SBP < 90 or DBP <= 60. With only one side charted and normal, the other is unknown."""
    name = "SBP < 90 or DBP ≤ 60"
    sbp = _threshold_comp(name, win.vital("sbp"), lambda v: v < 90, 1, lambda v: f"SBP {_fmt(v)}", lambda r: -r[1])
    dbp = _threshold_comp(name, win.vital("dbp"), lambda v: v <= 60, 1, lambda v: f"DBP {_fmt(v)}", lambda r: -r[1])
    for c in (sbp, dbp):
        if c.points == 1:
            return c
    if sbp.points == 0 and dbp.points == 0:
        return sbp.model_copy(update={"value": f"{sbp.value}, {dbp.value}"})
    shown = next((c.value for c in (sbp, dbp) if c.points == 0), None)
    return ScoreComponent(name=name, value=f"{shown}; other pressure not charted" if shown else "not charted")


def _age_comp(bundle: ChartBundle, name: str, points: Callable[[int], int]) -> ScoreComponent:
    age = bundle.patient.age_on(bundle.encounter.arrival.date())
    if age is None:
        return ScoreComponent(name=name, value="not recorded")
    return ScoreComponent(name=name, value=f"{age} years", points=points(age))


def _band_for_range(lo: int, hi: int, band: Callable[[int], str], lowest: str) -> str | None:
    """Band when the lower bound and the most it could be fall in the same band; else 'at least' a band."""
    b_lo, b_hi = band(lo), band(hi)
    if b_lo == b_hi:
        return b_lo
    return None if b_lo == lowest else f"at least {b_lo}"


def _total(comps: list[ScoreComponent]) -> tuple[int, bool]:
    charted = [c for c in comps if c.points is not None]
    return sum(c.points or 0 for c in charted), len(charted) == len(comps)


# ------------------------------------------------------------------ CURB-65


def curb65_band(total: int) -> str:
    if total <= 1:
        return "low (0-1)"
    if total == 2:
        return "moderate (2)"
    return "high (3-5)"


def curb65(bundle: ChartBundle, win: _Window) -> tuple[list[ScoreComponent], int, bool]:
    comps = [_mental_status(bundle, win, "Confusion", 1)]
    comps.append(
        _threshold_comp(
            "BUN > 19 mg/dL (urea > 7 mmol/L)",
            win.rows(_bun_mg_dl),
            lambda v: v > 19,
            1,
            lambda v: f"{_fmt(v)} mg/dL",
            lambda r: r[1],
        )
    )
    comps.append(
        _threshold_comp("RR ≥ 30", win.vital("rr"), lambda v: v >= 30, 1, lambda v: f"{_fmt(v)}/min", lambda r: r[1])
    )
    comps.append(_low_bp(win))
    comps.append(_age_comp(bundle, "Age ≥ 65", lambda age: 1 if age >= 65 else 0))
    total, complete = _total(comps)
    return comps, total, complete


# ------------------------------------------------------------------ PSI / PORT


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


def psi(bundle: ChartBundle, win: _Window) -> tuple[list[ScoreComponent], int, bool]:
    comps: list[ScoreComponent] = []
    age = bundle.patient.age_on(bundle.encounter.arrival.date())
    sex = (bundle.patient.sex or "").lower()
    if age is None or sex not in ("male", "female", "m", "f"):
        comps.append(ScoreComponent(name="Age (women: age - 10)", value="age or sex not recorded"))
    else:
        female = sex in ("female", "f")
        comps.append(
            ScoreComponent(
                name="Age (women: age - 10)",
                value=f"{age} years, {'female' if female else 'male'}",
                points=age - 10 if female else age,
            )
        )

    # Nursing-home residence and comorbid illness from physician notes (any time in the stay).
    hist_docs = _docs(bundle, DOC_ROLES_FOR_HISTORY)
    nh = None
    for d in sorted(hist_docs, key=lambda d: d.datetime):
        for _, _, sentence in split_sentences(d.text):
            if NURSING_HOME_RE.search(sentence):
                nh = (d, sentence)
                break
        if nh:
            break
    comps.append(
        _note_comp("Nursing home resident", nh, 10)
        if nh
        else ScoreComponent(name="Nursing home resident", value="not found in the gathered notes")
    )
    for name, terms in HISTORY_TERMS.items():
        hit = find_mention(hist_docs, terms)
        comps.append(
            _note_comp(name, hit, HISTORY_POINTS[name])
            if hit
            else ScoreComponent(name=name, value="not found in the gathered notes")
        )

    # Exam findings in the first 24 h.
    comps.append(_mental_status(bundle, win, "Altered mental status", 20))
    comps.append(
        _threshold_comp("RR ≥ 30", win.vital("rr"), lambda v: v >= 30, 20, lambda v: f"{_fmt(v)}/min", lambda r: r[1])
    )
    comps.append(
        _threshold_comp("SBP < 90", win.vital("sbp"), lambda v: v < 90, 20, lambda v: _fmt(v), lambda r: -r[1])
    )
    comps.append(
        _threshold_comp(
            "Temp < 35 or ≥ 40 C",
            win.vital("temp"),
            lambda v: v < 35 or v >= 40,
            15,
            lambda v: f"{_fmt(v)} C",
            lambda r: abs(r[1] - 37.0),
        )
    )
    comps.append(
        _threshold_comp("Pulse ≥ 125", win.vital("hr"), lambda v: v >= 125, 10, lambda v: _fmt(v), lambda r: r[1])
    )

    # Labs and imaging in the first 24 h.
    comps.append(
        _threshold_comp("Arterial pH < 7.35", win.rows(_blood_ph), lambda v: v < 7.35, 30, _fmt, lambda r: -r[1])
    )
    comps.append(
        _threshold_comp(
            "BUN ≥ 30 mg/dL", win.rows(_bun_mg_dl), lambda v: v >= 30, 20, lambda v: f"{_fmt(v)} mg/dL", lambda r: r[1]
        )
    )
    comps.append(
        _threshold_comp(
            "Sodium < 130", win.analyte("sodium"), lambda v: v < 130, 20, lambda v: f"{_fmt(v)} mmol/L", lambda r: -r[1]
        )
    )
    comps.append(
        _threshold_comp(
            "Glucose ≥ 250 mg/dL",
            win.rows(_glucose_mg_dl),
            lambda v: v >= 250,
            10,
            lambda v: f"{_fmt(v)} mg/dL",
            lambda r: r[1],
        )
    )
    comps.append(
        _threshold_comp(
            "Hematocrit < 30%", win.rows(_hematocrit), lambda v: v < 30, 10, lambda v: f"{_fmt(v)}%", lambda r: -r[1]
        )
    )
    pao2 = _threshold_comp(
        "PaO2 < 60 or SpO2 < 90%", win.rows(_pao2), lambda v: v < 60, 10, lambda v: f"PaO2 {_fmt(v)}", lambda r: -r[1]
    )
    if pao2.points != 10:
        spo2 = _threshold_comp(
            "PaO2 < 60 or SpO2 < 90%",
            win.vital("spo2"),
            lambda v: v < 90,
            10,
            lambda v: f"SpO2 {_fmt(v)}%",
            lambda r: -r[1],
        )
        if spo2.points == 10 or pao2.points is None:
            pao2 = spo2
    comps.append(pao2)
    img_docs = _docs(bundle, DOC_ROLES_FOR_IMAGING, win.arrival - PRE_ARRIVAL_GRACE, win.arrival + EFFUSION_WINDOW)
    eff = find_mention(img_docs, EFFUSION_TERMS)
    comps.append(
        _note_comp("Pleural effusion", eff, 10)
        if eff
        else ScoreComponent(name="Pleural effusion", value="not found in notes from the first 48 h")
    )
    total, complete = _total(comps)
    return comps, total, complete


# ------------------------------------------------------------------ entry point


def condition_scores(bundle: ChartBundle, physician_dx: set[str] | None) -> list[ConditionScore]:
    out: list[ConditionScore] = []
    if not physician_dx or not (PNEUMONIA_DX & {t.lower() for t in physician_dx}):
        return out
    dx = find_mention(_docs(bundle, DOC_ROLES_FOR_HISTORY), sorted(PNEUMONIA_DX))
    dx_doc, dx_quote = (dx[0].doc_id, _excerpt(dx[1])) if dx else (None, "")
    win = _Window(bundle)
    window = "worst values in the first 24 hours after arrival"

    comps, total, complete = curb65(bundle, win)
    missing = sum(1 for c in comps if c.points is None)
    out.append(
        ConditionScore(
            kind="curb65",
            name="CURB-65",
            condition="pneumonia",
            dx_doc_id=dx_doc,
            dx_quote=dx_quote,
            value=total,
            complete=complete,
            label=f"CURB-65 {'' if complete else '≥ '}{total}",
            band=_band_for_range(total, total + missing, curb65_band, "low (0-1)"),
            window=window,
            basis="Lim et al. 2003 (Thorax); BTS 2009: 0-1 consider home treatment, 2 consider a short inpatient "
            "stay or hospital-supervised outpatient treatment, 3-5 manage in hospital as severe pneumonia.",
            components=comps,
        )
    )

    comps, total, complete = psi(bundle, win)
    max_more = sum(_PSI_MAX.get(c.name, 0) for c in comps if c.points is None)
    lo, hi = psi_class(total), psi_class(total + max_more)
    if complete:
        label, band = f"PSI {total}, class {lo}", f"class {lo}"
    else:
        label = f"PSI ≥ {total}"
        band = f"class {lo}" if lo == hi else (f"class {lo} or higher" if lo != "II" else None)
    out.append(
        ConditionScore(
            kind="psi",
            name="Pneumonia Severity Index (PORT)",
            condition="pneumonia",
            dx_doc_id=dx_doc,
            dx_quote=dx_quote,
            value=total,
            complete=complete,
            label=label,
            band=band,
            window=window + "; history from physician notes",
            basis="Fine et al. 1997 (NEJM); IDSA/ATS 2019 prefers PSI for site of care: classes I-II outpatient, "
            "III outpatient or brief inpatient observation, IV-V inpatient, always with clinical judgment.",
            components=comps,
            note=None if complete else "History items not found in the notes count as not found, not as absent.",
        )
    )
    return out


_PSI_MAX = {
    "Age (women: age - 10)": 120,
    "Nursing home resident": 10,
    **HISTORY_POINTS,
    "Altered mental status": 20,
    "RR ≥ 30": 20,
    "SBP < 90": 20,
    "Temp < 35 or ≥ 40 C": 15,
    "Pulse ≥ 125": 10,
    "Arterial pH < 7.35": 30,
    "BUN ≥ 30 mg/dL": 20,
    "Sodium < 130": 20,
    "Glucose ≥ 250 mg/dL": 10,
    "Hematocrit < 30%": 10,
    "PaO2 < 60 or SpO2 < 90%": 10,
    "Pleural effusion": 10,
}
