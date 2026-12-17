"""Every rule in spec section 8, enforced in code, with a failing and a passing example."""

from __future__ import annotations

from datetime import datetime

import pytest

from advisor_prep.models import (
    Category,
    ChartBundle,
    Coverage,
    Document,
    Encounter,
    Fact,
    Patient,
    PayerType,
    RawFact,
    Sentence,
    SourceRef,
    Strength,
)
from advisor_prep.rules.engine import CaseContext, RuleEngine

ENGINE = RuleEngine()

NOTE = Document(
    doc_id="n1",
    doc_type="Progress note",
    author="Ana Lee, MD",
    author_role="physician",
    datetime=datetime(2025, 1, 7, 9, 0),
    text="Patient confused overnight. Continue furosemide 40 mg IV BID. Normal saline at 125 mL/hr.\n"
    "Acute on chronic systolic heart failure. No evidence of sepsis.",
)
RN = Document(
    doc_id="r1",
    doc_type="Nursing note",
    author="Kim Patel, RN",
    author_role="nurse",
    datetime=datetime(2025, 1, 7, 3, 0),
    text="Patient with sepsis per family. Confused overnight.",
)
BUNDLE = ChartBundle(
    source="test",
    patient=Patient(name="T", mrn="1"),
    encounter=Encounter(encounter_id="e", arrival=datetime(2025, 1, 5, 14, 0)),
    coverage=Coverage(),
    documents=[NOTE, RN],
)
PHYS_DX = ENGINE.physician_dx_terms(BUNDLE)


def raw(stmt: str, quote: str, doc: Document = NOTE, cat: Category = Category.IV_MED, **ev: object) -> RawFact:
    return RawFact(
        category=cat,
        statement=stmt,
        quote=quote,
        exact_value=dict(ev),
        extractor="llm:test",
        source=SourceRef(
            kind="note",
            ref_id=doc.doc_id,
            label=doc.doc_type,
            author=doc.author,
            author_role=doc.author_role,
            datetime=doc.datetime,
        ),
    )


def codes(raw_fact: RawFact, day: int = 3) -> set[str]:
    return {v.code for v in ENGINE.check_raw_fact(raw_fact, BUNDLE, day, PHYS_DX, set())}


def fact(fid: str, day: int, cat: Category = Category.IV_MED, **ev: object) -> Fact:
    return Fact(
        fact_id=fid,
        hospital_day=day,
        midnights=day - 1,
        datetime=datetime(2025, 1, 4 + day, 9),
        category=cat,
        statement="Furosemide 40 mg IV (BID)",
        quote="Continue furosemide 40 mg IV BID.",
        exact_value=dict(ev),
        source=SourceRef(kind="note", ref_id="n1", label="Progress note"),
        strength=Strength.STRONG,
    )


def ctx(payer: PayerType = PayerType.COMMERCIAL) -> CaseContext:
    facts = [
        fact("F1", 3, dose="40 mg"),
        fact("F2", 3, continuous=True, rate="18 units/kg/hr"),
        fact("F3", 2, Category.VITAL_ACTED, acted_on=True),
    ]
    return CaseContext(
        payer_type=payer,
        physician_dx_terms=PHYS_DX,
        facts_by_id={f.fact_id: f for f in facts},
        grid_days={1, 2, 3, 4, 5},
        unstable_days={2},
    )


def text_codes(
    text: str,
    ids: list[str] | None = None,
    lens: str = "p2p",
    payer: PayerType = PayerType.COMMERCIAL,
    framing: bool = False,
) -> set[str]:
    return {
        v.code
        for v in ENGINE.check_sentence(Sentence(text=text, fact_ids=ids or [], framing=framing), ctx(payer), lens)
    }


# ---- facts


def test_valid_fact_passes() -> None:
    assert codes(raw("Furosemide 40 mg IV (BID)", "Continue furosemide 40 mg IV BID.", dose="40 mg")) == set()


def test_rule8_quote_must_be_verbatim() -> None:
    assert "quote_not_verbatim" in codes(raw("Furosemide 40 mg IV", "Continue Lasix 40 mg IV twice daily."))


def test_rule8_quote_tolerates_whitespace_and_case() -> None:
    assert codes(raw("Furosemide 40 mg IV", "continue   FUROSEMIDE 40 mg IV BID.")) == set()


def test_rule8_numbers_must_come_from_source() -> None:
    assert "number_not_in_source" in codes(raw("Furosemide 80 mg IV", "Continue furosemide 40 mg IV BID."))


def test_rule8_unknown_document() -> None:
    r = raw("x", "y")
    r.source.ref_id = "missing"
    assert "unknown_source" in codes(r)


def test_rule8_model_cannot_create_structured_facts() -> None:
    r = raw("Furosemide 40 mg IV", "MAR: furosemide 40 mg IV")
    r.source.kind = "mar"
    assert "unverifiable_source" in codes(r)


def test_rule3_symptom_never_upgraded_to_diagnosis() -> None:
    assert "diagnosis_not_in_quote" in codes(
        raw("Encephalopathy overnight", "Patient confused overnight.", cat=Category.SYMPTOM)
    )


def test_rule3_diagnosis_only_from_physician() -> None:
    c = codes(raw("Sepsis", "Patient with sepsis per family.", doc=RN, cat=Category.DIAGNOSIS))
    assert {"diagnosis_wrong_author", "diagnosis_not_physician"} <= c


def test_rule3_negated_diagnosis_is_not_documented() -> None:
    assert "sepsis" not in PHYS_DX
    assert "heart failure" in PHYS_DX  # general term inside the documented specific term


