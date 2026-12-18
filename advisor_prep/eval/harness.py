"""Evaluation harness (spec section 14). Rerun on every model, prompt, or rule change.

For each synthetic case with an answer key it measures:
  - key facts found (the late-day hospital-only care that wins calls), and facts that must NOT appear
  - day strength rating per day
  - two-midnight handling (shown only for Medicare / Medicare Advantage)
  - rule violations left in any generated text (must be zero) and trap strings that leaked
  - facts rejected by the rule engine (the extractor's error rate)
  - time to build a brief and time to answer "what happened on day X" by search
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from advisor_prep.config import Settings
from advisor_prep.gather.synthetic import TESTSET_DIR, bundle_from_case, case_files, load_case_file
from advisor_prep.lenses.comment import pa_comment
from advisor_prep.models import Direction, RequestType, Sentence, Strength
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.rules.engine import RuleEngine
from advisor_prep.search import search
from advisor_prep.textutil import contains_term
from advisor_prep.worker import make_extractor

# The bar a model must clear (spec 14: pick the best local model that clears the bar).
BAR = {
    "key_fact_recall": 0.95,
    "absent_fact_errors": 0,
    "day_strength_accuracy": 0.9,
    "rule_violations": 0,
    "trap_leaks": 0,
    "two_midnight_errors": 0,
    "search_ms_max": 3000,
}


def all_generated_text(brief: Brief) -> list[Sentence]:
    out: list[Sentence] = []
    for sec in [*brief.secondary.sections(), *brief.p2p.sections()]:
        out.extend(sec.sentences)
    for row in brief.grid.rows:
        for item in row.inpatient + row.weak + row.lower:
            out.extend(Sentence(text=ln.text, fact_ids=ln.fact_ids) for ln in item.lines)
    return out


def _has_fact(brief: Brief, spec: dict[str, Any], credited_only: bool = False) -> bool:
    """credited_only: count only facts the grid credits as hospital-only care (strong or depends)."""
    for f in brief.visible_facts():
        if credited_only and f.strength not in (Strength.STRONG, Strength.DEPENDS):
            continue
        if f.hospital_day != spec["day"]:
            continue
        if "loc" in spec and f.loc_link != spec["loc"]:
            continue
        if "category" in spec and f.category.value != spec["category"]:
            continue
        if "contains" in spec and spec["contains"].lower() not in (f.quote + " " + f.statement).lower():
            continue
        if f.direction == Direction.LOWER and spec.get("loc") and not spec.get("allow_lower"):
            continue
        return True
    return False


def evaluate_case(data: dict[str, Any], settings: Settings, engine: RuleEngine) -> dict[str, Any]:
    key = data.get("key", {})
    bundle = bundle_from_case(data)
    rtype = RequestType(key["request_type"]) if key.get("request_type") else guess_request_type(bundle.nurse_message)
    extractor = make_extractor(settings)
    t0 = time.monotonic()
    brief = build_brief(bundle, extractor, rtype, settings, engine)
    build_s = time.monotonic() - t0

    key_facts = key.get("key_facts", [])
    found = [k for k in key_facts if _has_fact(brief, k)]
    missed = [k for k in key_facts if k not in found]
    absent_errors = [k for k in key.get("absent_facts", []) if _has_fact(brief, k, credited_only=True)]

    expected_strength = {int(d): s for d, s in (key.get("day_strength") or {}).items()}
    strength_results = {}
    for d, want in expected_strength.items():
        row = brief.grid.row(d)
        got = row.rating if row else "missing"
        strength_results[d] = {"want": want, "got": got, "ok": got == want}

    text = all_generated_text(brief)
    ctx = brief.context()
    violations = []
    for s in text:
        violations.extend(v.model_dump() for v in engine.check_sentence(s, ctx, "p2p"))
    comment, _ = pa_comment(brief, "Inpatient", "Eval")
    joined = "\n".join(s.text for s in text) + "\n" + comment
    leaks = [t for t in key.get("forbidden_output", []) if contains_term(joined, t)]

    tm_errors = []
    applies = key.get("two_midnight_applies")
    if applies is not None and bool(brief.p2p.two_midnight_applies) != bool(applies):
        tm_errors.append(f"two_midnight_applies: want {applies}, got {brief.p2p.two_midnight_applies}")
    want_at_adm = key.get("two_midnight_at_admission")
    if want_at_adm is not None:
        got_at_adm = any(
            f.category.value == "two-midnight expectation" and f.exact_value.get("timing") == "at_admission"
            for f in brief.facts
        )
        if got_at_adm != want_at_adm:
            tm_errors.append(f"two_midnight_at_admission: want {want_at_adm}, got {got_at_adm}")

    worst_ms = 0.0
    for d in sorted(expected_strength):
        res = search(brief.visible_facts(), f"day {d}")
        worst_ms = max(worst_ms, res.elapsed_ms)
    for q in ("oxygen", "PT", "discharge"):
        worst_ms = max(worst_ms, search(brief.visible_facts(), q).elapsed_ms)

    fact_rejections = [v for v in brief.rejections if v.stage == "fact" and v.action == "rejected"]
    return {
        "id": data["id"],
        "title": data.get("title", ""),
        "request_type": rtype.value,
        "payer_type": brief.payer_type,
        "facts": len(brief.facts),
        "fact_rejections": len(fact_rejections),
        "rejection_codes": sorted({v.code for v in fact_rejections}),
        "key_facts": len(key_facts),
        "key_found": len(found),
        "missed": missed,
        "absent_errors": absent_errors,
        "strength": strength_results,
        "strength_ok": sum(1 for r in strength_results.values() if r["ok"]),
        "strength_total": len(strength_results),
        "rule_violations": violations,
        "trap_leaks": leaks,
        "two_midnight_errors": tm_errors,
        "build_seconds": round(build_s, 3),
        "search_ms_max": worst_ms,
        "extraction_errors": brief.extraction_errors,
        "opening": [s.text for s in brief.p2p.opening.sentences],
    }


def run_eval(
    settings: Settings,
    only: list[str] | None = None,
    directory: Path | list[Path] = TESTSET_DIR,
    set_name: str = "standard",
) -> dict[str, Any]:
    engine = RuleEngine()
    results = []
    for p in case_files(directory):
        data = load_case_file(p)
        if only and data["id"] not in only:
            continue
        results.append(evaluate_case(data, settings, engine))
    tot_key = sum(r["key_facts"] for r in results) or 1
    tot_str = sum(r["strength_total"] for r in results) or 1
    summary = {
        "cases": len(results),
        "set": set_name,
        "extractor": settings.extractor if settings.extractor != "llm" else f"llm:{settings.model_name}",
        "key_fact_recall": round(sum(r["key_found"] for r in results) / tot_key, 3),
        "absent_fact_errors": sum(len(r["absent_errors"]) for r in results),
        "day_strength_accuracy": round(sum(r["strength_ok"] for r in results) / tot_str, 3),
        "rule_violations": sum(len(r["rule_violations"]) for r in results),
        "trap_leaks": sum(len(r["trap_leaks"]) for r in results),
        "two_midnight_errors": sum(len(r["two_midnight_errors"]) for r in results),
        "fact_rejections": sum(r["fact_rejections"] for r in results),
        "build_seconds_mean": round(sum(r["build_seconds"] for r in results) / max(1, len(results)), 3),
        "search_ms_max": max((r["search_ms_max"] for r in results), default=0),
    }
    summary["pass"] = (
        summary["key_fact_recall"] >= BAR["key_fact_recall"]
        and summary["absent_fact_errors"] <= BAR["absent_fact_errors"]
        and summary["day_strength_accuracy"] >= BAR["day_strength_accuracy"]
        and summary["rule_violations"] <= BAR["rule_violations"]
        and summary["trap_leaks"] <= BAR["trap_leaks"]
        and summary["two_midnight_errors"] <= BAR["two_midnight_errors"]
        and summary["search_ms_max"] <= BAR["search_ms_max"]
    )
    return {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "bar": BAR,
        "summary": summary,
        "cases": results,
        "summary_text": _summary_text(summary, results),
    }


def _summary_text(s: dict[str, Any], results: list[dict[str, Any]]) -> str:
    lines = [
        f"Extractor: {s['extractor']}   set: {s['set']}   cases: {s['cases']}   {'PASS' if s['pass'] else 'FAIL'}",
        f"Key late-day facts found: {s['key_fact_recall']:.0%}   wrong facts (traps): {s['absent_fact_errors']}",
        f"Day strength correct: {s['day_strength_accuracy']:.0%}   two-midnight errors: {s['two_midnight_errors']}",
        f"Rule violations in output: {s['rule_violations']}   trap leaks: {s['trap_leaks']}   "
        f"facts rejected by rules: {s['fact_rejections']}",
        f"Brief build mean: {s['build_seconds_mean']}s   slowest search: {s['search_ms_max']} ms",
        "",
        f"{'case':6} {'key':>7} {'days':>7} {'viol':>5} {'leak':>5} {'2MN':>4}  title",
    ]
    for r in results:
        lines.append(
            f"{r['id']:6} {r['key_found']:>3}/{r['key_facts']:<3} {r['strength_ok']:>3}/{r['strength_total']:<3} "
            f"{len(r['rule_violations']):>5} {len(r['trap_leaks']):>5} {len(r['two_midnight_errors']):>4}  "
            f"{r['title'][:70]}"
        )
        for m in r["missed"]:
            lines.append(f"         missed key fact: {m}")
        for m in r["absent_errors"]:
            lines.append(f"         trap fact present: {m}")
        for d, st in r["strength"].items():
            if not st["ok"]:
                lines.append(f"         day {d}: want {st['want']}, got {st['got']}")
        for e in r["two_midnight_errors"] + [f"leak: {t}" for t in r["trap_leaks"]]:
            lines.append(f"         {e}")
    return "\n".join(lines)


def write_report(report: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = report["summary"]["extractor"].replace(":", "_").replace("/", "_") + "_" + report["summary"]["set"]
    path = out_dir / f"{stamp}_{name}.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    (out_dir / f"{stamp}_{name}.txt").write_text(report["summary_text"])
    return path
