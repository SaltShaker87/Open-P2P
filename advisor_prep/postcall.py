"""Post-call log (spec 12d): the shared Excel row, the permanent de-identified record, and learning stats."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from advisor_prep.models import ChartBundle, Direction
from advisor_prep.pipeline import Brief

EXCEL_COLUMNS = [
    "Patient Name",
    "Patient MRN",
    "Service Department",
    "Admission Date",
    "Discharge Date",
    "Level of care on discharge",
    "Primary Payer",
    "Secondary Payer",
    "Date of Denial",
    "Denial Reason",
    "Peer to Peer offered",
    "Peer to Peer Accepted",
    "Peer to Peer Date",
    "PA for Peer to Peer",
    "Peer to Peer Outcome",
    "Final Determination",
    "Additional Notes",
]

ARGUMENT_PICKS = [
    "Asked about a specific day",
    "Why not discharged the day before",
    "Could be observation",
    "Could be done as outpatient",
    "Waiting for placement (non-medical)",
    "Cited payer guideline",
    "Disputed severity on arrival",
    "Asked for PT/OT wording",
    "Other",
]

OUTCOMES = ["Overturned", "Upheld", "Partially overturned", "Pending", "Withdrawn"]

DX_CATEGORIES: list[tuple[str, list[str]]] = [
    (
        "cardiac",
        [
            "heart failure",
            "chf",
            "atrial fibrillation",
            "rapid ventricular",
            "nstemi",
            "stemi",
            "acute coronary",
            "syncope",
        ],
    ),
    ("pulmonary", ["copd", "respiratory failure", "pneumonia", "pulmonary embolism"]),
    (
        "infection",
        [
            "sepsis",
            "bacteremia",
            "cellulitis",
            "pyelonephritis",
            "urinary tract",
            "uti",
            "endocarditis",
            "osteomyelitis",
            "septic",
        ],
    ),
    (
        "gastrointestinal",
        [
            "gi bleed",
            "gastrointestinal",
            "pancreatitis",
            "cholecystitis",
            "diverticulitis",
            "bowel obstruction",
            "colitis",
            "cholangitis",
        ],
    ),
    ("neurologic", ["stroke", "transient ischemic", "encephalopathy", "delirium", "withdrawal"]),
    (
        "renal / metabolic",
        [
            "kidney",
            "aki",
            "hyponatremia",
            "hypernatremia",
            "hypokalemia",
            "hyperkalemia",
            "dka",
            "ketoacidosis",
            "rhabdomyolysis",
            "dehydration",
        ],
    ),
]


class PostCallForm(BaseModel):
    arguments: list[str] = Field(default_factory=list)
    arguments_text: str = ""
    day_challenged: int | None = None
    outcome: str = ""
    accepted_fact_ids: list[str] = Field(default_factory=list)
    service_department: str = ""
    level_of_care_on_discharge: str = ""
    secondary_payer: str = ""
    date_of_denial: str = ""
    denial_reason: str = ""
    p2p_offered: str = "Yes"
    p2p_accepted: str = "Yes"
    p2p_date: str = ""
    pa_name: str = ""
    final_determination: str = ""
    additional_notes: str = ""


def _cell(v: Any) -> str:
    return " ".join(str(v or "").split())


def excel_values(bundle: ChartBundle, brief: Brief, form: PostCallForm) -> list[str]:
    enc = bundle.encounter
    return [
        _cell(x)
        for x in [
            bundle.patient.name,
            bundle.patient.mrn,
            form.service_department or enc.service_department,
            enc.arrival.strftime("%m/%d/%Y"),
            enc.discharge.strftime("%m/%d/%Y") if enc.discharge else "",
            form.level_of_care_on_discharge or (enc.admit_status or "").capitalize(),
            brief.payer,
            form.secondary_payer or bundle.coverage.secondary_payer,
            form.date_of_denial,
            form.denial_reason,
            form.p2p_offered,
            form.p2p_accepted,
            form.p2p_date,
            form.pa_name,
            form.outcome,
            form.final_determination,
            form.additional_notes,
        ]
    ]


def excel_row(bundle: ChartBundle, brief: Brief, form: PostCallForm) -> str:
    """One tab-separated row, in the group's exact column order, ready to paste into Excel."""
    return "\t".join(excel_values(bundle, brief, form))


def diagnosis_category(physician_dx: list[str]) -> str:
    for cat, words in DX_CATEGORIES:
        if any(w in dx for dx in physician_dx for w in words):
            return cat
    return "other"


def deid_record(bundle: ChartBundle, brief: Brief, form: PostCallForm) -> dict[str, Any]:
    """No names, MRNs, dates, quotes or authors: payer, category, day numbers and care-list items only."""
    enc = bundle.encounter
    los = (enc.discharge.date() - enc.arrival.date()).days if enc.discharge else None
    presented = sorted({f.loc_link for f in brief.visible_facts() if f.loc_link and f.direction == Direction.INPATIENT})
    accepted = [brief.fact(fid) for fid in form.accepted_fact_ids]
    accepted_facts = [
        {
            "day": f.hospital_day,
            "loc_link": f.loc_link,
            "category": f.category.value,
            "strength": f.strength.value,
        }
        for f in accepted
        if f
    ]
    return {
        "payer": brief.payer,
        "payer_type": brief.payer_type,
        "request_type": brief.request_type.value,
        "diagnosis_category": diagnosis_category(brief.physician_dx),
        "length_of_stay_days": los,
        "day_challenged": form.day_challenged,
        "arguments": form.arguments,  # picks only; free text may contain identifiers and is not kept here
        "presented_items": presented,
        "accepted_items": sorted({a["loc_link"] for a in accepted_facts if a["loc_link"]}),
        "accepted_facts": accepted_facts,
        "outcome": form.outcome,
    }


def learning_stats(deid: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per care-list item: how often a reviewer accepted it when it was in the grid (spec 9 learning loop)."""
    stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"accepted": 0, "presented": 0, "by_payer": defaultdict(lambda: [0, 0])}
    )
    for rec in deid:
        for item in rec.get("presented_items", []):
            s = stats[item]
            s["presented"] += 1
            s["by_payer"][rec["payer"]][1] += 1
            if item in rec.get("accepted_items", []):
                s["accepted"] += 1
                s["by_payer"][rec["payer"]][0] += 1
    return {
        k: {"accepted": v["accepted"], "presented": v["presented"], "by_payer": dict(v["by_payer"])}
        for k, v in stats.items()
    }


def payer_history(deid: list[dict[str, Any]], payer: str) -> list[dict[str, Any]]:
    return [
        {
            "outcome": r["outcome"],
            "day_challenged": r["day_challenged"],
            "accepted_items": r["accepted_items"],
            "diagnosis_category": r["diagnosis_category"],
        }
        for r in deid
        if r["payer"] == payer
    ]
