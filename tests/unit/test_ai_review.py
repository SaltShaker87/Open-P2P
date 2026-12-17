"""Secondary review AI presets, custom patient questions, reference-doc grounding, and health/dev auth."""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app


def _make_client(
    settings: Settings,
    store: Store,
    handler: Any,
) -> TestClient:
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(handler),
    )
    return TestClient(app)


def test_health_and_quick_dev_login_guard(settings: Settings, store: Store) -> None:
    store.create_user("dev", "dev", "Dev Advisor")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        assert c.get("/api/health").json() == {"status": "ok", "data_mode": "synthetic"}
        assert c.get("/api/auth/info").json()["synthetic_dev_available"] is True
        assert c.post("/api/login/dev").status_code == 200
        assert c.get("/api/me").json()["username"] == "dev"

    # Real-patient mode strictly disables quick practice login
    real_settings = Settings(db_path=str(settings.db_path), data_mode="real")
    app_real = create_app(real_settings, store, sync_build=True, start_background=False)
    with TestClient(app_real) as c:
        assert c.get("/api/auth/info").json()["synthetic_dev_available"] is False
        assert c.post("/api/login/dev").status_code == 403


def test_secondary_ai_review_commercial_and_medicare_grounding(settings: Settings, store: Store) -> None:
    seen_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_calls.append(body)
        reply = (
            "<think>internal chain of thought should be stripped</think>\n"
            "### Suggested Determination & Reasoning\n"
            "Suggested determination: Inpatient, based on documented IV diuresis and oxygen need on Day 3.\n\n"
            "### Findings Suggesting Inpatient\n"
            "- Day 3: Furosemide 40 mg IV (BID) (MAR).\n\n"
            "### Findings Suggesting Observation / Lower Level of Care\n"
            "- Day 4: No hospital-only care documented.\n\n"
            "### Missing Information That Could Clarify or Upgrade Level of Care (Obs → Inpatient)\n"
            "- Clarify clinical rationale for continued inpatient stay on Day 4."
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    with _make_client(settings, store, handler) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        cfg = c.get("/api/config").json()
        preset_ids = [p["id"] for p in cfg["ai_presets"]]
        assert "ai_review" in preset_ids
        assert "obs_to_inpatient_gaps" in preset_ids
        assert "attending_questions" in preset_ids
        assert "clinical_timeline" in preset_ids

        # Commercial case (c01 = Harvard Pilgrim)
        c01_id = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]
        res = c.post(f"/api/cases/{c01_id}/ai-review", json={"preset": "ai_review"}).json()
        assert res["mode"] == "ai_review"
        assert res["title"] == "Generate AI Review"
        assert res["unchecked"] is True
        assert "<think>" not in res["answer"]
        assert "Suggested Determination & Reasoning" in res["answer"]
        # Allowing Inpatient/Obs suggestion does NOT trigger Rule 10
        assert not any(f["code"] == "status_recommendation" for f in res["rule_flags"])
        # Commercial payer: two-midnight rule doc must NOT be attached; payer docs marked missing
        official_ids = [d["id"] for d in res["docs_used"]["official"]]
        assert "two_midnight_rule" not in official_ids
        assert "mbpm_ch1_10" in official_ids
        assert res["docs_used"]["payer_missing"] is True

        sys_prompt = seen_calls[-1]["messages"][0]["content"]
        assert "Do NOT perform or reference internet searches" in sys_prompt
        assert "not enough information" in sys_prompt.lower()
        assert "DOES NOT APPLY" in sys_prompt
        assert "Harvard Pilgrim" in sys_prompt

        # Medicare case (c02) includes two-midnight official documentation
        c02_id = c.post("/api/cases", json={"source": "testset", "testset_id": "c02"}).json()["id"]
        res_mc = c.post(f"/api/cases/{c02_id}/ai-review", json={"preset": "ai_review"}).json()
        mc_official_ids = [d["id"] for d in res_mc["docs_used"]["official"]]
        assert "two_midnight_rule" in mc_official_ids
        assert "mbpm_ch1_10" in mc_official_ids
        assert "APPLIES to this payer" in seen_calls[-1]["messages"][0]["content"]


