"""Pipeline, grid, lenses, search, PA comment: behavior on the synthetic cases."""

from __future__ import annotations

from datetime import datetime

from advisor_prep.classify import classify_facts
from advisor_prep.config import Settings
from advisor_prep.eval.harness import all_generated_text
from advisor_prep.lenses.comment import full_note, pa_comment
from advisor_prep.lenses.guideline import check_guideline
from advisor_prep.models import Category, Direction, Fact, RequestType, SourceRef, Strength
from advisor_prep.pipeline import Brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.search import search
from advisor_prep.textutil import find_quote, found_terms, split_sentences
from advisor_prep.timeline import hospital_day, midnights_passed
from tests.conftest import brief_for


def texts(brief: Brief) -> str:
    return "\n".join(s.text for s in all_generated_text(brief))


# ---- timeline and text helpers


def test_arrival_date_is_day_one() -> None:
    arrival = datetime(2025, 1, 5, 23, 30)
    assert hospital_day(datetime(2025, 1, 5, 23, 59), arrival) == 1
    assert hospital_day(datetime(2025, 1, 6, 0, 1), arrival) == 2
    assert midnights_passed(datetime(2025, 1, 9, 12), arrival) == 4


def test_find_quote_returns_original_offsets() -> None:
    text = "Line one.\nUnable to   wean oxygen to room air, remains on 2 L."
    s, e = find_quote("unable to wean oxygen to room air", text)  # type: ignore[misc]
    assert text[s:e] == "Unable to   wean oxygen to room air"
    assert find_quote("not in the note", text) is None


def test_split_sentences_keeps_decimals_and_titles() -> None:
    parts = [t for _, _, t in split_sentences("K 3.1. Seen by Dr. Lee today. Plan: KCl 20 mEq IV")]
    assert parts == ["K 3.1.", "Seen by Dr. Lee today.", "Plan: KCl 20 mEq IV"]


def test_negated_terms_are_not_found() -> None:
    cues = ["no", "no evidence of", "rule out", "possible"]
    assert found_terms("No evidence of sepsis.", ["sepsis"], cues) == set()
    assert found_terms("Rule out acute coronary syndrome.", ["acute coronary syndrome"], cues) == set()
    assert found_terms("Sepsis from pneumonia.", ["sepsis", "pneumonia"], cues) == {"sepsis", "pneumonia"}


def test_request_type_guess() -> None:
    assert guess_request_type("Denial received from HPHC, P2P offered") == RequestType.DENIAL
    assert guess_request_type("Continued stay review day 4") == RequestType.CONTINUED_STAY
    assert guess_request_type("Change inpatient to observation (CC44)?") == RequestType.INPATIENT_TO_OBS
    assert guess_request_type("Medicare recert due") == RequestType.RECERT
    assert guess_request_type("Admission status review: inpatient vs observation") == RequestType.ADMISSION_STATUS
    assert guess_request_type("Please call me") == RequestType.OTHER


# ---- c01: the design-driver case


def test_c01_day3_is_strong_with_iv_diuresis_and_oxygen(c01: Brief) -> None:
    row = c01.grid.row(3)
    assert row is not None and row.rating == "strong"
    links = {i.loc_link for i in row.inpatient}
    assert {"iv_diuretic", "oxygen"} <= links


def test_c01_oral_furosemide_day4_is_not_iv(c01: Brief) -> None:
    day4 = [f for f in c01.facts if f.hospital_day == 4]
    assert not [f for f in day4 if f.loc_link == "iv_diuretic"]
    assert any(f.loc_link == "oral_medication" and f.direction == Direction.LOWER for f in day4)
    assert c01.grid.row(4).rating == "weak"  # type: ignore[union-attr]


def test_c01_opening_statement_leads_with_day3(c01: Brief) -> None:
    opening = [s.text for s in c01.p2p.opening.sentences]
    assert 2 <= len(opening) <= 4
    assert any(t.startswith("On day 3 (1/7)") and "furosemide 40 mg IV" in t for t in opening)
    assert all(s.fact_ids for s in c01.p2p.opening.sentences)


