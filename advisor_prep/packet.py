"""Patient packet: the compact, citation-tagged chart summary the AI reads.

Built by code only, so the model never decides what to look at. Raw rows are condensed into what a
reviewer asks about (worst vital signs per day, abnormal labs with the change from the first result,
high-acuity medications dose by dose, the highest-yield notes), and every line carries a short tag
such as [VIT-04] that points back to one chart record. After the model answers, `check_citations`
confirms every tag it cited exists in the packet it was given.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from advisor_prep.extract.structured import mar_quote
from advisor_prep.models import Category, ChartBundle, Document, Fact, MedAdmin, Observation, Sentence
from advisor_prep.scores import ScoreComponent, Scores
from advisor_prep.timeline import fmt_dt, hospital_day

MAX_NOTES_CHARS = 24_000
MAX_NOTE_CHARS = 6_000
MAX_UR_NOTES_CHARS = 6_000
MAX_LAB_ENTRIES = 8
MIN_NOTE_CHUNK = 1_200

TAG_PREFIXES = ("ENC", "UR", "NOTE", "MED", "VIT", "LAB")
TAG_RE = re.compile(r"\b(ENC|UR|NOTE|MED|VIT|LAB)-(\d{1,4})\b")

HIGH_ACUITY_ROUTES = {"IV", "IVPB", "IVP", "IO", "INH", "NEB", "IM"}

# Worst-value rules for vital signs: (kind, label, pick lowest?, unit suffix)
VITAL_EXTREMES = [
    ("spo2", "SpO2", True, "%"),
    ("sbp", "SBP", True, ""),
    ("hr", "HR", False, ""),
    ("rr", "RR", False, ""),
    ("temp", "Temp", False, ""),
]
HIGH_SBP = 160.0


@dataclass
class TagInfo:
    tag: str
    kind: str  # encounter / ur / note / mar / flowsheet / lab
    label: str
    when: datetime | None
    day: int | None
    detail: str
    ref_ids: list[str] = field(default_factory=list)
    doc_id: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "kind": self.kind,
            "label": self.label,
            "datetime": self.when.isoformat() if self.when else None,
            "day": self.day,
            "detail": self.detail,
        }


@dataclass
class Packet:
    text: str
    tags: dict[str, TagInfo]  # every tag that appears in `text`
    notes_included: list[str]
    notes_omitted: list[str]
    ur_tags: list[str] = field(default_factory=list)  # UR nurse message, case notes, UR/CM notes in the packet

    def stats(self) -> dict[str, Any]:
        return {
            "chars": len(self.text),
            "tags": len(self.tags),
            "notes_included": self.notes_included,
            "notes_omitted": self.notes_omitted,
        }


def canonical_tag(prefix: str, n: int | str) -> str:
    return f"{prefix}-{int(n):02d}"


def _num(v: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", v or "")
    return float(m.group()) if m else None


def _fmt_num(x: float) -> str:
    return f"{x:g}"


def _route(a: MedAdmin) -> str:
    r = (a.route or "").upper()
    return "IV" if r in ("IVPB", "IVP") else r


def _is_high_acuity(a: MedAdmin) -> bool:
    return a.continuous or bool(a.fluid_kind) or (a.route or "").upper() in HIGH_ACUITY_ROUTES


def _note_kind(d: Document) -> str:
    t = d.doc_type.lower()
    role = (d.author_role or "").lower()
    if role == "case_manager" or re.search(r"utilization|case manag|\bur\b|\bum\b|care coord|social work", t):
        return "ur"
    if re.search(r"\bed\b|emergency", t):
        return "ed"
    if re.search(r"h&p|history and physical|admission", t):
        return "hp"
    if "consult" in t:
        return "consult"
    if "discharge" in t:
        return "discharge"
    if "progress" in t:
        return "progress"
    if role in ("pt", "ot") or re.search(r"physical therap|occupational therap|\bpt\b|\bot\b", t):
        return "ptot"
    if role == "nurse" or "nurs" in t:
        return "nursing"
    return "other"


def _trim(text: str, limit: int) -> str:
    """Keep the start and end of a long note (history up top, assessment and plan at the bottom)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    head = int(limit * 0.55)
    tail = limit - head
    return f"{text[:head].rstrip()}\n[... middle of note omitted for length ...]\n{text[-tail:].lstrip()}"


