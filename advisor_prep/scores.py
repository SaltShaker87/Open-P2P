"""Published, non-proprietary physiologic scores, calculated by code from charted rows (never by the AI).

- NEWS2 (Royal College of Physicians, 2017), SpO2 scale 1, highest set per hospital day.
- KDIGO 2012 acute kidney injury stage by serum creatinine, worst result per hospital day.
- SOFA (Vincent 1996, as used by Sepsis-3 2016), worst value of each organ system per hospital day.
- Lab threshold flags: results past published cutoffs (lactate, sodium, potassium, pH, hemoglobin level and
  fall, lab-flagged troponin) and results the reporting lab marked critical. One row per flag, worst result.

Missing inputs are never filled in. NEWS2 components are all zero or more, so with inputs missing the
charted components give a lower bound and the score is shown as "≥ N". Every component keeps the id of
the row it came from so the packet can tag it and the advisor can open it.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field

from advisor_prep.models import ChartBundle, MedAdmin, Observation
from advisor_prep.timeline import hospital_day

VITAL_SET_WINDOW = timedelta(minutes=60)  # rows charted within an hour before a reading count as one set
MIN_NEWS2_VITALS = 3  # of RR, SpO2, SBP, HR, temp charted together; fewer gives a misleading total
KDIGO_BASELINE_WINDOW = timedelta(days=7)
KDIGO_RISE_WINDOW = timedelta(hours=48)
HGB_DROP_WINDOW = timedelta(hours=48)
HGB_DROP_G_DL = 2.0
GIVEN_STATUSES = ("given", "new bag", "rate change", "started")  # same as the MAR extractor
MIN_SOFA_SYSTEMS = 3  # of 6 organ systems charted on a day; fewer gives a misleading total

NEWS2_PARAMS = ("rr", "spo2", "o2", "sbp", "hr", "consciousness", "temp")
NEWS2_LABELS = {
    "rr": "RR",
    "spo2": "SpO2",
    "o2": "Air or oxygen",
    "sbp": "SBP",
    "hr": "HR",
    "consciousness": "Consciousness",
    "temp": "Temp",
}


class ScoreComponent(BaseModel):
    name: str
    value: str  # "24", "86%", "on oxygen", "not charted"
    points: int | None = None  # None = input not charted
    obs_id: str | None = None
    admin_id: str | None = None  # MAR row, for vasopressor components
    info: bool = False  # shown for context, not scored (anion gap, a physician-documented score)
    doc_id: str | None = None  # note, for findings only notes give (confusion, comorbidities)
    at_least: bool = False  # points are a lower bound (e.g. vasopressor running, dose not in mcg/kg/min)


class DayScore(BaseModel):
    day: int
    kind: str  # news2 / kdigo / sofa
    value: int  # NEWS2 or SOFA total (lower bound if incomplete) or KDIGO stage 0-3
    complete: bool = True
    label: str  # "NEWS2 ≥ 7", "KDIGO stage 2"
    band: str | None = None
    at: datetime | None = None
    components: list[ScoreComponent] = Field(default_factory=list)
    note: str | None = None


class LabFlag(BaseModel):
    """A lab result past a published cutoff (or marked critical by the lab). Numbers only, no conclusion."""

    key: str  # potassium_low, lactate, hgb_drop, troponin, critical
    day: int
    at: datetime
    label: str  # "Potassium 2.4 mmol/L"
    threshold: str  # "below 2.5 mmol/L"
    basis: str  # where the cutoff comes from
    components: list[ScoreComponent] = Field(default_factory=list)
    note: str | None = None


class Scores(BaseModel):
    news2: list[DayScore] = Field(default_factory=list)
    kdigo: list[DayScore] = Field(default_factory=list)
    sofa: list[DayScore] = Field(default_factory=list)
    flags: list[LabFlag] = Field(default_factory=list)
    flags_not_drawn: list[str] = Field(default_factory=list)  # checked analytes with no result in the record
    # Condition scores (CURB-65, PSI, ...): advisor_prep.condition_scores.ConditionScore, kept as dicts here
    # to avoid a circular import. Only present when a physician documented the diagnosis.
    condition: list[dict[str, Any]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def obs_ids(self) -> set[str]:
        comps = [c for s in self.news2 + self.kdigo + self.sofa for c in s.components]
        comps += [c for f in self.flags for c in f.components]
        comps += [ScoreComponent(**c) for cs in self.condition for c in cs.get("components", [])]
        return {c.obs_id for c in comps if c.obs_id}


def _num(v: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", v or "")
    return float(m.group()) if m else None


def _fmt(x: float) -> str:
    return f"{x:g}"


# ------------------------------------------------------------------ NEWS2


def _band(value: float, above: int, table: list[tuple[float, int]]) -> int:
    """table: ascending (inclusive upper bound, points); values above the last bound score `above`."""
    for upper, pts in table:
        if value <= upper:
            return pts
    return above


def news2_points(param: str, value: float) -> int:
    if param == "rr":
        return _band(value, 3, [(8, 3), (11, 1), (20, 0), (24, 2)])
    if param == "spo2":
        return _band(value, 0, [(91, 3), (93, 2), (95, 1)])
    if param == "sbp":
        return _band(value, 3, [(90, 3), (100, 2), (110, 1), (219, 0)])
    if param == "hr":
        return _band(value, 3, [(40, 3), (50, 1), (90, 0), (110, 1), (130, 2)])
    if param == "temp":
        return _band(value, 2, [(35.0, 3), (36.0, 1), (38.0, 0), (39.0, 1)])
    raise ValueError(param)


def _temp_c(o: Observation) -> float | None:
    v = _num(o.value)
    if v is None:
        return None
    unit = (o.unit or "").lower()
    if "f" in unit or v > 45:
        return round((v - 32) * 5 / 9, 1)
    return v


def _fio2(o: Observation) -> float | None:
    """FiO2 as a fraction (0.21-1.0) from a row charted as a percent or a fraction."""
    v = _num(o.value)
    if v is None:
        return None
    f = v if v <= 1 else v / 100
    return round(f, 2) if 0.21 <= f <= 1.0 else None


def _on_oxygen(o: Observation) -> bool:
    if o.kind == "fio2":
        f = _fio2(o)
        return f is None or f > 0.21
    if (o.device or "").lower() in ("room air", "ra"):
        return False
    v = _num(o.value)
    return v is None or v > 0 or bool(o.device)


def _consciousness_points(o: Observation) -> int | None:
    v = o.value.strip().lower()
    if v in ("a", "alert"):
        return 0
    if v in ("c", "v", "p", "u", "confused", "new confusion", "voice", "pain", "unresponsive"):
        return 3
    return None


def news2_band(total: int, complete: bool, any_three: bool) -> str | None:
    """RCP 2017 clinical-risk bands. With missing inputs only bands the lower bound already reaches are given."""
    if total >= 7:
        return "high (7 or more)"
    if total >= 5:
        return "medium (5-6)" if complete else "at least medium (5-6)"
    if any_three:
        return "low-medium (a single parameter scored 3)" if complete else "at least low-medium (a parameter scored 3)"
    if complete:
        return "low (0-4)"
    return None


def news2_by_day(bundle: ChartBundle) -> list[DayScore]:
    arrival = bundle.encounter.arrival
    obs = sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id))
    by_kind: dict[str, list[Observation]] = {k: [] for k in ("rr", "spo2", "o2", "fio2", "sbp", "hr", "temp", "avpu")}
    for o in obs:
        if o.kind in by_kind:
            by_kind[o.kind].append(o)
    anchors = sorted({o.datetime for k in ("rr", "spo2", "sbp", "hr", "temp") for o in by_kind[k]})
    air = sorted(by_kind["o2"] + by_kind["fio2"], key=lambda o: o.datetime)
    air_times = [o.datetime for o in air]
    times = {k: [o.datetime for o in v] for k, v in by_kind.items()}
    best: dict[int, DayScore] = {}
    for at in anchors:
        comps: list[ScoreComponent] = []
        for param in NEWS2_PARAMS:
            name = NEWS2_LABELS[param]
            if param == "o2":
                i = bisect_right(air_times, at)
                if not i:
                    comps.append(ScoreComponent(name=name, value="not charted"))
                    continue
                last = air[i - 1]
                on = _on_oxygen(last)
                comps.append(
                    ScoreComponent(
                        name=name,
                        value="on oxygen" if on else "room air",
                        points=2 if on else 0,
                        obs_id=last.obs_id,
                    )
                )
                continue
            kind = "avpu" if param == "consciousness" else param
            i = bisect_right(times[kind], at)  # the latest reading no later than this time
            if not i or times[kind][i - 1] < at - VITAL_SET_WINDOW:
                comps.append(ScoreComponent(name=name, value="not charted"))
                continue
            last = by_kind[kind][i - 1]
            if param == "consciousness":
                pts = _consciousness_points(last)
                comps.append(ScoreComponent(name=name, value=last.value, points=pts, obs_id=last.obs_id))
                continue
            v = _temp_c(last) if param == "temp" else _num(last.value)
            if v is None:
                comps.append(ScoreComponent(name=name, value="not charted"))
                continue
            shown = f"{_fmt(v)}%" if param == "spo2" else (f"{_fmt(v)} C" if param == "temp" else _fmt(v))
            comps.append(ScoreComponent(name=name, value=shown, points=news2_points(param, v), obs_id=last.obs_id))
        charted = [c for c in comps if c.points is not None]
        vitals = [c for c in charted if c.name not in ("Air or oxygen", "Consciousness")]
        if len(vitals) < MIN_NEWS2_VITALS:
            continue
        total = sum(c.points or 0 for c in charted)
        complete = len(charted) == len(NEWS2_PARAMS)
        any_three = any(c.points == 3 for c in charted)
        day = max(1, hospital_day(at, arrival))
        ds = DayScore(
            day=day,
            kind="news2",
            value=total,
            complete=complete,
            label=f"NEWS2 {'' if complete else '≥ '}{total}",
            band=news2_band(total, complete, any_three),
            at=at,
            components=comps,
        )
        cur = best.get(day)
        if cur is None or (ds.value, ds.complete) > (cur.value, cur.complete):
            best[day] = ds
    return [best[d] for d in sorted(best)]


# ------------------------------------------------------------------ KDIGO


def _is_creatinine(o: Observation) -> bool:
    n = o.name.lower()
    return o.kind == "lab" and "creatinine" in n and not re.search(r"urine|clearance|ratio|kinase|gfr", n)


def _cr_mg_dl(o: Observation) -> float | None:
    v = _num(o.value)
    if v is None:
        return None
    return round(v / 88.4, 2) if "mol" in (o.unit or "").lower() else v


def kdigo_stage(cr: float, baseline7: float | None, min48: float | None) -> int | None:
    if baseline7 is None and min48 is None:
        return None
    # Rounded so values exactly at a threshold (1.4 - 1.1 = 0.3, 3.3 / 1.1 = 3.0) are not lost to float error.
    ratio = round(cr / baseline7, 2) if baseline7 else 0.0
    rise = round(cr - min48, 2) if min48 is not None else 0.0
    if ratio >= 3.0 or (cr >= 4.0 and (rise >= 0.3 or ratio >= 1.5)):
        return 3
    if ratio >= 2.0:
        return 2
    if ratio >= 1.5 or rise >= 0.3:
        return 1
    return 0


def kdigo_by_day(bundle: ChartBundle) -> tuple[list[DayScore], list[str]]:
    arrival = bundle.encounter.arrival
    rows = [(o, v) for o in bundle.observations if _is_creatinine(o) and (v := _cr_mg_dl(o)) is not None]
    rows.sort(key=lambda r: (r[0].datetime, r[0].obs_id))
    notes: list[str] = []
    if not rows:
        return [], notes
    best: dict[int, DayScore] = {}
    for i, (o, cr) in enumerate(rows):
        prior7 = [r for r in rows[:i] if o.datetime - r[0].datetime <= KDIGO_BASELINE_WINDOW]
        prior48 = [r for r in prior7 if o.datetime - r[0].datetime <= KDIGO_RISE_WINDOW]
        base = min(prior7, key=lambda r: r[1]) if prior7 else None
        low48 = min(prior48, key=lambda r: r[1]) if prior48 else None
        stage = kdigo_stage(cr, base[1] if base else None, low48[1] if low48 else None)
        if stage is None:
            continue
        comps = [ScoreComponent(name="Creatinine", value=f"{_fmt(cr)} mg/dL", obs_id=o.obs_id)]
        detail = []
        if base:
            comps.append(
                ScoreComponent(name="7-day baseline (lowest prior)", value=f"{_fmt(base[1])}", obs_id=base[0].obs_id)
            )
            if cr > base[1]:
                detail.append(f"{cr / base[1]:.1f}x the lowest prior value {_fmt(base[1])}")
            else:
                detail.append(f"down from {_fmt(base[1])}" if cr < base[1] else f"unchanged at {_fmt(cr)}")
        if low48 and round(cr - low48[1], 2) >= 0.3:
            comps.append(ScoreComponent(name="48-h low", value=f"{_fmt(low48[1])}", obs_id=low48[0].obs_id))
            detail.append(f"+{cr - low48[1]:.1f} mg/dL within 48 h")
        day = max(1, hospital_day(o.datetime, arrival))
        ds = DayScore(
            day=day,
            kind="kdigo",
            value=stage,
            label=f"KDIGO stage {stage}" if stage else "No AKI stage by in-stay creatinine rise",
            at=o.datetime,
            components=comps,
            note="; ".join(detail) or None,
        )
        cur = best.get(day)
        if cur is None or ds.value > cur.value:
            best[day] = ds

    # Retrospective look: a first value far above the later low suggests the injury began before arrival,
    # which in-stay comparison cannot stage. Report the numbers only.
    first, low = rows[0], min(rows, key=lambda r: r[1])
    if low[0].datetime > first[0].datetime and first[1] >= 1.5 * low[1]:
        stage = kdigo_stage(first[1], low[1], None) or 0
        notes.append(
            f"First creatinine {_fmt(first[1])} mg/dL (Day {max(1, hospital_day(first[0].datetime, arrival))}) "
            f"is {first[1] / low[1]:.1f}x the later in-stay low of {_fmt(low[1])} "
            f"(Day {max(1, hospital_day(low[0].datetime, arrival))}). Measured against that later value, the "
            f"first result would be KDIGO stage {stage}; in-stay staging above compares only with earlier results."
        )
    return [best[d] for d in sorted(best)], notes


# ------------------------------------------------------------------ SOFA

SOFA_SYSTEMS = ("Respiration", "Coagulation", "Liver", "Cardiovascular", "CNS", "Renal")
RESP_SUPPORT = re.compile(r"vent|bipap|bi-pap|cpap|niv|non-?invasive|high.?flow|hfnc|optiflow|airvo")
PRESSOR_RE = re.compile(r"norepinephrine|levophed|epinephrine|adrenalin|dopamine|dobutamine|vasopressin|phenylephrine")
DOSE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mcg|µg|ug|microgram)s?\s*/\s*kg\s*/\s*min", re.I)


def sofa_points(system: str, value: float, support: bool = False) -> int:
    """Organ-system points from the 1996 SOFA table (Vincent et al.)."""
    if system == "Respiration":  # PaO2/FiO2 in mmHg; 3-4 points need respiratory support
        if value < 100 and support:
            return 4
        if value < 200 and support:
            return 3
        return _band(value, 0, [(299.99, 2), (399.99, 1)])
    if system == "Coagulation":  # platelets x10^3/uL
        return _band(value, 0, [(19.99, 4), (49.99, 3), (99.99, 2), (149.99, 1)])
    if system == "Liver":  # bilirubin mg/dL
        return _band(value, 4, [(1.19, 0), (1.99, 1), (5.99, 2), (11.99, 3)])
    if system == "CNS":  # Glasgow coma score
        return _band(value, 0, [(5, 4), (9, 3), (12, 2), (14, 1)])
    if system == "Renal":  # creatinine mg/dL (urine output not used)
        return _band(value, 4, [(1.19, 0), (1.99, 1), (3.49, 2), (4.99, 3)])
    raise ValueError(system)


def _pressor_points(a: MedAdmin) -> tuple[int | None, bool, str]:
    """(points, at_least, shown). None points = a pressor the SOFA table does not cover."""
    drug = a.medication.lower()
    m = DOSE_RE.search(f"{a.rate or ''} {a.dose or ''}")
    dose = float(m.group(1)) if m else None
    shown = f"{a.medication} {a.rate or a.dose or ''}".strip()
    if "dobutamine" in drug:
        return 2, False, shown
    if "dopamine" in drug:
        if dose is None:
            return 2, True, shown
        return (4 if dose > 15 else 3 if dose > 5 else 2), False, shown
    if re.search(r"norepinephrine|levophed|epinephrine|adrenalin", drug):
        if dose is None:
            return 3, True, shown
        return (4 if dose > 0.1 else 3), False, shown
    return None, False, shown  # vasopressin, phenylephrine: not in the 1996 table


def _platelets(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or not re.search(r"platelet|^plt\b", n):
        return None
    if re.search(r"mean|mpv|volume|function|aggreg|antibod|factor|pf4|large|clump|transfus", n):
        return None
    v = _num(o.value)
    return round(v / 1000) if v is not None and v > 2000 else v


def _bilirubin(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or "bilirubin" not in n or NON_BLOOD.search(n):
        return None
    if re.search(r"direct|indirect|conjugated|unconjugated|neonat|delta", n):
        return None
    v = _num(o.value)
    return round(v / 17.1, 1) if v is not None and "mol" in (o.unit or "").lower() else v


def _pao2(o: Observation) -> float | None:
    n = o.name.lower()
    if o.kind != "lab" or not re.search(r"pao2|\bpo2\b|partial pressure of oxygen|oxygen partial", n):
        return None
    if re.search(r"ven|vbg|mixed|cap", n) or not re.search(r"pao2|art|abg", n):
        return None  # only arterial samples; venous pO2 would give a falsely low ratio
    v = _num(o.value)
    return round(v * 7.5) if v is not None and "kpa" in (o.unit or "").lower() else v


def _gcs(o: Observation) -> float | None:
    if o.kind != "gcs" and not re.search(r"glasgow|\bgcs\b", o.name.lower()):
        return None
    if re.search(r"eye|verbal|motor", o.name.lower()):
        return None
    v = _num(o.value)
    return v if v is not None and 3 <= v <= 15 else None


def pf_ratios(bundle: ChartBundle) -> tuple[list[tuple[Observation, int, float, float, bool]], bool]:
    """(PaO2 row, PaO2/FiO2, PaO2, FiO2, on respiratory support) for each arterial PaO2 with a charted FiO2
    in the hour before, or on room air (0.21). Second value: a PaO2 was charted without a usable FiO2.
    FiO2 is never estimated from an oxygen flow rate."""
    obs = sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id))
    oxy = [o for o in obs if o.kind in ("o2", "fio2")]
    out: list[tuple[Observation, int, float, float, bool]] = []
    missing_fio2 = False
    for o in obs:
        pao2 = _pao2(o)
        if pao2 is None:
            continue
        prior = [r for r in oxy if r.datetime <= o.datetime]
        fio2_rows = [r for r in prior if r.kind == "fio2" and o.datetime - r.datetime <= VITAL_SET_WINDOW]
        last_o2 = next((r for r in reversed(prior) if r.kind == "o2"), None)
        support = bool(last_o2 and RESP_SUPPORT.search((last_o2.device or "").lower()))
        fio2: float | None = None
        if fio2_rows and (f := _fio2(fio2_rows[-1])) is not None:
            fio2 = f
        elif last_o2 is not None and not _on_oxygen(last_o2):
            fio2 = 0.21
        if fio2 is None:
            missing_fio2 = True
            continue
        out.append((o, round(pao2 / fio2), pao2, fio2, support))
    return out, missing_fio2


def sofa_by_day(bundle: ChartBundle) -> tuple[list[DayScore], list[str]]:
    arrival = bundle.encounter.arrival
    obs = sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id))
    notes: list[str] = []

    def day(t: datetime) -> int:
        return max(1, hospital_day(t, arrival))

    # Worst component per day: system -> day -> (points, ScoreComponent)
    worst: dict[str, dict[int, ScoreComponent]] = {s: {} for s in SOFA_SYSTEMS}

    def offer(system: str, d: int, comp: ScoreComponent) -> None:
        cur = worst[system].get(d)
        if cur is None or (comp.points or 0, comp.at_least is False) > (cur.points or 0, cur.at_least is False):
            worst[system][d] = comp

    for o in obs:
        if (v := _platelets(o)) is not None:
            offer(
                "Coagulation",
                day(o.datetime),
                ScoreComponent(
                    name="Platelets", value=f"{_fmt(v)} x10^3/uL", points=sofa_points("Coagulation", v), obs_id=o.obs_id
                ),
            )
        elif (v := _bilirubin(o)) is not None:
            offer(
                "Liver",
                day(o.datetime),
                ScoreComponent(
                    name="Bilirubin", value=f"{_fmt(v)} mg/dL", points=sofa_points("Liver", v), obs_id=o.obs_id
                ),
            )
        elif _is_creatinine(o) and (v := _cr_mg_dl(o)) is not None:
            offer(
                "Renal",
                day(o.datetime),
                ScoreComponent(
                    name="Creatinine", value=f"{_fmt(v)} mg/dL", points=sofa_points("Renal", v), obs_id=o.obs_id
                ),
            )
        elif (v := _gcs(o)) is not None:
            offer(
                "CNS",
                day(o.datetime),
                ScoreComponent(name="GCS", value=_fmt(v), points=sofa_points("CNS", v), obs_id=o.obs_id),
            )

    # Cardiovascular: MAP charted, or calculated from SBP and DBP charted at the same time.
    sbp_at = {o.datetime: o for o in obs if o.kind == "sbp"}
    for o in obs:
        mapv: float | None = None
        if o.kind == "map":
            mapv = _num(o.value)
        elif o.kind == "dbp" and o.datetime in sbp_at:
            s_v, d_v = _num(sbp_at[o.datetime].value), _num(o.value)
            if s_v is not None and d_v is not None:
                mapv = round((s_v + 2 * d_v) / 3)
        if mapv is not None:
            offer(
                "Cardiovascular",
                day(o.datetime),
                ScoreComponent(name="MAP", value=f"{_fmt(mapv)} mmHg", points=1 if mapv < 70 else 0, obs_id=o.obs_id),
            )
    uncovered: set[str] = set()
    for a in sorted(bundle.med_admins, key=lambda a: (a.datetime, a.admin_id)):
        if a.status.lower() not in GIVEN_STATUSES:
            continue
        if not PRESSOR_RE.search(a.medication.lower()):
            continue
        pts, at_least, shown = _pressor_points(a)
        if pts is None:
            uncovered.add(a.medication)
            continue
        offer(
            "Cardiovascular",
            day(a.datetime),
            ScoreComponent(name="Vasopressor", value=shown, points=pts, admin_id=a.admin_id, at_least=at_least),
        )
    if uncovered:
        notes.append(
            f"SOFA cardiovascular: {', '.join(sorted(uncovered))} was given but is not in the 1996 SOFA table, "
            "so it adds no points; the cardiovascular points come from MAP and the listed agents only."
        )

    # Respiration: arterial PaO2 with FiO2 charted within the hour before (room air = 0.21).
    ratios, pao2_without_fio2 = pf_ratios(bundle)
    for o, pf, pao2, fio2, support in ratios:
        offer(
            "Respiration",
            day(o.datetime),
            ScoreComponent(
                name="PaO2/FiO2",
                value=f"{pf} (PaO2 {_fmt(pao2)} / FiO2 {fio2:.2f}{', on support' if support else ''})",
                points=sofa_points("Respiration", pf, support),
                obs_id=o.obs_id,
            ),
        )
    if pao2_without_fio2:
        notes.append(
            "SOFA respiration: an arterial PaO2 was charted without an FiO2 (for example on nasal cannula), so the "
            "PaO2/FiO2 ratio was not calculated. FiO2 is never estimated from the oxygen flow rate."
        )

    days = sorted({d for sys in worst.values() for d in sys})
    out: list[DayScore] = []
    for d in days:
        comps = [worst[sys].get(d) or ScoreComponent(name=sys, value="not charted") for sys in SOFA_SYSTEMS]
        charted = [c for c in comps if c.points is not None]
        if len(charted) < MIN_SOFA_SYSTEMS:
            continue
        total = sum(c.points or 0 for c in charted)
        complete = len(charted) == len(SOFA_SYSTEMS) and not any(c.at_least for c in charted)
        at = max((c_at for c_at in [_component_time(bundle, c) for c in charted] if c_at), default=None)
        out.append(
            DayScore(
                day=d,
                kind="sofa",
                value=total,
                complete=complete,
                label=f"SOFA {'' if complete else '≥ '}{total}",
                at=at,
                components=comps,
                note=f"{len(charted)} of 6 organ systems charted" if len(charted) < 6 else None,
            )
        )
    if out:
        first = out[0]
        for s in out[1:]:
            if s.value - first.value >= 2:
                s.note = "; ".join(filter(None, [s.note, f"up {s.value - first.value} from Day {first.day}"]))
    return out, notes


def _component_time(bundle: ChartBundle, c: ScoreComponent) -> datetime | None:
    if c.obs_id:
        return next((o.datetime for o in bundle.observations if o.obs_id == c.obs_id), None)
    if c.admin_id:
        return next((a.datetime for a in bundle.med_admins if a.admin_id == c.admin_id), None)
    return None


# ------------------------------------------------------------------ lab threshold flags

NON_BLOOD = re.compile(r"urine|\bur\b|csf|pleural|fluid|stool|fecal|ascit|peritoneal|synovial|gastric|sweat")


@dataclass(frozen=True)
class _Analyte:
    label: str  # shown in "not in the record"
    unit: str  # canonical unit
    name_re: re.Pattern[str]
    exclude_re: re.Pattern[str] | None = None


ANALYTES = {
    "lactate": _Analyte("lactate", "mmol/L", re.compile(r"\blact(ate|ic)"), re.compile(r"dehydrogenase|\bld")),
    "sodium": _Analyte("sodium", "mmol/L", re.compile(r"\bsodium\b|^na\b"), re.compile(r"fraction|excret")),
    "potassium": _Analyte("potassium", "mmol/L", re.compile(r"\bpotassium\b|^k\b"), re.compile(r"fraction|excret")),
    "ph": _Analyte("blood pH", "", re.compile(r"(?<![a-z])ph(?![a-z])")),
    "hgb": _Analyte(
        "hemoglobin",
        "g/dL",
        re.compile(r"\bh(a)?emoglobin\b|^hgb\b|^hb\b"),
        re.compile(r"a1c|glyc|carboxy|met|mean|corpuscular|\bfree\b|\bmch"),
    ),
    "troponin": _Analyte("troponin", "", re.compile(r"troponin|\bhs-?tn|\btn[it]\b")),
}


@dataclass(frozen=True)
class _Rule:
    family: str  # one row per family; the highest tier reached is shown
    analyte: str
    direction: str  # high / low
    cut: float
    inclusive: bool
    threshold: str
    basis: str

    def hit(self, v: float) -> bool:
        if self.direction == "high":
            return v >= self.cut if self.inclusive else v > self.cut
        return v <= self.cut if self.inclusive else v < self.cut


# Highest tier first within a family.
RULES = [
    _Rule(
        "lactate", "lactate", "high", 4.0, True, "4 mmol/L or more",
        "CMS SEP-1 measure: lactate 4 mmol/L or more calls for 30 mL/kg crystalloid",
    ),
    _Rule(
        "lactate", "lactate", "high", 2.0, False, "above 2 mmol/L",
        "Sepsis-3 (2016) and CMS SEP-1: lactate above 2 mmol/L is elevated and SEP-1 requires a repeat",
    ),
    _Rule(
        "sodium_low", "sodium", "low", 125.0, False, "below 125 mmol/L",
        "European hyponatraemia guideline (Spasovski 2014): below 125 mmol/L is profound hyponatraemia",
    ),
    _Rule(
        "potassium_low", "potassium", "low", 2.5, False, "below 2.5 mmol/L",
        "Kardalas et al. 2018 (Endocrine Connections) review: below 2.5 mmol/L is severe hypokalemia",
    ),
    _Rule(
        "potassium_high", "potassium", "high", 6.5, True, "6.5 mmol/L or more",
        "UK Kidney Association 2020: 6.5 mmol/L or more is severe hyperkalaemia",
    ),
    _Rule(
        "potassium_high", "potassium", "high", 6.0, True, "6.0 mmol/L or more",
        "UK Kidney Association 2020: 6.0-6.4 mmol/L is moderate hyperkalaemia",
    ),
    _Rule(
        "ph_low", "ph", "low", 7.35, False, "below 7.35",
        "Below the normal blood pH range of 7.35-7.45 (acidemia)",
    ),
    _Rule(
        "hgb_low", "hgb", "low", 7.0, False, "below 7 g/dL",
        "AABB 2023 guideline: restrictive red cell transfusion threshold of 7 g/dL for most hospitalized adults",
    ),
]  # fmt: skip

CRITICAL_FLAGS = {"HH", "LL", "CRITICAL", "CRIT"}


def _tier(tiers: list[_Rule], v: float) -> int | None:
    return next((i for i, r in enumerate(tiers) if r.hit(v)), None)


def _analyte(o: Observation) -> str | None:
    if o.kind != "lab":
        return None
    n = o.name.lower()
    if NON_BLOOD.search(n):
        return None
    for key, a in ANALYTES.items():
        if a.name_re.search(n) and not (a.exclude_re and a.exclude_re.search(n)):
            return key
    return None


def _canonical(key: str, o: Observation) -> float | None:
    v = _num(o.value)
    if v is None:
        return None
    unit = (o.unit or "").lower().replace(" ", "")
    if key == "lactate" and "mg/dl" in unit:
        return round(v / 9.01, 1)
    if key == "hgb" and (unit == "g/l" or ("dl" not in unit and v > 30)):
        return round(v / 10, 1)
    if key == "ph" and not 6.5 <= v <= 8.0:
        return None
    return v


def _shown(key: str, v: float) -> str:
    unit = ANALYTES[key].unit
    return f"{_fmt(v)} {unit}".strip()


def _comp(name: str, o: Observation, value: str) -> ScoreComponent:
    return ScoreComponent(name=name, value=value, obs_id=o.obs_id)


def lab_flags(bundle: ChartBundle) -> tuple[list[LabFlag], list[str]]:
    arrival = bundle.encounter.arrival
    by_key: dict[str, list[tuple[Observation, float]]] = {k: [] for k in ANALYTES}
    for o in sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id)):
        key = _analyte(o)
        if key and (v := _canonical(key, o)) is not None:
            by_key[key].append((o, v))

    def day(o: Observation) -> int:
        return max(1, hospital_day(o.datetime, arrival))

    flags: list[LabFlag] = []
    for family in dict.fromkeys(r.family for r in RULES):
        tiers = [r for r in RULES if r.family == family]
        key = tiers[0].analyte
        rows = by_key[key]
        hits = [(o, v, t) for o, v in rows if (t := _tier(tiers, v)) is not None]
        if not hits:
            continue
        low = tiers[0].direction == "low"
        worst = min(hits, key=lambda h: (h[2], h[1] if low else -h[1]))
        o, v, tier = worst
        rule = tiers[tier]
        name = o.name
        comps = [_comp(name, o, _shown(key, v))]
        last_o, last_v = rows[-1]
        days = sorted({day(h[0]) for h in hits})
        span = f"Day {days[0]}" if len(days) == 1 else f"Days {days[0]}-{days[-1]}"
        note = f"{len(hits)} of {len(rows)} result{'s' if len(rows) != 1 else ''} past the cutoff, {span}"
        if last_o.obs_id != o.obs_id:
            comps.append(_comp(f"Latest {name}", last_o, _shown(key, last_v)))
            note += f"; latest {_shown(key, last_v)} on Day {day(last_o)}"
        flags.append(
            LabFlag(
                key=family,
                day=day(o),
                at=o.datetime,
                label=f"{name} {_shown(key, v)}",
                threshold=rule.threshold,
                basis=rule.basis,
                components=comps,
                note=note,
            )
        )

    # Hemoglobin fall: largest drop from the highest result in the prior 48 hours.
    hgb = by_key["hgb"]
    best_drop: tuple[float, Observation, float, Observation, float] | None = None
    for i, (o, v) in enumerate(hgb):
        prior = [r for r in hgb[:i] if o.datetime - r[0].datetime <= HGB_DROP_WINDOW]
        if not prior:
            continue
        hi_o, hi_v = max(prior, key=lambda r: r[1])
        drop = round(hi_v - v, 2)
        if drop >= HGB_DROP_G_DL and (best_drop is None or drop > best_drop[0]):
            best_drop = (drop, o, v, hi_o, hi_v)
    if best_drop:
        drop, o, v, hi_o, hi_v = best_drop
        flags.append(
            LabFlag(
                key="hgb_drop",
                day=day(o),
                at=o.datetime,
                label=f"{o.name} {_shown('hgb', v)}",
                threshold="fall of 2 g/dL or more within 48 h",
                basis="ISTH major bleeding definition includes a hemoglobin fall of 2 g/dL or more",
                components=[_comp(o.name, o, _shown("hgb", v)), _comp(f"Prior {hi_o.name}", hi_o, _shown("hgb", hi_v))],
                note=f"down {_fmt(drop)} g/dL from {_shown('hgb', hi_v)} on Day {day(hi_o)}",
            )
        )

    # Troponin: no universal cutoff across assays, so only results the lab itself flagged as high.
    trop = by_key["troponin"]
    high = [(o, v) for o, v in trop if (o.flag or "").upper() in {"H", "HH", "CRITICAL", "CRIT", "A"}]
    if high:
        peak_o, peak_v = max(high, key=lambda r: r[1])
        first_o, first_v = trop[0]
        unit = f" {peak_o.unit}" if peak_o.unit else ""
        comps = [_comp(peak_o.name, peak_o, f"{peak_o.value}{unit}")]
        note = f"{len(high)} of {len(trop)} results flagged high"
        if first_o.obs_id != peak_o.obs_id and (first_o.unit or "") == (peak_o.unit or ""):
            comps.append(_comp(f"First {first_o.name}", first_o, f"{first_o.value}{unit}"))
            change = "rose" if peak_v > first_v else "changed"
            note += f"; {change} from {first_o.value} (Day {day(first_o)}) to {peak_o.value} (Day {day(peak_o)})"
        flags.append(
            LabFlag(
                key="troponin",
                day=day(peak_o),
                at=peak_o.datetime,
                label=f"{peak_o.name} {peak_o.value}{unit}",
                threshold=f"flagged high by the lab ({peak_o.flag})",
                basis="Fourth Universal Definition of MI (2018): troponin above the assay's 99th percentile "
                "upper reference limit indicates myocardial injury",
                components=comps,
                note=note,
            )
        )

    # Results the reporting lab marked critical that no rule above already shows.
    shown_ids = {c.obs_id for f in flags for c in f.components}
    crit: dict[str, list[Observation]] = {}
    for o in sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id)):
        if o.kind == "lab" and (o.flag or "").upper() in CRITICAL_FLAGS:
            if o.obs_id in shown_ids:
                f = next(f for f in flags if any(c.obs_id == o.obs_id for c in f.components))
                if "marked critical" not in (f.note or ""):
                    f.note = f"{f.note}; marked critical by the lab" if f.note else "marked critical by the lab"
                continue
            crit.setdefault(o.name.lower(), []).append(o)
    for rows in crit.values():
        o = rows[0]
        unit = f" {o.unit}" if o.unit else ""
        flags.append(
            LabFlag(
                key="critical",
                day=day(o),
                at=o.datetime,
                label=f"{o.name} {o.value}{unit}",
                threshold=f"marked critical by the lab ({o.flag})",
                basis="The reporting lab's own critical-value flag",
                components=[_comp(o.name, o, f"{o.value}{unit}")],
                note=f"{len(rows)} critical results" if len(rows) > 1 else None,
            )
        )

    order = {r.family: i for i, r in enumerate(RULES)} | {"hgb_drop": 90, "troponin": 91, "critical": 99}
    flags.sort(key=lambda f: (f.day, f.at, order.get(f.key, 99)))
    not_drawn = [a.label for k, a in ANALYTES.items() if not by_key[k]]
    return flags, not_drawn


def compute_scores(bundle: ChartBundle) -> Scores:
    from advisor_prep.condition_scores import condition_scores

    news2 = news2_by_day(bundle)
    kdigo, notes = kdigo_by_day(bundle)
    flags, not_drawn = lab_flags(bundle)
    sofa, sofa_notes = sofa_by_day(bundle)
    notes.extend(sofa_notes)
    if not news2 and any(o.kind in ("rr", "spo2", "sbp", "hr", "temp") for o in bundle.observations):
        notes.insert(0, f"NEWS2 not calculated: no time with at least {MIN_NEWS2_VITALS} vital signs charted together.")
    if news2 and not any(c.points is not None for s in news2 for c in s.components if c.name == "Consciousness"):
        notes.insert(
            0, "NEWS2: consciousness level (ACVPU) is not charted in the gathered data, so totals are lower bounds."
        )
    condition = [c.model_dump() for c in condition_scores(bundle)]
    return Scores(
        news2=news2, kdigo=kdigo, sofa=sofa, condition=condition, flags=flags, flags_not_drawn=not_drawn, notes=notes
    )
