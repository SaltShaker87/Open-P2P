"""Published, non-proprietary physiologic scores, calculated by code from charted rows (never by the AI).

- NEWS2 (Royal College of Physicians, 2017), SpO2 scale 1, highest set per hospital day.
- KDIGO 2012 acute kidney injury stage by serum creatinine, worst result per hospital day.

Missing inputs are never filled in. NEWS2 components are all zero or more, so with inputs missing the
charted components give a lower bound and the score is shown as "≥ N". Every component keeps the id of
the row it came from so the packet can tag it and the advisor can open it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from advisor_prep.models import ChartBundle, Observation
from advisor_prep.timeline import hospital_day

VITAL_SET_WINDOW = timedelta(minutes=60)  # rows charted within an hour before a reading count as one set
MIN_NEWS2_VITALS = 3  # of RR, SpO2, SBP, HR, temp charted together; fewer gives a misleading total
KDIGO_BASELINE_WINDOW = timedelta(days=7)
KDIGO_RISE_WINDOW = timedelta(hours=48)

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


class DayScore(BaseModel):
    day: int
    kind: str  # news2 / kdigo
    value: int  # NEWS2 total (lower bound if incomplete) or KDIGO stage 0-3
    complete: bool = True
    label: str  # "NEWS2 ≥ 7", "KDIGO stage 2"
    band: str | None = None
    at: datetime | None = None
    components: list[ScoreComponent] = Field(default_factory=list)
    note: str | None = None


class Scores(BaseModel):
    news2: list[DayScore] = Field(default_factory=list)
    kdigo: list[DayScore] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def obs_ids(self) -> set[str]:
        return {c.obs_id for s in self.news2 + self.kdigo for c in s.components if c.obs_id}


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


def _on_oxygen(o: Observation) -> bool:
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
    by_kind: dict[str, list[Observation]] = {k: [] for k in ("rr", "spo2", "o2", "sbp", "hr", "temp", "avpu")}
    for o in obs:
        if o.kind in by_kind:
            by_kind[o.kind].append(o)
    anchors = sorted({o.datetime for k in ("rr", "spo2", "sbp", "hr", "temp") for o in by_kind[k]})
    best: dict[int, DayScore] = {}
    for at in anchors:
        comps: list[ScoreComponent] = []
        for param in NEWS2_PARAMS:
            name = NEWS2_LABELS[param]
            if param == "o2":
                rows = [o for o in by_kind["o2"] if o.datetime <= at]
                if not rows:
                    comps.append(ScoreComponent(name=name, value="not charted"))
                    continue
                last = rows[-1]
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
            rows = [o for o in by_kind[kind] if at - VITAL_SET_WINDOW <= o.datetime <= at]
            if not rows:
                comps.append(ScoreComponent(name=name, value="not charted"))
                continue
            last = rows[-1]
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


def compute_scores(bundle: ChartBundle) -> Scores:
    news2 = news2_by_day(bundle)
    kdigo, notes = kdigo_by_day(bundle)
    if not news2 and any(o.kind in ("rr", "spo2", "sbp", "hr", "temp") for o in bundle.observations):
        notes.insert(0, f"NEWS2 not calculated: no time with at least {MIN_NEWS2_VITALS} vital signs charted together.")
    if news2 and not any(c.points is not None for s in news2 for c in s.components if c.name == "Consciousness"):
        notes.insert(
            0, "NEWS2: consciousness level (ACVPU) is not charted in the gathered data, so totals are lower bounds."
        )
    return Scores(news2=news2, kdigo=kdigo, notes=notes)
