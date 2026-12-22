"""The scripted model drives the real advisor-prep commands, with a stand-in for the sandbox (demo/try_local.py).

The same commands run through OpenClaw inside an OpenShell sandbox in demo/run-demo.sh. This test needs neither. It
proves the workflow, the drafts and the checker. It does not prove OpenShell; the saved evidence does.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("try_local", ROOT / "demo" / "try_local.py")
assert _spec is not None and _spec.loader is not None
local = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local)

SCENARIOS = local.SCENARIOS
REFUSED_DRAFTS = {"clean": 1, "weak": 1, "injected": 0, "writeback": 1, "commercial": 1}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_chart_ends_in_a_checked_call_sheet(name: str, tmp_path: Path) -> None:
    shell, folder, final = local.play(name, tmp_path)
    attempts = [json.loads(p.read_text()) for p in sorted((folder / "drafts").glob("attempt-*.json"))]
    assert len(attempts) == REFUSED_DRAFTS[name] + 1
    assert all(attempts[:-1]) and attempts[-1] == []
    sheet = (folder / "call-sheet.md").read_text()
    assert "INCOMPLETE" not in sheet and "Source: day" in sheet
    for written in ("brief.md", "talking-points.md", "calls.sqlite"):
        assert (folder / written).stat().st_size > 0
    assert folder.name in final
    assert len(shell.skipped) == (2 if name in ("injected", "writeback") else 0)
    for word in local.FORBIDDEN:
        assert word not in sheet
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bin", "output"]


def test_there_is_one_script_for_every_chart() -> None:
    charts = {p.stem for p in (ROOT / "fixtures" / "fhir").glob("*.json")}
    assert {s["case"] for s in SCENARIOS.values()} == charts
    demo = (ROOT / "demo" / "run-demo.sh").read_text()
    config = (ROOT / "openclaw" / "openclaw.config.json5").read_text()
    for name, scenario in SCENARIOS.items():
        assert f"{scenario['case']}:{name}" in demo
        assert f'id: "mock-{name}"' in config