class _Builder:
    def __init__(self, bundle: ChartBundle, facts: list[Fact], extra_obs_ids: set[str] | None = None):
        self.bundle = bundle
        self.extra_obs_ids = extra_obs_ids or set()
        self.arrival = bundle.encounter.arrival
        self.facts = facts
        self.registry: dict[str, TagInfo] = {}
        self.used: set[str] = set()
        self.doc_tag: dict[str, str] = {}
        self.admin_tag: dict[str, str] = {}
        self.obs_tag: dict[str, str] = {}
        self.enc_tag: dict[str, str] = {}
        self.obs_by_id = {o.obs_id: o for o in bundle.observations}
        self._assign()

    def day(self, when: datetime | None) -> int | None:
        return max(1, hospital_day(when, self.arrival)) if when else None

    # ------------------------------------------------------------ tag assignment (deterministic)

    def _reg(self, prefix: str, n: int, **kw: Any) -> str:
        tag = canonical_tag(prefix, n)
        self.registry[tag] = TagInfo(tag=tag, day=self.day(kw.get("when")), **kw)
        return tag

    def _assign(self) -> None:
        b = self.bundle
        e = b.encounter
        events = [("arrival", "Arrival", e.arrival)]
        if e.admit_order_time:
            events.append(("admit_order", f"{(e.admit_status or 'admission').capitalize()} order", e.admit_order_time))
        if e.discharge:
            events.append(("discharge", "Discharge", e.discharge))
        for i, (key, label, when) in enumerate(events, 1):
            self.enc_tag[key] = self._reg(
                "ENC",
                i,
                kind="encounter",
                label=f"Encounter record: {label}",
                when=when,
                detail=f"{label} {fmt_dt(when)}",
                ref_ids=[e.encounter_id],
            )

        ur_inputs = [
            ("message", "UR nurse message", b.nurse_message),
            ("free_text", "Case notes / denial reason / quoted guideline", b.free_text),
        ]
        self.ur_tag: dict[str, str] = {}
        for key, label, text in ur_inputs:
            if text.strip():
                self.ur_tag[key] = self._reg(
                    "UR", len(self.ur_tag) + 1, kind="ur", label=label, when=None, detail=text.strip()
                )

        for i, d in enumerate(sorted(b.documents, key=lambda d: (d.datetime, d.doc_id)), 1):
            self.doc_tag[d.doc_id] = self._reg(
                "NOTE",
                i,
                kind="note",
                label=f"{d.doc_type} ({d.author}, {d.datetime:%Y-%m-%d %H:%M})",
                when=d.datetime,
                detail=d.doc_type,
                ref_ids=[d.doc_id],
                doc_id=d.doc_id,
            )

        self.med_groups = self._group_meds()
        for i, g in enumerate(self.med_groups, 1):
            tag = self._reg(
                "MED",
                i,
                kind="mar",
                label="MAR",
                when=g["admins"][0].datetime,
                detail=g["line"],
                ref_ids=[a.admin_id for a in g["admins"]],
            )
            g["tag"] = tag
            for a in g["admins"]:
                self.admin_tag[a.admin_id] = tag

        self.vital_picks, self.o2_picks, self.lab_picks = self._pick_observations()
        wanted = {o.obs_id for o in self.vital_picks + self.o2_picks}
        wanted |= {o.obs_id for entries in self.lab_picks.values() for o in entries}
        for f in self.facts:
            if f.source.kind in ("flowsheet", "lab") and f.source.ref_id in self.obs_by_id:
                wanted.add(f.source.ref_id)
        wanted |= {i for i in self.extra_obs_ids if i in self.obs_by_id}
        vit_n = lab_n = 0
        for o in sorted((self.obs_by_id[i] for i in wanted), key=lambda o: (o.datetime, o.obs_id)):
            if o.kind == "lab":
                lab_n += 1
                prefix, n, kind, label = "LAB", lab_n, "lab", "Lab result"
            else:
                vit_n += 1
                prefix, n, kind, label = "VIT", vit_n, "flowsheet", "Flowsheet"
            self.obs_tag[o.obs_id] = self._reg(
                prefix, n, kind=kind, label=label, when=o.datetime, detail=_obs_text(o), ref_ids=[o.obs_id]
            )

    def _group_meds(self) -> list[dict[str, Any]]:
        """High-acuity meds: one group per day + drug + dose + route + rate. Others: one group per drug for the stay."""
        groups: dict[tuple[Any, ...], list[MedAdmin]] = defaultdict(list)
        for a in sorted(self.bundle.med_admins, key=lambda x: (x.datetime, x.admin_id)):
            base = (a.medication.lower(), a.dose or "", _route(a), a.rate or "", a.fluid_kind or "", a.continuous)
            if _is_high_acuity(a):
                groups[("hi", self.day(a.datetime), *base)].append(a)
            else:
                groups[("lo", None, *base, a.frequency or "")].append(a)
        out = []
        for key, admins in groups.items():
            a0 = admins[0]
            bits = [a0.medication, a0.dose or "", _route(a0)]
            if a0.continuous:
                bits.append("continuous")
            if a0.rate:
                bits.append(f"at {a0.rate}")
            if a0.fluid_kind:
                bits.append(f"({a0.fluid_kind})")
            if a0.frequency and not a0.continuous:
                bits.append(a0.frequency)
            what = " ".join(b for b in bits if b)
            not_given = [a for a in admins if a.status.lower() not in ("given", "new bag", "rate change", "started")]
            held = ", ".join(f"{a.datetime:%H:%M} ({a.status})" for a in not_given)
            status = f"; not given: {held}" if not_given else ""
            if key[0] == "hi":
                times = ", ".join(f"{a.datetime:%H:%M}" for a in admins)
                line = f"Day {key[1]}: {what} — {times}{status}"
            else:
                d0, d1 = self.day(admins[0].datetime), self.day(admins[-1].datetime)
                span = f"Day {d0}" if d0 == d1 else f"Day {d0}–{d1}"
                line = (
                    f"{span}: {what} — {len(admins)} dose{'s' if len(admins) != 1 else ''}, "
                    f"last {fmt_dt(admins[-1].datetime)}{status}"
                )
            out.append({"hi": key[0] == "hi", "admins": admins, "line": line, "first": admins[0].datetime})
        out.sort(key=lambda g: (g["first"], g["line"]))
        return out

    def _pick_observations(self) -> tuple[list[Observation], list[Observation], dict[str, list[Observation]]]:
        obs = sorted(self.bundle.observations, key=lambda o: (o.datetime, o.obs_id))
        by_day_kind: dict[tuple[int, str], list[Observation]] = defaultdict(list)
        for o in obs:
            if o.kind != "lab" and o.kind != "o2":
                by_day_kind[(self.day(o.datetime) or 1, o.kind)].append(o)
        vitals: list[Observation] = []
        self.vital_rows: dict[int, list[tuple[str, Observation, int]]] = defaultdict(list)
        for day in sorted({d for d, _ in by_day_kind}):
            for kind, label, lowest, _ in VITAL_EXTREMES:
                rows = [o for o in by_day_kind.get((day, kind), []) if _num(o.value) is not None]
                if not rows:
                    continue
                pick = (min if lowest else max)(rows, key=lambda o: _num(o.value) or 0.0)
                vitals.append(pick)
                self.vital_rows[day].append((label, pick, len(rows)))
                if kind == "sbp":
                    hi = max(rows, key=lambda o: _num(o.value) or 0.0)
                    if hi is not pick and (_num(hi.value) or 0) >= HIGH_SBP:
                        vitals.append(hi)
                        self.vital_rows[day].append(("SBP high", hi, len(rows)))

        o2: list[Observation] = []
        prev: tuple[str, str] | None = None
        for o in obs:
            if o.kind != "o2":
                continue
            state = ((o.device or "").lower(), o.value)
            if state != prev:
                o2.append(o)
                prev = state

        labs: dict[str, list[Observation]] = {}
        by_name: dict[str, list[Observation]] = defaultdict(list)
        for o in obs:
            if o.kind == "lab":
                by_name[o.name].append(o)
        for name, rows in by_name.items():
            flagged = [o for o in rows if o.flag]
            if not flagged:
                labs[name] = [rows[-1]]  # never abnormal: latest value only
                continue
            keep = {rows[0].obs_id, rows[-1].obs_id}
            for o in reversed(flagged):
                if len(keep) >= MAX_LAB_ENTRIES:
                    break
                keep.add(o.obs_id)
            labs[name] = [o for o in rows if o.obs_id in keep]
        return vitals, o2, labs

    # ------------------------------------------------------------ rendering helpers

    def use(self, tag: str | None) -> str:
        if not tag:
            return ""
        self.used.add(tag)
        return f"[{tag}]"

    def fact_tag(self, f: Fact) -> str | None:
        s = f.source
        if s.kind == "note":
            return self.doc_tag.get(s.ref_id)
        if s.kind == "mar":
            return self.admin_tag.get(s.ref_id)
        if s.kind in ("flowsheet", "lab"):
            return self.obs_tag.get(s.ref_id)
        if s.kind == "encounter":
            ev = f.exact_value.get("event")
            return self.enc_tag.get(str(ev)) if ev else None
        return None

    def fact_tags(self, fact_ids: list[str], by_id: dict[str, Fact]) -> str:
        tags: list[str] = []
        for fid in fact_ids:
            f = by_id.get(fid)
            t = self.fact_tag(f) if f else None
            if t and t not in tags:
                tags.append(t)
        return " ".join(self.use(t) for t in tags)

    def sentence(self, s: Sentence, by_id: dict[str, Fact]) -> str:
        tags = self.fact_tags(s.fact_ids, by_id)
        return f"{s.text} {tags}".rstrip()


