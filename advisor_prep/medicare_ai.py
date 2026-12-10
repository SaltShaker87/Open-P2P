"""AI Medicare evidence map: the model reads the notes for each checklist item, then code checks every answer.

The code-built map (advisor_prep.medicare_map) handles what charted data can answer. The model's only job is the
note-reading items: copy the exact words that document each one and cite the packet tag. Code then decides
everything that can be decided without judgment:

- every checklist item answered (a missing item is shown as unclear);
- every tag exists and every quote is found word for word in the tagged record;
- whether each quote was written by the admission decision or later (from the note's time, never the model's);
- whether the author is a practitioner (physician, NP, PA) for items that need the admitting practitioner;
- DOCUMENTED only when a checked quote supports it, and a flag when the app's own word match disagrees.

Statuses describe documentation only. Nothing here says a rule or criterion is met.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from advisor_prep.medicare_map import STATUSES, MedicareMap, map_config
from advisor_prep.models import ChartBundle
from advisor_prep.packet import TAG_RE, Packet, canonical_tag, tag_source_text
from advisor_prep.textutil import find_quote

STATUS_LABELS = {
    "DOCUMENTED": "Documented",
    "NOT_DOCUMENTED": "Not documented",
    "UNCLEAR": "Unclear: verify in the chart",
}
# Items the model answers. The expectation is one item; code splits its quotes into "at the admission decision"
# and "later" by the note's time.
AI_ITEMS = ("expectation", "admission_reasons", "severity", "current_needs", "adverse_risk", "history", "unforeseen")
PRACTITIONER_ITEMS = {"expectation", "admission_reasons", "adverse_risk", "history"}
# The code-built map item each AI item is compared with.
CODE_ITEM = {"expectation": "expectation_at_admission"}
CROSS_CHECK = {"expectation", "admission_reasons", "adverse_risk", "history"}

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "enum": list(AI_ITEMS)},
                    "status": {"type": "string", "enum": list(STATUSES)},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"tag": {"type": "string"}, "quote": {"type": "string"}},
                            "required": ["tag", "quote"],
                            "additionalProperties": False,
                        },
                    },
                    "verify": {"type": "string"},
                },
                "required": ["id", "status", "evidence", "verify"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def ai_items(mmap: MedicareMap) -> list[dict[str, str]]:
    """The checklist the model answers, with the question for each (unforeseen only for short stays)."""
    cfg = {str(i["id"]): i for i in map_config().get("items", [])}
    out = []
    for item_id in AI_ITEMS:
        if item_id == "unforeseen" and mmap.item("unforeseen") is None:
            continue
        src = cfg[CODE_ITEM.get(item_id, item_id)]
        question = " ".join(str(src.get("question", "")).split())
        if item_id == "expectation":
            question = (
                "Did a practitioner document that the patient is expected to need hospital care spanning at least "
                "two midnights (an expected length of stay)? Quote every such statement, early or late."
            )
        out.append(
            {"id": item_id, "title": str(src["title"]), "basis": str(src.get("basis", "")), "question": question}
        )
    return out


def checklist_prompt(mmap: MedicareMap) -> str:
    t = mmap.timeline
    lines = ["=== MEDICARE EVIDENCE MAP CHECKLIST (ANSWER EVERY ITEM) ==="]
    if t.order_time and t.decision_window_end:
        lines.append(
            f"Admission order: {t.order_time:%Y-%m-%d %H:%M}. The code decides from each note's time whether a quote "
            f"was written by the admission decision (up to {t.decision_window_end:%Y-%m-%d %H:%M}) or later; "
            "you do not."
        )
    for it in ai_items(mmap):
        lines.append(f'- id "{it["id"]}": {it["title"]} ({it["basis"]}). {it["question"]}')
    return "\n".join(lines)


def parse_map_json(content: str) -> dict[str, Any]:
    cleaned = _THINK_RE.sub("", content or "").strip()
    if m := _FENCE_RE.search(cleaned):
        cleaned = m.group(1).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("The model did not return the evidence map as JSON.")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
        raise ValueError("The model's JSON did not contain a list of items.")
    return data


def _tag_of(raw: Any) -> str | None:
    m = TAG_RE.search(str(raw or "").upper())
    return canonical_tag(m.group(1), m.group(2)) if m else None


def _timing(when: datetime | None, mmap: MedicareMap) -> str:
    end = mmap.timeline.decision_window_end
    if when is None or end is None:
        return "unknown"
    return "at_admission" if when <= end else "later"


def _check_evidence(
    raw: Any, item_id: str, packet: Packet, bundle: ChartBundle, mmap: MedicareMap, roles: set[str]
) -> dict[str, Any]:
    quote = str(raw.get("quote", "")).strip() if isinstance(raw, dict) else str(raw or "").strip()
    raw_tag = raw.get("tag", "") if isinstance(raw, dict) else ""
    tag = _tag_of(raw_tag) or _tag_of(quote)
    out: dict[str, Any] = {"quote": quote, "tag": tag or str(raw_tag or ""), "valid": False, "issues": []}
    if not tag:
        out["issues"].append("No citation tag")
        return out
    info = packet.tags.get(tag)
    if not info:
        out["issues"].append(f"{tag} is not in the patient packet (possible fabricated finding)")
        return out
    out["valid"] = True
    out["tag_info"] = info.public()
    if info.kind == "ur":
        out["issues"].append("A UR message or denial is not chart documentation")
    source = tag_source_text(info, bundle) + "\n" + info.detail
    if not quote:
        out["issues"].append("No quote given")
    elif not find_quote(quote, source):
        out["issues"].append(f"Quote not found word for word in {tag}")
    doc = bundle.doc(info.doc_id) if info.doc_id else None
    out["author_role"] = doc.author_role if doc else None
    out["timing"] = _timing(info.when, mmap)
    out["day"] = info.day
    if item_id in PRACTITIONER_ITEMS and (doc is None or doc.author_role not in roles):
        who = f"a {doc.author_role} note" if doc else f"a {info.kind} record"
        out["issues"].append(f"From {who}, not a practitioner's note")
    if item_id != "expectation" and item_id != "unforeseen" and out["timing"] == "later":
        out["issues"].append(
            f"Written after the admission decision (Day {info.day}); the decision is judged on what was known then"
        )
    return out


def verify_map(data: dict[str, Any], packet: Packet, bundle: ChartBundle, mmap: MedicareMap) -> dict[str, Any]:
    checklist = ai_items(mmap)
    wanted = {c["id"]: c for c in checklist}
    roles = set(map_config().get("practitioner_roles", ["physician"]))
    answers: dict[str, dict[str, Any]] = {}
    extra: list[str] = []
    for raw in data.get("items", []):
        if not isinstance(raw, dict):
            continue
        item_id = str(raw.get("id", "")).strip()
        if item_id not in wanted:
            extra.append(item_id or "(no id)")
        elif item_id not in answers:
            answers[item_id] = raw

    items_out: list[dict[str, Any]] = []
    for c in checklist:
        raw = answers.get(c["id"])
        issues: list[str] = []
        if raw is None:
            status, evidence, verify = "UNCLEAR", [], ""
            issues.append("The AI did not answer this item")
        else:
            status = str(raw.get("status", "")).strip().upper().replace(" ", "_")
            if status not in STATUSES:
                issues.append(f"Model gave an unknown status ({raw.get('status')!r})")
                status = "UNCLEAR"
            evidence = [_check_evidence(e, c["id"], packet, bundle, mmap, roles) for e in raw.get("evidence") or []]
            verify = str(raw.get("verify", "")).strip()
        clean = [e for e in evidence if e["valid"] and not e["issues"]]
        if status == "DOCUMENTED" and not clean:
            issues.append("Marked as documented but no quote passed the checks; shown as unclear")
            status = "UNCLEAR"
        if any(e["issues"] for e in evidence):
            issues.append("One or more quotes failed a check")
        label = STATUS_LABELS[status]
        if c["id"] == "expectation" and status == "DOCUMENTED":
            if any(e["timing"] == "at_admission" for e in clean):
                label = "Documented by the admission decision"
            elif all(e["timing"] == "later" for e in clean):
                label = "Documented later only"
            else:
                label = "Documented; timing unknown (no order time)"
        code_item = mmap.item(CODE_ITEM.get(c["id"], c["id"]))
        if c["id"] in CROSS_CHECK and code_item and code_item.status == "DOCUMENTED" and status != "DOCUMENTED":
            ev = next((e for e in code_item.evidence if e.quote and not e.context), None)
            if ev:
                issues.append(f'The app\'s own check found: "{ev.quote}" ({ev.source_label})')
        items_out.append(
            {
                **c,
                "status": status,
                "status_label": label,
                "evidence": evidence,
                "verify": verify,
                "issues": issues,
                "needs_review": status == "UNCLEAR" or bool(issues),
            }
        )
    counts = {s.lower(): sum(1 for i in items_out if i["status"] == s) for s in STATUSES}
    return {
        "items": items_out,
        "extra_items": extra,
        "decision_window_end": mmap.timeline.decision_window_end.isoformat()
        if mmap.timeline.decision_window_end
        else None,
        "summary": {
            "total": len(items_out),
            **counts,
            "needs_review": sum(1 for i in items_out if i["needs_review"]),
        },
    }


def model_written_text(result: dict[str, Any]) -> str:
    """Only the model's own words (not the chart quotes), for the code-enforced wording rules."""
    return "\n".join(i["verify"] for i in result["items"] if i["verify"])


_TIMING_TEXT = {"at_admission": "by the admission decision", "later": "later", "unknown": "timing unknown"}


def map_plain_text(result: dict[str, Any]) -> str:
    lines: list[str] = []
    for i in result["items"]:
        lines.append(f"{i['title']}: {i['status_label']}")
        for e in i["evidence"]:
            when = _TIMING_TEXT.get(e.get("timing") or "", "")
            src = (e.get("tag_info") or {}).get("label", "")
            lines.append(f'- "{e["quote"]}" ({src}{", " + when if when else ""})')
        if i["verify"]:
            lines.append(f"- Verify: {i['verify']}")
        lines.append("")
    return "\n".join(lines).strip()
