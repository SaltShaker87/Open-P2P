"""Model extractor against a fake OpenAI-compatible endpoint. Model output is never trusted."""

from __future__ import annotations

import json

import httpx
import pytest

from advisor_prep.config import Settings
from advisor_prep.extract.llm import LLMClient, LLMExtractor, LocalOnlyError, is_local_endpoint
from advisor_prep.models import RequestType
from advisor_prep.pipeline import build_brief
from tests.conftest import bundle_for

GOOD = {
    "category": "IV medication",
    "statement": "Furosemide 40 mg IV (BID)",
    "quote": "Continue furosemide 40 mg IV BID today, potassium 3.2, repleted with potassium chloride 20 mEq IV.",
    "exact_value": {"medication": "furosemide", "dose": "40 mg", "route": "IV", "continuous": False},
}
BAD = [
    # symptom upgraded to a diagnosis
    {
        "category": "diagnosis (physician-documented)",
        "statement": "Encephalopathy overnight",
        "quote": "Patient confused overnight, reoriented easily.",
        "exact_value": {},
    },
    # paraphrased quote
    {
        "category": "oxygen",
        "statement": "Oxygen 2 L/min",
        "quote": "She needed two liters of oxygen all day.",
        "exact_value": {"on_oxygen": True},
    },
    # intermittent dose called a drip
    {
        "category": "IV medication",
        "statement": "Furosemide drip",
        "quote": "Continue furosemide 40 mg IV BID today, potassium 3.2, repleted with potassium chloride 20 mEq IV.",
        "exact_value": {"medication": "furosemide", "route": "IV", "continuous": False},
    },
    # banned word + wrong number
    {
        "category": "oxygen",
        "statement": "Profound hypoxia needing 6 L",
        "quote": "Unable to wean oxygen to room air, remains on 2 L nasal cannula.",
        "exact_value": {"on_oxygen": True},
    },
]


def fake_endpoint(seen: list[dict]) -> httpx.MockTransport:  # type: ignore[type-arg]
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        note = body["messages"][1]["content"]
        facts = []
        if "Unable to wean oxygen" in note:
            facts = [GOOD, *BAD]
        content = json.dumps({"facts": facts})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def test_model_facts_are_checked_and_bad_ones_rejected(settings: Settings) -> None:
    seen: list[dict] = []  # type: ignore[type-arg]
    client = LLMClient(settings, transport=fake_endpoint(seen))
    ext = LLMExtractor(client)
    brief = build_brief(bundle_for("c01"), ext, RequestType.DENIAL, settings)
    assert len(seen) == 8  # one request per note
    assert seen[0]["response_format"]["type"] == "json_schema"
    assert seen[0]["model"] == "test-model"
    llm_facts = [f for f in brief.facts if f.extractor == "llm:test-model"]
    assert [f.statement for f in llm_facts] == ["Furosemide 40 mg IV (BID)"]
    assert llm_facts[0].hospital_day == 3  # day computed by code from the note time
    codes = {v.code for v in brief.rejections}
    assert {
        "diagnosis_not_in_quote",
        "quote_not_verbatim",
        "infusion_not_continuous",
        "banned_phrase",
        "number_not_in_source",
    } <= codes


def test_falls_back_to_json_object_and_survives_garbage(settings: Settings) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = json.loads(request.content)["response_format"]["type"]
        calls.append(fmt)
        if fmt == "json_schema":
            return httpx.Response(400, json={"error": "unsupported"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})

    ext = LLMExtractor(LLMClient(settings, transport=httpx.MockTransport(handler)))
    bundle = bundle_for("c01")
    assert ext.extract(bundle) == []
    assert calls[:2] == ["json_schema", "json_object"]
    assert len(ext.errors) == len(bundle.documents)


def test_real_data_only_goes_to_local_model() -> None:
    assert is_local_endpoint("http://127.0.0.1:8000/v1")
    assert is_local_endpoint("http://spark.local:8000/v1")
    assert is_local_endpoint("http://10.2.3.4:8000/v1")
    assert not is_local_endpoint("https://api.example.com/v1")
    with pytest.raises(LocalOnlyError):
        LLMClient(Settings(data_mode="real", model_base_url="https://api.example.com/v1"))
    LLMClient(Settings(data_mode="synthetic", model_base_url="https://api.example.com/v1"))  # fake data: allowed
