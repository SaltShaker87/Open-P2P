"""Secondary review AI assistant: preset reviews and grounded custom patient Q&A.

Prompts live in config/ai_prompts.yaml so the physician advisor can swap in a custom
review template later without touching Python code.
"""

from __future__ import annotations

import re
from typing import Any

from advisor_prep.config import load_yaml
from advisor_prep.extract.llm import LLMClient
from advisor_prep.medicare_ai import MAP_SCHEMA, checklist_prompt, map_plain_text, parse_map_json, verify_map
from advisor_prep.medicare_ai import model_written_text as map_model_text
from advisor_prep.models import ChartBundle, PayerType
from advisor_prep.packet import Packet, build_packet, check_citations
from advisor_prep.pipeline import Brief
from advisor_prep.reference import all_entries, entry, payer_entries
from advisor_prep.ur_gaps import (
    GAP_SCHEMA,
    gaps_plain_text,
    model_written_text,
    parse_gap_json,
    ur_sources,
    verify_gaps,
)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def load_ai_prompts() -> dict[str, Any]:
    return load_yaml("ai_prompts.yaml")


def list_presets(group: str = "presets") -> list[dict[str, Any]]:
    cfg = load_ai_prompts()
    out: list[dict[str, Any]] = []
    for p in cfg.get(group, []):
        out.append(
            {
                "id": str(p["id"]),
                "label": str(p["label"]),
                "description": str(p.get("description", "")),
                "primary": bool(p.get("primary", False)),
                "payer_types": [str(t) for t in p.get("payer_types", [])],
            }
        )
    return out


def list_p2p_presets() -> list[dict[str, Any]]:
    return list_presets("p2p_presets")


def get_preset(preset_id: str, group: str = "presets") -> dict[str, Any] | None:
    cfg = load_ai_prompts()
    for p in cfg.get(group, []):
        if str(p.get("id")) == preset_id:
            return dict(p)
    return None


def gather_reference_docs(brief: Brief) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (official_docs, payer_docs) relevant to this patient's payer type and carrier."""
    payer_type = PayerType(brief.payer_type)
    official: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def add_official(doc: dict[str, Any] | None) -> None:
        if doc and doc["id"] not in seen_ids:
            seen_ids.add(doc["id"])
            official.append(doc)

    if payer_type.two_midnight_applies:
        # Include all Medicare official orientation entries applicable to Medicare / MA.
        for e in all_entries():
            if e.get("folder") != "medicare":
                continue
            applies = e.get("applies_to") or []
            if not applies or payer_type.value in applies:
                add_official(e)
    else:
        # Non-Medicare: include general admission-decision medical necessity factors (MBPM Ch 1 §10)
        # and payer guideline usage guidance — never include two-midnight rule docs.
        add_official(entry("mbpm_ch1_10"))
        add_official(entry("payer_guidelines"))

    # The payer folder can hold the same entries (traditional Medicare's folder is "medicare"): list each once,
    # and only the entries that apply to this payer type.
    payer_docs = [
        e
        for e in payer_entries(brief.payer_folder)
        if e["id"] not in seen_ids and (not e.get("applies_to") or payer_type.value in e["applies_to"])
    ]
    return official, payer_docs