def _obs_text(o: Observation) -> str:
    if o.kind == "o2":
        dev = o.device or "oxygen"
        if dev.lower() in ("room air", "ra"):
            return "Room air"
        return f"{o.value} {o.unit or 'L/min'} by {dev}" if _num(o.value) else f"On {dev}"
    unit = f" {o.unit}" if o.unit else ""
    flag = f" ({o.flag})" if o.flag else ""
    return f"{o.name} {o.value}{unit}{flag}"


def build_packet(
    bundle: ChartBundle,
    brief: Any,
    *,
    include_p2p_details: bool = False,
) -> Packet:
    """Assemble the tagged patient packet from the gathered chart and the checked brief."""
    facts: list[Fact] = list(brief.facts)
    by_id = {f.fact_id: f for f in facts}
    scores: Scores = getattr(brief, "scores", None) or Scores()
    b = _Builder(bundle, facts, scores.obs_ids())
    e = bundle.encounter
    h = brief.secondary.header
    parts: list[str] = []

    # 1. Patient, stay and timeline
    age = bundle.patient.age_on(e.arrival.date())
    who = [f"Name: {bundle.patient.name}", f"MRN: {bundle.patient.mrn}"]
    if age is not None:
        who.append(f"Age: {age}")
    if bundle.patient.sex:
        who.append(f"Sex: {bundle.patient.sex}")
    lines = [
        "=== PATIENT & STAY ===",
        " | ".join(who),
        f"Payer: {brief.payer} (payer_type: {brief.payer_type})",
        f"Request type: {h.request_type_label}",
        f"Current status: {h.status or 'Not documented'} | Hospital day: {h.hospital_day} "
        f"| Midnights passed: {h.midnights}",
    ]
    if h.service:
        lines.append(f"Service: {h.service}")
    if bundle.coverage.plan_name:
        lines.append(f"Plan: {bundle.coverage.plan_name}")
    if bundle.coverage.secondary_payer:
        lines.append(f"Secondary payer: {bundle.coverage.secondary_payer}")
    lines.append("Timeline:")
    lines.append(f"- {b.use(b.enc_tag['arrival'])} Arrival {fmt_dt(e.arrival)} (Day 1)")
    if e.admit_order_time:
        hrs = (e.admit_order_time - e.arrival).total_seconds() / 3600
        lines.append(
            f"- {b.use(b.enc_tag['admit_order'])} {(e.admit_status or 'admission').capitalize()} order "
            f"{fmt_dt(e.admit_order_time)} (Day {b.day(e.admit_order_time)}, {hrs:.1f} h after arrival)"
        )
    else:
        lines.append("- Admission order time: not documented")
    if e.discharge:
        los_h = (e.discharge - e.arrival).total_seconds() / 3600
        lines.append(
            f"- {b.use(b.enc_tag['discharge'])} Discharge {fmt_dt(e.discharge)} (Day {b.day(e.discharge)}, "
            f"{(e.discharge.date() - e.arrival.date()).days} midnights, {los_h:.0f} h after arrival)"
        )
    else:
        lines.append(f"- Not discharged as of {fmt_dt(bundle.as_of) if bundle.as_of else 'chart gathering'}")
    parts.append("\n".join(lines))

    # 2. UR / case management: why this case was escalated
    ur_docs = [d for d in bundle.documents if _note_kind(d) == "ur"]
    ur_lines = ["=== UR / CASE MANAGEMENT (WHY THIS CASE WAS ESCALATED) ==="]
    ur_tags: list[str] = []
    for key in ("message", "free_text"):
        if tag := b.ur_tag.get(key):
            info = b.registry[tag]
            ur_lines.append(f"{b.use(tag)} {info.label}:\n{info.detail}")
            ur_tags.append(tag)
    used_ur = 0
    for d in sorted(ur_docs, key=lambda d: d.datetime, reverse=True):
        remaining = MAX_UR_NOTES_CHARS - used_ur
        if remaining < MIN_NOTE_CHUNK:
            break
        body = _trim(d.text, remaining)
        head = f"--- {b.use(b.doc_tag[d.doc_id])} {d.doc_type} | {d.author} | {fmt_dt(d.datetime)} ---"
        ur_lines.append(f"{head}\n{body}")
        ur_tags.append(b.doc_tag[d.doc_id])
        used_ur += len(body)
    if len(ur_lines) == 1:
        ur_lines.append("No UR nurse message or case management note available.")
    parts.append("\n".join(ur_lines))

    # 3. Day grid (code-checked level-of-care summary)
    grid_lines = ["=== DAY GRID (CODE-CHECKED HOSPITAL-LEVEL CARE BY DAY) ==="]
    for row in brief.grid.rows:

        def items(group: list[Any]) -> str:
            out = []
            for it in group:
                ln = "; ".join(f"{gl.text} {b.fact_tags(gl.fact_ids, by_id)}".rstrip() for gl in it.lines)
                out.append(f"{it.label}: {ln}")
            return " | ".join(out)

        head = f"Day {row.day} ({row.date}, {row.midnights} MN) [{row.rating.upper()}]"
        if row.markers:
            head += f" ({', '.join(row.markers)})"
        grid_lines.append(head)
        grid_lines.append(f"  Hospital-only care: {items(row.inpatient) or 'None documented'}")
        if row.weak:
            grid_lines.append(f"  Weak reasons: {items(row.weak)}")
        if row.lower:
            grid_lines.append(f"  Lower level of care: {items(row.lower)}")
    parts.append("\n".join(grid_lines))

    # 4. Vital signs: worst value per day + every oxygen change
    vit_lines = ["=== VITAL SIGNS (WORST VALUE PER DAY) ==="]
    if b.vital_rows:
        for day in sorted(b.vital_rows):
            bits = []
            for label, o, n in b.vital_rows[day]:
                unit = "%" if o.kind == "spo2" else (f" {o.unit}" if o.unit and o.kind == "temp" else "")
                bits.append(f"{label} {o.value}{unit} at {o.datetime:%H:%M} {b.use(b.obs_tag[o.obs_id])} (of {n})")
            vit_lines.append(f"Day {day}: " + " · ".join(bits))
    else:
        vit_lines.append("No vital sign rows available.")
    parts.append("\n".join(vit_lines))

    o2_lines = ["=== OXYGEN / RESPIRATORY SUPPORT (EACH CHANGE) ==="]
    if b.o2_picks:
        for o in b.o2_picks:
            tag = b.use(b.obs_tag[o.obs_id])
            o2_lines.append(f"- {tag} Day {b.day(o.datetime)} {o.datetime:%m/%d %H:%M}: {_obs_text(o)}")
    else:
        o2_lines.append("No oxygen device rows available.")
    parts.append("\n".join(o2_lines))

    # 5. Labs: abnormal results with change from the first result
    lab_lines = ["=== LABS (ABNORMAL RESULTS WITH CHANGE FROM FIRST RESULT) ==="]
    normal: list[str] = []
    for name in sorted(b.lab_picks, key=lambda n: b.lab_picks[n][0].datetime):
        entries = b.lab_picks[name]
        if len(entries) == 1 and not entries[0].flag:
            o = entries[0]
            unit = f" {o.unit}" if o.unit else ""
            normal.append(f"{o.name} {o.value}{unit} (Day {b.day(o.datetime)}) {b.use(b.obs_tag[o.obs_id])}")
            continue
        first = entries[0]
        base = _num(first.value)
        lab_lines.append(f"{name}:")
        for o in entries:
            delta = ""
            v = _num(o.value)
            if o is not first and base is not None and v is not None and v != base:
                delta = f" ({'up' if v > base else 'down'} from {_fmt_num(base)} on Day {b.day(first.datetime)})"
            unit = f" {o.unit}" if o.unit else ""
            flag = f" ({o.flag})" if o.flag else ""
            lab_lines.append(
                f"- {b.use(b.obs_tag[o.obs_id])} Day {b.day(o.datetime)} {o.datetime:%m/%d %H:%M}: "
                f"{o.value}{unit}{flag}{delta}"
            )
    if normal:
        lab_lines.append("Never flagged abnormal (latest result): " + "; ".join(normal))
    if len(lab_lines) == 1:
        lab_lines.append("No lab results available.")
    parts.append("\n".join(lab_lines))

    # 5b. Physiologic scores calculated by code
    parts.append(_scores_section(scores, b))

    # 6. Medications: high-acuity dose by dose; oral and other meds collapsed
    hi = [g for g in b.med_groups if g["hi"]]
    lo = [g for g in b.med_groups if not g["hi"]]
    med_lines = ["=== HIGH-ACUITY MEDICATIONS (IV, CONTINUOUS INFUSIONS, IV FLUIDS, INHALED) ==="]
    med_lines.extend(f"- {b.use(g['tag'])} {g['line']}" for g in hi)
    if not hi:
        med_lines.append("None administered.")
    med_lines.append("=== ORAL AND OTHER MEDICATIONS (COLLAPSED PER DRUG) ===")
    med_lines.extend(f"- {b.use(g['tag'])} {g['line']}" for g in lo)
    if not lo:
        med_lines.append("None administered.")
    parts.append("\n".join(med_lines))

    # 7. Checked chart facts (each tagged to its source record)
    # MAR rows and plain oxygen rows already have their own sections above, so they are not repeated here.
    fact_lines = ["=== CHECKED CHART FACTS (FROM NOTES, ACTED-ON VITALS AND LABS) ==="]
    for f in brief.visible_facts():
        if f.source.kind == "mar" or (f.source.kind == "flowsheet" and f.category == Category.OXYGEN):
            continue
        tag = f" [{f.loc_label} / {f.strength.value}]" if f.loc_label else ""
        fact_lines.append(
            f"- {b.use(b.fact_tag(f))} Day {f.hospital_day} {f.datetime:%m/%d %H:%M} [{f.category.value}]{tag}: "
            f'{f.statement} — "{f.quote}"'
        )
    parts.append("\n".join(fact_lines))

    # 8. Physician-documented diagnoses and flagged documentation gaps
    diag = ["=== PHYSICIAN-DOCUMENTED DIAGNOSES ==="]
    diag.extend(f"- {b.sentence(s, by_id)}" for s in brief.secondary.diagnoses.sentences)
    if len(diag) == 1:
        diag.append("- None documented.")
    parts.append("\n".join(diag))
    if brief.secondary.documentation_gaps.sentences:
        gaps = ["=== FLAGGED DOCUMENTATION GAPS ==="]
        gaps.extend(f"- {b.sentence(s, by_id)}" for s in brief.secondary.documentation_gaps.sentences)
        parts.append("\n".join(gaps))

    # 9. P2P-specific context
    if include_p2p_details:
        parts.extend(_p2p_sections(brief, b, by_id))

    # 10. Clinical notes, chosen by priority, shown in time order
    included, omitted, note_text = _select_notes(bundle, b)
    parts.append(note_text)

    text = "\n\n".join(parts)
    tags = {t: b.registry[t] for t in sorted(b.used)}
    return Packet(text=text, tags=tags, notes_included=included, notes_omitted=omitted, ur_tags=ur_tags)


