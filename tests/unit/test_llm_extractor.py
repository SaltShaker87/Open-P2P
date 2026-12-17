"""Model extractor against a fake OpenAI-compatible endpoint. Model output is never trusted."""

from __future__ import annotations

import json

import httpx
import pytest

from advisor_prep.config import Settings
from advisor_prep.extract.llm import (
    LLMClient,
    LLMExtractor,
    LocalOnlyError,
    _parse,
    is_local_endpoint,
    normalize_base_url,
)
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


def test_normalize_base_url() -> None:
    assert normalize_base_url("http://127.0.0.1:11435") == "http://127.0.0.1:11435/v1"
    assert normalize_base_url("http://127.0.0.1:11435/") == "http://127.0.0.1:11435/v1"
    assert normalize_base_url("http://127.0.0.1:8000/v1/") == "http://127.0.0.1:8000/v1"
    assert normalize_base_url("http://127.0.0.1:8000/v1/chat/completions") == "http://127.0.0.1:8000/v1"
    assert normalize_base_url("https://host.example/openai/v1") == "https://host.example/openai/v1"
    with pytest.raises(ValueError):
        normalize_base_url("not-a-url")
    with pytest.raises(ValueError):
        normalize_base_url("")


def test_parse_strips_think_tags_and_fences() -> None:
    raw = '<think>reasoning about note</think>\n```json\n{"facts": [{"statement": "ok"}]}\n```'
    assert _parse(raw) == [{"statement": "ok"}]
    assert _parse('[{"statement": "bare array"}]') == [{"statement": "bare array"}]


def test_falls_back_past_json_object_to_plain_chat(settings: Settings) -> None:
    seen_fmts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fmt = (body.get("response_format") or {}).get("type")
        seen_fmts.append(fmt)
        if fmt is not None:
            return httpx.Response(422, json={"error": "response_format unsupported"})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"facts": [GOOD]})}}]})

    client = LLMClient(settings, transport=httpx.MockTransport(handler))
    out = client.chat([{"role": "user", "content": "hi"}], schema={"type": "object"})
    assert seen_fmts == ["json_schema", "json_object", None]
    assert _parse(out)[0]["statement"] == GOOD["statement"]


def test_list_models_and_test_connection(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "nemotron-bolt"}, {"id": "qwen-32b"}]})
        body = json.loads(request.content)
        if body["model"] == "missing-model":
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11435", model_name="nemotron-bolt"),
        transport=httpx.MockTransport(handler),
    )
    assert client.list_models() == ["nemotron-bolt", "qwen-32b"]
    res = client.test_connection()
    assert res["ok"] is True
    assert res["base_url"] == "http://127.0.0.1:11435/v1"
    assert res["model"] == "nemotron-bolt"
    assert "Connected in" in res["message"]

    bad = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11435", model_name="missing-model"),
        transport=httpx.MockTransport(handler),
    ).test_connection()
    assert bad["ok"] is False
    assert "Available: nemotron-bolt, qwen-32b" in bad["message"]
