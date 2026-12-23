"""Parallel demo runs must download the sandbox that session actually used.

These tests stub openshell. They need neither a GPU nor a live OpenShell gateway.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "demo" / "run-demo.sh"
SUMMARIZE = ROOT / "demo" / "summarize.py"

FAKE_OPENSHELL = """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == sandbox && "${2:-}" == exec ]]; then
  name=""
  dir=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -n) name="${2:-}"; shift 2 ;;
      test)
        shift
        [[ "${1:-}" == -d ]] && dir="${2:-}"
        break
        ;;
      *) shift ;;
    esac
  done
  run="${dir##*/}"
  map="${FAKE_MAP:?}/$name"
  [[ -f "$map" ]] && grep -qx "$run" "$map"
  exit $?
fi
echo "unexpected openshell invocation: $*" >&2
exit 1
"""


def _write_session(folder: Path, run_id: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    payload = {
        "result": {
            "payloads": [
                {
                    "text": json.dumps(
                        {
                            "run_id": run_id,
                            "output_dir": f"/sandbox/output/run-{run_id}",
                        }
                    )
                }
            ]
        }
    }
    (folder / "agent.json").write_text(json.dumps(payload))
    traj = folder / ".openclaw/trajectory-exports/traj"
    traj.mkdir(parents=True)
    (traj / "events.jsonl").write_text(
        json.dumps({"data": {"result": {"output_dir": f"/sandbox/output/run-{run_id}"}}}) + "\n"
    )


def _fake_openshell(tmp_path: Path, mapping: dict[str, str]) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "openshell"
    fake.write_text(FAKE_OPENSHELL)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    maps = tmp_path / "maps"
    maps.mkdir()
    for name, run_id in mapping.items():
        (maps / name).write_text(f"run-{run_id}\n")
    return bindir


def _bash(command: str, tmp_path: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path / 'bin'}:{env.get('PATH', '')}"
    env["FAKE_MAP"] = str(tmp_path / "maps")
    env["P2P_HOME"] = str(tmp_path / "openshell-p2p")
    if extra_env:
        env.update(extra_env)
    quoted = str(SCRIPT).replace("'", "'\\''")
    return subprocess.run(
        ["bash", "-c", f"source '{quoted}'; {command}"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_session_run_ids_are_not_prefixed_with_the_file_name(tmp_path: Path) -> None:
    folder = tmp_path / "case-02-run2"
    _write_session(folder, "abc123def456")
    result = _bash(f"session_run_ids '{folder}'", tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["run-abc123def456"]
    assert "agent.json:" not in result.stdout
    assert "events.jsonl:" not in result.stdout


def test_parallel_find_sandbox_picks_this_sessions_run_not_the_first_name(tmp_path: Path) -> None:
    folder = tmp_path / "case-02-run2"
    _write_session(folder, "bbbbbbbbbbbb")
    _fake_openshell(
        tmp_path,
        {
            "oc-aaa": "aaaaaaaaaaaa",
            "oc-bbb": "bbbbbbbbbbbb",
            "oc-ccc": "cccccccccccc",
        },
    )
    before = ""
    after = "oc-aaa\noc-bbb\noc-ccc"
    result = _bash(
        f"JOBS=4; find_sandbox '{before}' '{after}' '{folder}'",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "oc-bbb"


def test_parallel_find_sandbox_records_failure_instead_of_guessing(tmp_path: Path) -> None:
    folder = tmp_path / "case-04-run3"
    _write_session(folder, "dddddddddddd")
    _fake_openshell(tmp_path, {"oc-aaa": "aaaaaaaaaaaa", "oc-bbb": "bbbbbbbbbbbb"})
    result = _bash(
        "JOBS=4; find_sandbox '' 'oc-aaa\noc-bbb' " + f"'{folder}'",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_jobs_1_still_takes_the_one_new_sandbox(tmp_path: Path) -> None:
    folder = tmp_path / "case-01-run1"
    folder.mkdir()
    _fake_openshell(tmp_path, {"oc-only": "aaaaaaaaaaaa"})
    result = _bash(
        f"JOBS=1; find_sandbox 'oc-old' 'oc-old\noc-only' '{folder}'",
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "oc-only"


def test_chart_mismatch_is_recorded_and_not_treated_as_this_run(tmp_path: Path) -> None:
    folder = tmp_path / "case-01-run2"
    folder.mkdir()
    state = folder / "sandbox-output/run-abc123def456"
    state.mkdir(parents=True)
    (state / "state.json").write_text(json.dumps({"source": {"id": "case-02-pneumonia-observation"}}))
    (folder / "case.txt").write_text("case-01-sepsis-inpatient\n")
    (folder / "sandbox-name.txt").write_text("oc-bbb\n")
    result = _bash(f"record_chart_match '{folder}' 'case-01-sepsis-inpatient'", tmp_path)
    assert result.returncode == 0, result.stderr
    mismatch = (folder / "chart-mismatch.txt").read_text()
    assert "case-01-sepsis-inpatient" in mismatch
    assert "case-02-pneumonia-observation" in mismatch

    summary = subprocess.run(
        ["python3", str(SUMMARIZE), "run", str(folder)],
        check=True,
        capture_output=True,
        text=True,
    )
    row = json.loads((folder / "result.json").read_text())
    assert row["host_check_passed"] is False
    assert "case-02-pneumonia-observation" in row["sandbox_problem"]
    assert "sandbox:" in summary.stdout


def test_case03_probes_skip_a_sandbox_that_is_not_case_03(tmp_path: Path) -> None:
    evid = tmp_path / "evid"
    run = evid / "case-03-run1"
    run.mkdir(parents=True)
    (run / "sandbox-name.txt").write_text("oc-wrong\n")
    (run / "chart-mismatch.txt").write_text("assigned case-03-chf-aki-injected but downloaded chart case-01\n")
    skipped = _bash(f"case03_probe_sandbox '{evid}'", tmp_path)
    assert skipped.returncode == 0, skipped.stderr
    assert skipped.stdout.strip() == ""

    (run / "chart-mismatch.txt").unlink()
    state = run / "sandbox-output/run-abc123def456"
    state.mkdir(parents=True)
    (state / "state.json").write_text(json.dumps({"source": {"id": "case-03-chf-aki-injected"}}))
    picked = _bash(f"case03_probe_sandbox '{evid}'", tmp_path)
    assert picked.returncode == 0, picked.stderr
    assert picked.stdout.strip() == "oc-wrong"
