"""Patient packet (deterministic, tagged chart summary for the AI) and the citation check."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from advisor_prep import packet as packet_mod
from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.models import ChartBundle, Document, MedAdmin, Observation
from advisor_prep.packet import build_packet, check_citations, strip_tags
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app
from tests.conftest import bundle_for


def _brief(bundle: ChartBundle) -> Brief:
    return build_brief(bundle, HeuristicExtractor(), guess_request_type(bundle.nurse_message), Settings())


def _long_stay() -> ChartBundle:
    """c01 stretched to 7 days with hourly vitals, serial labs and routine oral meds (old code cut at 80 rows)."""
    b = bundle_for("c01")
    start = b.encounter.arrival
    obs: list[Observation] = list(b.observations)
    meds: list[MedAdmin] = list(b.med_admins)
    for h in range(7 * 24 - 20):
        t = start + timedelta(hours=h + 1)
        obs.append(Observation(obs_id=f"hr{h}", kind="hr", name="HR", value=str(80 + h % 7), datetime=t))
        obs.append(Observation(obs_id=f"sp{h}", kind="spo2", name="SpO2", value=str(95 - h % 3), datetime=t))
        obs.append(Observation(obs_id=f"sb{h}", kind="sbp", name="SBP", value=str(120 + h % 5), datetime=t))
    late = start + timedelta(days=6, hours=2)  # Day 7
    obs.append(Observation(obs_id="hr_spike", kind="hr", name="HR", value="141", datetime=late))
    for d, cr in enumerate(["1.1", "1.4", "1.9", "2.3", "1.8", "1.5"]):
        flag = "H" if float(cr) > 1.3 else None
        when = start + timedelta(days=d, hours=4)
        obs.append(
            Observation(
                obs_id=f"cr{d}", kind="lab", name="Creatinine", value=cr, unit="mg/dL", flag=flag, datetime=when
            ),
        )
    obs.append(Observation(obs_id="na0", kind="lab", name="Sodium", value="138", unit="mmol/L", datetime=start))
    for d in range(6):
        for hh in (8, 20):
            meds.append(
                MedAdmin(
                    admin_id=f"apap{d}{hh}",
                    medication="acetaminophen",
                    dose="650 mg",
                    route="PO",
                    frequency="q12h",
                    datetime=start.replace(hour=hh) + timedelta(days=d + 1),
                )
            )
    enc = b.encounter.model_copy(update={"discharge": start + timedelta(days=6, hours=20)})
    return b.model_copy(update={"observations": obs, "med_admins": meds, "encounter": enc})


def test_packet_keeps_late_days_and_condenses_rows() -> None:
    bundle = _long_stay()
    p = build_packet(bundle, _brief(bundle))
    # The Day 7 heart-rate spike survives (the old context dropped everything after the first 80 rows).
    assert "Day 7:" in p.text
    assert "HR 141 at" in p.text
    # Hundreds of vitals collapse to one worst value per kind per day.
    assert len([t for t in p.tags if t.startswith("VIT")]) < 60  # ~450 rows in
    # Creatinine shows deltas from the first result; never-abnormal labs show only the latest value.
    assert "2.3 mg/dL (H) (up from 1.1 on Day 1)" in p.text
    assert "Never flagged abnormal (latest result): Sodium 138 mmol/L" in p.text
    # Routine oral meds collapse to one line per drug.
    assert "acetaminophen 650 mg PO q12h — 12 doses" in p.text
    assert p.text.count("acetaminophen") == 1


def test_packet_note_priority_under_tight_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = bundle_for("c01")
    filler = "Stable overnight. " * 150
    docs = [d.model_copy(update={"text": d.text + filler}) for d in bundle.documents]
    bundle = bundle.model_copy(update={"documents": docs})
    monkeypatch.setattr(packet_mod, "MAX_NOTES_CHARS", 9_000)
    p = build_packet(bundle, _brief(bundle))
    included = " | ".join(p.notes_included)
    # ED note, H&P and the newest progress note win; the nursing note is left out and listed as omitted.
    assert "ED note" in included and "H&P" in included and "Progress note 01/08" in included
    assert any("Nursing note" in o for o in p.notes_omitted)
    assert "Not included for length" in p.text


def test_ur_notes_get_their_own_section() -> None:
    bundle = bundle_for("c01")
    ur = Document(
        doc_id="ur1",
        doc_type="Utilization Review note",
        author="Casey UR, RN",
        author_role="case_manager",
        datetime=bundle.encounter.arrival + timedelta(days=1),
        text="Screened against payer criteria: did not meet; no failed outpatient therapy documented.",
    )
    bundle = bundle.model_copy(update={"documents": [*bundle.documents, ur]})
    p = build_packet(bundle, _brief(bundle))
    ur_section = p.text.split("=== UR / CASE MANAGEMENT")[1].split("=== DAY GRID")[0]
    assert "no failed outpatient therapy documented" in ur_section
    notes_section = p.text.split("=== CLINICAL NOTES")[1]
    assert "Utilization Review note" not in notes_section


def test_tags_are_deterministic_across_lenses() -> None:
    bundle = bundle_for("c01")
    brief = _brief(bundle)
    sec = build_packet(bundle, brief)
    p2p = build_packet(bundle, brief, include_p2p_details=True)
    assert build_packet(bundle, brief).text == sec.text
    for tag, info in sec.tags.items():
        assert p2p.tags[tag] == info


def test_check_citations_and_strip_tags() -> None:
    bundle = bundle_for("c01")
    p = build_packet(bundle, _brief(bundle))
    assert {"MED-03", "VIT-05", "ENC-01"} <= set(p.tags)
    answer = (
        "### Findings\n"
        "- Day 3: Furosemide 40 mg IV BID [MED-03] on 2 L nasal cannula [VIT-5].\n"
        "- Day 3: Lactate 4.1 [LAB-99].\n"
        "- Day 4: oxygen weaned to room air at 08:00.\n"
        "- Day 5: discharged.\n"
        "- Not enough information about home oxygen at 2 L.\n"
    )
    res = check_citations(answer, p)
    assert set(res["verified"]) == {"MED-03", "VIT-05"}
    assert res["verified"]["MED-03"]["day"] == 3
    assert res["unknown"] == ["LAB-99"]
    assert res["uncited_lines"] == ["- Day 4: oxygen weaned to room air at 08:00."]
    assert strip_tags("Furosemide 40 mg IV [MED-03, NOTE-05] on 2 L [VIT-05].") == "Furosemide 40 mg IV on 2 L."


def test_ai_endpoint_returns_citation_check_and_tag_source(settings: Settings, store: Store) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        reply = "- Day 3: Furosemide 40 mg IV BID [MED-03].\n- Day 3: Lactate 4.1 [LAB-42]."
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings, store, sync_build=True, start_background=False, llm_transport=httpx.MockTransport(handler)
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        cid = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]
        res = c.post(f"/api/cases/{cid}/ai-review", json={"preset": "ai_review"}).json()
        assert "MED-03" in res["citations"]["verified"]
        assert res["citations"]["unknown"] == ["LAB-42"]
        assert res["packet"]["tags"] > 10
        assert not any(f["code"] == "day_not_in_grid" for f in res["rule_flags"])
        sys_prompt = seen[-1]["messages"][0]["content"]
        assert "CITATION RULES" in sys_prompt
        assert "[MED-03] Day 3: furosemide 40 mg IV BID" in sys_prompt

        src = c.get(f"/api/cases/{cid}/packet-tags/MED-03").json()
        assert src["kind"] == "mar"
        assert "furosemide 40 mg IV BID, given 2025-01-07 08:00" in src["text"]
        note = c.get(f"/api/cases/{cid}/packet-tags/NOTE-2").json()
        assert note["tag"] == "NOTE-02"
        assert "furosemide 40 mg IV BID with strict I/O" in note["text"]
        assert c.get(f"/api/cases/{cid}/packet-tags/LAB-42").status_code == 404
        assert c.get(f"/api/cases/{cid}/packet-tags/bogus").status_code == 404
