"""DKA severity (ADA consensus), and acute pancreatitis: BISAP (Wu 2008) and modified Marshall organ
failure (Revised Atlanta 2012)."""

from __future__ import annotations

import re
from datetime import timedelta

from advisor_prep.condition_scores.base import (
    DOC_ROLES_FOR_HISTORY,
    Card,
    ConditionScore,
    Window,
    any_ph,
    bicarbonate,
    bun_mg_dl,
    chloride,
    creatinine,
    documented,
    effusion_comp,
    excerpt,
    finish,
    glucose_mg_dl,
    mental_status,
    note_number,
    threshold_comp,
    unknown,
    wbc,
)
from advisor_prep.models import ChartBundle, Observation
from advisor_prep.scores import ScoreComponent, _fmt, pf_ratios
from advisor_prep.timeline import hospital_day

DKA_TERMS = ["diabetic ketoacidosis", "dka", "euglycemic dka", "euglycemic diabetic ketoacidosis"]
PANCREATITIS_TERMS = ["acute pancreatitis", "pancreatitis", "gallstone pancreatitis", "alcoholic pancreatitis"]
CHRONIC_ONLY = re.compile(r"\bchronic pancreatitis\b(?!.*\bacute\b)", re.I)

GRADES = ["below the DKA range", "mild", "moderate", "severe"]
NOTE_PH = re.compile(r"\bph\s*(?:of|was|is|=|:)?\s*(\d\.\d{1,2})\b", re.I)
NOTE_BICARB = re.compile(
    r"\b(?:bicarbonate|bicarb|hco3|serum co2|co2)\s*(?:of|was|is|=|:)?\s*(\d{1,2}(?:\.\d)?)\b(?!\s*(?:mmhg|%))", re.I
)
NOTE_GAP = re.compile(r"\banion gap\s*(?:of|was|is|=|:)?\s*(\d{1,2})\b", re.I)


def dka_ph_grade(ph: float) -> int:
    return 3 if ph < 7.0 else 2 if ph < 7.25 else 1 if ph <= 7.30 else 0


def dka_bicarb_grade(hco3: float) -> int:
    return 3 if hco3 < 10 else 2 if hco3 < 15 else 1 if hco3 <= 18 else 0


def _lowest_or_note(
    win: Window, rows: list[tuple[Observation, float]], pattern: re.Pattern[str], name: str, grade, unit: str
) -> ScoreComponent:
    if rows:
        o, v = min(rows, key=lambda r: r[1])
        return ScoreComponent(name=name, value=f"{_fmt(v)}{unit}", points=grade(v), obs_id=o.obs_id)
    hit = note_number(win, pattern)
    if hit:
        d, s, v = hit
        return ScoreComponent(
            name=name,
            value=f'{_fmt(v)}{unit}, from the note: "{excerpt(s)}" ({d.doc_type})',
            points=grade(v),
            doc_id=d.doc_id,
        )
    return unknown(name)


