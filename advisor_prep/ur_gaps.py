"""UR gap analysis: check the model's gap-by-gap answer in code before the advisor sees it.

The UR nurse has already screened the case with the hospital's licensed criteria and written down why it
did not pass. The model's only job is to copy out each stated gap and map chart evidence (by packet tag)
to it. This module holds the deterministic half: the JSON schema the model must follow, parsing, and the
verification gate (gap quoted from a real UR source, every tag exists, numbers match the tagged record,
status consistent with the evidence, and no gap-like UR sentence silently skipped).

The app never holds screening-criteria content and never says criteria are "met": statuses describe
only whether the chart documents something that addresses the nurse's own words.
"""

from __future__ import annotations

import json
import re
from typing import Any

from advisor_prep.models import ChartBundle
from advisor_prep.packet import TAG_RE, Packet, canonical_tag, tag_source_text
from advisor_prep.textutil import numbers_in, split_sentences, strip_day_refs

STATUSES = ("DOCUMENTED", "NOT_DOCUMENTED", "UNCLEAR")
STATUS_LABELS = {
    "DOCUMENTED": "Chart evidence addresses this gap",
    "NOT_DOCUMENTED": "Not documented in the chart",
    "UNCLEAR": "Unclear: verify in the chart",
}

_ITEM_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "tag": {"type": "string"}},
    "required": ["text", "tag"],
    "additionalProperties": False,
}
GAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "gaps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "gap": {"type": "string"},
                    "gap_source": {"type": "string"},
                    "status": {"type": "string", "enum": list(STATUSES)},
                    "evidence": {"type": "array", "items": _ITEM_SCHEMA},
                    "other_support": {"type": "array", "items": _ITEM_SCHEMA},
                    "verify": {"type": "string"},
                },
                "required": ["gap", "gap_source", "status", "evidence", "other_support", "verify"],
                "additionalProperties": False,
            },
        },
        "no_gaps_reason": {"type": "string"},
    },
    "required": ["gaps", "no_gaps_reason"],
    "additionalProperties": False,
}

# Sentences in UR sources that state an unmet point or a denial reason (used for the completeness check).
GAP_CUES = re.compile(
    r"does(?:n't| not) meet|did(?:n't| not) meet|not met|\bunmet\b|\bfail|could (?:have been|be) "
    r"(?:managed|treated|given|done|cared)|lower level of care|not medically necessary|no evidence|"
    r"not documented|no documentation|\black|\babsent\b|\bwithout\b|does(?:n't| not) (?:require|need)|"
    r"\bno (?:iv|oxygen|o2|failed|documented|telemetry|acute)\b|\bonly\b|not certified|non-?certif|"
    r"observation (?:status |level )?(?:is |was )?appropriate|\bawaiting\b|\bwaiting (?:for|on)\b",
    re.IGNORECASE,
)
_STOP = {
    "the", "a", "an", "and", "or", "of", "for", "to", "in", "on", "at", "is", "was", "be", "been", "with",
    "as", "by", "per", "that", "this", "it", "pt", "patient", "states", "reason",
}  # fmt: skip
_DATE_TIME = re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b|\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b")
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _norm(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9.]+", s.lower()))


def _tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP and len(t) > 1}


def _overlap(part: str, whole: str) -> float:
    """Share of `part`'s meaningful words that also appear in `whole`."""
    p = _tokens(part)
    return len(p & _tokens(whole)) / len(p) if p else 0.0


def ur_sources(bundle: ChartBundle, packet: Packet) -> list[dict[str, str]]:
    """The UR nurse message, case notes / denial reason, and UR or case management notes in the packet."""
    return [
        {"tag": t, "label": packet.tags[t].label, "text": tag_source_text(packet.tags[t], bundle)}
        for t in packet.ur_tags
        if t in packet.tags
    ]


def _unwrap(text: str) -> str:
    """Join hard-wrapped lines ("could have been\nmanaged in observation") but keep list items on their own lines."""
    return re.sub(r"(?<![.!?:;])[ \t]*\n[ \t]*(?=[a-z(])", " ", text.strip())


def candidate_gaps(sources: list[dict[str, str]]) -> list[dict[str, str]]:
    """Sentences in the UR sources that read like an unmet point or a denial reason."""
    out = []
    for src in sources:
        for _, _, sent in split_sentences(_unwrap(src["text"])):
            if GAP_CUES.search(sent):
                out.append({"tag": src["tag"], "text": sent.strip()})
    return out


def parse_gap_json(content: str) -> dict[str, Any]:
    cleaned = _THINK_RE.sub("", content or "").strip()
    if m := _FENCE_RE.search(cleaned):
        cleaned = m.group(1).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("The model did not return the gap analysis as JSON.")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict) or not isinstance(data.get("gaps", []), list):
        raise ValueError("The model's JSON did not contain a list of gaps.")
    return data


def _tag_of(raw: Any) -> str | None:
    m = TAG_RE.search(str(raw or "").upper())
    return canonical_tag(m.group(1), m.group(2)) if m else None


def _clinical_numbers(text: str) -> set[str]:
    return numbers_in(_DATE_TIME.sub(" ", strip_day_refs(text)))