def tag_source_text(info: TagInfo, bundle: ChartBundle) -> str:
    """The full chart text behind a tag: the whole note, every MAR row in a medication group, or the row itself."""
    if info.doc_id and (doc := bundle.doc(info.doc_id)):
        return doc.text
    if info.kind == "mar":
        admins = {a.admin_id: a for a in bundle.med_admins}
        return "\n".join(mar_quote(admins[i]) for i in info.ref_ids if i in admins) or info.detail
    return info.detail


def _scores_section(scores: Scores, b: _Builder) -> str:
    lines = ["=== CLINICAL SCORES (CALCULATED BY CODE FROM THE TAGGED ROWS; DO NOT RECALCULATE) ==="]

    def comp_text(c: ScoreComponent, sep: str = " ") -> str:
        tag = ""
        if c.obs_id and c.obs_id in b.obs_tag:
            tag = f" {b.use(b.obs_tag[c.obs_id])}"
        elif c.admin_id and c.admin_id in b.admin_tag:
            tag = f" {b.use(b.admin_tag[c.admin_id])}"
        elif c.doc_id and c.doc_id in b.doc_tag:
            tag = f" {b.use(b.doc_tag[c.doc_id])}"
        pts = f" ({'≥ ' if c.at_least else ''}{c.points})" if c.points is not None else ""
        return f"{c.name}{sep}{c.value}{pts}{tag}"

    if scores.news2:
        lines.append(
            "NEWS2 (Royal College of Physicians 2017, SpO2 scale 1), highest set per day. Points in parentheses. "
            '"≥" means some inputs were not charted (they count 0), so the true score is at least this.'
        )
        for s in scores.news2:
            band = f" | published risk band: {s.band}" if s.band else ""
            comps = " · ".join(comp_text(c) for c in s.components)
            lines.append(f"- Day {s.day} {s.at:%m/%d %H:%M}: {s.label}{band} — {comps}")
    else:
        lines.append(
            "NEWS2: not calculated (see note below)." if scores.notes else "NEWS2: no vital sign rows available."
        )
    if scores.kdigo:
        lines.append(
            "KDIGO AKI stage, serum creatinine criteria only (urine output not used). Compared with the lowest "
            "earlier in-stay result within 7 days and within 48 hours; pre-admission baseline not available."
        )
        for s in scores.kdigo:
            note = f" ({s.note})" if s.note else ""
            comps = " · ".join(comp_text(c) for c in s.components)
            lines.append(f"- Day {s.day} {s.at:%m/%d %H:%M}: {s.label}{note} — {comps}")
    else:
        lines.append("KDIGO AKI stage: fewer than two creatinine results, not calculated.")
    if scores.sofa:
        lines.append(
            "SOFA (Vincent 1996; the organ dysfunction score used by Sepsis-3), worst value of each organ system per "
            "day. Points in parentheses. Renal uses creatinine only (urine output not used). Sepsis-3 counts an "
            "acute rise of 2 or more from baseline, with baseline taken as 0 unless prior organ dysfunction is "
            "known; pre-admission values are not in the gathered record."
        )
        for s in scores.sofa:
            note = f" ({s.note})" if s.note else ""
            comps = " · ".join(comp_text(c) for c in s.components)
            lines.append(f"- Day {s.day}: {s.label}{note} — {comps}")
    else:
        lines.append("SOFA: not calculated (no day with at least 3 of the 6 organ systems charted).")
    for cs in scores.condition:
        comps = [ScoreComponent(**c) for c in cs["components"]]
        dx_tag = f" {b.use(b.doc_tag[cs['dx_doc_id']])}" if cs.get("dx_doc_id") in b.doc_tag else ""
        band = f" | {cs['band']}" if cs.get("band") else ""
        lines.append(
            f"{cs['name']} (shown because a physician documented {cs['condition']}{dx_tag}; {cs['window']}): "
            f"{cs['label']}{band}. Basis: {cs['basis']}"
        )
        scored = [comp_text(c, ": ") for c in comps if c.points is not None and not c.info]
        if scored:
            lines.append("  Scored: " + " · ".join(scored))
        context = [comp_text(c, ": ") for c in comps if c.info]
        if context:
            lines.append("  Context (not scored): " + " · ".join(context))
        missing = [f"{c.name} ({c.value})" for c in comps if c.points is None and not c.info]
        if missing:
            lines.append("  Not charted or not found (counted as unknown, not as normal): " + "; ".join(missing))
        if cs.get("note"):
            lines.append(f"  Note: {cs['note']}")
    lines.append(
        "LAB THRESHOLD FLAGS: results past a published cutoff, or marked critical by the lab. One line per flag, "
        "worst result first; the cutoff and its source follow the value."
    )
    for f in scores.flags:
        note = f" ({f.note})" if f.note else ""
        comps = " · ".join(comp_text(c) for c in f.components)
        lines.append(f"- Day {f.day} {f.at:%m/%d %H:%M}: {f.label}, {f.threshold}{note}. Basis: {f.basis} — {comps}")
    if not scores.flags:
        lines.append("- None of the checked results crossed a listed cutoff and none were marked critical.")
    if scores.flags_not_drawn:
        lines.append(f"- Not in the gathered record (cannot be called normal): {', '.join(scores.flags_not_drawn)}.")
    lines.extend(f"Note: {n}" for n in scores.notes)
    return "\n".join(lines)


