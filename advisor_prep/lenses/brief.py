"""The two lenses over one checked fact base (spec 12b secondary review, 12c peer-to-peer).

All text here is built from checked facts by templates, then every sentence is run through the rule
engine again (pipeline step 7). A sentence that fails a rule is dropped and logged.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from advisor_prep.grid import DayRow, Grid, GridItem
from advisor_prep.models import (
    REQUEST_TYPE_LABELS,
    Category,
    Direction,
    Encounter,
    Fact,
    PayerType,
    RequestType,
    Section,
    Sentence,
    Strength,
)
from advisor_prep.timeline import fmt_date, fmt_dt, fmt_time

MENTAL_STATUS_SYMPTOMS = (
    "confus",
    "disoriented",
    "altered mental status",
    "ams",
    "agitat",
    "letharg",
    "somnolent",
)
MENTAL_STATUS_DX = ("encephalopathy", "delirium", "altered mental status", "dementia", "withdrawal")


class Header(BaseModel):
    nurse_message: str
    request_type: RequestType
    request_type_label: str
    payer: str
    payer_type: PayerType
    hospital_day: int
    midnights: int
    status: str | None
    admit_order_time: str | None
    arrival: str
    discharge: str | None
    service: str | None


class DayCompare(BaseModel):
    before_day: int | None
    after_day: int | None
    before_label: str
    after_label: str
    before: list[Sentence] = Field(default_factory=list)
    after: list[Sentence] = Field(default_factory=list)
    changes: Section


class SecondaryBrief(BaseModel):
    header: Header
    lead: Section
    supporting_inpatient: Section
    supporting_lower: Section
    current_status: Section
    diagnoses: Section
    discharge: Section
    documentation_gaps: Section
    questions_for_attending: Section
    physician_queries: Section

    def sections(self) -> list[Section]:
        return [
            self.lead,
            self.supporting_inpatient,
            self.supporting_lower,
            self.current_status,
            self.diagnoses,
            self.discharge,
            self.documentation_gaps,
            self.questions_for_attending,
            self.physician_queries,
        ]


class P2PBrief(BaseModel):
    opening: Section
    weak_days: list[dict[str, object]] = Field(default_factory=list)
    day_before_discharge: DayCompare
    payer_panel: Section
    two_midnight_applies: bool
    function_fact_ids: list[str] = Field(default_factory=list)

    def sections(self) -> list[Section]:
        dbd = self.day_before_discharge
        return [
            self.opening,
            dbd.changes,
            self.payer_panel,
            Section(key="dbd_before", title="", sentences=dbd.before),
            Section(key="dbd_after", title="", sentences=dbd.after),
        ]


# ---------------------------------------------------------------- helpers


def S(text: str, *facts: Fact | str) -> Sentence:
    ids = [f if isinstance(f, str) else f.fact_id for f in facts]
    return Sentence(text=text, fact_ids=list(dict.fromkeys(ids)))


def framing(text: str) -> Sentence:
    return Sentence(text=text, framing=True)


def _low_first(s: str) -> str:
    if len(s) > 1 and s[1].isupper():
        return s
    return s[:1].lower() + s[1:]


def _line_core(text: str) -> str:
    """Grid line without its trailing times."""
    return text.split(" — ")[0]


def _item_sentence(day: int, item: GridItem, with_times: bool = True) -> list[Sentence]:
    out = []
    for line in item.lines:
        txt = line.text if with_times else _line_core(line.text)
        out.append(S(f"Day {day}: {txt}.", *line.fact_ids))
    return out


class _Facts:
    def __init__(self, facts: list[Fact]):
        self.all = facts
        self.by_id = {f.fact_id: f for f in facts}
        self.by_day: dict[int, list[Fact]] = defaultdict(list)
        for f in facts:
            self.by_day[f.hospital_day].append(f)

    def cat(self, *cats: Category) -> list[Fact]:
        return sorted((f for f in self.all if f.category in cats), key=lambda f: f.datetime)

    def encounter(self, event: str) -> Fact | None:
        return next(
            (f for f in self.all if f.category == Category.ENCOUNTER and f.exact_value.get("event") == event),
            None,
        )


def _diagnosis_groups(fx: _Facts) -> dict[str, list[Fact]]:
    groups: dict[str, list[Fact]] = defaultdict(list)
    for f in fx.cat(Category.DIAGNOSIS):
        groups[str(f.exact_value.get("diagnosis", f.statement)).lower()].append(f)
    # Drop terms contained in a longer documented term ("heart failure" inside "acute on chronic heart failure").
    keys = sorted(groups, key=len, reverse=True)
    keep: dict[str, list[Fact]] = {}
    for k in keys:
        if not any(k != big and k in big for big in keep):
            keep[k] = groups[k]
    return keep


def _query_facts(fx: _Facts, physician_dx: set[str]) -> list[Fact]:
    """Nursing-documented mental status changes that no physician addressed (possible query)."""
    if any(any(d in t for d in MENTAL_STATUS_DX) for t in physician_dx):
        return []
    out = []
    for f in fx.cat(Category.SYMPTOM):
        sym = str(f.exact_value.get("symptom", "")).lower()
        if any(sym.startswith(m) for m in MENTAL_STATUS_SYMPTOMS) and not f.is_physician_source:
            out.append(f)
    return out


def _strong_items(row: DayRow) -> list[GridItem]:
    return [i for i in row.inpatient if i.strength == Strength.STRONG]


def _target_day(grid: Grid) -> DayRow | None:
    """The latest day with strong hospital-only care, before the discharge day."""
    last = grid.discharge_day - 1 if grid.discharge_day else (grid.rows[-1].day if grid.rows else 0)
    cands = [r for r in grid.rows if r.rating == "strong" and r.day <= max(last, 1)]
    return cands[-1] if cands else None


# ---------------------------------------------------------------- shared sections


def _header(
    enc: Encounter, grid: Grid, payer: str, payer_type: PayerType, rtype: RequestType, nurse_message: str
) -> Header:
    last = grid.rows[-1] if grid.rows else None
    return Header(
        nurse_message=nurse_message,
        request_type=rtype,
        request_type_label=REQUEST_TYPE_LABELS[rtype],
        payer=payer,
        payer_type=payer_type,
        hospital_day=last.day if last else 1,
        midnights=(enc.discharge.date() - enc.arrival.date()).days
        if enc.discharge
        else (last.midnights if last else 0),
        status=enc.admit_status,
        admit_order_time=fmt_dt(enc.admit_order_time) if enc.admit_order_time else None,
        arrival=fmt_dt(enc.arrival),
        discharge=fmt_dt(enc.discharge) if enc.discharge else None,
        service=enc.service_department,
    )


def _two_midnight_sentences(fx: _Facts, enc: Encounter) -> list[Sentence]:
    out: list[Sentence] = []
    at_adm = [f for f in fx.cat(Category.TWO_MIDNIGHT) if f.exact_value.get("timing") == "at_admission"]
    later = [f for f in fx.cat(Category.TWO_MIDNIGHT) if f.exact_value.get("timing") != "at_admission"]
    arrival = fx.encounter("arrival")
    end = fx.encounter("discharge")
    if arrival and end:
        out.append(
            S(
                f"Midnights passed from arrival to discharge: {end.exact_value.get('midnights')}.",
                arrival,
                end,
            )
        )
    if at_adm:
        f = at_adm[0]
        out.append(
            S(
                f"Two-midnight expectation documented at the time of the admission decision: "
                f"{f.source.label}, {fmt_time(f.datetime)}.",
                f,
            )
        )
    else:
        out.append(framing("No two-midnight expectation documented at the time of the admission decision."))
    for f in later[:2]:
        out.append(S(f"Expectation documented later (not at the admission decision): {f.source.label}.", f))
    return out


# ---------------------------------------------------------------- secondary review lens


def build_secondary(
    facts: list[Fact],
    grid: Grid,
    enc: Encounter,
    payer: str,
    payer_type: PayerType,
    rtype: RequestType,
    nurse_message: str,
    physician_dx: set[str],
    now: datetime | None = None,
) -> SecondaryBrief:
    fx = _Facts(facts)
    queries = _query_facts(fx, physician_dx)
    header = _header(enc, grid, payer, payer_type, rtype, nurse_message)
    discharge_day = grid.discharge_day

    # Supporting inpatient / lower level of care, by day.
    sup_in: list[Sentence] = []
    sup_low: list[Sentence] = []
    for row in grid.rows:
        for item in row.inpatient:
            sup_in.extend(_item_sentence(row.day, item))
        for item in row.weak if row.rating != "strong" else []:
            for line in item.lines:
                sup_low.append(S(f"Day {row.day}: {line.text} (weak reason: {item.label}).", *line.fact_ids))
        for item in row.lower:
            sup_low.extend(_item_sentence(row.day, item))
        if row.rating == "weak":
            sup_low.append(framing(f"Day {row.day}: no hospital-only care documented."))

    # Current status: last 24 hours before the reference time.
    ref = enc.discharge or now or datetime.now()
    recent = [
        f
        for f in facts
        if ref - timedelta(hours=24) <= f.datetime <= ref
        and f.category != Category.ENCOUNTER
        and (f.direction != Direction.NEUTRAL or f.category in (Category.DISPOSITION, Category.PENDING))
    ]
    recent.sort(
        key=lambda f: (
            {Strength.STRONG: 0, Strength.DEPENDS: 1, Strength.WEAK: 2}.get(f.strength, 3),
            f.datetime,
        )
    )
    seen: set[str] = set()
    current: list[Sentence] = []
    for f in recent:
        key = f.statement.lower()
        if key in seen:
            continue
        seen.add(key)
        current.append(S(f"Day {f.hospital_day} {fmt_time(f.datetime)}: {f.statement}.", f))
    current = current[:10]

    # Diagnosis support with duration.
    dx: list[Sentence] = []
    for _, fs in _diagnosis_groups(fx).items():
        first, last = fs[0], fs[-1]
        wording = first.statement.removeprefix("Physician documented ").strip()
        span = (
            f"day {first.hospital_day}"
            if first.hospital_day == last.hospital_day
            else f"day {first.hospital_day} through day {last.hospital_day}"
        )
        dx.append(S(f"{wording[:1].upper() + wording[1:]}: documented by a physician on {span}.", first, last))

    # Discharge plan and barriers.
    dc: list[Sentence] = []
    for f in fx.cat(Category.DISPOSITION):
        if f.exact_value.get("barrier"):
            dc.append(S(f"Day {f.hospital_day}: {f.statement} (non-medical barrier).", f))
        elif f.exact_value.get("medically_ready"):
            dc.append(S(f"Day {f.hospital_day}: {f.statement}.", f))
    for f in fx.cat(Category.FUNCTION):
        if f.exact_value.get("recommendation"):
            dc.append(S(f"Day {f.hospital_day}: {f.statement}.", f))
    last_row = grid.rows[-1] if grid.rows else None
    if last_row and discharge_day is None:
        for item in last_row.inpatient:
            for line in item.lines:
                dc.append(S(f"Day {last_row.day}: {_line_core(line.text)} (medical barrier).", *line.fact_ids))

    # Documentation gaps.
    gaps: list[Sentence] = []
    if payer_type.two_midnight_applies and not [
        f for f in fx.cat(Category.TWO_MIDNIGHT) if f.exact_value.get("timing") == "at_admission"
    ]:
        gaps.append(framing("No two-midnight expectation documented at the time of the admission decision."))
    for row in grid.rows:
        strong_struct = [
            fx.by_id[i]
            for it in _strong_items(row)
            for ln in it.lines
            for i in ln.fact_ids
            if fx.by_id[i].source.kind in ("mar", "flowsheet", "lab")
        ]
        phys_notes = [f for f in fx.by_day.get(row.day, []) if f.source.kind == "note" and f.is_physician_source]
        if strong_struct and not phys_notes and row.day != discharge_day:
            gaps.append(
                S(
                    f"Day {row.day}: hospital-only care in the MAR or flowsheet, but no physician note "
                    f"that day describes it.",
                    strong_struct[0],
                )
            )
        o2 = [f for f in fx.by_day.get(row.day, []) if f.category == Category.OXYGEN]
        on = [f for f in o2 if f.exact_value.get("on_oxygen")]
        off = [f for f in o2 if f.exact_value.get("on_oxygen") is False]
        if on and off and {f.source.kind for f in on} != {f.source.kind for f in off}:
            gaps.append(
                S(
                    f"Day {row.day}: oxygen documentation differs between sources "
                    f"({on[0].source.label} vs {off[0].source.label}).",
                    on[0],
                    off[0],
                )
            )
    recs = [f for f in fx.cat(Category.FUNCTION) if f.exact_value.get("recommendation")]
    assists = [f for f in fx.cat(Category.FUNCTION) if f.exact_value.get("assist")]
    if recs and not assists:
        gaps.append(S(f"Day {recs[0].hospital_day}: therapy recommendation without documented assist level.", recs[0]))

    # Questions for the attending.
    qs: list[Sentence] = []
    for row in grid.rows:
        if row.rating in ("weak", "moderate") and row.day != discharge_day:
            labels = sorted({i.label for i in row.weak + row.inpatient})
            if labels:
                ids = [i for it in row.weak + row.inpatient for ln in it.lines for i in ln.fact_ids][:3]
                qs.append(
                    S(
                        f"Day {row.day}: only {', '.join(labels)} documented. "
                        f"Was other hospital care given that is not in the notes?",
                        *ids,
                    )
                )
            else:
                qs.append(framing(f"Day {row.day}: what required hospital care that day?"))

    # Possible physician queries (rule 9: these facts appear nowhere else).
    pq = [
        S(
            f'Day {f.hospital_day}: {f.source.label} documents "{f.exact_value.get("symptom")}". '
            f"No physician note addresses mental status. Consider a non-leading clarification query.",
            f,
        )
        for f in queries
    ]

    lead = _secondary_lead(rtype, fx, grid, enc, payer_type)

    return SecondaryBrief(
        header=header,
        lead=lead,
        supporting_inpatient=Section(key="supporting_inpatient", title="Supporting inpatient", sentences=sup_in),
        supporting_lower=Section(key="supporting_lower", title="Supporting a lower level of care", sentences=sup_low),
        current_status=Section(key="current_status", title="Current status (last 24 hours)", sentences=current),
        diagnoses=Section(key="diagnoses", title="Diagnosis support (physician-documented)", sentences=dx),
        discharge=Section(key="discharge", title="Discharge plan and barriers", sentences=dc),
        documentation_gaps=Section(key="documentation_gaps", title="Documentation gaps", sentences=gaps),
        questions_for_attending=Section(key="questions", title="Questions for attending", sentences=qs),
        physician_queries=Section(key="physician_queries", title="Possible physician queries", sentences=pq),
    )


def _secondary_lead(rtype: RequestType, fx: _Facts, grid: Grid, enc: Encounter, payer_type: PayerType) -> Section:
    s: list[Sentence] = []
    refs: list[str] = []
    title = REQUEST_TYPE_LABELS[rtype]
    if rtype == RequestType.ADMISSION_STATUS:
        title = "Admission-time facts"
        order_day = grid.admit_order_day or 1
        for f in fx.cat(Category.ADMISSION_RATIONALE)[:2]:
            s.append(S(f"Day {f.hospital_day}: {f.statement} ({f.source.label}).", f))
        for row in grid.rows[:order_day]:
            for item in row.inpatient:
                s.extend(_item_sentence(row.day, item))
        if payer_type.two_midnight_applies:
            s.extend(_two_midnight_sentences(fx, enc))
            refs.append("two_midnight_rule")
        refs.append("mbpm_ch1_10")
    elif rtype == RequestType.CONTINUED_STAY:
        title = "Today's hospital-only care and trend"
        rows = grid.rows[-2:]
        for row in rows:
            if not row.inpatient:
                s.append(framing(f"Day {row.day}: no hospital-only care documented."))
            for item in row.inpatient:
                s.extend(_item_sentence(row.day, item))
    elif rtype == RequestType.INPATIENT_TO_OBS:
        title = "Change inpatient to observation"
        if payer_type in (PayerType.MEDICARE, PayerType.MEDICARE_ADVANTAGE):
            refs.append("condition_code_44")
            s.append(framing("Medicare: Condition Code 44 requirements apply (see reference below)."))
        if fx.encounter("discharge"):
            d = fx.encounter("discharge")
            assert d is not None
            s.append(S(f"Discharged {fmt_dt(d.datetime)} (day {d.hospital_day}).", d))
    elif rtype == RequestType.DENIAL:
        title = "Day grid strength by day"
        for row in grid.rows:
            labels = "; ".join(i.label for i in row.inpatient) or "no hospital-only care"
            ids = [i for it in row.inpatient for ln in it.lines for i in ln.fact_ids][:4]
            text = f"Day {row.day} ({row.rating}): {labels}."
            s.append(S(text, *ids) if ids else framing(text))
    elif rtype == RequestType.RECERT:
        title = "Day count for recertification"
        arrival = fx.encounter("arrival")
        last = grid.rows[-1] if grid.rows else None
        if arrival and last:
            s.append(framing(f"Hospital day {last.day} today."))
        refs.append("recertification")
    else:
        title = "General facts"
        for row in grid.rows:
            for item in _strong_items(row):
                s.extend(_item_sentence(row.day, item, with_times=False))
    return Section(key="lead", title=title, sentences=s, refs=refs)


# ---------------------------------------------------------------- peer-to-peer lens


def build_p2p(
    facts: list[Fact],
    grid: Grid,
    enc: Encounter,
    payer: str,
    payer_type: PayerType,
    physician_dx: set[str],
) -> P2PBrief:
    del physician_dx
    fx = _Facts(facts)
    opening: list[Sentence] = []
    arrival = fx.encounter("arrival")
    discharge = fx.encounter("discharge")

    # 1. Who and why (physician's own diagnostic words only).
    groups = _diagnosis_groups(fx)
    early = sorted((fs[0] for fs in groups.values()), key=lambda f: (f.hospital_day, -len(f.statement)))
    dx = early[0] if early else None
    if arrival:
        age = arrival.exact_value.get("age")
        who = f"{age}-year-old" if age is not None else "Patient"
        if dx:
            wording = dx.statement.removeprefix("Physician documented ").strip()
            opening.append(
                S(
                    f"{who} admitted {fmt_date(arrival.datetime)} with {wording}, "
                    f"per the {dx.source.label.split(' (')[0]}.",
                    arrival,
                    dx,
                )
            )
        else:
            opening.append(S(f"{who} admitted {fmt_date(arrival.datetime)}.", arrival))

    # 2. The specific later day the reviewer will ask about.
    target = _target_day(grid)
    if target:
        parts, ids = [], []
        for item in _strong_items(target)[:3]:
            ln = item.lines[0]
            parts.append(_low_first(_line_core(ln.text)))
            ids.extend(ln.fact_ids)
        opening.append(
            S(
                f"On day {target.day} ({fmt_date(target.date)}) the patient still required: {'; '.join(parts)}.",
                *ids,
            )
        )

    # 3. The day before discharge, when it was strong and is not already the target day.
    if grid.discharge_day and grid.discharge_day > 1:
        dbd = grid.row(grid.discharge_day - 1)
        if dbd and dbd.rating == "strong" and (not target or dbd.day != target.day):
            parts, ids = [], []
            for item in _strong_items(dbd)[:2]:
                ln = item.lines[0]
                parts.append(_low_first(_line_core(ln.text)))
                ids.extend(ln.fact_ids)
            opening.append(S(f"On day {dbd.day}, the day before discharge: {'; '.join(parts)}.", *ids))

    # 4. Discharge.
    if discharge:
        opening.append(S(f"Discharged on day {discharge.hospital_day} ({fmt_date(discharge.datetime)}).", discharge))

    weak_days = [
        {"day": r.day, "rating": r.rating, "challenge": r.challenge}
        for r in grid.rows
        if r.rating in ("weak", "moderate")
    ]

    # Day before discharge panel.
    dbd_panel = _day_compare(grid, fx)

    # Payer panel.
    pp: list[Sentence] = []
    refs: list[str] = []
    if payer_type.two_midnight_applies:
        pp.extend(_two_midnight_sentences(fx, enc))
        refs.append("two_midnight_rule")
        if payer_type == PayerType.MEDICARE_ADVANTAGE:
            refs.append("cms_4201_f")
    else:
        pp.append(
            framing(
                f"{payer}: argue current medical need against this payer's posted medical necessity "
                f"guideline. Paste the reviewer's quoted wording below to check the grid against it."
            )
        )
        refs.append("payer_guidelines")

    func = [f.fact_id for f in fx.cat(Category.FUNCTION)]

    return P2PBrief(
        opening=Section(key="opening", title="Opening statement", sentences=opening),
        weak_days=weak_days,
        day_before_discharge=dbd_panel,
        payer_panel=Section(key="payer", title="Payer", sentences=pp, refs=refs),
        two_midnight_applies=payer_type.two_midnight_applies,
        function_fact_ids=func,
    )


def _day_compare(grid: Grid, fx: _Facts) -> DayCompare:
    if len(grid.rows) < 2:
        return DayCompare(
            before_day=None,
            after_day=None,
            before_label="",
            after_label="",
            changes=Section(key="dbd_changes", title="What changed", sentences=[]),
        )
    if grid.discharge_day:
        a, b = grid.row(grid.discharge_day - 1), grid.row(grid.discharge_day)
        la, lb = "Day before discharge", "Discharge day"
    else:
        a, b = grid.rows[-2], grid.rows[-1]
        la, lb = "Yesterday", "Today"
    assert a is not None and b is not None

    def lines(row: DayRow) -> list[Sentence]:
        out: list[Sentence] = []
        for item in row.inpatient + row.weak + row.lower:
            out.extend(_item_sentence(row.day, item))
        if not out:
            out.append(framing(f"Day {row.day}: nothing level-of-care related documented."))
        return out

    changes: list[Sentence] = []
    after_links = {i.loc_link for i in b.inpatient}
    anchor = fx.encounter("discharge") if grid.discharge_day else None
    b_ids = b.fact_ids[:1]
    for item in a.inpatient:
        if item.loc_link not in after_links:
            ids = item.lines[0].fact_ids + ([anchor.fact_id] if anchor else b_ids)
            changes.append(
                S(
                    f"{item.label}: on day {a.day} ({_low_first(_line_core(item.lines[0].text))}), not on day {b.day}.",
                    *ids,
                )
            )
    for item in b.lower:
        changes.append(S(f"Day {b.day}: {_line_core(item.lines[0].text)}.", *item.lines[0].fact_ids))
    if not changes:
        changes.append(framing(f"No change in hospital-only care documented between day {a.day} and day {b.day}."))
    if a.rating != "strong":
        last_strong = next((r for r in reversed(grid.rows) if r.rating == "strong" and r.day < a.day), None)
        if last_strong:
            ids = [i for it in _strong_items(last_strong)[:2] for i in it.lines[0].fact_ids]
            labels = "; ".join(_low_first(_line_core(it.lines[0].text)) for it in _strong_items(last_strong)[:2])
            changes.append(
                S(
                    f"Day {a.day} has no hospital-only care. Last hospital-only care was day "
                    f"{last_strong.day}: {labels}.",
                    *ids,
                    *a.fact_ids[:1],
                )
            )
    return DayCompare(
        before_day=a.day,
        after_day=b.day,
        before_label=la,
        after_label=lb,
        before=lines(a),
        after=lines(b),
        changes=Section(key="dbd_changes", title="What changed", sentences=changes),
    )
