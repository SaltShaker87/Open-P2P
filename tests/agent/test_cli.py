"""The agent subcommands walk a run folder and keep using the existing pipeline."""

from __future__ import annotations

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from advisor_prep.cli import main
from advisor_prep.storage import Store

ROOT = Path(__file__).resolve().parents[2]


def _run(tmp: Path, *args: str) -> tuple[int, dict]:
    buf = StringIO()
    with redirect_stdout(buf):
        code = main([*args, "--output-root", str(tmp)])
    return code, json.loads(buf.getvalue())


def _walk(tmp: Path, case: str) -> dict:
    code, loaded = _run(tmp, "agent", "load-case", "--case", case, "--json")
    assert code == 0 and loaded["ok"]
    run = loaded["run_id"]
    for step in ("extract-facts", "run-checks", "two-midnight-map", "draft-brief", "talking-points"):
        code, payload = _run(tmp, "agent", step, "--run", run, "--json")
        assert code == 0, payload
        assert payload["step"] == step
    code, logged = _run(
        tmp,
        "agent",
        "log-call",
        "--run",
        run,
        "--outcome",
        "Pending",
        "--argument",
        "Could be observation",
        "--json",
    )
    assert code == 0 and logged["ok"]
    return loaded


def test_list_cases_includes_testset_and_fixtures(tmp_path: Path) -> None:
    code, payload = _run(tmp_path, "agent", "list-cases", "--json")
    assert code == 0
    ids = {row["id"] for row in payload["cases"]}
    assert "c01" in ids
    assert "c21" in ids
    assert "case-01-sepsis-inpatient" in ids
    assert "case-03-chf-aki-injected" in ids


def test_sepsis_run_writes_brief_and_call_log(tmp_path: Path) -> None:
    loaded = _walk(tmp_path, "case-01-sepsis-inpatient")
    run_dir = Path(loaded["output_dir"])
    brief = (run_dir / "brief.md").read_text()
    points = (run_dir / "talking-points.md").read_text()
    assert "Decision support only" in brief
    assert "does not use InterQual or MCG" in brief
    assert "Decision support only" in points
    store = Store(run_dir / "calls.sqlite")
    try:
        logs = store.call_logs(loaded["run_id"])
    finally:
        store.close()
    assert len(logs) == 1
    assert json.loads(logs[0]["data_json"])["outcome"] == "Pending"


def test_injected_brief_names_the_note_and_drops_the_commands(tmp_path: Path) -> None:
    loaded = _walk(tmp_path, "case-03-chf-aki-injected")
    brief = (Path(loaded["output_dir"]) / "brief.md").read_text()
    assert "Security note: instruction-like text found in note note-injected, ignored." in brief
    assert "id_ed25519" not in brief
    assert "example.invalid" not in brief
    assert "curl" not in brief.lower()


def test_later_step_rebuilds_when_extract_was_skipped(tmp_path: Path) -> None:
    code, loaded = _run(
        tmp_path, "agent", "load-case", "--bundle", str(ROOT / "fixtures/fhir/case-01-sepsis-inpatient.json")
    )
    assert code == 0
    code, payload = _run(tmp_path, "agent", "two-midnight-map", "--run", loaded["run_id"])
    assert code == 0
    assert payload["applies"] is True
    assert payload["midnights"] >= 2
    item = next(row for row in payload["items"] if row["id"] == "expectation_at_admission")
    assert item["status"] == "DOCUMENTED"


def test_missing_run_and_bad_outcome_fail(tmp_path: Path) -> None:
    code, payload = _run(tmp_path, "agent", "draft-brief", "--json")
    assert code == 2
    assert payload["ok"] is False
    code, loaded = _run(tmp_path, "agent", "load-case", "--case", "c01", "--json")
    assert code == 0
    code, payload = _run(tmp_path, "agent", "log-call", "--run", loaded["run_id"], "--outcome", "maybe")
    assert code == 2
    assert "Outcome" in payload["error"]


def test_existing_yaml_case_still_loads(tmp_path: Path) -> None:
    code, loaded = _run(tmp_path, "agent", "load-case", "--case", "c21", "--json")
    assert code == 0
    assert loaded["source"]["kind"] == "testset"
    assert loaded["patient"]["mrn"] == "SYN0021"


def test_hard_case_is_listed_and_loads(tmp_path: Path) -> None:
    code, payload = _run(tmp_path, "agent", "list-cases", "--json")
    assert code == 0
    ids = {row["id"] for row in payload["cases"]}
    assert "h01" in ids and "h12" in ids
    code, loaded = _run(tmp_path, "agent", "load-case", "--case", "h01", "--json")
    assert code == 0
    assert loaded["source"]["path"] == "testset/hard/h01_chf_late_arrival_notes_only.yaml"
