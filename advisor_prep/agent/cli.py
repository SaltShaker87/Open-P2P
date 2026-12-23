"""`advisor-prep agent <step>` command."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from advisor_prep.agent.service import (
    AgentError,
    check_argument,
    draft_brief,
    extract_facts,
    list_cases,
    load_case,
    log_call,
    open_case,
    output_root,
    read_notes,
    run_checks,
    talking_points,
    two_midnight_map,
    worklist,
)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    agent = sub.add_parser("agent", help="One step of the chart workflow, printed as JSON")
    steps = agent.add_subparsers(dest="step", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="Print one JSON object (this command always does)")
    common.add_argument("--output-root", type=Path, default=None, help="Folder for run-<id> (default: output/)")
    common.add_argument("--run", help="Run id returned by load-case")

    steps.add_parser("list-cases", parents=[common], help="List synthetic cases and FHIR fixtures")
    load = steps.add_parser("load-case", parents=[common], help="Start a run from a case id or a FHIR bundle")
    load.add_argument("--case", help="Testset id (c01) or fixture name (case-01-sepsis-inpatient)")
    load.add_argument("--bundle", type=Path, help="Path to a FHIR R4 Bundle JSON file")

    opened = steps.add_parser(
        "open-case",
        parents=[common],
        help="Start a run and return notes, day-grouped facts, grid, two-midnight map, and draft rules",
    )
    opened.add_argument("--case", help="Testset id (c01) or fixture name (case-01-sepsis-inpatient)")
    opened.add_argument("--bundle", type=Path, help="Path to a FHIR R4 Bundle JSON file")

    notes = steps.add_parser("read-notes", parents=[common], help="Print the notes word for word")
    notes.add_argument("--note", help="Only this note")
    check = steps.add_parser("check-draft", parents=[common], help="Check the argument the agent wrote")
    check.add_argument("--file", type=Path, default=None, help="Default: argument.md in the run folder")
    check.add_argument("--stdin", action="store_true", help="Read argument.md from stdin and save it before checking")
    check.add_argument(
        "--finalize",
        action="store_true",
        help="When done (passed or max attempts), also write brief.md, talking-points.md, and log Pending",
    )
    work = steps.add_parser("worklist", parents=[common], help="Host side: re-check every run and list them")
    work.add_argument("--runs", type=Path, default=None, help="Folder to search for run-<id> (default: output root)")

    for name, help_text in (
        ("extract-facts", "Extract and check chart facts"),
        ("run-checks", "Show rule results, the day grid, and public scores"),
        ("two-midnight-map", "Show the Medicare two-midnight documentation map"),
        ("draft-brief", "Write the decision-support brief"),
        ("talking-points", "Write phone talking points"),
    ):
        steps.add_parser(name, parents=[common], help=help_text)

    call = steps.add_parser("log-call", parents=[common], help="Save the peer-to-peer call result for this run")
    call.add_argument(
        "--outcome", required=True, help="Overturned, Upheld, Partially overturned, Pending, or Withdrawn"
    )
    call.add_argument("--notes", default="", help="Extra notes stored with the call")
    call.add_argument("--argument", action="append", default=[], help="Reviewer argument, repeatable")
    call.add_argument("--pa-name", default="Demo Advisor", help="Name recorded on the call log")
    call.add_argument("--day", type=int, default=None, help="Hospital day the reviewer challenged")


def run_agent(args: argparse.Namespace) -> int:
    root = output_root(args.output_root)
    try:
        payload = _dispatch(args, root)
    except AgentError as e:
        return _emit({"ok": False, "step": args.step, "error": str(e)}, e.code)
    return _emit(payload, 0)


def _dispatch(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    step = args.step
    if step == "list-cases":
        return {"ok": True, "step": "list-cases", "cases": list_cases()}
    if step == "load-case":
        return load_case(root, case_id=args.case, bundle_path=args.bundle, run_id=args.run)
    if step == "open-case":
        return open_case(root, case_id=args.case, bundle_path=args.bundle, run_id=args.run)
    if step == "worklist":
        return worklist(args.runs or root, root)
    if not args.run:
        raise AgentError("--run is required after load-case")
    commands: dict[str, Callable[[], dict[str, Any]]] = {
        "read-notes": lambda: read_notes(root, args.run, args.note),
        "check-draft": lambda: check_argument(
            root,
            args.run,
            args.file,
            draft_text=sys.stdin.read() if args.stdin else None,
            finalize=bool(args.finalize),
        ),
        "extract-facts": lambda: extract_facts(root, args.run),
        "run-checks": lambda: run_checks(root, args.run),
        "two-midnight-map": lambda: two_midnight_map(root, args.run),
        "draft-brief": lambda: draft_brief(root, args.run),
        "talking-points": lambda: talking_points(root, args.run),
        "log-call": lambda: log_call(
            root,
            args.run,
            outcome=args.outcome,
            notes=args.notes,
            arguments=args.argument,
            pa_name=args.pa_name,
            day=args.day,
        ),
    }
    if step not in commands:
        raise AgentError(f"Unknown step {step}")
    return commands[step]()


def _emit(payload: dict[str, Any], code: int) -> int:
    json.dump(payload, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return code