def _check_item(item: Any, packet: Packet, bundle: ChartBundle) -> dict[str, Any]:
    text = str((item or {}).get("text", "")).strip() if isinstance(item, dict) else str(item)
    raw_tag = item.get("tag", "") if isinstance(item, dict) else ""
    tag = _tag_of(raw_tag) or _tag_of(text)
    out: dict[str, Any] = {"text": text, "tag": tag or str(raw_tag or ""), "valid": False, "issues": []}
    if not tag:
        out["issues"].append("No citation tag")
        return out
    info = packet.tags.get(tag)
    if not info:
        out["issues"].append(f"{tag} is not in the patient packet (possible fabricated finding)")
        return out
    out["valid"] = True
    out["tag_info"] = info.public()
    src = tag_source_text(info, bundle) + " " + info.detail
    allowed = numbers_in(src) | ({str(info.day)} if info.day else set())
    missing = _clinical_numbers(text) - allowed
    if missing:
        out["issues"].append(f"Number(s) {', '.join(sorted(missing))} not found in {tag}")
    return out


def _quote_check(gap: str, source_tag: str | None, sources: list[dict[str, str]]) -> tuple[str, str | None]:
    """verbatim / close / not_found, plus the UR source tag where the gap was found."""
    if not gap:
        return "not_found", None
    ordered = sorted(sources, key=lambda s: s["tag"] != source_tag)
    ng = _norm(gap)
    for s in ordered:
        if ng and ng in _norm(s["text"]):
            return "verbatim", s["tag"]
    best, best_tag = 0.0, None
    for s in ordered:
        for _, _, sent in split_sentences(s["text"]):
            score = _overlap(gap, sent)
            if score > best:
                best, best_tag = score, s["tag"]
    return ("close", best_tag) if best >= 0.7 else ("not_found", None)


def _covers(gap: str, line: str) -> bool:
    ng, nl = _norm(gap), _norm(line)
    return ng in nl or nl in ng or _overlap(line, gap) >= 0.5


def verify_gaps(
    data: dict[str, Any], packet: Packet, bundle: ChartBundle, sources: list[dict[str, str]]
) -> dict[str, Any]:
    gaps_out: list[dict[str, Any]] = []
    for g in data.get("gaps", []):
        if not isinstance(g, dict):
            continue
        gap_text = str(g.get("gap", "")).strip()
        issues: list[str] = []
        status = str(g.get("status", "")).strip().upper().replace(" ", "_")
        if status not in STATUSES:
            issues.append(f"Model gave an unknown status ({g.get('status')!r})")
            status = "UNCLEAR"
        quote, found_tag = _quote_check(gap_text, _tag_of(g.get("gap_source")), sources)
        if quote == "close":
            issues.append("Gap is paraphrased, not copied word for word from the UR source")
        elif quote == "not_found":
            issues.append("Gap wording was not found in any UR source (the model may have invented it)")
        evidence = [_check_item(i, packet, bundle) for i in (g.get("evidence") or [])]
        support = [_check_item(i, packet, bundle) for i in (g.get("other_support") or [])]
        clean_evidence = [e for e in evidence if e["valid"] and not e["issues"]]
        if status == "DOCUMENTED" and not clean_evidence:
            issues.append("Marked as documented but no evidence item passed the citation check; shown as unclear")
            status = "UNCLEAR"
        if any(i["issues"] for i in evidence + support):
            issues.append("One or more cited items failed the citation check")
        gaps_out.append(
            {
                "gap": gap_text,
                "gap_source": found_tag or _tag_of(g.get("gap_source")),
                "gap_source_info": packet.tags[found_tag].public() if found_tag in packet.tags else None,
                "quote_check": quote,
                "status": status,
                "status_label": STATUS_LABELS[status],
                "evidence": evidence,
                "other_support": support,
                "verify": str(g.get("verify", "")).strip(),
                "issues": issues,
                "needs_review": status == "UNCLEAR" or bool(issues),
            }
        )

    missed = []
    for c in candidate_gaps(sources):
        if not any(_covers(g["gap"], c["text"]) for g in gaps_out if g["gap"]):
            missed.append(c)

    counts = {s: sum(1 for g in gaps_out if g["status"] == s) for s in STATUSES}
    return {
        "gaps": gaps_out,
        "possibly_missed": missed,
        "no_gaps_reason": str(data.get("no_gaps_reason", "")).strip(),
        "sources": [{"tag": s["tag"], "label": s["label"]} for s in sources],
        "summary": {
            "total": len(gaps_out),
            **{s.lower(): n for s, n in counts.items()},
            "needs_review": sum(1 for g in gaps_out if g["needs_review"]),
            "possibly_missed": len(missed),
        },
    }


def model_written_text(result: dict[str, Any]) -> str:
    """Only the model's own words (not the quoted UR text), for the code-enforced wording rules."""
    parts = [result.get("no_gaps_reason", "")]
    for g in result["gaps"]:
        parts.extend(i["text"] for i in g["evidence"] + g["other_support"])
        parts.append(g["verify"])
    return "\n".join(p for p in parts if p)


def gaps_plain_text(result: dict[str, Any]) -> str:
    """Copy-ready plain text (no tags) of the verified gap analysis."""
    lines: list[str] = []
    if not result["gaps"]:
        lines.append(result.get("no_gaps_reason") or "No specific gap stated in the UR sources.")
    for n, g in enumerate(result["gaps"], 1):
        lines.append(f'Gap {n}: "{g["gap"]}" ({g["status_label"]})')
        for e in g["evidence"]:
            lines.append(f"- Evidence: {e['text']}")
        for e in g["other_support"]:
            lines.append(f"- Other support: {e['text']}")
        if g["verify"]:
            lines.append(f"- Verify: {g['verify']}")
        lines.append("")
    for m in result["possibly_missed"]:
        lines.append(f'Possibly missed UR point: "{m["text"]}"')
    return "\n".join(lines).strip()
