"""Model extractor against a fake OpenAI-compatible endpoint. Model output is never trusted."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from advisor_prep.config import Settings, load_settings, normalize_thinking, resolved_thinking
from advisor_prep.extract.llm import (
    REASONING_EXHAUSTED_MESSAGE,
    LLMClient,
    LLMExtractor,
    LocalOnlyError,
    ModelOutputError,
    _expanded_max_tokens,
    _parse,
    is_local_endpoint,
    is_ollama_endpoint,
    normalize_base_url,
)
from advisor_prep.models import RequestType
from advisor_prep.pipeline import build_brief
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app
from advisor_prep.worker import effective_settings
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


def _completion(content: str, finish: str = "stop", **hidden: str) -> dict:
    return {"choices": [{"finish_reason": finish, "message": {"content": content, **hidden}}]}


def _recording(responses: list[tuple[int, dict]]) -> tuple[httpx.MockTransport, list[dict]]:
    seen: list[dict] = []
    pending = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        status, body = pending.pop(0)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), seen


def test_ollama_ports_default_to_no_reasoning() -> None:
    assert is_ollama_endpoint("http://127.0.0.1:11434/v1")
    assert is_ollama_endpoint("http://127.0.0.1:11435")
    assert not is_ollama_endpoint("http://127.0.0.1:8000/v1")
    assert not is_ollama_endpoint("http://127.0.0.1:8410/v1")
    for url in ("http://127.0.0.1:11434", "http://127.0.0.1:11435/v1"):
        transport, seen = _recording([(200, _completion("The answer."))])
        client = LLMClient(
            Settings(model_base_url=url, model_name="nemotron-3.5-lightning:latest"),
            transport=transport,
        )
        assert client.s.model_thinking == "auto"
        assert client.chat([{"role": "user", "content": "hi"}], max_tokens=400) == "The answer."
        assert seen[0]["reasoning_effort"] == "none"
        assert seen[0]["max_tokens"] == 400


def test_auto_leaves_non_ollama_requests_unchanged(settings: Settings) -> None:
    transport, seen = _recording([(200, _completion("ok"))])
    client = LLMClient(settings, transport=transport)
    assert client.chat([{"role": "user", "content": "hi"}]) == "ok"
    assert "reasoning_effort" not in seen[0]


def test_thinking_on_omits_reasoning_effort_on_ollama() -> None:
    transport, seen = _recording([(200, _completion("direct answer"))])
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11434/v1", model_name="nemotron", model_thinking="on"),
        transport=transport,
    )
    assert client.chat([{"role": "user", "content": "hi"}]) == "direct answer"
    assert "reasoning_effort" not in seen[0]


def test_explicit_thinking_off_sends_reasoning_effort_to_any_server() -> None:
    transport, seen = _recording([(200, _completion("ok"))])
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:8000/v1", model_name="llama", model_thinking="off"),
        transport=transport,
    )
    assert client.chat([{"role": "user", "content": "hi"}]) == "ok"
    assert seen[0]["reasoning_effort"] == "none"


@pytest.mark.parametrize("status", [400, 422])
def test_non_ollama_rejects_reasoning_effort_and_retries_without_it(status: int) -> None:
    transport, seen = _recording(
        [
            (status, {"error": {"message": "unknown field: reasoning_effort"}}),
            (200, _completion("recovered")),
        ]
    )
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:8410/v1", model_name="llama", model_thinking="off"),
        transport=transport,
    )
    assert client.chat([{"role": "user", "content": "hi"}]) == "recovered"
    assert len(seen) == 2
    assert seen[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in seen[1]


def test_reasoning_retry_keeps_a_schema_the_server_accepts() -> None:
    transport, seen = _recording(
        [
            (422, {"error": {"message": "reasoning_effort is not supported"}}),
            (200, _completion(json.dumps({"facts": []}))),
        ]
    )
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:8000/v1", model_name="llama", model_thinking="off"),
        transport=transport,
    )
    out = client.chat([{"role": "user", "content": "hi"}], schema={"type": "object"})
    assert json.loads(out) == {"facts": []}
    assert seen[0]["response_format"]["type"] == "json_schema"
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[1]["response_format"]["type"] == "json_schema"
    assert "reasoning_effort" not in seen[1]


def test_ollama_does_not_drop_reasoning_effort_when_the_server_returns_400() -> None:
    transport, seen = _recording([(400, {"error": {"message": "bad request"}})])
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11434/v1", model_name="nemotron"),
        transport=transport,
    )
    with pytest.raises(httpx.HTTPStatusError):
        client.chat([{"role": "user", "content": "hi"}])
    assert len(seen) == 1
    assert seen[0]["reasoning_effort"] == "none"


@pytest.mark.parametrize("hidden_key", ["reasoning", "reasoning_content"])
def test_empty_length_retries_larger_and_hides_reasoning(hidden_key: str) -> None:
    secret = "SECRET-REASONING-do-not-show"
    transport, seen = _recording(
        [
            (200, _completion("", finish="length", **{hidden_key: secret})),
            (200, _completion("IV furosemide on day 3.", **{hidden_key: secret})),
        ]
    )
    client = LLMClient(
        Settings(
            model_base_url="http://127.0.0.1:11434/v1",
            model_name="nemotron-3.5-lightning:latest",
            model_thinking="on",
        ),
        transport=transport,
    )
    answer = client.chat([{"role": "user", "content": "What care is documented?"}], max_tokens=400)
    assert answer == "IV furosemide on day 3."
    assert secret not in answer
    assert [body["max_tokens"] for body in seen] == [400, _expanded_max_tokens(400)]
    assert _expanded_max_tokens(400) == 8192
    assert "reasoning_effort" not in seen[0]


def test_length_retry_grows_past_the_floor_and_keeps_reasoning_off() -> None:
    transport, seen = _recording(
        [
            (200, _completion("", finish="length", reasoning="still thinking")),
            (200, _completion("done")),
        ]
    )
    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11435/v1", model_name="nemotron", model_thinking="auto"),
        transport=transport,
    )
    assert client.chat([{"role": "user", "content": "q"}], max_tokens=3000) == "done"
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[1]["reasoning_effort"] == "none"
    assert seen[1]["max_tokens"] == 12000


def test_second_empty_length_raises_a_clear_error_without_the_reasoning() -> None:
    secret = "SECRET-REASONING-do-not-show"
    transport, seen = _recording(
        [
            (200, _completion("  \n", finish="length", reasoning=secret)),
            (200, _completion("", finish="length", reasoning_content=secret)),
        ]
    )
    client = LLMClient(Settings(model_base_url="http://127.0.0.1:8000/v1", model_name="any"), transport=transport)
    with pytest.raises(ModelOutputError) as caught:
        client.chat([{"role": "user", "content": "q"}], max_tokens=900)
    message = str(caught.value)
    assert message == REASONING_EXHAUSTED_MESSAGE
    assert "output token limit" in message
    assert "thinking" in message.lower()
    assert "Settings" in message
    assert secret not in message
    assert len(seen) == 2
    assert seen[1]["max_tokens"] == max(900 * 4, 8192)


def test_visible_content_is_returned_and_reasoning_is_never_the_answer() -> None:
    transport, seen = _recording([(200, _completion("Visible answer.", reasoning="hidden chain of thought"))])
    client = LLMClient(Settings(model_base_url="http://127.0.0.1:8000/v1", model_name="m"), transport=transport)
    assert client.chat([{"role": "user", "content": "q"}]) == "Visible answer."
    assert len(seen) == 1

    transport, seen = _recording([(200, _completion("", finish="stop", reasoning="should stay hidden"))])
    client = LLMClient(Settings(model_base_url="http://127.0.0.1:8000/v1", model_name="m"), transport=transport)
    assert client.chat([{"role": "user", "content": "q"}]) == ""
    assert len(seen) == 1


def test_connection_probe_disables_reasoning_and_retries_a_rejection() -> None:
    seen: list[dict] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "nemotron"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_completion("OK"))

    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11434", model_name="nemotron"),
        transport=httpx.MockTransport(ollama),
    )
    assert client.test_connection()["ok"] is True
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[0]["max_tokens"] == 16

    llama_seen: list[dict] = []

    def llama(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "llama"}]})
        body = json.loads(request.content)
        llama_seen.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field reasoning_effort"}})
        return httpx.Response(200, json=_completion("OK"))

    probed = LLMClient(
        Settings(model_base_url="http://127.0.0.1:8410/v1", model_name="llama", model_thinking="off"),
        transport=httpx.MockTransport(llama),
    ).test_connection()
    assert probed["ok"] is True
    assert llama_seen[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in llama_seen[1]


def test_thinking_values_and_saved_settings_stay_compatible(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert normalize_thinking("ON") == "on"
    assert normalize_thinking("none") == "off"
    assert normalize_thinking(None) == "auto"
    assert resolved_thinking("banana") == "auto"
    with pytest.raises(ValueError):
        normalize_thinking("banana")

    # A saved blob from before this setting existed must not change an explicit value,
    # and a missing key on a fresh install stays auto.
    assert Settings(model_thinking="on").with_model_overrides({"model": "kept"}).model_thinking == "on"
    assert Settings().with_model_overrides({"thinking": "off"}).model_thinking == "off"
    assert Settings().with_model_overrides({"thinking": "banana"}).model_thinking == "auto"

    store.set_setting(
        "model",
        {"base_url": "http://127.0.0.1:11434/v1", "model": "nemotron-3.5-lightning:latest", "extractor": "llm"},
    )
    legacy = effective_settings(settings, store)
    assert legacy.model_thinking == "auto"
    transport, seen = _recording([(200, _completion("from legacy settings"))])
    assert (
        LLMClient(legacy, transport=transport).chat([{"role": "user", "content": "hi"}], max_tokens=400)
        == "from legacy settings"
    )
    assert seen[0]["reasoning_effort"] == "none"

    def quiet(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json=_completion("ok"))
        return httpx.Response(200, json={"data": []})

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(settings, store, sync_build=True, start_background=False, llm_transport=httpx.MockTransport(quiet))
    with TestClient(app) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        assert client.get("/api/settings/model").json()["thinking"] == "auto"
        saved = client.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434",
                "model": "nemotron-3.5-lightning:latest",
                "thinking": "on",
            },
        ).json()
        assert saved["thinking"] == "on"
        assert "api_key" not in saved
        kept = client.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "nemotron-3.5-lightning:latest",
            },
        ).json()
        assert kept["thinking"] == "on"
        rejected = client.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "nemotron-3.5-lightning:latest",
                "thinking": "banana",
            },
        )
        assert rejected.status_code == 422
        turned_off = client.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "nemotron-3.5-lightning:latest",
                "thinking": "off",
            },
        ).json()
        assert turned_off["thinking"] == "off"

    current = effective_settings(settings, store)
    assert current.model_thinking == "off"
    transport, seen = _recording([(200, _completion("still off"))])
    LLMClient(current, transport=transport).chat([{"role": "user", "content": "hi"}])
    assert seen[0]["reasoning_effort"] == "none"

    cfg = tmp_path / "settings.toml"
    cfg.write_text('[model]\nthinking = "auto"\n')
    monkeypatch.setenv("ADVISOR_PREP_MODEL_THINKING", "on")
    assert load_settings(cfg).model_thinking == "on"
    monkeypatch.delenv("ADVISOR_PREP_MODEL_THINKING", raising=False)
    assert load_settings(cfg).model_thinking == "auto"


def test_ask_and_review_surface_the_retry_instead_of_an_empty_answer(settings: Settings, store: Store) -> None:
    secret = "SECRET-REASONING-do-not-show"
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        body = json.loads(request.content)
        calls.append(body)
        prompt = body["messages"][-1]["content"]
        if prompt == "Reply with OK.":
            return httpx.Response(200, json=_completion("OK"))
        if "ASK-EMPTY" in prompt:
            return httpx.Response(200, json=_completion("", finish="length", reasoning=secret))
        review_calls = [item for item in calls if "REVIEW-OK" in item["messages"][-1]["content"]]
        if "REVIEW-OK" in prompt and len(review_calls) == 1:
            return httpx.Response(200, json=_completion("", finish="length", reasoning_content=secret))
        if "REVIEW-OK" in prompt:
            return httpx.Response(200, json=_completion("Documented IV diuretics on day 3."))
        return httpx.Response(200, json=_completion("unused"))

    settings.model_base_url = "http://127.0.0.1:11434"
    settings.model_name = "nemotron-3.5-lightning:latest"
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings, store, sync_build=True, start_background=False, llm_transport=httpx.MockTransport(handler)
    )
    with TestClient(app) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        created = client.post("/api/cases", json={"source": "testset", "testset_id": "c01"})
        assert created.status_code == 200, created.text
        case_id = created.json()["id"]

        asked = client.post(f"/api/cases/{case_id}/ask", json={"text": "ASK-EMPTY what happened?"})
        assert asked.status_code == 503
        detail = asked.json()["detail"]
        assert detail == REASONING_EXHAUSTED_MESSAGE
        assert secret not in detail

        reviewed = client.post(
            f"/api/cases/{case_id}/ai-review",
            json={"question": "REVIEW-OK what care is documented?"},
        )
        assert reviewed.status_code == 200, reviewed.text
        body = reviewed.json()
        assert "Documented IV diuretics on day 3." in body["answer"]
        assert secret not in json.dumps(body)

    review_budgets = [item["max_tokens"] for item in calls if "REVIEW-OK" in item["messages"][-1]["content"]]
    assert review_budgets == [900, _expanded_max_tokens(900)]
    model_calls = [item for item in calls if item["messages"][-1]["content"] != "Reply with OK."]
    assert model_calls
    assert all(item.get("reasoning_effort") == "none" for item in model_calls)


def _scripted(outcomes: list[str]) -> tuple[httpx.MockTransport, list[str]]:
    """One outcome per request; the last one repeats."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        kind = outcomes[min(len(seen), len(outcomes) - 1)]
        seen.append(kind)
        if kind == "connect":
            raise httpx.ConnectError("refused", request=request)
        if kind == "timeout":
            raise httpx.ReadTimeout("no answer", request=request)
        if kind == "dropped":
            raise httpx.RemoteProtocolError("server disconnected", request=request)
        if kind == "500":
            return httpx.Response(500, json={"error": "boom"})
        content = "not json" if kind == "garbage" else json.dumps({"facts": [GOOD]})
        return httpx.Response(200, json=_completion(content))

    return httpx.MockTransport(handler), seen