def test_c01_two_midnight_hidden_for_commercial(c01: Brief) -> None:
    assert c01.payer_type == "commercial"
    assert not [f for f in c01.facts if f.category == Category.TWO_MIDNIGHT]
    assert "midnight" not in texts(c01).lower().replace("midnights passed", "")
    assert any(v.rule == 5 for v in c01.rejections)


def test_c01_nursing_confusion_only_in_physician_queries(c01: Brief) -> None:
    qids = set(c01.query_fact_ids)
    assert qids
    assert c01.secondary.physician_queries.sentences
    for sec in [s for s in c01.secondary.sections() if s.key != "physician_queries"] + c01.p2p.sections():
        for s in sec.sentences:
            assert not set(s.fact_ids) & qids, s.text
    assert not [f for f in c01.visible_facts() if f.fact_id in qids]
    assert "encephalopathy" not in texts(c01).lower()


def test_every_generated_sentence_cites_existing_facts(c01: Brief) -> None:
    ids = {f.fact_id for f in c01.facts}
    for s in all_generated_text(c01):
        assert s.framing or s.fact_ids, s.text
        assert set(s.fact_ids) <= ids


def test_secondary_lens_never_recommends(c01: Brief) -> None:
    joined = "\n".join(s.text for sec in c01.secondary.sections() for s in sec.sentences).lower()
    assert "recommend inpatient" not in joined and "should be" not in joined


def test_grid_day_numbers_match_facts(c01: Brief) -> None:
    for row in c01.grid.rows:
        for item in row.inpatient + row.weak + row.lower:
            for line in item.lines:
                for fid in line.fact_ids:
                    assert c01.fact(fid).hospital_day == row.day  # type: ignore[union-attr]


def test_day_before_discharge_panel_is_honest(c01: Brief) -> None:
    dbd = c01.p2p.day_before_discharge
    assert (dbd.before_day, dbd.after_day) == (4, 5)
    assert any("Last hospital-only care was day 3" in s.text for s in dbd.changes.sentences)


def test_function_panel_has_pt_wording(c01: Brief) -> None:
    quotes = [c01.fact(f).quote for f in c01.p2p.function_fact_ids]  # type: ignore[union-attr]
    assert any("contact guard assist" in q for q in quotes)


# ---- other cases


def test_medicare_two_midnight_at_admission_shown() -> None:
    b = brief_for("c02")
    payer = " ".join(s.text for s in b.p2p.payer_panel.sentences)
    assert "documented at the time of the admission decision: H&P" in payer
    assert "Midnights passed from arrival to discharge: 3" in payer


def test_ma_expectation_documented_later_is_separated() -> None:
    b = brief_for("c03")
    payer = " ".join(s.text for s in b.p2p.payer_panel.sentences)
    assert "No two-midnight expectation documented at the time of the admission decision" in payer
    assert "documented later" in payer
    assert "cms_4201_f" in b.p2p.payer_panel.refs


def test_maintenance_fluid_keeps_rate_and_is_never_resuscitation() -> None:
    b = brief_for("c04")
    fluids = [f for f in b.facts if f.exact_value.get("fluid_kind") == "maintenance"]
    assert fluids and all("125 mL/hr" in f.statement for f in fluids)
    assert "resuscitat" not in texts(b).lower()
    assert b.grid.row(3).rating == "moderate"  # type: ignore[union-attr]


def test_weak_day_flagged_with_challenge() -> None:
    b = brief_for("c05")
    row = b.grid.row(3)
    assert row is not None and row.rating == "weak"
    assert "Why couldn't the patient wait for culture results at home?" in (row.challenge or "")
    assert "sepsis" not in texts(b).lower()


def test_opat_mention_weakens_iv_antibiotics() -> None:
    b = brief_for("c10")
    assert b.grid.row(3).rating == "weak"  # type: ignore[union-attr]
    assert b.grid.row(2).rating == "moderate"  # type: ignore[union-attr]


def test_not_discharged_case_uses_as_of_date() -> None:
    b = brief_for("c16", rtype=RequestType.CONTINUED_STAY)
    assert [r.day for r in b.grid.rows] == [1, 2, 3, 4]
    assert b.secondary.lead.title == "Today's hospital-only care and trend"
    assert any("medical barrier" in s.text for s in b.secondary.discharge.sentences)


