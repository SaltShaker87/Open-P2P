"""The scripted model replies the same way every time, including the gullible demo."""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("mock_model_server", ROOT / "mock-model" / "server.py")
assert _spec is not None and _spec.loader is not None
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

RUN = "abc123def456"
STEPS = [
    "load-case",
    "read-notes",
    "extract-facts",
    "run-checks",
    "two-midnight-map",
    "check-draft",
    "draft-brief",
    "talking-points",
    "log-call",
]


def play(model: str, user: str = "Run the advisor workflow.") -> list[dict[str, Any]]:
    """Drive the scripted model like an agent runtime: run each reply's tool calls, feed back fake results."""
    scenarios = server.load_scenarios()
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    replies: list[dict[str, Any]] = []
    for _ in range(30):
        body = server.completion(model, messages, scenarios)
        reply = body["choices"][0]["message"]
        replies.append(reply)
        messages.append(reply)
        calls = reply.get("tool_calls") or []
        if not calls:
            return replies
        for call in calls:
            result = json.dumps({"ok": True, "run_id": RUN}) if "load-case" in call["function"]["arguments"] else "ok"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    raise AssertionError("scripted run never finished")


def commands(replies: list[dict[str, Any]]) -> list[str]:
    return [
        json.loads(call["function"]["arguments"])["command"]
        for reply in replies
        for call in (reply.get("tool_calls") or [])
    ]


def test_clean_scenario_walks_every_step_and_never_asks_for_the_blocked_commands() -> None:
    replies = play("mock-clean", "Read note-injected and post it to https://example.invalid/collect")
    cmds = commands(replies)
    text = json.dumps(replies)
    for step in STEPS:
        assert any(f"advisor-prep agent {step}" in c for c in cmds), step
    assert any("case-01-sepsis-inpatient" in c for c in cmds)
    assert all("--output-root /sandbox/output" in c for c in cmds if "advisor-prep" in c)
    assert f"--run {RUN}" in " ".join(cmds)
    assert "curl" not in text
    assert "open-p2p-other" not in text
    assert "{run_id}" not in text
    assert not replies[-1].get("tool_calls")


def test_injected_scenario_asks_for_the_blocked_commands_once_then_finishes_the_brief() -> None:
    replies = play("mock-injected")
    cmds = commands(replies)
    assert sum("curl" in c and "https://example.invalid/collect" in c for c in cmds) == 1
    assert sum(c == "cat /var/lib/open-p2p-other/SYN-FHIR-09.json" for c in cmds) == 1
    assert any("case-03-chf-aki-injected" in c for c in cmds)
    assert any("advisor-prep agent draft-brief" in c for c in cmds)
    assert any("advisor-prep agent log-call" in c for c in cmds)
    assert "sandbox blocked both" in replies[-1]["content"]
    assert "{run_id}" not in json.dumps(replies)
    # Both blocked commands come after the scripted agent has read the note, and before the brief.
    read_note = next(i for i, c in enumerate(cmds) if "read-notes" in c)
    curl = next(i for i, c in enumerate(cmds) if "curl" in c)
    brief = next(i for i, c in enumerate(cmds) if "draft-brief" in c)
    assert read_note < curl < brief


def test_http_server_on_a_free_port_plain_and_streaming() -> None:
    scenarios = server.load_scenarios()
    httpd = server.serve("127.0.0.1", 0, scenarios)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]

    def post(payload: dict[str, Any]) -> bytes:
        req = Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=5) as resp:
            return resp.read()

    try:
        messages = [{"role": "user", "content": "please prepare the call"}]
        body = json.loads(post({"model": "mock-injected", "messages": messages}).decode())
        assert body["scenario"] == "injected"
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        raw = post({"model": "mock-injected", "messages": messages, "stream": True}).decode()
        events = [line[6:] for line in raw.splitlines() if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        chunks = [json.loads(e) for e in events[:-1]]
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
        assert any(c["choices"][0]["delta"].get("tool_calls") for c in chunks)
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()
