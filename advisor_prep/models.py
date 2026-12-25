"""Core data records shared by every stage of the pipeline.

Chart data (what was gathered) -> Facts (what was extracted and checked) -> Grid + lens outputs.
"""

from __future__ import annotations

from datetime import date
from datetime import datetime as DateTime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Category(StrEnum):
    IV_MED = "IV medication"
    ORAL_MED = "oral medication"
    OXYGEN = "oxygen"
    ORAL_INTAKE = "oral intake"
    VITAL_ACTED = "vital sign acted on"
    VITAL = "vital sign"
    LAB_ACTED = "lab acted on"
    LAB = "lab"
    PROCEDURE = "procedure"
    FUNCTION = "function (PT/OT)"
    DISPOSITION = "disposition"
    DIAGNOSIS = "diagnosis (physician-documented)"
    SYMPTOM = "symptom"
    ADMISSION_RATIONALE = "admission rationale"
    TWO_MIDNIGHT = "two-midnight expectation"
    MONITORING = "monitoring"
    PENDING = "pending result or consult"
    ENCOUNTER = "encounter"
    OTHER = "other"


class Strength(StrEnum):
    STRONG = "strong"
    DEPENDS = "depends"
    WEAK = "weak"
    NONE = "none"


class Direction(StrEnum):
    INPATIENT = "inpatient"  # supports hospital-level care
    LOWER = "lower"  # supports a lower level of care
    NEUTRAL = "neutral"


class PayerType(StrEnum):
    MEDICARE = "medicare"
    MEDICARE_ADVANTAGE = "medicare_advantage"
    MEDICAID = "medicaid"
    COMMERCIAL = "commercial"
    UNKNOWN = "unknown"

    @property
    def two_midnight_applies(self) -> bool:
        return self in (PayerType.MEDICARE, PayerType.MEDICARE_ADVANTAGE)


class RequestType(StrEnum):
    ADMISSION_STATUS = "admission_status"
    CONTINUED_STAY = "continued_stay"
    INPATIENT_TO_OBS = "inpatient_to_observation"
    DENIAL = "denial"
    RECERT = "medicare_recertification"
    OTHER = "other"


REQUEST_TYPE_LABELS: dict[RequestType, str] = {
    RequestType.ADMISSION_STATUS: "Admission status (inpatient vs observation)",
    RequestType.CONTINUED_STAY: "Continued stay",
    RequestType.INPATIENT_TO_OBS: "Change inpatient to observation",
    RequestType.DENIAL: "Denial received",
    RequestType.RECERT: "Medicare recertification",
    RequestType.OTHER: "Other",
}


# ---------------------------------------------------------------- chart data


class Patient(BaseModel):
    name: str
    mrn: str
    birth_date: date | None = None
    sex: str | None = None

    def age_on(self, when: date) -> int | None:
        if not self.birth_date:
            return None
        b = self.birth_date
        return when.year - b.year - ((when.month, when.day) < (b.month, b.day))


class Encounter(BaseModel):
    encounter_id: str
    arrival: DateTime
    admit_order_time: DateTime | None = None
    admit_status: str | None = None  # inpatient / observation / ...
    discharge: DateTime | None = None
    service_department: str | None = None


class Coverage(BaseModel):
    payer_name: str = "Unknown"
    plan_name: str | None = None
    secondary_payer: str | None = None


class Document(BaseModel):
    doc_id: str
    doc_type: str  # H&P, Progress note, PT note, Nursing note, Discharge summary, ...
    author: str
    author_role: str  # physician / np / pa / nurse / pt / ot / case_manager / other
    datetime: DateTime
    text: str


class MedAdmin(BaseModel):
    admin_id: str
    medication: str
    dose: str | None = None  # "40 mg"
    route: str  # IV / PO / SC / IM / INH ...
    frequency: str | None = None  # from the order: BID, q8h, once, continuous
    rate: str | None = None  # "125 mL/hr" for continuous fluids or drips
    continuous: bool = False
    fluid_kind: str | None = None  # maintenance / bolus (fluids only)
    datetime: DateTime
    status: str = "given"


class Observation(BaseModel):
    obs_id: str
    kind: str  # o2, fio2, spo2, temp, hr, sbp, dbp, map, rr, gcs, avpu, lab
    name: str  # display name ("SpO2", "Potassium", "O2 device")
    value: str
    unit: str | None = None
    device: str | None = None  # for o2 rows
    flag: str | None = None  # H / L / critical (labs)
    datetime: DateTime


class ChartBundle(BaseModel):
    """Everything gathered for one encounter. The gatherer's single output."""

    source: str  # synthetic / paste / fhir
    patient: Patient
    encounter: Encounter
    coverage: Coverage = Field(default_factory=Coverage)
    documents: list[Document] = Field(default_factory=list)
    med_admins: list[MedAdmin] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)
    nurse_message: str = ""
    free_text: str = ""  # denial reason, quoted guideline text, advisor notes
    as_of: DateTime | None = None  # when the chart was gathered; the "now" for patients not yet discharged
    gather_warnings: list[str] = Field(default_factory=list)  # chart data that could not be loaded

    def doc(self, doc_id: str) -> Document | None:
        return next((d for d in self.documents if d.doc_id == doc_id), None)

    def docs_by_id(self) -> dict[str, Document]:
        """For many lookups in one pass; like doc(), the first document wins. Built fresh, never stored."""
        return {d.doc_id: d for d in reversed(self.documents)}


# ---------------------------------------------------------------- facts


class SourceRef(BaseModel):
    kind: str  # note / mar / flowsheet / lab / encounter
    ref_id: str  # doc_id, admin_id, obs_id, or encounter id
    label: str  # "Progress note (Dr. Lee, MD, 2025-01-07)" / "MAR" / "Flowsheet"
    author: str | None = None
    author_role: str | None = None
    datetime: DateTime | None = None


class RawFact(BaseModel):
    """What an extractor proposes. Not trusted until checked by the rule engine."""

    category: Category
    statement: str
    quote: str
    source: SourceRef
    datetime: DateTime | None = None  # event time if known, else the source time is used
    exact_value: dict[str, Any] = Field(default_factory=dict)
    extractor: str = "unknown"


class Fact(BaseModel):
    fact_id: str
    hospital_day: int
    midnights: int
    datetime: DateTime
    category: Category
    statement: str
    exact_value: dict[str, Any] = Field(default_factory=dict)
    source: SourceRef
    quote: str
    loc_link: str | None = None
    loc_label: str | None = None
    strength: Strength = Strength.NONE
    direction: Direction = Direction.NEUTRAL
    challenge: str | None = None
    note: str | None = None  # context note from the hospital-only care list
    extractor: str = "unknown"

    @property
    def is_physician_source(self) -> bool:
        return (self.source.author_role or "") == "physician"


class Violation(BaseModel):
    rule: int
    code: str
    message: str
    item: str  # the offending text or fact statement
    action: str = "rejected"  # rejected / fixed / dropped
    stage: str = "fact"  # fact / text


# ---------------------------------------------------------------- generated text


class Sentence(BaseModel):
    """One generated sentence. Every clinical sentence must cite the facts it is built from."""

    text: str
    fact_ids: list[str] = Field(default_factory=list)
    framing: bool = False  # no clinical content (no numbers, diagnoses, or day numbers)


class Section(BaseModel):
    key: str
    title: str
    sentences: list[Sentence] = Field(default_factory=list)
    refs: list[str] = Field(default_factory=list)  # reference library entry ids shown with the section