def test_rule2_banned_words_in_statement() -> None:
    assert "banned_phrase" in codes(raw("Profound overload, furosemide 40 mg IV", "Continue furosemide 40 mg IV BID."))
    assert "dramatic_adjective" in codes(
        raw("Alarming need for furosemide 40 mg IV", "Continue furosemide 40 mg IV BID.")
    )


def test_rule4_infusion_only_when_continuous() -> None:
    assert "infusion_not_continuous" in codes(raw("Furosemide drip", "Continue furosemide 40 mg IV BID."))
    assert "infusion_not_continuous" not in codes(
        raw("Furosemide drip", "Continue furosemide 40 mg IV BID.", continuous=True)
    )


def test_rule4_maintenance_fluid_is_not_resuscitation() -> None:
    c = codes(
        raw(
            "Resuscitation with normal saline",
            "Normal saline at 125 mL/hr.",
            fluid_kind="maintenance",
            rate="125 mL/hr",
        )
    )
    assert {"bolus_not_bolus", "fluid_rate_missing"} <= c


def test_rule6_day_in_statement_must_match_timeline() -> None:
    assert "day_mismatch" in codes(raw("Day 2: furosemide 40 mg IV", "Continue furosemide 40 mg IV BID."), day=3)
    assert "day_mismatch" not in codes(raw("Day 3: furosemide 40 mg IV", "Continue furosemide 40 mg IV BID."), day=3)


def test_rule1_criteria_never_met() -> None:
    assert "criteria_met" in codes(
        raw("InterQual criteria met, furosemide 40 mg IV", "Continue furosemide 40 mg IV BID.")
    )


def test_rule7_unstable_vitals_only_when_acted_on() -> None:
    assert "unstable_without_action" in codes(
        raw("Unstable vital signs", "Patient confused overnight.", cat=Category.VITAL)
    )


# ---- generated text


def test_rule1_text() -> None:
    assert "criteria_met" in text_codes("Day 3 does not meet MCG.", ["F1"])
    assert "criteria_met" in text_codes("Patient meets InterQual criteria.", ["F1"])


@pytest.mark.parametrize(
    "word", ["profoundly", "hyperpyrexia", "reasonably supported", "indicates", "suggests", "meets criteria"]
)
def test_rule2_text_banned(word: str) -> None:
    assert text_codes(f"Day 3: furosemide 40 mg IV, which {word} need.", ["F1"]) & {
        "banned_phrase",
        "criteria_met",
    }


def test_rule2_broad_spectrum_needs_physician() -> None:
    assert "physician_only_phrase" in text_codes("Day 3: broad-spectrum antibiotics.", ["F1"])


def test_rule3_text_diagnosis() -> None:
    assert "diagnosis_not_physician" in text_codes("Day 3: encephalopathy.", ["F1"])
    assert text_codes("Day 3: acute on chronic systolic heart failure.", ["F1"]) == set()


def test_rule4_text_drip() -> None:
    assert "infusion_not_continuous" in text_codes("Day 3: furosemide drip.", ["F1"])
    assert "infusion_not_continuous" not in text_codes("Day 3: heparin infusion at 18 units/kg/hr.", ["F2"])


def test_rule5_two_midnight_only_medicare() -> None:
    assert "two_midnight_wrong_payer" in text_codes("Two-midnight expectation documented.", framing=True)
    assert text_codes("Two-midnight expectation documented.", framing=True, payer=PayerType.MEDICARE) == set()
    assert text_codes("Two-midnight expectation documented.", framing=True, payer=PayerType.MEDICARE_ADVANTAGE) == set()


def test_rule6_day_must_match_grid_and_facts() -> None:
    assert "day_not_in_grid" in text_codes("Day 9: furosemide 40 mg IV.", ["F1"])
    assert "day_mismatch" in text_codes("Day 2: furosemide 40 mg IV.", ["F1"])
    assert text_codes("Day 3: furosemide 40 mg IV.", ["F1"]) == set()


def test_rule7_unstable_vitals_text() -> None:
    assert "unstable_without_action" in text_codes("Day 3: unstable vital signs.", ["F1"])
    assert "unstable_without_action" not in text_codes("Day 2: unstable vital signs.", ["F3"])


def test_rule8_unsourced_dropped() -> None:
    assert "unsourced" in text_codes("Patient needed furosemide.")
    assert "framing_with_content" in text_codes("Furosemide 40 mg was given.", framing=True)
    assert "unknown_fact" in text_codes("Day 3: furosemide 40 mg IV.", ["F404"])
    assert text_codes("Day 4: no hospital-only care documented.", framing=True) == set()


def test_rule8_numbers_in_text_must_be_cited() -> None:
    assert "number_not_in_source" in text_codes("Day 3: furosemide 80 mg IV.", ["F1"])


def test_rule10_secondary_never_recommends() -> None:
    assert "status_recommendation" in text_codes("We recommend inpatient status.", framing=True, lens="secondary")
    assert "status_recommendation" in text_codes("Patient should remain inpatient.", framing=True, lens="secondary")
    assert "status_recommendation" not in text_codes(
        "Day 3: PT recommends home with services.", ["F1"], lens="secondary"
    )


def test_free_text_check_flags_heidi_style_note(c01) -> None:
    from pathlib import Path

    text = (Path(__file__).parents[2] / "testset" / "heidi_style_sample_c01.txt").read_text()
    rules = {v.rule for v in ENGINE.check_free_text(text, c01.context())}
    assert {1, 2, 3, 4, 5, 6} <= rules
