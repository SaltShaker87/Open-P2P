"""Local engine presets: fast probes, model lists, and the saved-settings shape."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from advisor_prep.config import Settings, load_settings
from advisor_prep.extract.llm import LLMClient, probe_model_presets
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app

LLAMA_ID = "NVIDIA-Nemotron-3.5-Lightning-30B-A3B-UD-Q4_K_M"


def _tags() -> dict:
    return {
        "models": [
            {
                "name": "qwen3-embedding:0.6b",
                "size": 640 * 1024 * 1024,
                "details": {"parameter_size": "0.6B", "quantization_level": "Q8_0"},
            },
            {
                "name": "nemotron-3.5-bolt:latest",
                "size": 24 * 1024**3,
                "details": {"parameter_size": "30B", "quantization_level": "Q4_K_M"},
            },
        ]
    }


def _handler(request: httpx.Request, state: dict) -> httpx.Response:
    port = request.url.port
    path = request.url.path
    timeout = request.extensions.get("timeout")
    connect = getattr(timeout, "connect", None)
    if connect is None and isinstance(timeout, dict):
        connect = timeout.get("connect")
    state["timeouts"].append(connect)
    state["calls"].append((port, path, request.headers.get("authorization")))
    with state["lock"]:
        state["current"] += 1
        state["peak"] = max(state["peak"], state["current"])
    time.sleep(0.15)
    try:
        if port == 8000:
            raise httpx.ConnectError("refused")
        if path == "/api/tags":
            if port != 11434:
                raise httpx.ConnectError("tags down")
            return httpx.Response(200, json=_tags())
        if path.endswith("/models"):
            if port == 11434:
                data = [{"id": "qwen3-embedding:0.6b"}, {"id": "nemotron-3.5-bolt:latest"}]
            elif port == 11435:
                data = [{"id": "nomic-embed-text"}, {"id": "proxy-chat"}]
            elif port == 8410:
                data = [{"id": "text-embedding-ada"}, {"id": LLAMA_ID}]
            else:
                return httpx.Response(404)
            return httpx.Response(200, json={"data": data})
        return httpx.Response(404)
    finally:
        with state["lock"]:
            state["current"] -= 1


def _state() -> dict:
    return {"calls": [], "timeouts": [], "current": 0, "peak": 0, "lock": threading.Lock()}


def test_presets_probe_concurrently_and_sort_models(settings: Settings, store: Store) -> None:
    state = _state()
    settings.model_api_key = "preset-key"
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(lambda request: _handler(request, state)),
    )
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")

    with TestClient(app) as client:
        assert client.get("/api/settings/model/presets").status_code == 401
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        started = time.monotonic()
        body = client.get("/api/settings/model/presets").json()
    elapsed = time.monotonic() - started

    # Four local probes overlap, so this stays well under a serial walk of the ports.
    assert state["peak"] >= 2
    assert elapsed < 1.2
    assert body["presets"][0]["id"] == "heuristic"
    assert body["presets"][0]["status"] == "ready"
    assert body["presets"][0]["local"] is False

    by_id = {item["id"]: item for item in body["presets"]}
    assert list(by_id) == ["heuristic", "ollama", "ollama-proxy", "llama-server", "vllm", "custom"]

    ollama = by_id["ollama"]
    assert ollama["status"] == "online"
    assert ollama["base_url"] == "http://127.0.0.1:11434/v1"
    assert ollama["models"] == ["nemotron-3.5-bolt:latest", "qwen3-embedding:0.6b"]
    assert ollama["details"][0]["parameter_size"] == "30B"
    assert ollama["details"][0]["quantization"] == "Q4_K_M"
    assert ollama["details"][0]["size_label"] == "24.0 GB"
    assert ollama["details"][1]["embedding"] is True
    assert "Bearer preset-key" in {call[2] for call in state["calls"] if call[0] == 11434}

    proxy = by_id["ollama-proxy"]
    assert proxy["status"] == "online"
    assert proxy["models"] == ["proxy-chat", "nomic-embed-text"]
    assert proxy["details"][1]["embedding"] is True
    assert "size_label" not in proxy["details"][0]

    llama = by_id["llama-server"]
    assert llama["status"] == "online"
    assert llama["base_url"] == "http://127.0.0.1:8410/v1"
    assert llama["models"][0] == LLAMA_ID
    assert llama["details"][1]["embedding"] is True
    assert all(path != "/api/tags" for port, path, _auth in state["calls"] if port == 8410)

    assert by_id["vllm"]["status"] == "offline"
    assert by_id["vllm"]["reachable"] is False
    assert by_id["vllm"]["models"] == []
    assert "Could not reach" in by_id["vllm"]["error"]
    assert by_id["custom"]["status"] == "custom"
    assert by_id["custom"]["reachable"] is None

    connects = [item for item in state["timeouts"] if item is not None]
    assert connects
    assert all(item <= 1.0 for item in connects)


def test_models_endpoint_enriches_ollama_and_falls_back(settings: Settings, store: Store) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags" and request.url.port == 11434:
            return httpx.Response(200, json=_tags())
        if request.url.path == "/api/tags":
            raise httpx.ConnectError("no tags")
        if request.url.port == 11434:
            return httpx.Response(
                200,
                json={"data": [{"id": "qwen3-embedding:0.6b"}, {"id": "nemotron-3.5-bolt:latest"}]},
            )
        if request.url.port == 11435:
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": [{"id": "b-embed"}, {"id": "a-chat"}]})

    # Empty /v1/models on the proxy still picks up names when tags answer.
    def proxy_tags(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "embed-fallback:latest",
                            "size": 1000,
                            "details": {"parameter_size": "1B"},
                        },
                        {"name": "chat-fallback:latest", "size": 2000, "details": {"parameter_size": "7B"}},
                    ]
                },
            )
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(handler),
    )

    with TestClient(app) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        listed = client.post("/api/settings/model/models", json={"base_url": "http://127.0.0.1:11434"}).json()
        assert listed["ok"] is True
        assert listed["base_url"] == "http://127.0.0.1:11434/v1"
        assert listed["models"] == ["nemotron-3.5-bolt:latest", "qwen3-embedding:0.6b"]
        assert listed["details"][0]["size_bytes"] == 24 * 1024**3
        assert listed["details"][1]["embedding"] is True

        plain = client.post("/api/settings/model/models", json={"base_url": "http://127.0.0.1:8410/v1"}).json()
        assert plain["models"] == ["a-chat", "b-embed"]
        assert plain["details"][1]["embedding"] is True
        assert "size_label" not in plain["details"][0]

        view = client.get("/api/settings/model").json()
        for key in (
            "extractor",
            "provider",
            "base_url",
            "model",
            "has_api_key",
            "timeout_seconds",
            "temperature",
            "model_label",
            "data_mode",
            "local_only_enforced",
            "providers",
        ):
            assert key in view
        assert "api_key" not in view
        ids = [item["id"] for item in view["providers"]]
        assert "heuristic" in ids and "custom" in ids and "llama-server" in ids

        saved = client.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "llama-server",
                "base_url": "http://127.0.0.1:8410",
                "model": LLAMA_ID,
                "timeout_seconds": 300,
                "temperature": 0,
            },
        ).json()
        assert saved["provider"] == "llama-server"
        assert saved["extractor"] == "llm"
        assert saved["base_url"] == "http://127.0.0.1:8410/v1"
        assert saved["model"] == LLAMA_ID
        assert "api_key" not in saved

        unknown = client.put(
            "/api/settings/model",
            json={"extractor": "llm", "provider": "anthropic", "base_url": "http://127.0.0.1:8410/v1", "model": "x"},
        )
        assert unknown.status_code == 422

    fallback = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(proxy_tags),
    )
    with TestClient(fallback) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        listed = client.post("/api/settings/model/models", json={"base_url": "http://127.0.0.1:11435/v1"}).json()
        assert listed["models"] == ["chat-fallback:latest", "embed-fallback:latest"]
        assert listed["details"][1]["embedding"] is True


def test_real_mode_presets_stay_on_loopback(settings: Settings, store: Store) -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "local-chat"}]})
        raise httpx.ConnectError("no tags")

    settings.data_mode = "real"
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        body = client.get("/api/settings/model/presets").json()
        blocked = client.post("/api/settings/model/models", json={"base_url": "https://api.example.com/v1"})
    assert blocked.status_code == 403
    assert hosts
    assert set(hosts) == {"127.0.0.1"}
    assert all(item["status"] == "online" for item in body["presets"] if item["local"])


def test_catalog_puts_chat_models_first(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            raise httpx.ConnectError("no tags")
        return httpx.Response(
            200,
            json={"data": [{"id": "zeta-embed"}, {"id": "alpha"}, {"id": "mid-embedding"}]},
        )

    client = LLMClient(
        Settings(model_base_url="http://127.0.0.1:11434/v1", model_name="alpha"),
        transport=httpx.MockTransport(handler),
    )
    assert client.list_models() == ["alpha", "mid-embedding", "zeta-embed"]
    probed = probe_model_presets(settings, transport=httpx.MockTransport(handler), timeout=1.0)
    llama = next(item for item in probed if item["id"] == "llama-server")
    assert llama["status"] == "online"
    assert llama["models"] == ["alpha", "mid-embedding", "zeta-embed"]


def test_env_model_overrides_still_apply(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADVISOR_PREP_MODEL_BASE_URL", "http://127.0.0.1:8410/v1")
    monkeypatch.setenv("ADVISOR_PREP_MODEL_MODEL", LLAMA_ID)
    monkeypatch.setenv("ADVISOR_PREP_MODEL_PROVIDER", "llama-server")
    loaded = load_settings(tmp_path / "missing.toml")
    assert loaded.model_base_url == "http://127.0.0.1:8410/v1"
    assert loaded.model_name == LLAMA_ID
    assert loaded.model_provider == "llama-server"


def test_openclaw_keeps_mock_default_and_registers_llama_server() -> None:
    root = Path(__file__).resolve().parents[2]
    config = (root / "openclaw" / "openclaw.config.json5").read_text()
    script = (root / "demo" / "run-demo.sh").read_text()
    assert 'primary: "mock/mock-clean"' in config
    assert 'baseUrl: "http://127.0.0.1:8411/v1"' in config
    assert 'baseUrl: "http://127.0.0.1:8410/v1"' in config
    assert 'api: "openai-completions"' in config
    assert 'toolSchemaProfile: "llamacpp"' in config
    assert f'id: "{LLAMA_ID}"' in config
    assert f'LLAMA_MODEL_ID="{LLAMA_ID}"' in script
    assert "8411" in script and "--real" in script


def test_run_demo_flags() -> None:
    import subprocess

    script = Path(__file__).resolve().parents[2] / "demo" / "run-demo.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)

    def plan(args: str) -> str:
        quoted = str(script).replace("'", "'\\''")
        cmd = f'source \'{quoted}\'; parse_args {args}; printf "%s|%s|%s|%s" "$CMD" "$PROVIDER" "$MODEL" "$START_MOCK"'
        return subprocess.check_output(["bash", "-c", cmd], text=True)

    assert plan("") == "run|mock||1"
    assert plan("run") == "run|mock||1"
    assert plan("--real") == "run|llama-server||0"
    assert plan("--real up") == "up|llama-server||0"
    assert plan("--provider llama-server --model my-alias") == "run|llama-server|my-alias|0"
    assert plan("--model mock-clean") == "run|mock|mock-clean|1"

    help_out = subprocess.run(["bash", str(script), "--help"], check=True, capture_output=True, text=True)
    assert "--real" in help_out.stdout
    assert "8410" in help_out.stdout

    bad = subprocess.run(["bash", str(script), "--nope"], capture_output=True, text=True)
    assert bad.returncode == 2
    conflict = subprocess.run(
        ["bash", str(script), "--real", "--provider", "mock"],
        capture_output=True,
        text=True,
    )
    assert conflict.returncode == 2