def build_patient_context(
    bundle: ChartBundle,
    brief: Brief,
    *,
    include_references: bool = True,
    include_p2p_details: bool = False,
) -> tuple[str, dict[str, Any], Packet]:
    """The tagged patient packet plus the official and payer reference documents for this patient."""
    packet = build_packet(bundle, brief, include_p2p_details=include_p2p_details)
    parts = ["=== PATIENT PACKET (TAGGED; CITE THESE TAGS) ===", packet.text]
    docs_meta: dict[str, Any] = {"official": [], "payer": [], "payer_missing": False}

    if include_references:
        official_docs, payer_docs = gather_reference_docs(brief)
        ref_lines = ["=== OFFICIAL MEDICAL NECESSITY DOCUMENTATION ==="]
        if official_docs:
            for d in official_docs:
                docs_meta["official"].append({"id": d["id"], "title": d["title"], "status": d.get("status", "")})
                ref_lines.append(f"\n[{d['title']}] ({d.get('status', 'reference')})")
                ref_lines.append(d["body"])
        else:
            ref_lines.append("No official medical necessity reference documents loaded.")
        parts.append("\n".join(ref_lines))

        payer_lines = [f"=== PAYER-SPECIFIC DOCUMENTATION ({brief.payer}) ==="]
        if not payer_docs and PayerType(brief.payer_type) == PayerType.MEDICARE:
            docs_meta["payer"].append({"id": "official", "title": "The official Medicare documents", "status": ""})
            payer_lines.append(
                "This patient has traditional Medicare: the official Medicare documents above are this payer's rules."
            )
        elif payer_docs:
            for d in payer_docs:
                docs_meta["payer"].append({"id": d["id"], "title": d["title"], "status": d.get("status", "")})
                payer_lines.append(f"\n[{d['title']}]")
                payer_lines.append(d["body"])
        else:
            docs_meta["payer_missing"] = True
            folder_hint = f"reference/payers/{brief.payer_folder}/" if brief.payer_folder else "reference/payers/"
            payer_lines.append(
                f"No payer-specific posted medical necessity guideline is currently on file for {brief.payer} "
                f"(checked {folder_hint}). Do NOT guess or fabricate insurer-specific rules; note clearly that "
                f"payer-specific documentation is not currently loaded."
            )
        parts.append("\n".join(payer_lines))

    return "\n\n".join(parts), docs_meta, packet


