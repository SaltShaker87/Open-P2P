"""Pattern-based note extractor: the no-AI baseline.

Runs without a model so the app, the tests and the evaluation harness work offline. It is the bar a
local model must beat in the evaluation (spec section 14). It proposes RawFacts exactly like the model
extractor does, and its output goes through the same rule checks.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from advisor_prep.config import rules_vocab
from advisor_prep.models import Category, ChartBundle, Document, RawFact, SourceRef
from advisor_prep.textutil import found_terms, split_sentences, term_pattern

DIURETICS = ["furosemide", "lasix", "bumetanide", "bumex", "torsemide", "chlorothiazide"]
ANTIBIOTICS = [
    "ceftriaxone",
    "cefepime",
    "cefazolin",
    "piperacillin-tazobactam",
    "piperacillin",
    "zosyn",
    "vancomycin",
    "meropenem",
    "ampicillin-sulbactam",
    "ampicillin",
    "unasyn",
    "azithromycin",
    "levofloxacin",
    "metronidazole",
    "ertapenem",
    "nafcillin",
    "daptomycin",
    "gentamicin",
    "aztreonam",
    "linezolid",
    "ceftaroline",
    "cephalexin",
    "amoxicillin-clavulanate",
    "augmentin",
    "amoxicillin",
    "doxycycline",
    "ciprofloxacin",
    "nitrofurantoin",
    "cefpodoxime",
    "trimethoprim-sulfamethoxazole",
    "bactrim",
]
DRIPPABLE = [
    "heparin",
    "insulin",
    "diltiazem",
    "norepinephrine",
    "levophed",
    "vasopressin",
    "phenylephrine",
    "nicardipine",
    "esmolol",
    "amiodarone",
    "nitroglycerin",
    "dopamine",
    "epinephrine",
    "propofol",
]
ELECTROLYTES = [
    "potassium chloride",
    "kcl",
    "magnesium sulfate",
    "potassium phosphate",
    "sodium phosphate",
    "calcium gluconate",
]
OPIOIDS = ["morphine", "hydromorphone", "dilaudid", "fentanyl"]
BENZOS = ["lorazepam", "ativan", "diazepam", "valium", "phenobarbital"]
OTHER_MEDS = [
    "metoprolol",
    "ondansetron",
    "zofran",
    "pantoprazole",
    "protonix",
    "acetaminophen",
    "methylprednisolone",
    "solu-medrol",
    "prednisone",
    "dexamethasone",
]
ALL_MEDS = DIURETICS + ANTIBIOTICS + DRIPPABLE + ELECTROLYTES + OPIOIDS + BENZOS + OTHER_MEDS

FLUID_RE = re.compile(
    r"\b(normal saline|0\.9% (?:sodium chloride|saline)|NS|lactated ringer'?s|LR|D5W|D5 ?1/2 ?NS|D5NS|"
    r"half[- ]normal saline|IV fluids?|IVF)\b",
    re.I,
)
RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mL|cc|ml)\s*/\s*(?:hr|hour|h)\b", re.I)
BOLUS_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:L|mL|liters?|cc))\s*(?:IV\s*)?(?:fluid\s*)?bolus|bolus(?:ed)?\s*(?:of\s*|with\s*)?"
    r"(\d+(?:\.\d+)?\s*(?:L|mL|liters?|cc))",
    re.I,
)
DOSE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g|units?|mEq|mmol|grams?)\b", re.I)
FREQ_RE = re.compile(
    r"\b(BID|TID|QID|daily|once|twice daily|three times daily|q\s?\d+\s?h(?:rs?)?|"
    r"every \d+ hours|q\d+h prn|prn|x\s?1)\b",
    re.I,
)
DRIP_RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(units/kg/hr|units/hr|mg/hr|mcg/min|mcg/kg/min|mL/hr)", re.I)
IV_RE = re.compile(r"\b(IV|IVP|IVPB|intravenous(?:ly)?)\b", re.I)
PO_RE = re.compile(r"\b(PO|p\.o\.|oral(?:ly)?|by mouth|per os)\b", re.I)
DRIP_RE = re.compile(r"\b(drip|gtt|infusion|continuous infusion)\b", re.I)
TRANSITION_RE = re.compile(
    r"\b(transition\w*|switch\w*|chang\w*|convert\w*|step(?:ped)?[- ]down)\b"
    r"[^.]{0,40}\b(to|from)\b[^.]{0,30}\b(PO|oral(?:ly)?|by mouth)\b",
    re.I,
)
STOP_RE = re.compile(r"\b(hold|held|holding|discontinu\w*|stop(?:ped)?|d/c(?:'?d)?|off of|no longer|avoid)\b", re.I)

O2_FLOW_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:L|lpm|liters?)(?:\s*/\s*min)?\s*(?:of\s+)?(?:O2|oxygen)?\s*"
    r"(?:by|via|on)?\s*(NC|nasal cannula|face ?mask|venturi(?: mask)?|simple mask)",
    re.I,
)
O2_DEVICE_RE = re.compile(r"\b(high[- ]flow(?: nasal cannula)?|HFNC|BiPAP|NIPPV|non-?rebreather|NRB)\b", re.I)
RA_RE = re.compile(r"\b(?:on|to|weaned to|while on|remains on|saturating[^.]{0,30} on)\s+(room air|RA)\b", re.I)
NO_WEAN_RE = re.compile(r"\b(unable to wean|could not (?:be )?wean\w*|failed (?:to )?wean\w*|not able to wean)\b", re.I)

NPO_RE = re.compile(r"\bNPO\b")
NPO_PROC_RE = re.compile(r"after midnight|for (?:the )?(?:procedure|EGD|colonoscopy|surgery|scan|OR|ERCP)", re.I)
NO_PO_RE = re.compile(
    r"\b(?:unable to|not|cannot|can't|could not|couldn't|did not|didn't)\s+(?:tolerate|tolerating|keep(?:ing)? down)"
    r"(?:\s+\w+){0,2}?\s+(?:PO|po|oral|diet|food|fluids|liquids|anything|meds|medications|clears)\b"
    r"|\b(?:intractable|persistent|ongoing|continued|recurrent)\s+(?:nausea|vomiting|emesis)"
    r"|\bvomit\w*(?:\s+\w+){0,3}\s+(?:after|with)\s+(?:eating|meals|PO|clears|liquids|sips)",
    re.I,
)
YES_PO_RE = re.compile(
    r"\b(?:tolerating|tolerated)\s+(?:a\s+|his\s+|her\s+)?(?:regular|full|clear|soft|cardiac|renal|diabetic)?\s*"
    r"(?:diet|PO|po|clears|liquids|breakfast|lunch|dinner|meals|oral intake)\b|\bdiet (?:was )?advanced\b"
    r"|\badvanced (?:to (?:a )?)?(?:regular )?diet\b",
    re.I,
)

ASSIST_RE = re.compile(
    r"\b(?:(?:max(?:imal)?|mod(?:erate)?|min(?:imal)?|total|contact guard|stand-?by|supervision)\s*"
    r"(?:assist(?:ance)?)?(?:\s*(?:x|of)\s*(?:\d|one|two|three))?"
    r"|(?:\d|one|two|three)[- ]person (?:assist(?:ance)?|transfer)|assist(?:ance)? (?:of|x)\s*(?:\d|one|two|three)"
    r"|independent(?:ly)?|CGA|SBA)\b",
    re.I,
)
REC_RE = re.compile(
    r"\brecommend\w*\s+(?:discharge\s+to\s+)?(acute (?:inpatient )?rehab\w*|inpatient rehab\w*|"
    r"subacute rehab\w*|SNF|skilled nursing(?: facility)?|short[- ]term rehab\w*|"
    r"home with (?:services|PT|VNA|home health)|home)\b",
    re.I,
)

AWAIT_PLACEMENT_RE = re.compile(
    r"\b(?:await\w*|waiting (?:for|on)|pending)\s+(?:\w+\s+){0,3}?(placement|SNF(?: bed)?|bed(?: offer)?|rehab bed|"
    r"facility|insurance auth\w*|authorization|prior auth\w*|acceptance|transport\w*|family meeting)\b",
    re.I,
)
READY_RE = re.compile(
    r"\b(medically (?:stable|ready|cleared|appropriate) for discharge|stable for discharge|"
    r"ready for discharge|ok(?:ay)? (?:to|for) discharge|cleared for discharge|"
    r"medically ready|medically stable for (?:dc|d/c|discharge))\b",
    re.I,
)
NOT_READY_RE = re.compile(r"\bnot\s+(?:yet\s+)?(?:medically\s+)?(?:stable|ready|cleared)", re.I)
PENDING_CX_RE = re.compile(
    r"\b(?:await\w*|pending|follow(?:ing)? up|waiting (?:for|on)|f/u)\s+(?:\w+\s+){0,3}?"
    r"(?:blood |urine |wound )?cultures?\b|\bcultures?\s+(?:are\s+|remain\s+)?pending\b",
    re.I,
)
PENDING_TEST_RE = re.compile(
    r"\b(?:await\w*|pending|waiting (?:for|on))\s+(?:\w+\s+){0,3}?(consult\w*|MRI|CT|echo\w*|TEE|TTE|stress test|EGD|"
    r"colonoscopy|biopsy|cardiology|GI|neurology|surgery|surgical|ID|infectious disease|nephrology|"
    r"pulmonology|psychiatry|pathology|results?)\b",
    re.I,
)

FEVER_RE = re.compile(
    r"\b(?:febrile|fever(?:s)?)(?:\s+(?:to|of)\s+(\d{2,3}(?:\.\d)?))?|\bT(?:max)?\s*(?:of\s*)?"
    r"(3[89]\.\d|4[01]\.\d|10[0-4](?:\.\d)?)\b",
    re.I,
)
HYPOTENSION_RE = re.compile(r"\b(hypotensi\w+|SBP\s*(?:in the\s*)?[5-8]\d|BP\s*[5-8]\d/\d{2,3})", re.I)
TACHY_RE = re.compile(
    r"\b(RVR|rapid ventricular response|HR\s*(?:in the\s*)?1[2-9]\d|heart rate\s*(?:of\s*)?1[2-9]\d)", re.I
)
DESAT_RE = re.compile(
    r"\b(desat\w*(?:\s+to)?\s*(?:[5-8]\d)?|(?:SpO2|O2 sats?|sats?|saturation)\s*(?:of|to|in the)?\s*[5-8]\d%?)",
    re.I,
)
ACTION_RE = re.compile(
    r"\b(bolus\w*|start\w*|given|gave|initiat\w*|increas\w*|placed on|transferred to|"
    r"escalat\w*|pressors?|norepinephrine|diltiazem|metoprolol|amiodarone|BiPAP|"
    r"non-?rebreather|high[- ]flow|treated with)\b",
    re.I,
)
TELE_RE = re.compile(r"\b(telemetry|tele)\b", re.I)
TELE_EVENT_RE = re.compile(
    r"\b(runs? of|episodes? of|pauses?|NSVT|VT|afib|atrial fibrillation|RVR|bradycardi\w*|"
    r"ectopy|heart block|alarm\w*)\b",
    re.I,
)
TELE_NONE_RE = re.compile(
    r"\bno (?:events|alarms|arrhythmias|ectopy)\b|\bwithout (?:events|alarms)\b|"
    r"\bunremarkable\b|\bno acute events\b",
    re.I,
)
SITTER_RE = re.compile(r"\b(1:1 sitter|sitter|restraints?|posey|safety attendant)\b", re.I)
TRANSFUSE_RE = re.compile(r"\b(transfus\w+)\b|(\d+)\s*(?:units?|u)\s*(?:of\s*)?(?:PRBC|pRBC|packed red)", re.I)
ADMIT_RE = re.compile(
    r"\b(admit\w*|admission)\b[^.]{0,80}\b(for|given|due to|requiring|because|to (?:inpatient|"
    r"medicine|telemetry|the hospital|observation))\b",
    re.I,
)
TWO_MN_RE = re.compile(
    r"\b(?:two|2)[- ]midnights?\b|\bexpected (?:length of )?stay\b|"
    r"\banticipat\w*\s+(?:a\s+)?(?:stay|hospitali[sz]ation|length of stay)\b|"
    r"\bexpect\w*\s+(?:to\s+)?(?:require|need|remain|stay)[^.]{0,60}\b(?:midnights?|days|nights)\b",
    re.I,
)
SYMPTOM_RE = re.compile(
    r"\b(confus\w*|disoriented|altered mental status|AMS|agitat\w+|letharg\w+|somnolent|"
    r"short(?:ness)? of breath|dyspnea\w*|chest pain|abdominal pain)\b",
    re.I,
)


def _neg_before(text: str, start: int) -> bool:
    window = text[max(0, start - 40) : start].lower()
    window = re.split(r"[.;:\n]|\bbut\b", window)[-1]
    return bool(re.search(r"\b(no|not|denies|without|negative for|resolved|off)\b(?:\s+\w+){0,3}\s*$", window))


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _phys(doc: Document) -> bool:
    return doc.author_role in rules_vocab().get("diagnosis_author_roles", ["physician"])


def _is_therapy(doc: Document) -> bool:
    return bool(
        re.search(r"\b(PT|OT|physical therapy|occupational therapy)\b", doc.doc_type, re.I)
    ) or doc.author_role in ("pt", "ot")


def _therapy_label(doc: Document) -> str:
    return "OT" if re.search(r"\bOT\b|occupational", doc.doc_type, re.I) or doc.author_role == "ot" else "PT"


class _Ctx:
    def __init__(self, doc: Document):
        self.doc = doc
        self.out: list[RawFact] = []
        self.src = SourceRef(
            kind="note",
            ref_id=doc.doc_id,
            label=f"{doc.doc_type} ({doc.author}, {doc.datetime:%Y-%m-%d})",
            author=doc.author,
            author_role=doc.author_role,
            datetime=doc.datetime,
        )

    def add(self, cat: Category, stmt: str, quote: str, **ev: object) -> None:
        self.out.append(
            RawFact(
                category=cat,
                statement=stmt,
                quote=quote,
                source=self.src,
                datetime=self.doc.datetime,
                exact_value={k: v for k, v in ev.items() if v not in (None, "")},
                extractor="heuristic",
            )
        )


def _meds(c: _Ctx, s: str) -> None:
    taken: list[tuple[int, int]] = []
    for med in sorted(ALL_MEDS, key=len, reverse=True):
        for m in term_pattern(med).finditer(s):
            if any(m.start() < e and m.end() > b for b, e in taken):
                continue
            taken.append(m.span())
            name = s[m.start() : m.end()]
            if STOP_RE.search(s[max(0, m.start() - 30) : m.end() + 25]):
                continue
            # Route is decided by words close to the medication name.
            win_after = re.split(r"[;,]|\band\b|\bthen\b", s[m.end() : m.end() + 45])[0]
            win_before = re.split(r"[;,.]|\band\b", s[max(0, m.start() - 15) : m.start()])[-1]
            win = win_before + name + win_after
            dose_m = DOSE_RE.search(win_after) or DOSE_RE.search(win)
            dose = f"{dose_m.group(1)} {dose_m.group(2)}" if dose_m else None
            freq_m = FREQ_RE.search(win_after)
            freq = freq_m.group(1) if freq_m else None
            if TRANSITION_RE.search(s) and PO_RE.search(s):
                c.add(Category.ORAL_MED, f"{_cap(name)} changed to oral", s, medication=name.lower(), route="PO")
                continue
            if DRIP_RE.search(win) and med in DRIPPABLE:
                rate_m = DRIP_RATE_RE.search(win_after)
                rate = f"{rate_m.group(1)} {rate_m.group(2)}" if rate_m else None
                stmt = f"{_cap(name)} infusion" + (f" at {rate}" if rate else "")
                c.add(Category.IV_MED, stmt, s, medication=name.lower(), route="IV", continuous=True, rate=rate)
                continue
            if IV_RE.search(win):
                parts = [_cap(name), dose or "", "IV", f"({freq})" if freq else ""]
                c.add(
                    Category.IV_MED,
                    " ".join(p for p in parts if p),
                    s,
                    medication=name.lower(),
                    route="IV",
                    dose=dose,
                    frequency=freq,
                    continuous=False,
                )
            elif PO_RE.search(win):
                parts = [_cap(name), dose or "", "PO", f"({freq})" if freq else ""]
                c.add(
                    Category.ORAL_MED,
                    " ".join(p for p in parts if p),
                    s,
                    medication=name.lower(),
                    route="PO",
                    dose=dose,
                    frequency=freq,
                )


def _fluids(c: _Ctx, s: str) -> None:
    fm = FLUID_RE.search(s)
    bm = BOLUS_RE.search(s)
    if bm and not STOP_RE.search(s[: bm.start()][-25:]):
        vol = bm.group(1) or bm.group(2)
        fluid = fm.group(1) if fm else "IV fluid"
        c.add(
            Category.IV_MED,
            f"{fluid} {vol} IV bolus",
            s,
            fluid=fluid,
            dose=vol,
            fluid_kind="bolus",
            route="IV",
            continuous=False,
        )
        return
    if fm:
        rm = RATE_RE.search(s[fm.start() :]) or RATE_RE.search(s)
        if rm and not STOP_RE.search(s):
            rate = f"{rm.group(1)} mL/hr"
            c.add(
                Category.IV_MED,
                f"{fm.group(1)} IV at {rate} (maintenance rate)",
                s,
                fluid=fm.group(1),
                rate=rate,
                fluid_kind="maintenance",
                route="IV",
                continuous=True,
            )


def _oxygen(c: _Ctx, s: str) -> None:
    if NO_WEAN_RE.search(s) and re.search(r"\b(room air|RA|oxygen|O2)\b", s, re.I):
        fm = O2_FLOW_RE.search(s)
        flow = f"{fm.group(1)} L/min" if fm else None
        stmt = "Unable to wean oxygen to room air" + (f", on {flow}" if flow else "")
        c.add(Category.OXYGEN, stmt, s, on_oxygen=True, flow=flow, device=fm.group(2) if fm else None)
        return
    fm = O2_FLOW_RE.search(s)
    if fm and not _neg_before(s, fm.start()) and not re.search(r"\bhome\b", s, re.I):
        c.add(
            Category.OXYGEN,
            f"Oxygen {fm.group(1)} L/min by {fm.group(2)}",
            s,
            on_oxygen=True,
            flow=f"{fm.group(1)} L/min",
            device=fm.group(2),
        )
        return
    dm = O2_DEVICE_RE.search(s)
    if dm and not _neg_before(s, dm.start()) and not re.search(r"\b(home|OSA|sleep apnea|at night)\b", s, re.I):
        c.add(Category.OXYGEN, f"On {dm.group(1)}", s, on_oxygen=True, device=dm.group(1))
        return
    if RA_RE.search(s):
        c.add(Category.OXYGEN, "On room air", s, on_oxygen=False, device="room air")


def _oral_intake(c: _Ctx, s: str) -> None:
    m = NO_PO_RE.search(s)
    if m and not _neg_before(s, m.start()):
        c.add(Category.ORAL_INTAKE, "Not tolerating oral intake", s, tolerating=False)
        return
    if NPO_RE.search(s) and not NPO_PROC_RE.search(s) and not STOP_RE.search(s):
        c.add(Category.ORAL_INTAKE, "NPO", s, tolerating=False, npo=True)
        return
    m = YES_PO_RE.search(s)
    if m and not _neg_before(s, m.start()):
        c.add(Category.ORAL_INTAKE, "Tolerating oral intake", s, tolerating=True)


def _function(c: _Ctx, s: str) -> None:
    label = _therapy_label(c.doc)
    rec = REC_RE.search(s)
    if rec:
        c.add(Category.FUNCTION, f"{label} recommends {rec.group(1)}", s, recommendation=rec.group(1))
        return
    m = ASSIST_RE.search(s)
    if m:
        c.add(Category.FUNCTION, f"{label}: {m.group(0).strip()}", s, assist=m.group(0).strip())


def _disposition(c: _Ctx, s: str) -> None:
    m = AWAIT_PLACEMENT_RE.search(s)
    if m:
        c.add(Category.DISPOSITION, f"Awaiting {m.group(1)}", s, barrier="non-medical", waiting_for=m.group(1))
        return
    m = READY_RE.search(s)
    if m and not NOT_READY_RE.search(s) and not _neg_before(s, m.start()):
        c.add(Category.DISPOSITION, "Documented medically ready for discharge", s, medically_ready=True)


def _pending(c: _Ctx, s: str) -> None:
    if PENDING_CX_RE.search(s):
        c.add(Category.PENDING, "Awaiting culture results", s, waiting_for="cultures")
        return
    m = PENDING_TEST_RE.search(s)
    if m:
        c.add(Category.PENDING, f"Awaiting {m.group(1)}", s, waiting_for=m.group(1))


def _vitals(c: _Ctx, s: str) -> None:
    acted = bool(ACTION_RE.search(s))
    for rx, name in (
        (HYPOTENSION_RE, "Hypotension"),
        (TACHY_RE, "Tachycardia"),
        (DESAT_RE, "Low oxygen saturation"),
    ):
        m = rx.search(s)
        if m and not _neg_before(s, m.start()):
            if acted:
                c.add(
                    Category.VITAL_ACTED,
                    f"{name} documented and treated",
                    s,
                    acted_on=True,
                    finding=m.group(0),
                )
            else:
                c.add(Category.VITAL, f"{name} documented", s, acted_on=False, finding=m.group(0))
            return
    m = FEVER_RE.search(s)
    if m and not _neg_before(s, m.start()):
        temp = m.group(1) or m.group(2)
        c.add(Category.VITAL, f"Fever {temp}" if temp else "Fever documented", s, fever=True, temp=temp)


def _monitoring(c: _Ctx, s: str) -> None:
    if not TELE_RE.search(s):
        return
    event = bool(TELE_EVENT_RE.search(s)) and not TELE_NONE_RE.search(s)
    acted = event and bool(ACTION_RE.search(s))
    stmt = (
        "Telemetry with events, treatment changed"
        if acted
        else ("Telemetry with events" if event else "Telemetry, no events documented")
    )
    c.add(Category.MONITORING, stmt, s, event=event, acted_on=acted)


def _other(c: _Ctx, s: str) -> None:
    m = SITTER_RE.search(s)
    if m and not _neg_before(s, m.start()) and not STOP_RE.search(s):
        c.add(Category.OTHER, f"{_cap(m.group(1))} in use", s, safety=m.group(1))
    m = TRANSFUSE_RE.search(s)
    if m and not _neg_before(s, m.start()) and not re.search(r"\b(no need|not needed|threshold|if)\b", s, re.I):
        units = m.group(2)
        stmt = f"Transfused {units} unit(s) packed red blood cells" if units else "Transfusion given"
        c.add(Category.PROCEDURE, stmt, s, units=units)


def _physician(c: _Ctx, s: str, dx_terms: list[str], negation: list[str]) -> None:
    for term in sorted(found_terms(s, dx_terms, negation), key=len, reverse=True):
        m = term_pattern(term).search(s)
        wording = s[m.start() : m.end()] if m else term
        c.add(Category.DIAGNOSIS, f"Physician documented {wording}", s, diagnosis=term)
    if ADMIT_RE.search(s) and re.search(r"ED|emergency|H&P|history|admission", c.doc.doc_type, re.I):
        c.add(Category.ADMISSION_RATIONALE, f"Admission reasoning documented in {c.doc.doc_type}", s)
    if TWO_MN_RE.search(s):
        c.add(Category.TWO_MIDNIGHT, f"Expected length of stay documented in {c.doc.doc_type}", s)


def _symptom(c: _Ctx, s: str) -> None:
    m = SYMPTOM_RE.search(s)
    if m and not _neg_before(s, m.start()):
        c.add(
            Category.SYMPTOM,
            f"{c.doc.doc_type} documents {m.group(1).lower()}",
            s,
            symptom=m.group(1).lower(),
        )


class HeuristicExtractor:
    name = "heuristic"

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
        vocab = rules_vocab()
        dx_terms = vocab.get("diagnosis_terms", [])
        negation = vocab.get("negation_cues", [])
        out: list[RawFact] = []
        for doc in bundle.documents:
            out.extend(self.extract_document(doc, dx_terms, negation))
        return out

    def extract_document(self, doc: Document, dx_terms: list[str], negation: list[str]) -> list[RawFact]:
        c = _Ctx(doc)
        is_dc_summary = bool(re.search(r"discharge summary", doc.doc_type, re.I))
        steps: list[Callable[[_Ctx, str], None]]
        if is_dc_summary:
            # Discharge summaries describe earlier days; only the diagnosis and disposition are dated by the note.
            steps = []
        elif _is_therapy(doc):
            steps = [_function]
        else:
            steps = [
                _meds,
                _fluids,
                _oxygen,
                _oral_intake,
                _disposition,
                _pending,
                _vitals,
                _monitoring,
                _other,
            ]
        for _, _, s in split_sentences(doc.text):
            for step in steps:
                step(c, s)
            if _phys(doc):
                _physician(c, s, dx_terms, negation)
            elif not _is_therapy(doc):
                _symptom(c, s)
        return c.out