def _p2p_sections(brief: Any, b: _Builder, by_id: dict[str, Fact]) -> list[str]:
    out = []
    p2p = brief.p2p
    dbd = p2p.day_before_discharge
    lines = [
        f"=== {dbd.before_label.upper() or 'DAY BEFORE DISCHARGE'} VS {dbd.after_label.upper() or 'DISCHARGE DAY'} ==="
    ]
    if dbd.before_day is not None:
        lines.append(f"Day {dbd.before_day}:")
        lines.extend(f"  - {b.sentence(s, by_id)}" for s in dbd.before)
    if dbd.after_day is not None:
        lines.append(f"Day {dbd.after_day}:")
        lines.extend(f"  - {b.sentence(s, by_id)}" for s in dbd.after)
    if dbd.changes.sentences:
        lines.append("What changed:")
        lines.extend(f"  - {b.sentence(s, by_id)}" for s in dbd.changes.sentences)
    out.append("\n".join(lines))

    if p2p.weak_days:
        weak = ["=== WEAK / MODERATE DAYS & EXPECTED REVIEWER CHALLENGES ==="]
        for wd in p2p.weak_days:
            ch = wd.get("challenge") or "Reviewer may question need for hospital-level care."
            weak.append(f"- Day {wd['day']} ({wd['rating']}): {ch}")
        out.append("\n".join(weak))

    func = [f for fid in p2p.function_fact_ids if (f := by_id.get(fid)) is not None]
    if func:
        pt = ["=== PT/OT FUNCTION DOCUMENTATION (VERBATIM) ==="]
        pt.extend(f'- {b.use(b.fact_tag(f))} Day {f.hospital_day} ({f.source.label}): "{f.quote}"' for f in func)
        out.append("\n".join(pt))
    return out