def dka(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    ph = _lowest_or_note(win, win.rows(any_ph), NOTE_PH, "pH (grade)", dka_ph_grade, "")
    hco3 = _lowest_or_note(win, win.rows(bicarbonate), NOTE_BICARB, "Bicarbonate (grade)", dka_bicarb_grade, " mmol/L")
    comps = [ph, hco3]
    # Anion gap: calculated from sodium, chloride and bicarbonate drawn together, else a lab row or note value.
    gap = None
    na = {o.datetime: (o, v) for o, v in win.analyte("sodium")}
    cl = {o.datetime: v for o, v in win.rows(chloride)}
    for o, v in win.rows(bicarbonate):
        if o.datetime in na and o.datetime in cl:
            g = na[o.datetime][1] - (cl[o.datetime] + v)
            if gap is None or g > gap[1]:
                gap = (o, g)
    if gap:
        comps.append(
            ScoreComponent(name="Anion gap (Na - Cl - HCO3)", value=_fmt(gap[1]), obs_id=gap[0].obs_id, info=True)
        )
    elif hit := note_number(win, NOTE_GAP, DOC_ROLES_FOR_HISTORY):
        d, _s, v = hit
        comps.append(
            ScoreComponent(
                name="Anion gap", value=f"{_fmt(v)}, from the note ({d.doc_type})", doc_id=d.doc_id, info=True
            )
        )
    glu = win.rows(glucose_mg_dl)
    if glu:
        o, v = max(glu, key=lambda r: r[1])
        comps.append(ScoreComponent(name="Glucose (highest)", value=f"{_fmt(v)} mg/dL", obs_id=o.obs_id, info=True))
    comps.append(
        mental_status(win, "Mental status (stupor or coma suggests severe)", 0).model_copy(update={"info": True})
    )

    grades = [c.points for c in (ph, hco3) if c.points is not None]
    worst = max(grades) if grades else None
    if worst is None:
        label, band, complete = "DKA severity not determinable (pH and bicarbonate not charted)", None, False
    else:
        complete = len(grades) == 2
        by = "; ".join(
            f"{short} {c.value.split(',')[0]}: {GRADES[c.points]}"
            for short, c in (("pH", ph), ("bicarbonate", hco3))
            if c.points is not None
        )
        missing = "" if complete else f"; {'pH' if ph.points is None else 'bicarbonate'} not charted"
        if complete or worst == 3:
            label, band = f"DKA severity: {GRADES[worst]} ({by}{missing})", GRADES[worst]
        else:
            label = f"DKA severity: at least {GRADES[worst]} ({by}{missing})"
            band = f"at least {GRADES[worst]}" if worst > 0 else None
    return ConditionScore(
        kind="dka",
        name="DKA severity",
        condition="diabetic ketoacidosis",
        dx_doc_id=dx[0].doc_id,
        dx_quote=excerpt(dx[1]),
        value=worst if worst is not None else -1,
        complete=complete,
        label=label,
        band=band,
        window="lowest pH and bicarbonate in the first 24 hours after arrival (a physician's note value if no lab row)",
        basis="ADA hyperglycemic crises consensus (Kitabchi 2009; Umpierrez 2024): mild pH 7.25-7.30 or "
        "bicarbonate 15-18, moderate pH 7.00-7.24 or bicarbonate 10-14.9, severe pH below 7.00 or bicarbonate "
        "below 10. The more severe of the two grades is shown. Grades: 0 below range, 1 mild, 2 moderate, 3 severe.",
        components=comps,
    )


# ------------------------------------------------------------------ pancreatitis


def _sirs(win: Window) -> ScoreComponent:
    """SIRS (2 or more of temp, HR, RR, WBC criteria) from the first 24 h."""
    name = "SIRS (2 or more criteria)"
    checks = [
        ("Temp < 36 or > 38 C", win.vital("temp"), lambda v: v < 36 or v > 38),
        ("HR > 90", win.vital("hr"), lambda v: v > 90),
        ("RR > 20", win.vital("rr"), lambda v: v > 20),
        ("WBC > 12 or < 4", win.rows(wbc), lambda v: v > 12 or v < 4),
    ]
    present, unknown_n, shown, src = 0, 0, [], None
    for label, rows, hit in checks:
        if not rows:
            unknown_n += 1
            continue
        crossing = [r for r in rows if hit(r[1])]
        if crossing:
            present += 1
            o, v = crossing[0]
            shown.append(f"{label}: {_fmt(v)}")
            src = src or o
    if present >= 2:
        return ScoreComponent(name=name, value="; ".join(shown), points=1, obs_id=src.obs_id if src else None)
    if present + unknown_n < 2:
        return ScoreComponent(
            name=name, value=f"{present} of 4 criteria" + (f" ({shown[0]})" if shown else ""), points=0
        )
    return unknown(name, f"{present} criteria present, {unknown_n} not charted")


def bisap_band(total: int) -> str:
    return "higher risk (3-5)" if total >= 3 else "lower risk (0-2)"


def bisap(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    card.add(
        threshold_comp(
            "BUN > 25 mg/dL", win.rows(bun_mg_dl), lambda v: v > 25, 1, lambda v: f"{_fmt(v)} mg/dL", lambda r: r[1]
        ),
        hi=1,
    )
    card.add(mental_status(win, "Impaired mental status (GCS < 15 or disoriented)", 1, gcs_below=15), hi=1)
    card.add(_sirs(win), hi=1)
    age = win.age()
    card.add(
        ScoreComponent(name="Age > 60", value=f"{age} years", points=1 if age > 60 else 0)
        if age is not None
        else unknown("Age > 60", "not recorded"),
        hi=1,
    )
    card.add(effusion_comp(win, 1, hours=24), hi=1)
    return finish(
        card,
        kind="bisap",
        name="BISAP",
        short="BISAP",
        condition="acute pancreatitis",
        dx=dx,
        basis="Wu et al. 2008 (Gut): 3 or more within the first 24 hours marks higher in-hospital mortality "
        "(about 5% at 3 rising to about 20% at 5) and more organ failure.",
        band=bisap_band,
        lowest="lower risk (0-2)",
    )


def marshall_resp(pf: float) -> int:
    return 0 if pf > 400 else 1 if pf > 300 else 2 if pf > 200 else 3 if pf > 101 else 4


def marshall_renal(cr: float) -> int:
    return 0 if cr < 1.4 else 1 if cr < 1.9 else 2 if cr < 3.6 else 3 if cr <= 4.9 else 4


PERSISTENT = timedelta(hours=48)


def marshall(bundle: ChartBundle, dx: tuple) -> ConditionScore:
    """Modified Marshall over the whole stay: worst score per organ system, organ failure (2 or more), and
    whether failure lasted over 48 hours with no normal reading in between."""
    arrival = bundle.encounter.arrival
    readings: dict[str, list[tuple[Observation, int, str]]] = {"Respiratory": [], "Renal": [], "Cardiovascular": []}
    ratios, _ = pf_ratios(bundle)
    for o, pf, pao2, fio2, _sup in ratios:
        readings["Respiratory"].append((o, marshall_resp(pf), f"PaO2/FiO2 {pf} (PaO2 {_fmt(pao2)} / FiO2 {fio2:.2f})"))
    obs = sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id))
    for o in obs:
        if (v := creatinine(o)) is not None:
            readings["Renal"].append((o, marshall_renal(v), f"creatinine {_fmt(v)} mg/dL"))
    ph_by_day: dict[int, float] = {}
    for o in obs:
        if (v := any_ph(o)) is not None:
            d = hospital_day(o.datetime, arrival)
            ph_by_day[d] = min(v, ph_by_day.get(d, 9.0))
    cv_lower_bound = False
    for o in obs:
        if o.kind == "sbp" and (v := _num_or_none(o.value)) is not None:
            if v >= 90:
                readings["Cardiovascular"].append((o, 0, f"SBP {_fmt(v)}"))
                continue
            ph = ph_by_day.get(hospital_day(o.datetime, arrival))
            if ph is not None and ph < 7.2:
                readings["Cardiovascular"].append((o, 4, f"SBP {_fmt(v)} with pH {_fmt(ph)}"))
            elif ph is not None and ph < 7.3:
                readings["Cardiovascular"].append((o, 3, f"SBP {_fmt(v)} with pH {_fmt(ph)}"))
            else:
                cv_lower_bound = True
                readings["Cardiovascular"].append((o, 1, f"SBP {_fmt(v)} (fluid response not determinable)"))

    comps: list[ScoreComponent] = []
    failing: list[str] = []
    persistent: list[str] = []
    for system, rows in readings.items():
        if not rows:
            comps.append(unknown(system))
            continue
        o, pts, text = max(rows, key=lambda r: r[1])
        day = max(1, hospital_day(o.datetime, arrival))
        at_least = system == "Cardiovascular" and pts == 1 and cv_lower_bound
        comps.append(
            ScoreComponent(name=system, value=f"{text}, Day {day}", points=pts, obs_id=o.obs_id, at_least=at_least)
        )
        fails = [r for r in rows if r[1] >= 2]
        if fails:
            first = fails[0][0].datetime
            last = fails[-1][0].datetime
            normal_between = any(r[1] < 2 and first < r[0].datetime < last for r in rows)
            days = f"Days {max(1, hospital_day(first, arrival))}-{max(1, hospital_day(last, arrival))}"
            failing.append(f"{system.lower()} ({days})")
            if last - first > PERSISTENT and not normal_between:
                persistent.append(system.lower())
    worst = max((c.points for c in comps if c.points is not None), default=None)
    if worst is None:
        label, band = "Marshall: not assessable (no PaO2/FiO2, creatinine or blood pressure rows)", None
    elif failing:
        label = f"Marshall organ failure (score 2 or more): {', '.join(failing)}"
        band = (
            f"persistent over 48 h ({', '.join(persistent)}): the Revised Atlanta criterion for severe disease"
            if persistent
            else "transient (not shown to last over 48 h)"
        )
    else:
        label, band = f"Marshall: no organ failure in charted values (highest system score {worst})", None
    missing = [c.name for c in comps if c.points is None]
    return ConditionScore(
        kind="marshall",
        name="Modified Marshall (organ failure)",
        condition="acute pancreatitis",
        dx_doc_id=dx[0].doc_id,
        dx_quote=excerpt(dx[1]),
        value=worst if worst is not None else -1,
        complete=not missing and not cv_lower_bound,
        label=label,
        band=band,
        window="whole stay, worst reading per organ system",
        basis="Revised Atlanta classification (Banks et al. 2013, Gut): organ failure is a modified Marshall "
        "score of 2 or more in any system; failure lasting over 48 hours defines severe acute pancreatitis. "
        "SBP under 90 scores 1 unless pH is charted; fluid response cannot be read from charted data.",
        components=comps,
        note=f"Not charted: {', '.join(missing)}." if missing else None,
    )


def _num_or_none(v: str) -> float | None:
    from advisor_prep.scores import _num

    return _num(v)


def scores(bundle: ChartBundle) -> list[ConditionScore]:
    out: list[ConditionScore] = []
    win = Window(bundle)
    if d := documented(bundle, DKA_TERMS):
        out.append(dka(bundle, win, d))
    if p := documented(bundle, PANCREATITIS_TERMS, exclude=CHRONIC_ONLY):
        out.extend([bisap(bundle, win, p), marshall(bundle, p)])
    return out