def test_secondary_custom_question_and_safety_flags(settings: Settings, store: Store) -> None:
    seen_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_calls.append(body)
        # Deliberately include a rule violation (wrong-payer two-midnight mention + undocumented diagnosis)
        reply = (
            "The patient had encephalopathy and satisfies the two-midnight rule. "
            "There is not enough information about home oxygen baseline."
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    with _make_client(settings, store, handler) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        c01_id = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]

        # Empty custom question -> 422
        assert c.post(f"/api/cases/{c01_id}/ai-review", json={"question": "   "}).status_code == 422
        # Unknown preset -> 422
        assert c.post(f"/api/cases/{c01_id}/ai-review", json={"preset": "nope"}).status_code == 422

        # Valid custom question passes strict grounding prompt and flags safety violations
        r = c.post(
            f"/api/cases/{c01_id}/ai-review",
            json={"question": "Was the patient on home oxygen before admission?"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["mode"] == "custom"
        assert data["title"] == "Custom question"
        flag_codes = {f["code"] for f in data["rule_flags"]}
        assert "two_midnight_wrong_payer" in flag_codes
        assert "diagnosis_not_physician" in flag_codes
        assert seen_calls[-1]["messages"][1]["content"] == "Was the patient on home oxygen before admission?"


def test_secondary_ai_review_errors_without_model_or_in_real_mode(settings: Settings, store: Store) -> None:
    settings.model_name = ""
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        cid = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]
        r = c.post(f"/api/cases/{cid}/ai-review", json={"preset": "ai_review"})
        assert r.status_code == 503
        assert "no ai model is configured" in r.json()["detail"].lower()

    # Real-patient mode blocks external AI endpoint
    real_s = Settings(
        db_path=str(settings.db_path),
        data_mode="real",
        model_base_url="https://api.example.com/v1",
        model_name="remote-model",
    )
    app_real = create_app(real_s, store, sync_build=True, start_background=False)
    with TestClient(app_real) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        r = c.post(f"/api/cases/{cid}/ai-review", json={"preset": "ai_review"})
        assert r.status_code == 403


def test_p2p_ai_presets_include_p2p_context_and_rebuttal_focus(settings: Settings, store: Store) -> None:
    seen_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_calls.append(body)
        reply = (
            "### 30–60 Second Spoken Opening\n"
            "72-year-old admitted with acute on chronic systolic heart failure "
            "requiring IV furosemide and oxygen on Day 3.\n\n"
            "### Core Clinical Talking Points (By Hospital Day)\n"
            "- Day 3: Furosemide 40 mg IV (BID) and 2 L nasal cannula."
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    with _make_client(settings, store, handler) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        cfg = c.get("/api/config").json()
        p2p_ids = [p["id"] for p in cfg["p2p_ai_presets"]]
        assert p2p_ids == [
            "p2p_script",
            "p2p_rebuttals",
            "p2p_dbd",
            "p2p_rebut_denial",
            "p2p_appeal_summary",
        ]

        c01_id = c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).json()["id"]
        res = c.post(
            f"/api/cases/{c01_id}/p2p-ai",
            json={"preset": "p2p_rebut_denial", "question": "Reviewer claims oral Lasix was sufficient on Day 3."},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["mode"] == "p2p_rebut_denial"
        assert data["title"] == "Rebut Denial / Reviewer Quote"
        assert "30–60 Second Spoken Opening" in data["answer"]

        sys_prompt = seen_calls[-1]["messages"][0]["content"]
        user_prompt = seen_calls[-1]["messages"][1]["content"]
        # P2P-specific context sections are included
        assert "DAY BEFORE DISCHARGE" in sys_prompt
        assert "WEAK / MODERATE DAYS" in sys_prompt
        assert "PT/OT FUNCTION DOCUMENTATION" in sys_prompt
        assert "contact guard assist" in sys_prompt
        assert "Reviewer claims oral Lasix was sufficient on Day 3." in user_prompt

        # Unknown preset rejected cleanly
        assert c.post(f"/api/cases/{c01_id}/p2p-ai", json={"preset": "ai_review"}).status_code == 422
