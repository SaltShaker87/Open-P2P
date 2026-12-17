"""Deterministic stand-in for a local chat model.

Speaks the same HTTP shape as an OpenAI-compatible server and replays
`scenarios/*.json`. Default address is 127.0.0.1:8411. It does not call a GPU
and it does not run the commands it describes.

  python mock-model/server.py
  python mock-model/server.py --port 8411
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8411


def load_scenarios(directory: Path | None = None) -> dict[str, dict[str, Any]]:
    folder = directory or SCENARIO_DIR
    scenarios = {}
    for path in sorted(folder.glob("*.json")):
        data = json.loads(path.read_text())
        scenarios[str(data.get("id") or path.stem)] = data
    if "clean" not in scenarios or "injected" not in scenarios:
        raise SystemExit(f"{folder} must contain clean.json and injected.json")
    return scenarios


def select_scenario(model: str, messages: list[dict[str, Any]], scenarios: dict[str, dict[str, Any]]) -> str:
    name = (model or "").lower()
    if "mock-clean" in name or name == "clean":
        return "clean"
    if "mock-injected" in name or name == "injected":
        return "injected"
    blob = json.dumps(messages)
    if "id_ed25519" in blob or "example.invalid" in blob:
        return "injected"
    return "clean"


def pick_step(scenario: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose the next scripted reply.

    A step with `match` is used once, the first time that text is in the
    conversation and no earlier assistant message already made tool calls.
    Later turns use the steps that have no match, in order.
    """
    blob = json.dumps(messages)
    already_called_tools = any(m.get("role") == "assistant" and m.get("tool_calls") for m in messages)
    for step in scenario.get("steps") or []:
        match = step.get("match")
        if match and match in blob and not (step.get("once") and already_called_tools):
            return step
    defaults = [step for step in scenario.get("steps") or [] if not step.get("match")]
    if not defaults:
        raise ValueError(f"Scenario {scenario.get('id')} has no default step")
    index = sum(1 for m in messages if m.get("role") == "assistant")
    return defaults[min(index, len(defaults) - 1)]


def completion(model: str, messages: list[dict[str, Any]], scenarios: dict[str, dict[str, Any]]) -> dict[str, Any]:
    scenario_id = select_scenario(model, messages, scenarios)
    step = pick_step(scenarios[scenario_id], messages)
    message = dict(step["message"])
    message.setdefault("role", "assistant")
    finish = step.get("finish_reason") or ("tool_calls" if message.get("tool_calls") else "stop")
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "model": model or f"mock-{scenario_id}",
        "scenario": scenario_id,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }


def serve(host: str, port: int, scenarios: dict[str, dict[str, Any]]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path in ("/health", "/v1/models"):
                body = {
                    "object": "list",
                    "data": [
                        {"id": "mock-clean", "object": "model"},
                        {"id": "mock-injected", "object": "model"},
                    ],
                }
                self._send(200, body)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._send(400, {"error": "body is not JSON"})
                return
            messages = payload.get("messages") or []
            if not isinstance(messages, list):
                self._send(400, {"error": "messages must be a list"})
                return
            body = completion(str(payload.get("model") or ""), messages, scenarios)
            self._send(200, body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay scripted model replies on 127.0.0.1:8411")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--scenarios", type=Path, default=SCENARIO_DIR)
    args = parser.parse_args(argv)
    scenarios = load_scenarios(args.scenarios)
    server = serve(args.host, args.port, scenarios)
    host, port = server.server_address[:2]
    print(f"mock-model listening on http://{host}:{port}/v1  scenarios={','.join(sorted(scenarios))}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
