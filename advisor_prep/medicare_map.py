"""Medicare / Medicare Advantage evidence map, built by code from the checked facts and the notes.

A fixed checklist from public federal text (42 CFR 412.3, MBPM Ch. 1 §10, CMS-4201-F for Medicare Advantage),
in config/medicare_map.yaml. For each item the map shows what the chart documents, with the exact words and
their source, and whether it was written by the admission decision or later. The admission decision is judged
on what was known then, so "by the admission decision" means up to `admission_window_hours` after the order.

Statuses describe only documentation: DOCUMENTED / NOT_DOCUMENTED / UNCLEAR. The map never says a rule or a
criterion is met, and it is built only for Medicare and Medicare Advantage (spec rule 5).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from functools import cache
from typing import Any

from pydantic import BaseModel, Field

from advisor_prep.config import load_yaml
from advisor_prep.models import Category, ChartBundle, Direction, Document, Fact, PayerType, Strength
from advisor_prep.scores import Scores
from advisor_prep.textutil import split_sentences
from advisor_prep.timeline import fmt_dt, hospital_day

STATUSES = ("DOCUMENTED", "NOT_DOCUMENTED", "UNCLEAR")
STATUS_LABELS = {
    "DOCUMENTED": "Documented",
    "NOT_DOCUMENTED": "Not documented",
    "UNCLEAR": "Unclear: verify in the chart",
}
WORD_MATCH_LABEL = "Not found by the app's word match"
WORD_MATCH_NOTE = "The app matches a few phrasings only. Run the AI evidence map to read the notes for this item."
# Notes this far before arrival still count (ED triage notes are sometimes stamped early).
EARLY_NOTE_HOURS = 12
MAX_EVIDENCE = 6

NEEDS_EXCLUDED = {
    Category.ENCOUNTER,
    Category.DIAGNOSIS,
    Category.TWO_MIDNIGHT,
    Category.ADMISSION_RATIONALE,
    Category.SYMPTOM,
}


class MapEvidence(BaseModel):
    text: str  # what this is, in plain words
    quote: str = ""  # the exact chart words
    source_label: str = ""
    author_role: str | None = None
    doc_id: str | None = None
    fact_ids: list[str] = Field(default_factory=list)
    when: datetime | None = None
    day: int | None = None
    timing: str | None = None  # at_admission / later / unknown
    practitioner: bool | None = None  # None when the source is not a note
    context: bool = False  # calculated or charted context, not documentation of the item itself


class MapItem(BaseModel):
    id: str
    title: str
    basis: str
    question: str
    status: str
    status_label: str
    evidence: list[MapEvidence] = Field(default_factory=list)
    note: str = ""


class MapTimeline(BaseModel):
    arrival: datetime
    order_time: datetime | None = None
    order_status: str | None = None
    hours_before_order: float | None = None
    midnights_before_order: int | None = None
    end: datetime
    discharged: bool
    midnights: int  # from arrival to discharge (or to now if still admitted)
    decision_window_end: datetime | None = None
    window_hours: float
    lines: list[str] = Field(default_factory=list)


class MedicareMap(BaseModel):
    payer_type: str
    timeline: MapTimeline
    items: list[MapItem]
    ma_points: list[dict[str, str]] = Field(default_factory=list)
    ipo_list: str = ""

    def item(self, item_id: str) -> MapItem | None:
        return next((i for i in self.items if i.id == item_id), None)

    def summary(self) -> dict[str, int]:
        return {s.lower(): sum(1 for i in self.items if i.status == s) for s in STATUSES}


# ---------------------------------------------------------------- configuration


def map_config() -> dict[str, Any]:
    return load_yaml("medicare_map.yaml")


@cache
def _rx(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    return re.compile(pattern, flags)


def _any(patterns: list[str], text: str) -> re.Match[str] | None:
    for p in patterns:
        if m := _rx(p).search(text):
            return m
    return None


def practitioner_roles() -> set[str]:
    return set(map_config().get("practitioner_roles", ["physician"]))


# ---------------------------------------------------------------- building blocks


class _Ctx:
    def __init__(self, bundle: ChartBundle, facts: list[Fact], window_hours: float, now: datetime | None):
        self.bundle = bundle
        self.enc = bundle.encounter
        self.facts = facts
        self.cfg = map_config()
        self.roles = set(self.cfg.get("practitioner_roles", ["physician"]))
        self.window_hours = window_hours
        order = self.enc.admit_order_time
        self.decision_end: datetime | None = order + timedelta(hours=window_hours) if order else None
        if self.decision_end and self.enc.discharge and self.decision_end > self.enc.discharge:
            self.decision_end = self.enc.discharge
        self.end = self.enc.discharge or bundle.as_of or now or datetime.now()

    def timing(self, when: datetime | None) -> str:
        if when is None or self.decision_end is None:
            return "unknown"
        return "at_admission" if when <= self.decision_end else "later"

    def in_decision_window(self, when: datetime) -> bool:
        if self.decision_end is None:  # no order time: fall back to Day 1
            return hospital_day(when, self.enc.arrival) <= 1
        return self.enc.arrival - timedelta(hours=EARLY_NOTE_HOURS) <= when <= self.decision_end

    def decision_docs(self, practitioner_only: bool = True) -> list[Document]:
        return [
            d
            for d in sorted(self.bundle.documents, key=lambda d: (d.datetime, d.doc_id))
            if self.in_decision_window(d.datetime) and (not practitioner_only or d.author_role in self.roles)
        ]

    def fact_ev(self, f: Fact, text: str | None = None) -> MapEvidence:
        is_note = f.source.kind == "note"
        return MapEvidence(
            text=text or f.statement,
            quote=f.quote,
            source_label=f.source.label,
            author_role=f.source.author_role,
            doc_id=f.source.ref_id if is_note else None,
            fact_ids=[f.fact_id],
            when=f.datetime,
            day=f.hospital_day,
            timing=self.timing(f.source.datetime if is_note and f.source.datetime else f.datetime),
            practitioner=(f.source.author_role in self.roles) if is_note else None,
        )

    def doc_ev(self, d: Document, quote: str, text: str) -> MapEvidence:
        return MapEvidence(
            text=text,
            quote=quote.strip(),
            source_label=f"{d.doc_type} ({d.author}, {d.datetime:%Y-%m-%d %H:%M})",
            author_role=d.author_role,
            doc_id=d.doc_id,
            when=d.datetime,
            day=max(1, hospital_day(d.datetime, self.enc.arrival)),
            timing=self.timing(d.datetime),
            practitioner=d.author_role in self.roles,
        )

    def sentences(self, docs: list[Document], patterns: list[str]) -> list[tuple[Document, str]]:
        out: list[tuple[Document, str]] = []
        seen: set[str] = set()
        for d in docs:
            for _, _, s in split_sentences(d.text):
                key = s.strip().lower()
                if key and key not in seen and _any(patterns, s):
                    seen.add(key)
                    out.append((d, s.strip()))
        return out


def _item(
    cfg_item: dict[str, Any], status: str, evidence: list[MapEvidence], note: str = "", label: str = ""
) -> MapItem:
    return MapItem(
        id=str(cfg_item["id"]),
        title=str(cfg_item["title"]),
        basis=str(cfg_item.get("basis", "")),
        question=" ".join(str(cfg_item.get("question", "")).split()),
        status=status,
        status_label=label or STATUS_LABELS[status],
        evidence=evidence[:MAX_EVIDENCE],
        note=note,
    )


# ---------------------------------------------------------------- the items


def _timeline(c: _Ctx) -> MapTimeline:
    e = c.enc
    order = e.admit_order_time
    hours = round((order - e.arrival).total_seconds() / 3600, 1) if order else None
    mn_before = max(0, (order.date() - e.arrival.date()).days) if order else None
    mn = max(0, (c.end.date() - e.arrival.date()).days)
    lines = [f"Arrival {fmt_dt(e.arrival)} (Day 1)."]
    if order:
        lines.append(
            f"{(e.admit_status or 'Admission').capitalize()} order {fmt_dt(order)}, {hours} hours after arrival; "
            f"{mn_before} midnight(s) in the hospital before the order."
        )
        lines.append(
            f"Notes up to {fmt_dt(c.decision_end or order)} ({c.window_hours:g} hours after the order) count as "
            "written at the admission decision."
        )
    else:
        lines.append("Admission order time is not in the gathered record, so timing cannot be checked.")
    if e.discharge:
        lines.append(f"Discharge {fmt_dt(e.discharge)}: {mn} midnight(s) after arrival.")
    else:
        lines.append(f"Not discharged; {mn} midnight(s) since arrival as of {fmt_dt(c.end)}.")
    lines.append(
        "Time in the hospital before the inpatient order (ED, observation) counts toward the two-midnight benchmark."
    )
    return MapTimeline(
        arrival=e.arrival,
        order_time=order,
        order_status=e.admit_status,
        hours_before_order=hours,
        midnights_before_order=mn_before,
        end=c.end,
        discharged=e.discharge is not None,
        midnights=mn,
        decision_window_end=c.decision_end,
        window_hours=c.window_hours,
        lines=lines,
    )


def _order(c: _Ctx, ci: dict[str, Any]) -> MapItem:
    f = next(
        (x for x in c.facts if x.category == Category.ENCOUNTER and x.exact_value.get("event") == "admit_order"),
        None,
    )
    note = "Who wrote and signed the order is not in the gathered record; check it in Epic."
    if not f or not c.enc.admit_order_time:
        return _item(ci, "NOT_DOCUMENTED", [], "No admission order time in the gathered record.")
    status = (c.enc.admit_status or "").lower()
    ev = [c.fact_ev(f)]
    if status == "inpatient":
        return _item(ci, "DOCUMENTED", ev, note)
    label = f"No inpatient order (order on file: {status or 'status not recorded'})"
    return _item(ci, "NOT_DOCUMENTED", ev, note, label=label)


def _expectations(c: _Ctx, ci_adm: dict[str, Any], ci_later: dict[str, Any]) -> list[MapItem]:
    tm = sorted((f for f in c.facts if f.category == Category.TWO_MIDNIGHT), key=lambda f: f.datetime)
    evs = [c.fact_ev(f) for f in tm]
    at_adm = [e for e in evs if e.timing == "at_admission"]
    later = [e for e in evs if e.timing == "later"]
    unknown = [e for e in evs if e.timing == "unknown"]

    if at_adm and any(e.practitioner is not False for e in at_adm):
        first = _item(ci_adm, "DOCUMENTED", at_adm)
    elif at_adm:
        first = _item(ci_adm, "UNCLEAR", at_adm, label="Documented, but not in a practitioner's note")
    elif unknown:
        first = _item(
            ci_adm, "UNCLEAR", unknown, "The order time is missing, so the app cannot tell when this was written."
        )
    else:
        first = _item(ci_adm, "NOT_DOCUMENTED", [], "No expected length of stay found in notes written by then.")

    note = "Later notes can support the expectation but do not replace one documented at the admission decision."
    if later:
        label = "Documented later only" if first.status == "NOT_DOCUMENTED" else ""
        second = _item(ci_later, "DOCUMENTED", later, note, label=label)
    else:
        second = _item(ci_later, "NOT_DOCUMENTED", [], note)
    return [first, second]


def _reasons(c: _Ctx, ci: dict[str, Any]) -> MapItem:
    evs = [
        c.fact_ev(f)
        for f in c.facts
        if f.category == Category.ADMISSION_RATIONALE and c.in_decision_window(f.source.datetime or f.datetime)
    ]
    if evs:
        return _item(ci, "DOCUMENTED", evs)
    return _item(ci, "NOT_DOCUMENTED", [], WORD_MATCH_NOTE, label=WORD_MATCH_LABEL)


def _severity(c: _Ctx, ci: dict[str, Any], scores: Scores) -> MapItem:
    acted = [
        c.fact_ev(f)
        for f in c.facts
        if f.category in (Category.VITAL_ACTED, Category.LAB_ACTED) and c.in_decision_window(f.datetime)
    ]
    ctx: list[MapEvidence] = []
    last_day = hospital_day(c.decision_end, c.enc.arrival) if c.decision_end else 1
    for s in scores.news2 + scores.sofa:
        if s.day <= last_day and s.value > 0:
            ctx.append(
                MapEvidence(
                    text=f"Day {s.day}: {s.label}" + (f" ({s.band})" if s.band else ""), day=s.day, context=True
                )
            )
    for fl in scores.flags:
        if c.in_decision_window(fl.at):
            ctx.append(
                MapEvidence(text=f"{fl.label}, past the cutoff {fl.threshold}", when=fl.at, day=fl.day, context=True)
            )
    note = "Calculated scores and lab flags are context from charted values, not a practitioner's documentation."
    if acted:
        return _item(ci, "DOCUMENTED", acted + ctx, note if ctx else "")
    if ctx:
        return _item(
            ci,
            "UNCLEAR",
            ctx,
            note,
            label="Abnormal values charted; no documented action on them found by the admission decision",
        )
    return _item(
        ci,
        "NOT_DOCUMENTED",
        [],
        "No acted-on abnormal vital sign or lab found by the admission decision. The app checks charted values "
        "only; run the AI evidence map to read the notes.",
    )


def _needs(c: _Ctx, ci: dict[str, Any]) -> MapItem:
    seen: set[str] = set()
    evs: list[MapEvidence] = []
    for f in sorted(c.facts, key=lambda f: f.datetime):
        if (
            f.category in NEEDS_EXCLUDED
            or f.direction != Direction.INPATIENT
            or f.strength not in (Strength.STRONG, Strength.DEPENDS)
            or not c.in_decision_window(f.datetime)
        ):
            continue
        key = (f.loc_label or "") + "|" + f.statement.lower()
        if key in seen:
            continue
        seen.add(key)
        label = f" ({f.loc_label}, {f.strength.value})" if f.loc_label else ""
        same = next(
            (e for e in evs if f.source.kind == "note" and e.doc_id == f.source.ref_id and e.quote == f.quote), None
        )
        if same:  # one note sentence naming two treatments: one entry
            same.text += f"; {f.statement}{label}"
            same.fact_ids.append(f.fact_id)
            continue
        evs.append(c.fact_ev(f, text=f"{f.statement}{label}"))
    if evs:
        return _item(ci, "DOCUMENTED", evs)
    return _item(ci, "NOT_DOCUMENTED", [], "No hospital-only care item found by the admission decision.")


def _risk(c: _Ctx, ci: dict[str, Any], scores: Scores) -> MapItem:
    low = list(c.cfg.get("low_risk_patterns", []))
    hits = c.sentences(c.decision_docs(), list(c.cfg.get("risk_patterns", [])) + low)
    evs = [c.doc_ev(d, s, "Low-risk wording" if _any(low, s) else "Risk wording") for d, s in hits]
    ctx = [
        MapEvidence(text=f"{cs.get('label', '')}" + (f" · {cs['band']}" if cs.get("band") else ""), context=True)
        for cs in scores.condition
    ]
    note = (
        "Condition scores are calculated by the app from charted rows (shown only for physician-documented "
        "conditions); they are context, not the practitioner's documentation of risk."
        if ctx
        else ""
    )
    if any(e.text == "Risk wording" for e in evs):
        return _item(ci, "DOCUMENTED", evs + ctx, note)
    if evs:
        return _item(ci, "UNCLEAR", evs + ctx, note, label="Only low-risk wording found")
    return _item(ci, "NOT_DOCUMENTED", ctx, f"{WORD_MATCH_NOTE} {note}".strip(), label=WORD_MATCH_LABEL)


def _history(c: _Ctx, ci: dict[str, Any]) -> MapItem:
    hits = c.sentences(c.decision_docs(), list(c.cfg.get("history_patterns", [])))
    evs = [c.doc_ev(d, s, "History wording") for d, s in hits]
    if evs:
        return _item(ci, "DOCUMENTED", evs)
    return _item(ci, "NOT_DOCUMENTED", [], WORD_MATCH_NOTE, label=WORD_MATCH_LABEL)


def _unforeseen(c: _Ctx, ci: dict[str, Any]) -> MapItem | None:
    if not c.enc.discharge or (c.enc.discharge.date() - c.enc.arrival.date()).days >= 2:
        return None
    pats: dict[str, str] = dict(c.cfg.get("unforeseen_patterns", {}))
    evs: list[MapEvidence] = []
    for d in sorted(c.bundle.documents, key=lambda d: (d.datetime, d.doc_id)):
        for _, _, s in split_sentences(d.text):
            for kind, p in pats.items():
                if _rx(p).search(s):
                    evs.append(c.doc_ev(d, s, f"Documented: {kind}"))
                    break
    if evs:
        return _item(ci, "DOCUMENTED", evs, "Read the quote: the app matched wording only.")
    return _item(ci, "NOT_DOCUMENTED", [], "The stay ended before two midnights and no reason was found in the notes.")


def _inpatient_only(c: _Ctx, ci: dict[str, Any]) -> MapItem:
    ipo = c.cfg.get("inpatient_only", {}) or {}
    names = [str(n) for n in ipo.get("names", [])]
    op_type = _rx(str(c.cfg.get("procedure_note_types", r"$^")))
    this_stay = _rx(str(c.cfg.get("this_stay_cues", r"$^")))
    history = _rx(str(c.cfg.get("history_cues", r"$^")))
    op_word = _rx(str(c.cfg.get("operation_word", r"$^")))
    listed: list[MapEvidence] = []
    other: list[MapEvidence] = []
    for d in sorted(c.bundle.documents, key=lambda d: (d.datetime, d.doc_id)):
        is_op = bool(op_type.search(d.doc_type))
        if not is_op and d.author_role not in c.roles:
            continue
        for _, _, s in split_sentences(d.text):
            if not is_op and (not this_stay.search(s) or history.search(s)):
                continue
            name = next((n for n in names if re.search(rf"\b{re.escape(n)}\b", s, re.I)), None)
            if name:
                listed.append(c.doc_ev(d, s, f"Procedure on the app's list: {name}"))
            elif op_word.search(s):
                other.append(c.doc_ev(d, s, "Procedure documented"))
    year = ipo.get("list_year", "")
    src = ipo.get("source", "OPPS Addendum E")
    note = (
        f"Names are matched against the app's {year} seed list, not CPT codes. The list is being phased out "
        f"(complete by 2029); confirm the CPT code in {src}."
    )
    if listed:
        return _item(
            ci, "DOCUMENTED", listed + other, note, label="Procedure name is on the app's list: verify the CPT code"
        )
    if other:
        return _item(ci, "UNCLEAR", other, note, label="Procedure documented: check its CPT code against Addendum E")
    return _item(ci, "NOT_DOCUMENTED", [], "No procedure for this stay found in the notes.")


# ---------------------------------------------------------------- entry point


def build_medicare_map(
    bundle: ChartBundle,
    facts: list[Fact],
    scores: Scores,
    payer_type: PayerType,
    window_hours: float,
    now: datetime | None = None,
) -> MedicareMap | None:
    """The code-built evidence map, or None when the payer is not Medicare or Medicare Advantage."""
    if not payer_type.two_midnight_applies:
        return None
    c = _Ctx(bundle, facts, window_hours, now)
    ci = {str(i["id"]): i for i in c.cfg.get("items", [])}
    items: list[MapItem] = [_order(c, ci["inpatient_order"])]
    items += _expectations(c, ci["expectation_at_admission"], ci["expectation_later"])
    items.append(_reasons(c, ci["admission_reasons"]))
    items.append(_severity(c, ci["severity"], scores))
    items.append(_needs(c, ci["current_needs"]))
    items.append(_risk(c, ci["adverse_risk"], scores))
    items.append(_history(c, ci["history"]))
    if (u := _unforeseen(c, ci["unforeseen"])) is not None:
        items.append(u)
    items.append(_inpatient_only(c, ci["inpatient_only"]))
    ipo = c.cfg.get("inpatient_only", {}) or {}
    ma = (
        [
            {"text": " ".join(str(p["text"]).split()), "basis": str(p.get("basis", ""))}
            for p in c.cfg.get("ma_points", [])
        ]
        if payer_type == PayerType.MEDICARE_ADVANTAGE
        else []
    )
    return MedicareMap(
        payer_type=payer_type.value,
        timeline=_timeline(c),
        items=items,
        ma_points=ma,
        ipo_list=f"{ipo.get('list_year', '')} seed list".strip(),
    )


def map_texts(m: MedicareMap) -> list[str]:
    """Every sentence the app itself wrote into the map (not chart quotes), for the code-enforced wording rules."""
    out = list(m.timeline.lines)
    for i in m.items:
        out += [i.title, i.question, i.status_label, i.note]
        out += [e.text for e in i.evidence if not e.quote]
    out += [p["text"] for p in m.ma_points]
    return [t for t in out if t]