@pytest.mark.parametrize("failure", ["connect", "timeout", "dropped"])
def test_unresponsive_endpoint_skips_the_remaining_notes(settings: Settings, failure: str) -> None:
    transport, seen = _scripted([failure])
    ext = LLMExtractor(LLMClient(settings, transport=transport))
    bundle = bundle_for("c01")
    assert ext.extract(bundle) == []
    assert len(seen) == 2
    assert len(ext.errors) == len(bundle.documents)
    skipped = ext.errors[2:]
    assert all(e.endswith("skipped: model endpoint did not respond") for e in skipped)
    assert all(f"({d.doc_id})" in e for d, e in zip(bundle.documents[2:], skipped, strict=True))


@pytest.mark.parametrize(
    "outcomes",
    [
        ["garbage"],
        ["500"],
        ["timeout", "ok"],  # one blip
        ["timeout", "500", "timeout", "garbage", "timeout", "ok"],  # never two in a row
    ],
)
def test_per_note_failures_do_not_skip_notes(settings: Settings, outcomes: list[str]) -> None:
    transport, seen = _scripted(outcomes)
    ext = LLMExtractor(LLMClient(settings, transport=transport))
    bundle = bundle_for("c01")
    facts = ext.extract(bundle)
    assert len(seen) == len(bundle.documents)
    assert len(facts) == seen.count("ok")
    assert len(ext.errors) == len(seen) - seen.count("ok")
    assert not any("skipped" in e for e in ext.errors)


def test_connect_timeout_is_short_and_read_timeout_is_configured() -> None:
    timeout = LLMClient(Settings(model_timeout=600.0)).http.timeout
    assert (timeout.connect, timeout.read) == (10.0, 600.0)
    assert LLMClient(Settings(model_timeout=2.0)).http.timeout.connect == 2.0


def test_float_env_override_of_a_whole_number_in_settings_toml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = tmp_path / "settings.toml"
    cfg.write_text("[model]\ntimeout_seconds = 600\n")
    monkeypatch.setenv("ADVISOR_PREP_MODEL_TIMEOUT_SECONDS", "5.5")
    assert load_settings(cfg).model_timeout == 5.5