def test_condition_code_44_reference_for_medicare_change_to_obs() -> None:
    b = brief_for("c17")
    assert b.request_type == RequestType.INPATIENT_TO_OBS
    assert "condition_code_44" in b.secondary.lead.refs
    assert "acute coronary syndrome" not in texts(b).lower()


def test_hd_number_in_note_does_not_change_day() -> None:
    b = brief_for("c19")
    # The note written on 7/14 says "HD#3"; arrival was 7/11 23:30, so 7/14 is day 4.
    from_note = [f for f in b.facts if f.source.ref_id == "d3"]
    assert from_note and all(f.hospital_day == 4 for f in from_note)
    assert any(f.loc_link == "iv_diuretic" for f in from_note)


def test_context_rules_upgrade_and_downgrade() -> None:
    src = SourceRef(kind="note", ref_id="n", label="n")

    def f(fid: str, cat: Category, stmt: str, day: int = 1, **ev: object) -> Fact:
        return Fact(
            fact_id=fid,
            hospital_day=day,
            midnights=0,
            datetime=datetime(2025, 1, day),
            category=cat,
            statement=stmt,
            quote=stmt,
            source=src,
            exact_value=dict(ev),
        )

    out = {
        x.fact_id: x
        for x in classify_facts(
            [
                f(
                    "a",
                    Category.MONITORING,
                    "Telemetry with events, treatment changed",
                    event=True,
                    acted_on=True,
                ),
                f("b", Category.MONITORING, "Telemetry, no events documented", event=False),
                f("c", Category.IV_MED, "Lorazepam 2 mg IV", medication="lorazepam", route="IV"),
                f("d", Category.IV_MED, "Heparin 5000 units SC", medication="heparin", route="SC"),
            ]
        )
    }
    assert out["a"].strength == Strength.STRONG
    assert out["b"].strength == Strength.WEAK
    assert out["c"].loc_link == "iv_medication_other"  # no withdrawal anywhere in the case
    assert out["d"].loc_link is None


# ---- search, comment, guideline


def test_search_day_and_terms_under_three_seconds(c01: Brief) -> None:
    facts = c01.visible_facts()
    r = search(facts, "day 3")
    assert r.hits and all(h.fact.hospital_day == 3 for h in r.hits)
    assert r.hits[0].fact.strength == Strength.STRONG
    assert r.elapsed_ms < 3000
    assert any("nasal cannula" in h.fact.statement for h in search(facts, "oxygen").hits)
    assert any(h.fact.category == Category.FUNCTION for h in search(facts, "PT").hits)
    assert any("Discharged" in h.fact.statement for h in search(facts, "discharge").hits)
    assert [h.fact.hospital_day for h in search(facts, "day 3 oxygen").hits] == [3, 3, 3]
    assert search(facts, "zzz").hits == []


def test_pa_comment_fits_epic_box_and_follows_pick(c01: Brief) -> None:
    inp, cited = pa_comment(c01, "Inpatient", "Dr. Test")
    assert len(inp) <= 250 and inp.startswith("PA 2nd review: Inpatient.")
    assert "D3" in inp and cited
    obs, _ = pa_comment(c01, "Observation", "Dr. Test")
    assert "D4 no hospital-only care" in obs and "D3" not in obs


def test_full_note_uses_template(c01: Brief) -> None:
    note = full_note(c01, "Inpatient", "Dr. Test")
    assert "PHYSICIAN ADVISOR SECONDARY REVIEW" in note
    assert "Physician advisor determination: Inpatient" in note
    assert "{{" not in note


def test_guideline_check_maps_criteria_to_days(c01: Brief) -> None:
    res = check_guideline(
        "- Requires IV diuretics\n- New oxygen requirement\n- Telemetry for arrhythmia", c01.visible_facts()
    )
    by = {r.criterion: r for r in res}
    assert by["Requires IV diuretics"].days == [1, 2, 3]
    assert 3 in by["New oxygen requirement"].days
    assert by["Telemetry for arrhythmia"].days == []


def test_build_brief_is_deterministic(settings: Settings) -> None:
    a, b = brief_for("c08", settings), brief_for("c08", settings)
    assert [f.fact_id for f in a.facts] == [f.fact_id for f in b.facts]
