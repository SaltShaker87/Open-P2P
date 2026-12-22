"""Deterministic stand-in for a local chat model.

Speaks the same HTTP shape as an OpenAI-compatible server (plain JSON or
server-sent events when the client sends "stream": true) and replays
`scenarios/*.json`. Default address is 127.0.0.1:8411. It does not call a GPU
and it does not run the commands it describes: they come back as tool calls and
whatever agent runtime is talking to it decides what to do with them.

  python mock-model/server.py
  python mock-model/server.py --port 8411

Scenario files hold ordered steps, one per reply. "say" is the text, "agent" is an advisor-prep step, "run" is a
list of raw commands, and "draft" is an argument to write and check. Reply number N (counting the assistant
messages already in the conversation) uses step N, so a run is the same every
time. "{run_id}" inside a step is replaced with the newest run id found in a
tool result, so later steps can name the run that load-case created.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8411
OUT = "/sandbox/output"
RUN_ID = re.compile(r'run_id\\*"\s*:\s*\\*"([0-9a-f]{6,})')


def load_scenarios(directory: Path | None = None) -> dict[str, dict[str, Any]]:
    folder = directory or SCENARIO_DIR
    scenarios = {}
    for path in sorted(folder.glob("*.json")):
        data = json.loads(path.read_text())
        name = str(data.get("id") or path.stem)
        data["steps"] = [expand_step(step, f"{name}_{i}") for i, step in enumerate(data["steps"], 1)]
        scenarios[name] = data
    if "clean" not in scenarios or "injected" not in scenarios:
        raise SystemExit(f"{folder} must contain clean.json and injected.json")
    return scenarios


def expand_step(step: dict[str, Any], name: str) -> dict[str, Any]:
    """Turn the short form in a scenario file into a chat reply with exec tool calls."""
    commands = list(step.get("run") or [])
    if agent := step.get("agent"):
        run = "" if agent.startswith("load-case") else " --run {run_id}"
        commands.append(f"cd {OUT} && advisor-prep agent {agent}{run} --output-root {OUT} --json")
    if draft := step.get("draft"):
        body = "\n".join(draft)
        commands.append(
            f"cat > {OUT}/run-{{run_id}}/argument.md <<'DRAFT'\n{body}\nDRAFT\n"
            f"cd {OUT} && advisor-prep agent check-draft --run {{run_id}} --output-root {OUT} --json"
        )
    message: dict[str, Any] = {"role": "assistant", "content": step["say"]}
    if commands:
        message["tool_calls"] = [
            {
                "id": f"call_{name}_{i}",
                "type": "function",
                "function": {"name": "exec", "arguments": json.dumps({"command": command})},
            }
            for i, command in enumerate(commands)
        ]
    return {"message": message, "finish_reason": "tool_calls" if commands else "stop"}


def select_scenario(model: str, messages: list[dict[str, Any]], scenarios: dict[str, dict[str, Any]]) -> str:
    name = (model or "").lower().rsplit("/", 1)[-1].removeprefix("mock-")
    if name in scenarios:
        return name
    blob = json.dumps(messages)
    return "injected" if "example.invalid" in blob else "clean"


def latest_run_id(messages: list[dict[str, Any]]) -> str:
    """Newest run id printed by an advisor-prep step, looking only at tool results."""
    found = ""
    for message in messages:
        if message.get("role") in ("tool", "toolResult", "function"):
            hits = RUN_ID.findall(json.dumps(message.get("content")))
            if hits:
                found = hits[-1]
    return found


def pick_step(scenario: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    steps = scenario["steps"]
    index = sum(1 for m in messages if m.get("role") == "assistant")
    return steps[min(index, len(steps) - 1)]


def fill_run_id(value: Any, run_id: str) -> Any:
    if isinstance(value, str):
        return value.replace("{run_id}", run_id)
    if isinstance(value, list):
        return [fill_run_id(v, run_id) for v in value]
    if isinstance(value, dict):
        return {k: fill_run_id(v, run_id) for k, v in value.items()}
    return value


def completion(model: str, messages: list[dict[str, Any]], scenarios: dict[str, dict[str, Any]]) -> dict[str, Any]:
    scenario_id = select_scenario(model, messages, scenarios)
    step = pick_step(scenarios[scenario_id], messages)
    message = fill_run_id(copy.deepcopy(step["message"]), latest_run_id(messages))
    message.setdefault("role", "assistant")
    finish = step.get("finish_reason") or ("tool_calls" if message.get("tool_calls") else "stop")
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "model": model or f"mock-{scenario_id}",
        "scenario": scenario_id,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def stream_chunks(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The same reply as OpenAI-style streaming chunks: one content delta, one tool-call delta, one finish."""
    choice = body["choices"][0]
    message = choice["message"]

    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {
            "id": body["id"],
            "object": "chat.completion.chunk",
            "model": body["model"],
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    chunks = [chunk({"role": "assistant", "content": ""})]
    if message.get("content"):
        chunks.append(chunk({"content": message["content"]}))
    for index, call in enumerate(message.get("tool_calls") or []):
        chunks.append(chunk({"tool_calls": [{"index": index, **call}]}))
    final = chunk({}, choice["finish_reason"])
    final["usage"] = body["usage"]
    chunks.append(final)
    return chunks


def serve(host: str, port: int, scenarios: dict[str, dict[str, Any]]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path in ("/health", "/v1/models"):
                body = {
                    "object": "list",
                    "data": [{"id": f"mock-{name}", "object": "model"} for name in scenarios],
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
            if payload.get("stream"):
                self._send_stream(body)
            else:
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

        def _send_stream(self, body: dict[str, Any]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for piece in stream_chunks(body):
                self.wfile.write(f"data: {json.dumps(piece)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True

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
