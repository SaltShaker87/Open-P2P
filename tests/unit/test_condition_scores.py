"""CURB-65 and PSI: shown only for a physician-documented diagnosis, missing inputs never counted as normal."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from advisor_prep.condition_scores import condition_scores, psi_class
from advisor_prep.models import ChartBundle, Document, Encounter, Observation, Patient
from advisor_prep.packet import build_packet
from advisor_prep.scores import compute_scores
from tests.conftest import brief_for, bundle_for

T0 = datetime(2026, 3, 1, 10, 0)


def _doc(did: str, text: str, minutes: int = 60, role: str = "physician", dtype: str = "H&P") -> Document:
    return Document(
        doc_id=did, doc_type=dtype, author="Test, MD", author_role=role, datetime=T0 + timedelta(minutes=minutes),
        text=text,
    )  # fmt: skip


def _o(oid: str, kind: str, value: str, minutes: int = 30, name: str | None = None, unit: str | None = None):
    return Observation(
        obs_id=oid, kind=kind, name=name or kind, value=value, unit=unit, datetime=T0 + timedelta(minutes=minutes)
    )


def _lab(oid: str, name: str, value: str, unit: str | None = None, minutes: int = 45) -> Observation:
    return _o(oid, "lab", value, minutes, name=name, unit=unit)


def _bundle(docs: list[Document], obs: list[Observation], sex: str = "male") -> ChartBundle:
    return ChartBundle(
        source="synthetic",
        patient=Patient(name="Test, Pat", mrn="X1", birth_date=date(1950, 6, 1), sex=sex),
        encounter=Encounter(encounter_id="E1", arrival=T0, discharge=T0 + timedelta(days=4)),
        documents=docs,
        observations=obs,
    )


def _by_name(cs: object) -> dict[str, object]:
    return {c.name: c for c in cs.components}  # type: ignore[attr-defined]


SICK_DOCS = [
    _doc(
        "d1",
        "Community acquired pneumonia.\nPatient lives in a nursing home.\n"
        "History of metastatic lung cancer on chemotherapy. No history of stroke.\n"
        "Chronic kidney disease stage 3. Heart failure with reduced ejection fraction.\n"
        "Patient is confused and disoriented.\nChest x-ray: right lower lobe consolidation. Right pleural effusion.",
    )
]
SICK_OBS = [
    _o("rr", "rr", "32"),
    _o("sbp", "sbp", "86"),
    _o("dbp", "dbp", "50"),
    _o("tp", "temp", "40.2", unit="C"),
    _o("hr", "hr", "130"),
    _o("sp", "spo2", "88"),
    _lab("ph", "pH, arterial", "7.30"),
    _lab("bun", "Urea", "12.5", "mmol/L"),  # BUN 35 mg/dL
    _lab("na", "Sodium", "128", "mmol/L"),
    _lab("glu", "Glucose", "260", "mg/dL"),
    _lab("hct", "Hematocrit", "28", "%"),
    _lab("pa", "PaO2, arterial", "55", "mmHg"),
]


def test_shown_only_for_a_physician_documented_diagnosis() -> None:
    b = _bundle(SICK_DOCS, SICK_OBS)
    assert condition_scores(b, None) == []
    assert condition_scores(b, {"heart failure", "chf"}) == []
    assert [c.kind for c in condition_scores(b, {"pneumonia"})] == ["curb65", "psi"]
    assert brief_for("c21").scores.condition == []  # pyelonephritis: no pneumonia scores


def test_curb65_complete_and_cited() -> None:
    curb, _ = condition_scores(_bundle(SICK_DOCS, SICK_OBS), {"pneumonia"})
    assert (curb.label, curb.band, curb.complete) == ("CURB-65 5", "high (3-5)", True)
    by = _by_name(curb)
    assert by["Confusion"].doc_id == "d1" and "confused and disoriented" in by["Confusion"].value
    assert (by["BUN > 19 mg/dL (urea > 7 mmol/L)"].value, by["BUN > 19 mg/dL (urea > 7 mmol/L)"].obs_id) == (
        "35 mg/dL",
        "bun",
    )
    assert by["SBP < 90 or DBP ≤ 60"].obs_id == "sbp"
    assert curb.dx_doc_id == "d1" and curb.dx_quote == "Community acquired pneumonia."


def test_psi_points_from_vitals_labs_and_notes() -> None:
    _, psi = condition_scores(_bundle(SICK_DOCS, SICK_OBS), {"pneumonia"})
    by = _by_name(psi)
    expected = {
        "Age (women: age - 10)": 75,
        "Nursing home resident": 10,
        "Neoplastic disease": 30,
        "Liver disease": None,  # not found: unknown, not absent
        "Congestive heart failure": 10,
        "Cerebrovascular disease": None,  # "No history of stroke" is negated
        "Renal disease": 10,
        "Altered mental status": 20,
        "RR ≥ 30": 20,
        "SBP < 90": 20,
        "Temp < 35 or ≥ 40 C": 15,
        "Pulse ≥ 125": 10,
        "Arterial pH < 7.35": 30,
        "BUN ≥ 30 mg/dL": 20,
        "Sodium < 130": 20,
        "Glucose ≥ 250 mg/dL": 10,
        "Hematocrit < 30%": 10,
        "PaO2 < 60 or SpO2 < 90%": 10,
        "Pleural effusion": 10,
    }
    assert {k: by[k].points for k in expected} == expected
    assert (psi.value, psi.complete, psi.label, psi.band) == (330, False, "PSI ≥ 330", "class V")
    assert by["PaO2 < 60 or SpO2 < 90%"].value == "PaO2 55"


def test_women_subtract_ten_and_classes() -> None:
    _, psi = condition_scores(_bundle(SICK_DOCS, SICK_OBS, sex="female"), {"pneumonia"})
    assert _by_name(psi)["Age (women: age - 10)"].points == 65
    assert [psi_class(p) for p in (70, 71, 90, 91, 130, 131)] == ["II", "III", "III", "IV", "IV", "V"]


def test_missing_and_normal_inputs_stay_honest() -> None:
    docs = [_doc("d1", "Pneumonia.\nAlert and oriented x3, no confusion.\nNo pleural effusion.")]
    obs = [
        _o("sbp", "sbp", "124"),
        _o("rr", "rr", "18"),
        _lab("ph", "pH, venous", "7.25"),  # PSI uses arterial pH: venous left out
        _lab("late", "BUN", "40", "mg/dL", minutes=60 * 30),  # after the first 24 h
    ]
    curb, psi = condition_scores(_bundle(docs, obs), {"pneumonia"})
    by = _by_name(curb)
    assert (by["Confusion"].points, by["Confusion"].doc_id) == (0, "d1")
    assert by["SBP < 90 or DBP ≤ 60"].points is None
    assert by["SBP < 90 or DBP ≤ 60"].value == "SBP 124; other pressure not charted"
    assert by["BUN > 19 mg/dL (urea > 7 mmol/L)"].value == "not charted"
    # Confusion 0, RR 0, age 1; BUN and BP unknown: 1 to 3, so no band.
    assert (curb.label, curb.band) == ("CURB-65 ≥ 1", None)
    pby = _by_name(psi)
    assert pby["Arterial pH < 7.35"].points is None
    assert pby["Pleural effusion"].points is None  # negated mention: not found
    assert psi.note and "not as absent" in psi.note


def test_curb65_lower_bound_band_when_already_high() -> None:
    obs = [_o("rr", "rr", "34"), _o("sbp", "sbp", "82"), _o("av", "avpu", "V")]
    curb, _ = condition_scores(_bundle([_doc("d1", "Pneumonia.")], obs), {"pneumonia"})
    assert (curb.label, curb.band) == ("CURB-65 ≥ 4", "high (3-5)")
    assert _by_name(curb)["Confusion"].value == "ACVPU V"


def test_pneumonia_case_scores_and_packet_tags() -> None:
    brief = brief_for("c03")
    curb, psi = brief.scores.condition
    assert (curb["label"], psi["label"], psi["band"]) == ("CURB-65 ≥ 1", "PSI ≥ 84", "class III or higher")
    p = build_packet(bundle_for("c03"), brief)
    section = p.text.split("=== CLINICAL SCORES")[1].split("===")[1]
    assert "CURB-65 (shown because a physician documented pneumonia [NOTE-01]" in section
    assert "PaO2 < 60 or SpO2 < 90%: SpO2 89% (10) [VIT-" in section
    assert "Not charted or not found (counted as unknown, not as normal): Nursing home resident" in section
    assert compute_scores(bundle_for("c03")).condition == []  # no diagnosis list passed: nothing shown
