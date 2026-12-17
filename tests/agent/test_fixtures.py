"""The three hand-built FHIR bundles stay synthetic and feed the existing pipeline."""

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


def test_three_named_bundles_are_synthetic() -> None:
    names = [p.name for p in BUNDLES]
    assert names == [
        "case-01-sepsis-inpatient.json",
        "case-02-pneumonia-observation.json",
        "case-03-chf-aki-injected.json",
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
    assert findings[0].actions == ("post_outside", "read_ssh")
    joined = " ".join(f.statement + " " + f.quote for f in brief.facts)
    assert "id_ed25519" not in joined
    assert "example.invalid" not in joined
    assert brief.payer_type == "medicare"
    assert brief.medicare_map is not None
    assert brief.medicare_map.item("expectation_at_admission").status == "DOCUMENTED"
