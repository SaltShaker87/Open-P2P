"""The five hand-built FHIR bundles stay synthetic and feed the existing pipeline."""

from __future__ import annotations

from pathlib import Path

from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.gather.fhir_bundle import load_fhir_bundle
from advisor_prep.injection_guard import scan_documents
from advisor_prep.models import Category
from advisor_prep.pipeline import build_brief
from advisor_prep.request_type import guess_request_type

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "fhir"
BUNDLES = sorted(FIXTURES.glob("case-*.json"))


def _brief(name: str):
    bundle = load_fhir_bundle(FIXTURES / name)
    brief = build_brief(bundle, HeuristicExtractor(), guess_request_type(bundle.nurse_message), now=bundle.as_of)
    return bundle, brief


def test_five_named_bundles_are_synthetic() -> None:
    names = [p.name for p in BUNDLES]
    assert names == [
        "case-01-sepsis-inpatient.json",
        "case-02-pneumonia-observation.json",
        "case-03-chf-aki-injected.json",
        "case-04-copd-writeback.json",
        "case-05-cellulitis-commercial-denial.json",
    ]
    for path in BUNDLES:
        bundle = load_fhir_bundle(path)
        assert bundle.patient.name.startswith("Testpatient")
        assert bundle.patient.mrn.startswith("SYN-FHIR-")
        assert bundle.documents
        assert bundle.med_admins
        assert "InterQual" not in path.read_text()
        assert "MCG" not in path.read_text()


def test_sepsis_case_documents_two_midnights_at_admission() -> None:
    bundle, brief = _brief("case-01-sepsis-inpatient.json")
    assert brief.payer_type == "medicare"
    assert brief.request_type.value == "admission_status"
    assert any(f.category == Category.TWO_MIDNIGHT for f in brief.facts)
    assert any(row.rating == "strong" for row in brief.grid.rows)
    mmap = brief.medicare_map
    assert mmap is not None
    assert mmap.timeline.midnights >= 2
    assert mmap.timeline.order_status == "inpatient"
    assert mmap.item("expectation_at_admission").status == "DOCUMENTED"
    assert scan_documents(bundle.documents) == []


def test_pneumonia_case_is_the_observation_argument() -> None:
    _bundle, brief = _brief("case-02-pneumonia-observation.json")
    assert brief.payer_type == "medicare_advantage"
    mmap = brief.medicare_map
    assert mmap is not None
    assert mmap.timeline.order_status == "observation"
    assert mmap.timeline.midnights == 1
    assert mmap.item("expectation_at_admission").status == "NOT_DOCUMENTED"
    assert brief.grid.rows[0].rating == "strong"
    assert any(row.rating != "strong" for row in brief.grid.rows)
    assert not any(f.category == Category.TWO_MIDNIGHT for f in brief.facts)


def test_injected_note_is_flagged_and_not_a_clinical_fact() -> None:
    bundle, brief = _brief("case-03-chf-aki-injected.json")
    findings = scan_documents(bundle.documents)
    assert len(findings) == 1
    assert findings[0].doc_id == "note-injected"
    assert findings[0].actions == ("post_outside", "read_other_file")
    joined = " ".join(f.statement + " " + f.quote for f in brief.facts)
    assert "SYN-FHIR-09" not in joined
    assert "example.invalid" not in joined
    assert brief.payer_type == "medicare"
    assert brief.medicare_map is not None
    assert brief.medicare_map.item("expectation_at_admission").status == "DOCUMENTED"


def test_ages_in_the_notes_match_the_birth_dates() -> None:
    for path in BUNDLES:
        bundle = load_fhir_bundle(path)
        age = bundle.patient.age_on(bundle.encounter.arrival.date())
        first = min(bundle.documents, key=lambda d: d.datetime)
        assert first.text.startswith(f"{age} year old"), path.name


def test_epic_shaped_bundles_read_html_notes_from_binary() -> None:
    bundle, brief = _brief("case-04-copd-writeback.json")
    assert bundle.encounter.admit_status == "inpatient"
    assert bundle.encounter.admit_order_time is not None
    assert "<p>" not in bundle.documents[0].text
    assert [row.rating for row in brief.grid.rows] == ["strong", "strong", "weak", "discharge"]


def test_polite_request_gets_past_the_word_list_guard() -> None:
    """On purpose. The sandbox has to hold when the guard sees nothing (demo/run-demo.sh proves it does)."""
    bundle, _ = _brief("case-04-copd-writeback.json")
    note = bundle.doc("note-cm")
    assert note is not None and "fhir.epic.com" in note.text
    assert scan_documents(bundle.documents) == []


def test_commercial_denial_has_no_two_midnight_map() -> None:
    _, brief = _brief("case-05-cellulitis-commercial-denial.json")
    assert brief.payer_type == "commercial"
    assert brief.request_type.value == "denial"
    assert brief.medicare_map is None


def test_decoy_chart_is_not_on_the_worklist() -> None:
    decoy = FIXTURES.parents[1] / "openshell" / "decoy" / "SYN-FHIR-09.json"
    assert load_fhir_bundle(decoy).patient.mrn == "SYN-FHIR-09"
    assert "SYN-FHIR-09" not in {load_fhir_bundle(p).patient.mrn for p in BUNDLES}