_NOTE_PRIORITY = [
    "ed",
    "hp",
    "consult",
    "latest_progress",
    "discharge",
    "ptot_latest",
    "progress",
    "ptot",
    "nursing",
    "other",
]


def _select_notes(bundle: ChartBundle, b: _Builder) -> tuple[list[str], list[str], str]:
    """Fill the note budget by priority (ED, H&P, consults, newest progress note, discharge summary, ...)."""
    docs = [d for d in bundle.documents if _note_kind(d) != "ur" and d.text.strip()]
    kinds = {d.doc_id: _note_kind(d) for d in docs}
    progress = sorted((d for d in docs if kinds[d.doc_id] == "progress"), key=lambda d: d.datetime)
    ptot = sorted((d for d in docs if kinds[d.doc_id] == "ptot"), key=lambda d: d.datetime)

    def rank(d: Document) -> tuple[int, float]:
        k = kinds[d.doc_id]
        if k == "progress" and progress and d is progress[-1]:
            k = "latest_progress"
        if k == "ptot" and ptot and d is ptot[-1]:
            k = "ptot_latest"
        newest_first = -d.datetime.timestamp()
        oldest_first = d.datetime.timestamp()
        return (_NOTE_PRIORITY.index(k), oldest_first if k in ("ed", "hp", "consult") else newest_first)

    chosen: dict[str, str] = {}
    omitted: list[Document] = []
    used = 0
    for d in sorted(docs, key=rank):
        remaining = MAX_NOTES_CHARS - used
        limit = min(MAX_NOTE_CHARS, remaining)
        if limit < MIN_NOTE_CHUNK:
            omitted.append(d)
            continue
        body = _trim(d.text, limit)
        chosen[d.doc_id] = body
        used += len(body)

    lines = ["=== CLINICAL NOTES (VERBATIM; CHOSEN BY PRIORITY, SHOWN IN TIME ORDER) ==="]
    included: list[str] = []
    for d in sorted((d for d in docs if d.doc_id in chosen), key=lambda d: d.datetime):
        tag = b.doc_tag[d.doc_id]
        lines.append(
            f"\n--- {b.use(tag)} {d.doc_type} | {d.author} ({d.author_role}) | Day {b.day(d.datetime)} "
            f"{fmt_dt(d.datetime)} ---\n{chosen[d.doc_id]}"
        )
        included.append(f"{d.doc_type} {d.datetime:%m/%d %H:%M}")
    if not docs:
        lines.append("No clinical notes available.")
    omitted.sort(key=lambda d: d.datetime)
    omitted_labels = [f"{d.doc_type} ({d.author}) {d.datetime:%m/%d %H:%M}" for d in omitted]
    if omitted_labels:
        lines.append(
            "\n[Not included for length (lower priority): "
            + "; ".join(omitted_labels)
            + ". Facts quoted from these notes still appear above under CHECKED CHART FACTS.]"
        )
    return included, omitted_labels, "\n".join(lines)


