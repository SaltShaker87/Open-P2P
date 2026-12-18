"""Command line: serve, users, evaluation, rule checks on outside text, retention."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="advisor-prep")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="Run the web app")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument(
        "--dev-user", action="store_true", help="Create user dev/dev if no users exist (synthetic mode only)"
    )

    u = sub.add_parser("create-user", help="Create a sign-in account")
    u.add_argument("username")
    u.add_argument("--name", help="Display name")
    u.add_argument("--admin", action="store_true", help="Let this account install updates from Settings")

    e = sub.add_parser("eval", help="Run the synthetic test set and report metrics")
    e.add_argument("--extractor", choices=["heuristic", "llm"], default=None)
    e.add_argument("--model", help="Model name on the OpenAI-compatible endpoint")
    e.add_argument("--base-url", help="OpenAI-compatible endpoint, e.g. http://spark:8000/v1")
    e.add_argument("--cases", nargs="*", help="Only these case ids")
    e.add_argument(
        "--set",
        dest="case_set",
        choices=["standard", "hard", "all"],
        default="standard",
        help="standard = testset/cases (the CI gate), hard = testset/hard, all = both",
    )
    e.add_argument("--out", default="eval_runs", help="Folder for the JSON and Markdown report")

    c = sub.add_parser("check-text", help="Run the rule engine on outside text (e.g. a Heidi note)")
    c.add_argument("file", type=Path)
    c.add_argument("--case", help="Synthetic case id, to check diagnoses and days against its chart")
    c.add_argument(
        "--payer-type",
        default="commercial",
        choices=["medicare", "medicare_advantage", "medicaid", "commercial", "unknown"],
    )
    c.add_argument("--secondary", action="store_true", help="Also apply the no-status-recommendation rule")

    sub.add_parser("purge", help="Apply retention rules now")

    from advisor_prep.agent.cli import add_parser

    add_parser(sub)

    args = p.parse_args(argv)
    from advisor_prep.config import load_settings

    settings = load_settings()

    if args.cmd == "serve":
        import uvicorn

        from advisor_prep.storage import Store
        from advisor_prep.web.app import create_app

        store = Store(settings.resolved_db_path())
        if args.dev_user:
            if not settings.synthetic_only:
                print("--dev-user is refused in real-data mode", file=sys.stderr)
                return 2
            if store.ensure_dev_user() == "created":
                print("Created user dev / dev (synthetic mode only)")
        uvicorn.run(create_app(settings, store), host=args.host or settings.host, port=args.port or settings.port)
        return 0

    if args.cmd == "create-user":
        from advisor_prep.storage import Store

        pw = getpass.getpass("Password: ")
        if len(pw) < 10:
            print("Use at least 10 characters.", file=sys.stderr)
            return 2
        Store(settings.resolved_db_path()).create_user(args.username, pw, args.name, admin=args.admin)
        print(f"Created {args.username}")
        return 0

    if args.cmd == "eval":
        from advisor_prep.eval.harness import run_eval, write_report
        from advisor_prep.gather.synthetic import CASE_SETS
        from advisor_prep.storage import Store

        db_path = settings.resolved_db_path()
        if db_path.exists():
            store = Store(db_path)
            try:
                settings = settings.with_model_overrides(store.get_setting("model"))
            finally:
                store.close()
        if args.extractor:
            settings.extractor = args.extractor
        if args.model:
            settings.model_name = args.model
        if args.base_url:
            settings.model_base_url = args.base_url
        report = run_eval(settings, only=args.cases, directory=CASE_SETS[args.case_set], set_name=args.case_set)
        path = write_report(report, Path(args.out))
        print(report["summary_text"])
        print(f"\nReport: {path}")
        return 0 if report["summary"]["pass"] else 1

    if args.cmd == "check-text":
        from advisor_prep.models import PayerType
        from advisor_prep.rules.engine import CaseContext, RuleEngine

        engine = RuleEngine()
        ctx = CaseContext(payer_type=PayerType(args.payer_type))
        if args.case:
            from advisor_prep.extract.heuristic import HeuristicExtractor
            from advisor_prep.gather.base import GatherRequest
            from advisor_prep.gather.synthetic import TestsetGatherer
            from advisor_prep.pipeline import build_brief
            from advisor_prep.request_type import guess_request_type

            bundle = TestsetGatherer().gather(GatherRequest(patient_id=args.case))
            brief = build_brief(bundle, HeuristicExtractor(), guess_request_type(bundle.nurse_message), settings)
            ctx = brief.context()
            ctx.payer_type = PayerType(args.payer_type) if args.payer_type != "commercial" else ctx.payer_type
        problems = engine.check_free_text(args.file.read_text(), ctx, secondary=args.secondary)
        for v in problems:
            print(f"Rule {v.rule:>2} {v.code:28} {v.message}\n         > {v.item}")
        print(json.dumps({"violations": len(problems), "rules": sorted({v.rule for v in problems})}))
        return 1 if problems else 0

    if args.cmd == "agent":
        from advisor_prep.agent.cli import run_agent

        return run_agent(args)

    if args.cmd == "purge":
        from advisor_prep.storage import Store

        gone = Store(settings.resolved_db_path()).purge(
            settings.retention_days_after_final, settings.retention_max_age_days
        )
        print(f"Deleted {len(gone)} case(s)")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
