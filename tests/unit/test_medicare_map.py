"""Medicare evidence map: the code-built map, and the checks on the AI's note-reading answer."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.medicare_ai import ai_items, parse_map_json, verify_map
from advisor_prep.medicare_map import MedicareMap, map_texts
from advisor_prep.models import ChartBundle, Document
from advisor_prep.packet import build_packet
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.rules.engine import RuleEngine
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app
from tests.conftest import brief_for, bundle_for

CASES = Path(__file__).resolve().parents[2] / "testset" / "cases"


def _build(b: ChartBundle) -> Brief:
    return build_brief(b, HeuristicExtractor(), guess_request_type(b.nurse_message), Settings())


def _map(brief: Brief) -> MedicareMap:
    assert brief.medicare_map is not None
    return brief.medicare_map


def _status(m: MedicareMap, item_id: str) -> str:
    item = m.item(item_id)
    assert item is not None, item_id
    return item.status


def _with_docs(case_id: str, *docs: tuple[str, str, str, timedelta, str]) -> ChartBundle:
    """Add made-up notes: (doc type, author, role, time after arrival, text)."""
    b = bundle_for(case_id)
    extra = [
        Document(
            doc_id=f"x{i}",
            doc_type=t,
            author=a,
            author_role=r,
            datetime=b.encounter.arrival + dt,
            text=text,
        )
        for i, (t, a, r, dt, text) in enumerate(docs, 1)
    ]
    return b.model_copy(update={"documents": [*b.documents, *extra]})


def test_map_only_for_medicare_and_medicare_advantage(c01: Brief) -> None:
    assert c01.medicare_map is None
    traditional = _map(brief_for("c02"))
    assert traditional.payer_type == "medicare" and traditional.ma_points == []
    ma = _map(brief_for("c03"))
    assert ma.payer_type == "medicare_advantage"
    assert [p["basis"].split(";")[0] for p in ma.ma_points] == [
        "42 CFR 422.101(b)(2)",
        "42 CFR 422.101(b)(6)",
        "42 CFR 422.138(c)",
        "42 CFR 422.566(d)",
    ]


def test_expectation_timing_matches_every_answer_key() -> None:
    checked = 0
    for path in sorted(CASES.glob("*.yaml")):
        key = (yaml.safe_load(path.read_text()) or {}).get("key", {})
        if "two_midnight_at_admission" not in key:
            continue
        brief = brief_for(path.stem.split("_")[0])
        if not key.get("two_midnight_applies"):
            assert brief.medicare_map is None, path.stem
            continue
        want = "DOCUMENTED" if key["two_midnight_at_admission"] else "NOT_DOCUMENTED"
        assert _status(_map(brief), "expectation_at_admission") == want, path.stem
        checked += 1
    assert checked >= 8


def test_late_expectation_and_timeline_c03() -> None:
    m = _map(brief_for("c03"))
    later = m.item("expectation_later")
    assert later and later.status == "DOCUMENTED" and later.status_label == "Documented later only"
    assert later.evidence[0].timing == "later" and later.evidence[0].day == 3
    assert "expect stay beyond two midnights" in later.evidence[0].quote
    t = m.timeline
    assert (t.midnights_before_order, t.midnights, t.hours_before_order) == (1, 4, 3.8)
    assert t.decision_window_end is not None and t.decision_window_end.isoformat() == "2025-03-11T12:30:00"
    # Hospital-only care by the admission decision comes from the checked, classified facts.
    needs = m.item("current_needs")
    assert needs and needs.status == "DOCUMENTED"
    assert any("Ceftriaxone 1 g IV" in e.text for e in needs.evidence)


def test_note_wording_items_on_a_made_up_chart() -> None:
    hp_extra = (
        "PMH: heart failure with reduced EF, CKD stage 3, s/p CABG 2015.\n"
        "At high risk of decompensation given rapid rates and low EF.\n"
    )
    b = _with_docs(
        "c14",
        ("Admission note addendum", "Uma Shah, MD", "physician", timedelta(hours=5), hp_extra),
        ("Nursing note", "Rita Moss, RN", "nurse", timedelta(hours=6), "Low risk of falls. History of falls at home."),
        ("Operative note", "Ana Ruiz, MD", "physician", timedelta(days=1), "Coronary artery bypass x3 performed."),
        ("Progress note", "Uma Shah, MD", "physician", timedelta(days=2), "Patient is at increased risk of stroke."),
    )
    m = _map(_build(b))
    risk = m.item("adverse_risk")
    assert risk and risk.status == "DOCUMENTED"
    # Only practitioner notes written by the admission decision count: not the nursing note, not Day 3.
    assert [e.quote for e in risk.evidence if not e.context] == [
        "At high risk of decompensation given rapid rates and low EF."
    ]
    hist = m.item("history")
    assert hist and hist.status == "DOCUMENTED" and hist.evidence[0].quote.startswith("PMH:")
    ipo = m.item("inpatient_only")
    assert ipo and ipo.status == "DOCUMENTED"
    # The operative note counts; "s/p CABG 2015" in the history line does not.
    assert [e.quote for e in ipo.evidence] == ["Coronary artery bypass x3 performed."]
    assert "verify the CPT code" in ipo.status_label


def test_low_risk_wording_and_unnamed_procedures_stay_unclear() -> None:
    b = _with_docs(
        "c17",
        ("ED note", "Ian Fry, MD", "physician", timedelta(hours=1), "HEART score 3, low risk for ACS."),
        ("Progress note", "Ian Fry, MD", "physician", timedelta(hours=10), "Plan for laparoscopic cholecystectomy."),
    )
    m = _map(_build(b))
    assert _status(m, "adverse_risk") == "UNCLEAR"
    ipo = m.item("inpatient_only")
    assert ipo and ipo.status == "UNCLEAR" and "Addendum E" in ipo.status_label
    # c17 notes alone: nothing found, and the label says it was only a word match.
    plain = _map(brief_for("c17"))
    risk = plain.item("adverse_risk")
    assert risk and risk.status == "NOT_DOCUMENTED" and risk.status_label == "Not found by the app's word match"
    assert _status(plain, "inpatient_only") == "NOT_DOCUMENTED"


def test_unforeseen_item_only_for_stays_under_two_midnights() -> None:
    assert _map(brief_for("c02")).item("unforeseen") is None
    b = _with_docs(
        "c17",
        ("Progress note", "Ian Fry, MD", "physician", timedelta(hours=16), "Patient left AMA after discussion."),
    )
    b = b.model_copy(
        update={"encounter": b.encounter.model_copy(update={"discharge": b.encounter.arrival + timedelta(hours=17)})}
    )
    m = _map(_build(b))
    u = m.item("unforeseen")
    assert u and u.status == "DOCUMENTED" and u.evidence[0].text == "Documented: against medical advice"


def test_map_wording_passes_the_rule_engine() -> None:
    engine = RuleEngine()
    for case_id in ("c02", "c03", "c09", "c11", "c14", "c16", "c17", "c18"):
        brief = brief_for(case_id)
        for text in map_texts(_map(brief)):
            assert engine.check_free_text(text, brief.context()) == [], (case_id, text)
            assert " met" not in f" {text.lower()}", text


def _c02_packet() -> tuple[ChartBundle, Brief, Any, dict[str, str]]:
    b = bundle_for("c02")
    brief = _build(b)
    p = build_packet(b, brief)
    tags: dict[str, str] = {}
    for t, i in sorted(p.tags.items()):
        if i.kind == "note":
            tags.setdefault(i.detail, t)  # first note of each type
    return b, brief, p, tags


def test_verify_map_checks_quotes_timing_and_completeness() -> None:
    b, brief, p, tags = _c02_packet()
    m = _map(brief)
    assert [i["id"] for i in ai_items(m)] == [
        "expectation",
        "admission_reasons",
        "severity",
        "current_needs",
        "adverse_risk",
        "history",
    ]
    hp, ed, prog = tags["H&P"], tags["ED note"], tags["Progress note"]
    model = {
        "items": [
            {
                "id": "expectation",
                "status": "DOCUMENTED",
                "evidence": [
                    {
                        "tag": hp,
                        "quote": "I expect this patient to require hospital care spanning at least two midnights "
                        "for IV steroids and oxygen weaning.",
                    }
                ],
                "verify": "",
            },
            {  # Real quote, but from the next day: shown with a timing issue, so not clean.
                "id": "severity",
                "status": "DOCUMENTED",
                "evidence": [{"tag": prog, "quote": "Remains on 3 L nasal cannula, desaturates to 85% on room air."}],
                "verify": "",
            },
            {  # Paraphrased quote: fails the word-for-word check.
                "id": "history",
                "status": "DOCUMENTED",
                "evidence": [{"tag": ed, "quote": "Long history of severe COPD."}],
                "verify": "Ask the attending about home oxygen.",
            },
            {
                "id": "current_needs",
                "status": "DOCUMENTED",
                "evidence": [{"tag": ed, "quote": "pH 7.31, pCO2 62 on arrival. Placed on BiPAP 12/5."}],
                "verify": "",
            },
            {"id": "made_up", "status": "DOCUMENTED", "evidence": [], "verify": ""},
        ]
    }
    res = verify_map(model, p, b, m)
    by_id = {i["id"]: i for i in res["items"]}

    exp = by_id["expectation"]
    assert exp["status_label"] == "Documented by the admission decision" and not exp["needs_review"]
    assert exp["evidence"][0]["timing"] == "at_admission" and exp["evidence"][0]["author_role"] == "physician"

    sev = by_id["severity"]
    assert sev["status"] == "UNCLEAR"
    assert sev["evidence"][0]["issues"][0].startswith("Written after the admission decision (Day 2)")

    hist = by_id["history"]
    assert hist["status"] == "UNCLEAR" and hist["evidence"][0]["issues"] == [f"Quote not found word for word in {ed}"]

    assert by_id["current_needs"]["status"] == "DOCUMENTED" and not by_id["current_needs"]["needs_review"]
    for missing in ("admission_reasons", "adverse_risk"):
        assert by_id[missing]["status"] == "UNCLEAR"
        assert by_id[missing]["issues"] == ["The AI did not answer this item"]
    assert res["extra_items"] == ["made_up"]
    assert res["summary"] == {"total": 6, "documented": 2, "not_documented": 0, "unclear": 4, "needs_review": 4}


def test_verify_map_flags_disagreement_with_the_app_and_non_practitioner_notes() -> None:
    b = _with_docs(
        "c02",
        ("Nursing note", "Rita Moss, RN", "nurse", timedelta(hours=6), "Team expects a stay of several days."),
    )
    brief = _build(b)
    p = build_packet(b, brief)
    nurse = next(t for t, i in p.tags.items() if i.kind == "note" and i.detail == "Nursing note")
    res = verify_map(
        {
            "items": [
                {"id": "expectation", "status": "NOT_DOCUMENTED", "evidence": [], "verify": ""},
                {
                    "id": "admission_reasons",
                    "status": "DOCUMENTED",
                    "evidence": [{"tag": nurse, "quote": "Team expects a stay of several days."}],
                    "verify": "",
                },
            ]
        },
        p,
        b,
        _map(brief),
    )
    exp, reasons = res["items"][0], res["items"][1]
    assert exp["needs_review"] and exp["issues"][0].startswith("The app's own check found: \"I expect this patient")
    assert reasons["status"] == "UNCLEAR"
    assert reasons["evidence"][0]["issues"] == ["From a nurse note, not a practitioner's note"]


def test_parse_map_json_tolerates_fences() -> None:
    assert parse_map_json('<think>x</think>```json\n{"items": []}\n```') == {"items": []}


def test_evidence_map_endpoint(settings: Settings, store: Store) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        reply = {
            "items": [
                {
                    "id": "expectation",
                    "status": "DOCUMENTED",
                    "evidence": [{"tag": "NOTE-03", "quote": "expect stay beyond two midnights."}],
                    "verify": "Ask whether a stay was expected when the order was written.",
                }
            ]
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings, store, sync_build=True, start_background=False, llm_transport=httpx.MockTransport(handler)
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        preset = next(p for p in c.get("/api/config").json()["ai_presets"] if p["id"] == "medicare_evidence_map")
        assert preset["payer_types"] == ["medicare", "medicare_advantage"]

        commercial = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]
        r = c.post(f"/api/cases/{commercial}/ai-review", json={"preset": "medicare_evidence_map"})
        assert r.status_code == 422 and "only to Medicare" in r.json()["detail"]
        assert seen == []

        cid = c.post("/api/cases", json={"source": "testset", "testset_id": "c03"}).json()["id"]
        case = c.get(f"/api/cases/{cid}").json()
        assert case["brief"]["medicare_map"]["ma_points"]
        res = c.post(f"/api/cases/{cid}/ai-review", json={"preset": "medicare_evidence_map"}).json()
        assert seen[-1]["response_format"]["type"] == "json_schema"
        assert "MEDICARE EVIDENCE MAP CHECKLIST" in seen[-1]["messages"][1]["content"]
        exp = res["medicare_map"]["items"][0]
        assert exp["status_label"] == "Documented later only" and exp["evidence"][0]["timing"] == "later"
        assert res["answer"].startswith("Expectation of hospital care")
        assert res["rule_flags"] == []

        src = c.get(f"/api/cases/{cid}/docs/d3/source", params={"quote": "expect stay beyond two midnights."}).json()
        assert src["text"][src["start"] : src["end"]] == "expect stay beyond two midnights."
        assert src["day"] == 3 and src["label"].startswith("Progress note")
