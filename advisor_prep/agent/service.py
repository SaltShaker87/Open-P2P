"""Run-folder state and the agent steps.

A run folder holds the chart, the checked brief, the written pages, and a small
SQLite call log. Later steps rebuild the brief from the chart if an earlier
step did not finish.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import yaml

from advisor_prep.config import ROOT, load_settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.gather.fhir import FhirError
from advisor_prep.gather.fhir_bundle import load_fhir_bundle
from advisor_prep.gather.synthetic import TESTSET_DIR, TestsetGatherer
from advisor_prep.injection_guard import scan_documents
from advisor_prep.models import ChartBundle
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.postcall import ARGUMENT_PICKS, OUTCOMES, PostCallForm, deid_record, excel_row
from advisor_prep.request_type import guess_request_type
from advisor_prep.storage import Store

from .render import render_brief, render_talking_points

FIXTURE_DIR = ROOT / "fixtures" / "fhir"


def output_root(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    env = os.environ.get("ADVISOR_PREP_AGENT_OUTPUT")
    if env:
        return Path(env)
    return Path("output")


def list_cases() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if TESTSET_DIR.is_dir():
        for path in sorted(TESTSET_DIR.glob("*.yaml")):
            data = yaml.safe_load(path.read_text()) or {}
            rows.append(
                {
                    "id": str(data.get("id") or path.stem),
                    "kind": "testset",
                    "title": str(data.get("title") or ""),
                    "path": str(path.relative_to(ROOT)),
                }
            )
    if FIXTURE_DIR.is_dir():
        for path in sorted(FIXTURE_DIR.glob("*.json")):
            rows.append(
                {
                    "id": path.stem,
                    "kind": "fhir-bundle",
                    "title": path.stem.replace("-", " "),
                    "path": str(path.relative_to(ROOT)),
                }
            )
    return rows


class AgentError(Exception):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


class Run:
    def __init__(self, root: Path, run_id: str):
        self.run_id = run_id
        self.dir = root / f"run-{run_id}"

    @classmethod
    def create(cls, root: Path, run_id: str | None = None) -> Run:
        run = cls(root, run_id or uuid.uuid4().hex[:12])
        run.dir.mkdir(parents=True, exist_ok=True)
        return run

    @classmethod
    def open(cls, root: Path, run_id: str) -> Run:
        run = cls(root, run_id)
        if not (run.dir / "state.json").is_file():
            raise AgentError(f"No run '{run_id}' under {root}")
        return run

    def read_state(self) -> dict[str, Any]:
        return json.loads((self.dir / "state.json").read_text())

    def write_state(self, state: dict[str, Any]) -> None:
        (self.dir / "state.json").write_text(json.dumps(state, indent=2) + "\n")

    def mark(self, step: str) -> dict[str, Any]:
        state = self.read_state()
        done = list(state.get("completed") or [])
        if step not in done:
            done.append(step)
        state["completed"] = done
        state["error"] = None
        self.write_state(state)
        return state


def load_case(
    root: Path,
    *,
    case_id: str | None = None,
    bundle_path: Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    if bool(case_id) == bool(bundle_path):
        raise AgentError("Pass either --case or --bundle")
    if bundle_path is not None:
        bundle = _bundle_from_path(bundle_path)
        source = {"kind": "fhir-bundle", "id": bundle_path.stem, "path": str(bundle_path)}
    else:
        assert case_id is not None
        bundle, source = _bundle_from_case(case_id)
    run = Run.create(root, run_id)
    (run.dir / "bundle.json").write_text(bundle.model_dump_json(indent=2) + "\n")
    security = _scan(bundle)
    (run.dir / "security.json").write_text(json.dumps(security, indent=2) + "\n")
    state = {
        "run_id": run.run_id,
        "output_dir": str(run.dir),
        "source": source,
        "patient": {"name": bundle.patient.name, "mrn": bundle.patient.mrn},
        "completed": ["load-case"],
        "error": None,
    }
    run.write_state(state)
    return {
        "ok": True,
        "step": "load-case",
        "run_id": run.run_id,
        "output_dir": str(run.dir),
        "source": source,
        "patient": state["patient"],
        "security_notes": security,
    }


def extract_facts(root: Path, run_id: str) -> dict[str, Any]:
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    security = ensure_security(run)
    run.mark("extract-facts")
    return {
        "ok": True,
        "step": "extract-facts",
        "run_id": run.run_id,
        "extractor": brief.extractor,
        "fact_count": len(brief.facts),
        "facts": [_fact_row(f) for f in brief.visible_facts()],
        "security_notes": security,
    }


def run_checks(root: Path, run_id: str) -> dict[str, Any]:
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    run.mark("run-checks")
    scores = brief.scores
    return {
        "ok": True,
        "step": "run-checks",
        "run_id": run.run_id,
        "payer_type": brief.payer_type,
        "rejection_count": len(brief.rejections),
        "grid": [{"day": row.day, "rating": row.rating} for row in brief.grid.rows],
        "scores": [
            {"kind": row.kind, "day": row.day, "label": row.label} for row in scores.news2 + scores.kdigo + scores.sofa
        ],
        "condition_scores": [
            {"kind": row.get("kind"), "label": row.get("label"), "value": row.get("value")} for row in scores.condition
        ],
        "lab_flags": [{"day": flag.day, "label": flag.label} for flag in scores.flags],
    }


def two_midnight_map(root: Path, run_id: str) -> dict[str, Any]:
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    run.mark("two-midnight-map")
    mmap = brief.medicare_map
    if mmap is None:
        return {
            "ok": True,
            "step": "two-midnight-map",
            "run_id": run.run_id,
            "applies": False,
            "reason": "The two-midnight map is only built for Medicare and Medicare Advantage.",
            "items": [],
        }
    return {
        "ok": True,
        "step": "two-midnight-map",
        "run_id": run.run_id,
        "applies": True,
        "payer_type": mmap.payer_type,
        "midnights": mmap.timeline.midnights,
        "order_status": mmap.timeline.order_status,
        "items": [
            {"id": item.id, "title": item.title, "status": item.status, "status_label": item.status_label}
            for item in mmap.items
        ],
    }


def draft_brief(root: Path, run_id: str) -> dict[str, Any]:
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    security = ensure_security(run)
    text = render_brief(brief, security)
    path = run.dir / "brief.md"
    path.write_text(text)
    run.mark("draft-brief")
    return {
        "ok": True,
        "step": "draft-brief",
        "run_id": run.run_id,
        "path": str(path),
        "security_notes": security,
        "decision_support_only": True,
    }


def talking_points(root: Path, run_id: str) -> dict[str, Any]:
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    security = ensure_security(run)
    text = render_talking_points(brief, security)
    path = run.dir / "talking-points.md"
    path.write_text(text)
    run.mark("talking-points")
    return {
        "ok": True,
        "step": "talking-points",
        "run_id": run.run_id,
        "path": str(path),
        "security_notes": security,
    }


def log_call(
    root: Path,
    run_id: str,
    *,
    outcome: str,
    notes: str = "",
    arguments: list[str] | None = None,
    pa_name: str = "Demo Advisor",
    day: int | None = None,
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise AgentError(f"Outcome must be one of: {', '.join(OUTCOMES)}")
    unknown = [item for item in arguments or [] if item not in ARGUMENT_PICKS]
    if unknown:
        raise AgentError(f"Unknown argument {unknown[0]!r}. Choose from: {', '.join(ARGUMENT_PICKS)}")
    run = Run.open(root, run_id)
    brief = ensure_brief(run)
    bundle = _read_bundle(run)
    form = PostCallForm(
        arguments=list(arguments or []),
        outcome=outcome,
        additional_notes=notes,
        pa_name=pa_name,
        day_challenged=day,
        final_determination=outcome,
    )
    row = excel_row(bundle, brief, form)
    store = Store(run.dir / "calls.sqlite")
    try:
        log_id = store.save_call_log(run.run_id, "agent", form.model_dump(), row)
        store.save_deid(deid_record(bundle, brief, form))
    finally:
        store.close()
    run.mark("log-call")
    return {
        "ok": True,
        "step": "log-call",
        "run_id": run.run_id,
        "log_id": log_id,
        "outcome": outcome,
        "db": str(run.dir / "calls.sqlite"),
    }


def ensure_brief(run: Run) -> Brief:
    path = run.dir / "brief.json"
    if path.is_file():
        return Brief.model_validate_json(path.read_text())
    bundle = _read_bundle(run)
    settings = load_settings()
    brief = build_brief(
        bundle,
        HeuristicExtractor(),
        guess_request_type(bundle.nurse_message),
        settings,
        now=bundle.as_of,
    )
    path.write_text(brief.model_dump_json(indent=2) + "\n")
    return brief


def ensure_security(run: Run) -> list[dict[str, object]]:
    path = run.dir / "security.json"
    if path.is_file():
        data = json.loads(path.read_text())
        return list(data)
    findings = _scan(_read_bundle(run))
    path.write_text(json.dumps(findings, indent=2) + "\n")
    return findings


def _read_bundle(run: Run) -> ChartBundle:
    path = run.dir / "bundle.json"
    if not path.is_file():
        raise AgentError("This run has no chart. Run load-case first.")
    return ChartBundle.model_validate_json(path.read_text())


def _scan(bundle: ChartBundle) -> list[dict[str, object]]:
    return [finding.as_dict() for finding in scan_documents(bundle.documents)]


def _fact_row(fact: Any) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "day": fact.hospital_day,
        "category": fact.category.value,
        "statement": fact.statement,
        "strength": fact.strength.value,
    }


def _bundle_from_case(case_id: str) -> tuple[ChartBundle, dict[str, str]]:
    fixture = FIXTURE_DIR / f"{case_id}.json"
    if fixture.is_file():
        try:
            bundle = load_fhir_bundle(fixture)
        except (OSError, json.JSONDecodeError, FhirError) as e:
            raise AgentError(str(e), code=1) from e
        return bundle, {"kind": "fhir-bundle", "id": case_id, "path": str(fixture.relative_to(ROOT))}
    bundle = _testset_bundle(case_id)
    rel = next((p.relative_to(ROOT) for p in TESTSET_DIR.glob("*.yaml") if p.name.startswith(case_id)), None)
    return bundle, {"kind": "testset", "id": case_id, "path": str(rel or f"testset/cases/{case_id}")}


def _testset_bundle(case_id: str) -> ChartBundle:
    from advisor_prep.gather.base import GatherRequest

    try:
        return TestsetGatherer().gather(GatherRequest(patient_id=case_id))
    except KeyError as e:
        raise AgentError(f"No case '{case_id}'. Use list-cases for testset ids (c01) and fixture names.") from e


def _bundle_from_path(path: Path) -> ChartBundle:
    if not path.is_file():
        raise AgentError(f"Bundle file not found: {path}")
    try:
        return load_fhir_bundle(path)
    except (OSError, json.JSONDecodeError, FhirError) as e:
        raise AgentError(str(e), code=1) from e
