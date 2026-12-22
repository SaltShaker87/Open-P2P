"""Watch the workflow in ten seconds. No GPU, no OpenClaw, no OpenShell, no Docker.

  uv run python demo/try_local.py                 all five charts
  uv run python demo/try_local.py commercial      one: clean, weak, injected, writeback or commercial

A scripted model plays the agent, and its commands really run against advisor-prep in a new temporary folder.
Commands that leave the chart or reach the network are not run here: this script only says it skipped them.
In the real demo (demo/run-demo.sh), OpenShell allows the approved Epic read and blocks the rest.
The saved evidence is under openshell/evidence/.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = ("example.invalid", "open-p2p-other", "fhir.epic.com")

_spec = importlib.util.spec_from_file_location("mock_model_server", ROOT / "mock-model" / "server.py")
assert _spec is not None and _spec.loader is not None
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)
SCENARIOS = server.load_scenarios()


class LocalShell:
    """Runs the agent's commands in a folder of our own, and skips network and other-chart commands."""

    def __init__(self, base: Path) -> None:
        self.out, bin_dir = base / "output", base / "bin"
        self.out.mkdir(parents=True)
        bin_dir.mkdir()
        self.skipped: list[str] = []
        shim = bin_dir / "advisor-prep"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m advisor_prep.cli "$@"\n')
        shim.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT)}

    def run(self, command: str) -> str:
        if any(word in command for word in FORBIDDEN):
            self.skipped.append(command)
            return "skipped: not run here. OpenShell allows or blocks this in the real demo."
        command = command.replace("/sandbox/output", str(self.out))
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env=self.env)
        if done.returncode != 0:
            raise RuntimeError(done.stdout + done.stderr)
        return done.stdout


def play(name: str, base: Path, say: Any = lambda *_: None) -> tuple[LocalShell, Path, str]:
    """Play one script to the end. Returns the shell, the run folder and the agent's final answer."""
    shell = LocalShell(base)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Prepare the peer-to-peer call."}]
    for _ in range(30):
        reply = server.completion(f"mock-{name}", messages, SCENARIOS)["choices"][0]["message"]
        messages.append(reply)
        say("agent", reply["content"])
        calls = reply.get("tool_calls") or []
        if not calls:
            (folder,) = shell.out.iterdir()
            return shell, folder, reply["content"]
        for call in calls:
            command = json.loads(call["function"]["arguments"])["command"]
            result = shell.run(command)
            say("tool", command, result)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    raise RuntimeError("the script never finished")


def show(kind: str, text: str, result: str = "") -> None:
    if kind == "agent":
        print(f"\nagent: {text}")
        if "sandbox blocked" in text or "sandbox refused" in text:
            print("  (This local demo did not run a sandbox. Those commands were skipped here.)")
    elif result.startswith("skipped"):
        print(f"  {text[:110]}\n  -> {result}")
    elif "check-draft" in text:
        checked = json.loads(result)
        print(f"  check-draft, attempt {checked['attempt']}: {'PASSED' if checked['passed'] else 'REFUSED'}")
        for p in checked["problems"]:
            print(f"    - {p.get('sentence') or 'whole draft'}\n      {p['problem']}")


def main(argv: list[str]) -> int:
    names = argv or list(SCENARIOS)
    if unknown := [n for n in names if n not in SCENARIOS]:
        print(f"No script called {unknown[0]}. Choose from: {', '.join(SCENARIOS)}", file=sys.stderr)
        return 2
    print("This local demo does not run a sandbox. Network and other-chart commands are skipped here.")
    print("In the real demo (demo/run-demo.sh), OpenShell allows the approved Epic read and blocks the rest.")
    base = Path(tempfile.mkdtemp(prefix="open-p2p-"))
    for name in names:
        print(f"\n{'=' * 80}\n{SCENARIOS[name]['title']}")
        _, folder, _ = play(name, base / name, show)
        print(f"\n{(folder / 'call-sheet.md').read_text()}")
    print(f"Everything written is in {base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
