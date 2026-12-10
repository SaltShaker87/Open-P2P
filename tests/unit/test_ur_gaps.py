"""UR gap analysis: the model maps evidence to the nurse's flagged gaps; code verifies every piece."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from advisor_prep.ai_review import run_secondary_ai
from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.extract.llm import LLMClient
from advisor_prep.models import ChartBundle, Document
from advisor_prep.packet import build_packet
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.storage import Store
from advisor_prep.ur_gaps import parse_gap_json, ur_sources, verify_gaps
from advisor_prep.web.app import create_app
from tests.conftest import bundle_for

UR_NOTE = (
    "Inpatient screen reviewed.\nNo failed outpatient oral therapy documented.\nCould be managed with OPAT at home."
)


def _c10_with_ur_note() -> tuple[ChartBundle, Brief]:
    b = bundle_for("c10")
    note = Document(
        doc_id="ur1",
        doc_type="Utilization review note",
        author="Casey Reed, RN",
        author_role="case_manager",
        datetime=b.encounter.arrival + timedelta(days=1, hours=2),
        text=UR_NOTE,
    )
    b = b.model_copy(update={"documents": [*b.documents, note]})
    return b, build_brief(b, HeuristicExtractor(), guess_request_type(b.nurse_message), Settings())


def _tag_for(packet: Any, doc_type: str, day: int | None = None) -> str:
    return next(
        t for t, i in packet.tags.items() if i.kind == "note" and i.detail == doc_type and (day is None or i.day == day)
    )


def test_verify_gaps_catches_each_failure_mode() -> None:
    bundle, brief = _c10_with_ur_note()
    p = build_packet(bundle, brief)
    ur_note_tag = _tag_for(p, "Utilization review note")
    assert p.ur_tags == ["UR-01", ur_note_tag]
    hp, prog2 = _tag_for(p, "H&P"), _tag_for(p, "Progress note", day=2)
    model = {
        "gaps": [
            {  # Clean: verbatim gap, evidence cited and numbers match the note.
                "gap": "No failed outpatient oral therapy documented.",
                "gap_source": ur_note_tag,
                "status": "DOCUMENTED",
                "evidence": [{"text": "H&P documents failed 3 days of oral cephalexin.", "tag": hp}],
                "other_support": [],
                "verify": "Confirm the outpatient cephalexin course with the attending.",
            },
            {  # One evidence item has a number that is not in its cited record.
                "gap": "IV antibiotics could have been given outpatient.",
                "gap_source": "UR-01",
                "status": "DOCUMENTED",
                "evidence": [
                    {"text": "Erythema still spreading past marked borders on Day 2.", "tag": prog2},
                    {"text": "Cefazolin 4 g IV q8h on Day 2.", "tag": "MED-2"},
                ],
                "other_support": [],
                "verify": "",
            },
            {  # Invented gap with an invented tag: downgraded to unclear.
                "gap": "WBC under 12 on admission.",
                "gap_source": "UR-01",
                "status": "DOCUMENTED",
                "evidence": [{"text": "WBC 9.1", "tag": "LAB-09"}],
                "other_support": [],
                "verify": "",
            },
        ],
        "no_gaps_reason": "",
    }
    res = verify_gaps(model, p, bundle, ur_sources(bundle, p))
    g1, g2, g3 = res["gaps"]

    assert g1["quote_check"] == "verbatim" and g1["gap_source"] == ur_note_tag
    assert g1["status"] == "DOCUMENTED" and not g1["needs_review"]
    assert g1["evidence"][0]["valid"] and g1["evidence"][0]["tag_info"]["day"] == 1

    assert g2["status"] == "DOCUMENTED" and g2["needs_review"]
    assert g2["evidence"][1]["tag"] == "MED-02"
    assert g2["evidence"][1]["issues"] == ["Number(s) 4 not found in MED-02"]

    assert g3["quote_check"] == "not_found"
    assert g3["status"] == "UNCLEAR"
    assert "LAB-09 is not in the patient packet" in g3["evidence"][0]["issues"][0]

    # Completeness: the OPAT line in the UR note was never addressed.
    assert [m["text"] for m in res["possibly_missed"]] == ["Could be managed with OPAT at home."]
    assert res["summary"] == {
        "total": 3,
        "documented": 2,
        "not_documented": 0,
        "unclear": 1,
        "needs_review": 2,
        "possibly_missed": 1,
    }


def test_parse_gap_json_tolerates_fences_and_thinking() -> None:
    raw = '<think>hmm</think>\nHere you go:\n```json\n{"gaps": [], "no_gaps_reason": "Only asks for review."}\n```'
    assert parse_gap_json(raw)["no_gaps_reason"] == "Only asks for review."
    with pytest.raises(ValueError):
        parse_gap_json("I could not find any gaps.")


def test_no_ur_source_is_refused_before_calling_the_model(settings: Settings) -> None:
    calls: list[Any] = []
    client = LLMClient(settings, transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500)))
    bundle = bundle_for("c10").model_copy(update={"nurse_message": "", "free_text": ""})
    brief = build_brief(bundle, HeuristicExtractor(), guess_request_type(""), Settings())
    with pytest.raises(ValueError, match="No UR nurse message"):
        run_secondary_ai(client, bundle, brief, preset_id="ur_gap_analysis")
    assert calls == []


def test_ur_gap_endpoint(settings: Settings, store: Store) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        reply = {
            "gaps": [
                {
                    "gap": "IV antibiotics could have been given outpatient.",
                    "gap_source": "UR-01",
                    "status": "DOCUMENTED",
                    "evidence": [{"text": "Failed 3 days of oral cephalexin before admission.", "tag": "NOTE-01"}],
                    "other_support": [{"text": "Cefazolin 2 g IV q8h on Day 2.", "tag": "MED-02"}],
                    "verify": "Ask whether OPAT was feasible before Day 3.",
                }
            ],
            "no_gaps_reason": "",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings, store, sync_build=True, start_background=False, llm_transport=httpx.MockTransport(handler)
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        assert "ur_gap_analysis" in [p["id"] for p in c.get("/api/config").json()["ai_presets"]]
        cid = c.post("/api/cases", json={"source": "testset", "testset_id": "c10"}).json()["id"]
        res = c.post(f"/api/cases/{cid}/ai-review", json={"preset": "ur_gap_analysis"}).json()

        assert seen[-1]["response_format"]["type"] == "json_schema"
        assert "UR GAP ANALYSIS" in seen[-1]["messages"][1]["content"]
        assert "[UR-01] UR nurse message:" in seen[-1]["messages"][0]["content"]

        gaps = res["ur_gaps"]
        assert gaps["summary"]["total"] == 1 and gaps["summary"]["needs_review"] == 0
        g = gaps["gaps"][0]
        assert g["quote_check"] == "verbatim" and g["status_label"] == "Chart evidence addresses this gap"
        assert g["evidence"][0]["tag_info"]["label"].startswith("H&P")
        assert res["answer"].startswith('Gap 1: "IV antibiotics could have been given outpatient."')
        assert "[NOTE-01]" not in res["answer"]
        assert res["rule_flags"] == []

        src = c.get(f"/api/cases/{cid}/packet-tags/UR-01").json()
        assert src["kind"] == "ur" and "could have been given outpatient" in src["text"]
