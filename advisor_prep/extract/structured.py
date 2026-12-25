"""Facts from structured chart data (MAR, flowsheets, labs, encounter). No AI needed.

Structured records are the most reliable source for exact values (dose, route, rate, flow), so these
facts are built by code and quote the record line itself.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta

from advisor_prep.models import (
    Category,
    ChartBundle,
    MedAdmin,
    Observation,
    RawFact,
    SourceRef,
)
from advisor_prep.timeline import fmt_dt

FLUIDS = {
    "normal saline": "Normal saline",
    "0.9% sodium chloride": "Normal saline",
    "sodium chloride 0.9%": "Normal saline",
    "lactated ringer": "Lactated Ringer's",
    "lactated ringers": "Lactated Ringer's",
    "d5w": "D5W",
    "d5 1/2ns": "D5 1/2 NS",
    "d5ns": "D5NS",
    "half normal saline": "Half normal saline",
    "plasma-lyte": "Plasma-Lyte",
}

RATE_CONTROL = ["diltiazem", "metoprolol", "amiodarone", "esmolol", "digoxin"]
PRESSORS = ["norepinephrine", "vasopressin", "phenylephrine", "dopamine", "epinephrine"]

# Lab name -> medication or procedure words that count as acting on an abnormal value.
LAB_ACTIONS = {
    "potassium": ["potassium chloride", "kcl", "potassium phosphate"],
    "magnesium": ["magnesium sulfate", "magnesium"],
    "phosphorus": ["potassium phosphate", "sodium phosphate"],
    "hemoglobin": ["packed red", "prbc", "red blood cells", "transfus"],
    "glucose": ["insulin"],
    "lactate": ["bolus"],
    "sodium": ["hypertonic", "3% saline", "normal saline", "tolvaptan"],
    "calcium": ["calcium gluconate", "calcium chloride"],
    "troponin": ["heparin"],
    "inr": ["vitamin k", "phytonadione", "fresh frozen plasma", "ffp"],
}


def fluid_name(med: str) -> str | None:
    low = med.lower()
    for k, v in FLUIDS.items():
        if k in low:
            return v
    return None


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def mar_quote(a: MedAdmin) -> str:
    parts = [a.medication]
    if a.dose:
        parts.append(a.dose)
    parts.append(a.route)
    if a.rate:
        parts.append(f"at {a.rate}")
    if a.frequency:
        parts.append(a.frequency)
    return f"MAR: {' '.join(parts)}, {a.status} {fmt_dt(a.datetime)}"


def mar_fact(a: MedAdmin) -> RawFact | None:
    if a.status.lower() not in ("given", "new bag", "rate change", "started"):
        return None
    route = a.route.upper()
    fluid = fluid_name(a.medication)
    ev: dict[str, object] = {
        "medication": a.medication,
        "dose": a.dose,
        "route": "IV" if route in ("IV", "IVPB", "IVP") else route,
        "frequency": a.frequency,
        "rate": a.rate,
        "continuous": a.continuous,
    }
    if fluid:
        kind = a.fluid_kind or ("continuous" if a.continuous else "bolus")
        kind = "maintenance" if kind == "continuous" else kind
        ev["fluid"] = fluid
        ev["fluid_kind"] = kind
        ev["continuous"] = kind == "maintenance"
        if kind == "bolus":
            stmt = f"{fluid} {a.dose or ''} IV bolus".replace("  ", " ")
        else:
            stmt = f"{fluid} IV at {a.rate} (maintenance rate)"
        cat = Category.IV_MED
    elif ev["route"] == "IV":
        cat = Category.IV_MED
        if a.continuous:
            stmt = f"{_cap(a.medication)} infusion at {a.rate}" if a.rate else f"{_cap(a.medication)} infusion"
        else:
            freq = f" ({a.frequency})" if a.frequency else ""
            stmt = f"{_cap(a.medication)} {a.dose or ''} IV{freq}".replace("  ", " ")
    elif route in ("PO", "ORAL", "NG", "PEG"):
        cat = Category.ORAL_MED
        freq = f" ({a.frequency})" if a.frequency else ""
        stmt = f"{_cap(a.medication)} {a.dose or ''} {route}{freq}".replace("  ", " ")
    else:
        cat = Category.OTHER
        freq = f" ({a.frequency})" if a.frequency else ""
        stmt = f"{_cap(a.medication)} {a.dose or ''} {route}{freq}".replace("  ", " ")
    return RawFact(
        category=cat,
        statement=stmt.strip(),
        quote=mar_quote(a),
        source=SourceRef(kind="mar", ref_id=a.admin_id, label="MAR", datetime=a.datetime),
        datetime=a.datetime,
        exact_value={k: v for k, v in ev.items() if v not in (None, "")},
        extractor="structured",
    )


def obs_quote(o: Observation) -> str:
    unit = f" {o.unit}" if o.unit else ""
    dev = f" ({o.device})" if o.device else ""
    flag = f" [{o.flag}]" if o.flag else ""
    kind = "Lab" if o.kind == "lab" else "Flowsheet"
    return f"{kind}: {o.name} {o.value}{unit}{dev}{flag} {fmt_dt(o.datetime)}"


def _num(v: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", v)
    return float(m.group(0)) if m else None


class _Timeline:
    """MAR and oxygen rows sorted by time once, so each observation looks up only its own window."""

    def __init__(self, bundle: ChartBundle):
        self.o2 = sorted((o for o in bundle.observations if o.kind == "o2"), key=lambda o: o.datetime)
        self.o2_times = [o.datetime for o in self.o2]
        self.meds = bundle.med_admins
        self.med_order = sorted(range(len(self.meds)), key=lambda i: self.meds[i].datetime)
        self.med_times = [self.meds[i].datetime for i in self.med_order]


def _admins_within(tl: _Timeline, start: datetime, hours: float, words: list[str]) -> list[MedAdmin]:
    """Matching doses from 30 minutes before start to `hours` after it, both ends included, in chart order."""
    lo = bisect_left(tl.med_times, start - timedelta(minutes=30))
    hi = bisect_right(tl.med_times, start + timedelta(hours=hours))
    out = []
    for i in sorted(tl.med_order[lo:hi]):
        a = tl.meds[i]
        hay = f"{a.medication} {a.fluid_kind or ''} {a.dose or ''}".lower()
        if any(w in hay for w in words):
            out.append(a)
    return out


def _o2_flow(o: Observation) -> float:
    if (o.device or "").lower() in ("room air", "ra"):
        return 0.0
    return _num(o.value) or 0.0


def obs_fact(o: Observation, tl: _Timeline) -> RawFact | None:
    src = SourceRef(
        kind="lab" if o.kind == "lab" else "flowsheet",
        ref_id=o.obs_id,
        label="Lab result" if o.kind == "lab" else "Flowsheet",
        datetime=o.datetime,
    )
    quote = obs_quote(o)
    val = _num(o.value)

    def mk(cat: Category, stmt: str, ev: dict[str, object]) -> RawFact:
        return RawFact(
            category=cat,
            statement=stmt,
            quote=quote,
            source=src,
            datetime=o.datetime,
            exact_value=ev,
            extractor="structured",
        )

    if o.kind == "o2":
        device = o.device or "oxygen"
        if device.lower() in ("room air", "ra"):
            return mk(Category.OXYGEN, "Room air", {"on_oxygen": False, "device": "room air"})
        if not _num(o.value):
            return mk(Category.OXYGEN, f"On {device}", {"on_oxygen": True, "device": device})
        flow = f"{o.value} {o.unit or 'L/min'}"
        return mk(Category.OXYGEN, f"Oxygen {flow} by {device}", {"on_oxygen": True, "flow": flow, "device": device})

    if o.kind == "spo2" and val is not None and val < 90:
        now = bisect_right(tl.o2_times, o.datetime)
        before = _o2_flow(tl.o2[now - 1]) if now else 0.0
        after = tl.o2[now : bisect_right(tl.o2_times, o.datetime + timedelta(hours=2))]
        acted = any(_o2_flow(r) > before for r in after)
        ev = {"spo2": o.value, "acted_on": acted}
        if acted:
            r = next(r for r in after if _o2_flow(r) > before)
            flow = f"{r.value} {r.unit or 'L/min'}"
            return RawFact(
                category=Category.VITAL_ACTED,
                statement=f"SpO2 {o.value}%, oxygen increased to {flow}",
                quote=f"{quote}; {obs_quote(r)}",
                source=src,
                datetime=o.datetime,
                exact_value={**ev, "flow": flow},
                extractor="structured",
            )
        return mk(Category.VITAL, f"SpO2 {o.value}%", ev)

    if o.kind == "sbp" and val is not None and val < 90:
        acts = _admins_within(tl, o.datetime, 3, ["bolus", *PRESSORS])
        if acts:
            return mk(
                Category.VITAL_ACTED,
                f"Systolic BP {o.value}, treated with {acts[0].medication}",
                {"sbp": o.value, "acted_on": True, "action": acts[0].medication},
            )
        return mk(Category.VITAL, f"Systolic BP {o.value}", {"sbp": o.value, "acted_on": False})

    if o.kind == "hr" and val is not None and val > 120:
        acts = [a for a in _admins_within(tl, o.datetime, 3, RATE_CONTROL) if a.route.upper() == "IV"]
        if acts:
            return mk(
                Category.VITAL_ACTED,
                f"Heart rate {o.value}, treated with IV {acts[0].medication}",
                {"hr": o.value, "acted_on": True, "action": acts[0].medication},
            )
        return mk(Category.VITAL, f"Heart rate {o.value}", {"hr": o.value, "acted_on": False})

    if o.kind == "temp" and val is not None and ((val >= 38.0 and val < 45) or val >= 100.4):
        return mk(Category.VITAL, f"Temperature {o.value} {o.unit or ''}".strip(), {"temp": o.value, "fever": True})

    if o.kind == "lab" and o.flag:
        key = next((k for k in LAB_ACTIONS if k in o.name.lower()), None)
        acts = _admins_within(tl, o.datetime, 8, LAB_ACTIONS[key]) if key else []
        acts = [a for a in acts if a.route.upper() == "IV" or "bolus" in (a.fluid_kind or "")]
        unit = f" {o.unit}" if o.unit else ""
        if acts:
            a = acts[0]
            return RawFact(
                category=Category.LAB_ACTED,
                statement=f"{o.name} {o.value}{unit} ({o.flag}), treated with {a.medication} {a.dose or ''} IV".strip(),
                quote=f"{quote}; {mar_quote(a)}",
                source=src,
                datetime=o.datetime,
                exact_value={
                    "lab": o.name,
                    "value": o.value,
                    "flag": o.flag,
                    "acted_on": True,
                    "action": a.medication,
                    "dose": a.dose,
                },
                extractor="structured",
            )
        return mk(
            Category.LAB,
            f"{o.name} {o.value}{unit} ({o.flag})",
            {"lab": o.name, "value": o.value, "flag": o.flag, "acted_on": False},
        )
    return None


def encounter_facts(bundle: ChartBundle) -> list[RawFact]:
    e = bundle.encounter
    src = SourceRef(kind="encounter", ref_id=e.encounter_id, label="Encounter record")
    age = bundle.patient.age_on(e.arrival.date())
    age_txt = f", age {age}" if age is not None else ""
    out = [
        RawFact(
            category=Category.ENCOUNTER,
            statement=f"Arrived {fmt_dt(e.arrival)}",
            quote=f"Encounter: arrival {fmt_dt(e.arrival)}{age_txt}",
            source=src.model_copy(update={"datetime": e.arrival}),
            datetime=e.arrival,
            exact_value={"event": "arrival", "age": age},
            extractor="structured",
        ),
    ]
    if e.admit_order_time:
        status = (e.admit_status or "admission").lower()
        out.append(
            RawFact(
                category=Category.ENCOUNTER,
                statement=f"{_cap(status)} order {fmt_dt(e.admit_order_time)}",
                quote=f"Encounter: {status} order {fmt_dt(e.admit_order_time)}",
                source=src.model_copy(update={"datetime": e.admit_order_time}),
                datetime=e.admit_order_time,
                exact_value={"event": "admit_order", "status": status},
                extractor="structured",
            )
        )
    if e.discharge:
        out.append(
            RawFact(
                category=Category.ENCOUNTER,
                statement=f"Discharged {fmt_dt(e.discharge)}",
                quote=f"Encounter: discharge {fmt_dt(e.discharge)}, "
                f"{(e.discharge.date() - e.arrival.date()).days} midnights after arrival",
                source=src.model_copy(update={"datetime": e.discharge}),
                datetime=e.discharge,
                exact_value={"event": "discharge", "midnights": (e.discharge.date() - e.arrival.date()).days},
                extractor="structured",
            )
        )
    return out


def structured_facts(bundle: ChartBundle) -> list[RawFact]:
    out = encounter_facts(bundle)
    for a in sorted(bundle.med_admins, key=lambda x: x.datetime):
        f = mar_fact(a)
        if f:
            out.append(f)
    tl = _Timeline(bundle)
    for o in sorted(bundle.observations, key=lambda x: x.datetime):
        f = obs_fact(o, tl)
        if f:
            out.append(f)
    return out