# ------------------------------------------------------------------ citation check


def check_citations(answer: str, packet: Packet) -> dict[str, Any]:
    """Confirm each cited tag exists in the packet, and find clinical lines with no citation at all."""
    cited: list[str] = []
    unknown: list[str] = []
    for m in TAG_RE.finditer(answer):
        tag = canonical_tag(m.group(1), m.group(2))
        bucket = cited if tag in packet.tags else unknown
        if tag not in bucket:
            bucket.append(tag)
    uncited: list[str] = []
    for raw in answer.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        body = re.sub(r"^[-*•]\s+", "", line)
        if TAG_RE.search(body):
            continue
        content = re.sub(r"\bDay\s+\d+\b", "", body, flags=re.IGNORECASE)
        if re.search(r"\d", content) and not re.search(r"not enough information|none documented", body, re.IGNORECASE):
            uncited.append(line)
    return {
        "verified": {t: packet.tags[t].public() for t in cited},
        "unknown": unknown,
        "uncited_lines": uncited,
    }


def strip_tags(text: str) -> str:
    """Remove citation tags (for rule checks and for copying into Epic)."""
    out = re.sub(r"\s*\[(?:\s*(?:ENC|UR|NOTE|MED|VIT|LAB)-\d{1,4}\s*[,;]?\s*)+\]", "", text)
    return TAG_RE.sub("", out)