def _run_grounded_ai(
    client: LLMClient,
    bundle: ChartBundle,
    brief: Brief,
    *,
    group: str,
    include_p2p_details: bool,
    preset_id: str | None = None,
    question: str = "",
) -> dict[str, Any]:
    """Run either a preset prompt from `group` or a strict patient-grounded custom question."""
    cfg = load_ai_prompts()
    base_sys = str(cfg.get("base_system_prompt", "")).strip()
    payer_type = PayerType(brief.payer_type)
    payer_guard = f"IMPORTANT PAYER RULE: This patient's payer is {brief.payer} (type: {payer_type.value}). " + (
        "The Medicare two-midnight rule APPLIES to this payer."
        if payer_type.two_midnight_applies
        else "The Medicare two-midnight rule DOES NOT APPLY to this payer. Do NOT mention or apply two-midnight rules."
    )

    if preset_id:
        preset = get_preset(preset_id, group=group)
        if not preset:
            raise ValueError(f"Unknown AI preset: {preset_id}")
        context, docs_meta, packet = build_patient_context(
            bundle, brief, include_references=True, include_p2p_details=include_p2p_details
        )
        system_msg = f"{base_sys}\n\n{payer_guard}\n\n{context}"
        user_msg = str(preset["prompt"]).strip()
        if question.strip():
            user_msg += (
                f"\n\nAdditional focus / reviewer argument provided by the physician advisor:\n{question.strip()}"
            )
        max_tokens = int(preset.get("max_tokens", 1400))
        title = str(preset["label"])
        mode = str(preset["id"])
        allowed = [str(t) for t in preset.get("payer_types", [])]
        if allowed and payer_type.value not in allowed:
            raise ValueError(f"{preset['label']} applies only to Medicare and Medicare Advantage patients.")
        if preset.get("output") == "medicare_map":
            return _run_medicare_map(
                client,
                bundle,
                brief,
                packet,
                system_msg,
                user_msg,
                max_tokens,
                title=title,
                mode=mode,
                docs_meta=docs_meta,
            )
        if preset.get("output") == "ur_gaps":
            return _run_ur_gaps(
                client, bundle, packet, system_msg, user_msg, max_tokens, title=title, mode=mode, docs_meta=docs_meta
            )
    else:
        q = question.strip()
        if not q:
            raise ValueError("Enter a question or pick an AI action first.")
        custom_instr = str(cfg.get("custom_question_instructions", "")).strip()
        context, docs_meta, packet = build_patient_context(
            bundle, brief, include_references=True, include_p2p_details=include_p2p_details
        )
        system_msg = f"{base_sys}\n\n{custom_instr}\n\n{payer_guard}\n\n{context}"
        user_msg = q
        max_tokens = 900
        title = "Custom question"
        mode = "custom"

    answer = client.chat(
        [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        max_tokens=max_tokens,
    )
    cleaned = _THINK_RE.sub("", answer or "").strip()
    return {
        "citations": check_citations(cleaned, packet),
        "packet": packet.stats(),
        "mode": mode,
        "title": title,
        "answer": cleaned,
        "unchecked": True,
        "model": client.model,
        "docs_used": docs_meta,
    }


def _run_ur_gaps(
    client: LLMClient,
    bundle: ChartBundle,
    packet: Packet,
    system_msg: str,
    user_msg: str,
    max_tokens: int,
    *,
    title: str,
    mode: str,
    docs_meta: dict[str, Any],
) -> dict[str, Any]:
    """UR gap analysis: strict JSON from the model, then the deterministic verification gate."""
    sources = ur_sources(bundle, packet)
    if not sources:
        raise ValueError(
            "No UR nurse message, denial reason, or UR / case management note is available for this case. "
            "Add the nurse's screening note or the denial reason to the case notes first."
        )
    raw = client.chat(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        schema=GAP_SCHEMA,
        max_tokens=max_tokens,
    )
    base = {
        "mode": mode,
        "title": title,
        "unchecked": True,
        "model": client.model,
        "docs_used": docs_meta,
        "packet": packet.stats(),
    }
    try:
        data = parse_gap_json(raw)
    except ValueError as e:
        cleaned = _THINK_RE.sub("", raw or "").strip()
        return {**base, "answer": cleaned, "ur_gaps": None, "ur_gaps_error": str(e), "rule_text": cleaned}
    result = verify_gaps(data, packet, bundle, sources)
    return {**base, "answer": gaps_plain_text(result), "ur_gaps": result, "rule_text": model_written_text(result)}


def _run_medicare_map(
    client: LLMClient,
    bundle: ChartBundle,
    brief: Brief,
    packet: Packet,
    system_msg: str,
    user_msg: str,
    max_tokens: int,
    *,
    title: str,
    mode: str,
    docs_meta: dict[str, Any],
) -> dict[str, Any]:
    """Medicare evidence map: strict JSON from the model for the note-reading items, then the code checks."""
    mmap = brief.medicare_map
    if mmap is None:
        raise ValueError("The Medicare evidence map was not built for this case. Rebuild the brief and try again.")
    raw = client.chat(
        [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": f"{user_msg}\n\n{checklist_prompt(mmap)}"},
        ],
        schema=MAP_SCHEMA,
        max_tokens=max_tokens,
    )
    base = {
        "mode": mode,
        "title": title,
        "unchecked": True,
        "model": client.model,
        "docs_used": docs_meta,
        "packet": packet.stats(),
    }
    try:
        data = parse_map_json(raw)
    except ValueError as e:
        cleaned = _THINK_RE.sub("", raw or "").strip()
        return {**base, "answer": cleaned, "medicare_map": None, "medicare_map_error": str(e), "rule_text": cleaned}
    result = verify_map(data, packet, bundle, mmap)
    return {**base, "answer": map_plain_text(result), "medicare_map": result, "rule_text": map_model_text(result)}


def run_secondary_ai(
    client: LLMClient,
    bundle: ChartBundle,
    brief: Brief,
    *,
    preset_id: str | None = None,
    question: str = "",
) -> dict[str, Any]:
    """Run a secondary-review preset or grounded custom question."""
    return _run_grounded_ai(
        client,
        bundle,
        brief,
        group="presets",
        include_p2p_details=False,
        preset_id=preset_id,
        question=question,
    )


def run_p2p_ai(
    client: LLMClient,
    bundle: ChartBundle,
    brief: Brief,
    *,
    preset_id: str | None = None,
    question: str = "",
) -> dict[str, Any]:
    """Run a P2P call-screen preset or grounded custom question."""
    return _run_grounded_ai(
        client,
        bundle,
        brief,
        group="p2p_presets",
        include_p2p_details=True,
        preset_id=preset_id,
        question=question,
    )
