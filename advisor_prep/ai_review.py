"""Secondary review AI assistant: preset reviews and grounded custom patient Q&A.

Prompts live in config/ai_prompts.yaml so the physician advisor can swap in a custom
review template later without touching Python code.
"""

from __future__ import annotations

import re
from typing import Any

from advisor_prep.config import load_yaml
from advisor_prep.extract.llm import LLMClient
from advisor_prep.models import ChartBundle, PayerType
from advisor_prep.pipeline import Brief
from advisor_prep.reference import all_entries, entry, payer_entries

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
MAX_NOTES_CHARS = 24_000
MAX_OBSERVATIONS = 80
MAX_MED_ADMINS = 80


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

    payer_docs = payer_entries(brief.payer_folder)
    return official, payer_docs


def build_patient_context(
    bundle: ChartBundle,
    brief: Brief,
    *,
    include_references: bool = True,
    include_p2p_details: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Assemble all available information for the selected patient + relevant reference docs."""
    h = brief.secondary.header
    parts: list[str] = []

    # 1. Patient & stay overview
    age = bundle.patient.age_on(bundle.encounter.arrival.date())
    patient_bits = [f"Name: {bundle.patient.name}", f"MRN: {bundle.patient.mrn}"]
    if age is not None:
        patient_bits.append(f"Age: {age}")
    if bundle.patient.sex:
        patient_bits.append(f"Sex: {bundle.patient.sex}")
    stay_lines = [
        "=== PATIENT & STAY ===",
        " | ".join(patient_bits),
        f"Payer: {brief.payer} (payer_type: {brief.payer_type})",
        f"Request type: {h.request_type_label}",
        f"Hospital day: {h.hospital_day} | Midnights passed: {h.midnights}",
        f"Current status: {h.status or 'Not documented'}"
        + (f" | Admit order: {h.admit_order_time}" if h.admit_order_time else ""),
        f"Arrival: {h.arrival} | Discharge: {h.discharge or 'Not discharged'}",
    ]
    if h.service:
        stay_lines.append(f"Service: {h.service}")
    if bundle.coverage.plan_name:
        stay_lines.append(f"Plan: {bundle.coverage.plan_name}")
    if bundle.coverage.secondary_payer:
        stay_lines.append(f"Secondary payer: {bundle.coverage.secondary_payer}")
    if bundle.nurse_message.strip():
        stay_lines.append(f"UR nurse message: {bundle.nurse_message.strip()}")
    if bundle.free_text.strip():
        stay_lines.append(f"Additional case notes / denial reason / quoted guideline:\n{bundle.free_text.strip()}")
    parts.append("\n".join(stay_lines))

    # 2. Day grid summary
    grid_lines = ["=== DAY GRID (CHECKED LEVEL-OF-CARE SUMMARY) ==="]
    for row in brief.grid.rows:
        inpt = "; ".join(f"{it.label}: {', '.join(ln.text for ln in it.lines)}" for it in row.inpatient)
        weak = "; ".join(f"{it.label}: {', '.join(ln.text for ln in it.lines)}" for it in row.weak)
        lower = "; ".join(f"{it.label}: {', '.join(ln.text for ln in it.lines)}" for it in row.lower)
        line = f"Day {row.day} ({row.date}, {row.midnights} MN) [{row.rating.upper()}]"
        if row.markers:
            line += f" ({', '.join(row.markers)})"
        grid_lines.append(line)
        grid_lines.append(f"  Hospital-only care: {inpt or 'None documented'}")
        if weak:
            grid_lines.append(f"  Weak reasons: {weak}")
        if lower:
            grid_lines.append(f"  Lower level of care: {lower}")
    parts.append("\n".join(grid_lines))

    # 3. Checked visible facts
    fact_lines = ["=== CHECKED CHART FACTS ==="]
    for f in brief.visible_facts():
        tag = f" [{f.loc_label} / {f.strength.value}]" if f.loc_label else ""
        fact_lines.append(
            f"- Day {f.hospital_day} {f.datetime:%m/%d %H:%M} [{f.category.value}]{tag}: "
            f"{f.statement} (source: {f.source.label})"
        )
    parts.append("\n".join(fact_lines))

    # 4. Existing documentation gaps & physician-documented diagnoses
    diag_lines = ["=== PHYSICIAN-DOCUMENTED DIAGNOSES ==="]
    if brief.secondary.diagnoses.sentences:
        diag_lines.extend(f"- {s.text}" for s in brief.secondary.diagnoses.sentences)
    else:
        diag_lines.append("- None documented.")
    parts.append("\n".join(diag_lines))

    if brief.secondary.documentation_gaps.sentences:
        gap_lines = ["=== FLAGGED DOCUMENTATION GAPS ==="]
        gap_lines.extend(f"- {s.text}" for s in brief.secondary.documentation_gaps.sentences)
        parts.append("\n".join(gap_lines))

    # 4b. P2P-specific context (day-before-discharge comparison, weak-day challenges, verbatim PT/OT)
    if include_p2p_details:
        p2p = brief.p2p
        dbd = p2p.day_before_discharge
        dbd_lines = [
            f"=== {dbd.before_label.upper() or 'DAY BEFORE DISCHARGE'} VS "
            f"{dbd.after_label.upper() or 'DISCHARGE DAY'} ==="
        ]
        if dbd.before_day is not None:
            dbd_lines.append(f"Day {dbd.before_day}:")
            dbd_lines.extend(f"  - {s.text}" for s in dbd.before)
        if dbd.after_day is not None:
            dbd_lines.append(f"Day {dbd.after_day}:")
            dbd_lines.extend(f"  - {s.text}" for s in dbd.after)
        if dbd.changes.sentences:
            dbd_lines.append("What changed:")
            dbd_lines.extend(f"  - {s.text}" for s in dbd.changes.sentences)
        parts.append("\n".join(dbd_lines))

        if p2p.weak_days:
            weak_lines = ["=== WEAK / MODERATE DAYS & EXPECTED REVIEWER CHALLENGES ==="]
            for wd in p2p.weak_days:
                ch = wd.get("challenge") or "Reviewer may question need for hospital-level care."
                weak_lines.append(f"- Day {wd['day']} ({wd['rating']}): {ch}")
            parts.append("\n".join(weak_lines))

        func_facts = [brief.fact(fid) for fid in p2p.function_fact_ids]
        func_facts = [f for f in func_facts if f is not None]
        if func_facts:
            pt_lines = ["=== PT/OT FUNCTION DOCUMENTATION (VERBATIM) ==="]
            for f in func_facts:
                pt_lines.append(f'- Day {f.hospital_day} ({f.source.label}): "{f.quote}"')
            parts.append("\n".join(pt_lines))

    # 5. Structured MAR & Observations (labs/vitals/oxygen) so custom questions see everything
    if bundle.med_admins:
        med_lines = ["=== MEDICATION ADMINISTRATIONS (MAR) ==="]
        for m in sorted(bundle.med_admins, key=lambda x: x.datetime)[:MAX_MED_ADMINS]:
            bits = [m.medication, m.dose or "", m.route, m.frequency or "", m.rate or ""]
            detail = " ".join(b for b in bits if b).strip()
            med_lines.append(f"- {m.datetime:%Y-%m-%d %H:%M}: {detail} ({m.status})")
        parts.append("\n".join(med_lines))

    if bundle.observations:
        obs_lines = ["=== LABS, VITALS & FLOWSHEET OBSERVATIONS ==="]
        for o in sorted(bundle.observations, key=lambda x: x.datetime)[:MAX_OBSERVATIONS]:
            unit = f" {o.unit}" if o.unit else ""
            dev = f" via {o.device}" if o.device else ""
            flag = f" [{o.flag}]" if o.flag else ""
            obs_lines.append(f"- {o.datetime:%Y-%m-%d %H:%M} [{o.kind}] {o.name}: {o.value}{unit}{dev}{flag}")
        parts.append("\n".join(obs_lines))

    # 6. Clinical notes (full text up to budget, most recent & key notes preserved)
    if bundle.documents:
        note_lines = ["=== CLINICAL NOTES (VERBATIM) ==="]
        used = 0
        for doc in sorted(bundle.documents, key=lambda d: d.datetime):
            header = f"\n--- {doc.doc_type} | {doc.author} ({doc.author_role}) | {doc.datetime:%Y-%m-%d %H:%M} ---\n"
            body = doc.text.strip()
            remaining = MAX_NOTES_CHARS - used
            if remaining <= 200:
                note_lines.append("\n[Additional older/later notes truncated due to context length limit.]")
                break
            chunk = header + body
            if len(chunk) > remaining:
                chunk = chunk[:remaining] + "\n[Note truncated]"
            note_lines.append(chunk)
            used += len(chunk)
        parts.append("\n".join(note_lines))

    docs_meta: dict[str, Any] = {"official": [], "payer": [], "payer_missing": False}

    # 7. Official medical necessity & payer-specific documentation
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
        if payer_docs:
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

    return "\n\n".join(parts), docs_meta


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
        context, docs_meta = build_patient_context(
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
    else:
        q = question.strip()
        if not q:
            raise ValueError("Enter a question or pick an AI action first.")
        custom_instr = str(cfg.get("custom_question_instructions", "")).strip()
        context, docs_meta = build_patient_context(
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
        "mode": mode,
        "title": title,
        "answer": cleaned,
        "unchecked": True,
        "model": client.model,
        "docs_used": docs_meta,
    }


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
