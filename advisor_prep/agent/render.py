"""Plain-text brief and talking points from a checked brief.

Every clinical sentence comes from the existing lenses. A security note is added
when a chart contains instruction-like text. The pages say decision support only.
"""

from __future__ import annotations

from advisor_prep.lenses.brief import P2PBrief
from advisor_prep.models import Section
from advisor_prep.pipeline import Brief

BANNER = (
    "Decision support only. This chart is synthetic. "
    "The app does not decide inpatient versus observation, and it does not use InterQual or MCG."
)


def render_brief(brief: Brief, security: list[dict[str, object]]) -> str:
    lines = [
        "# Advisor Prep brief",
        "",
        BANNER,
        "",
        f"Payer: {brief.payer} ({brief.payer_type})",
        f"Request: {brief.secondary.header.request_type_label}",
        f"Hospital day: {brief.secondary.header.hospital_day}. Midnights passed: {brief.secondary.header.midnights}.",
        "",
    ]
    message = brief.secondary.header.nurse_message.strip()
    if message:
        lines.extend(["## Review request", "", message, ""])
    for section in brief.secondary.sections():
        lines.extend(_section(section))
    lines.extend(_p2p(brief.p2p))
    lines.extend(_security(security))
    lines.append(BANNER)
    lines.append("")
    return "\n".join(lines)


def render_talking_points(brief: Brief, security: list[dict[str, object]]) -> str:
    lines = [
        "# Talking points",
        "",
        BANNER,
        "",
        "Use these as a phone outline. Say only what the chart documents.",
        "",
    ]
    lines.extend(_section(brief.p2p.opening))
    if brief.p2p.weak_days:
        lines.extend(["## Days that are not clearly hospital-only", ""])
        for row in brief.p2p.weak_days:
            challenge = row.get("challenge") or "no extra challenge noted"
            lines.append(f"- Day {row.get('day')} is {row.get('rating')}: {challenge}")
        lines.append("")
    compare = brief.p2p.day_before_discharge
    if compare.changes.sentences:
        lines.extend(_section(compare.changes))
    if brief.p2p.payer_panel.sentences:
        lines.extend(_section(brief.p2p.payer_panel))
    if brief.medicare_map is not None:
        lines.extend(
            [
                "## Two-midnight documentation",
                "",
                "The map describes what the chart documents. It does not say a Medicare rule is met.",
                "",
            ]
        )
        for item in brief.medicare_map.items:
            if item.id in ("expectation_at_admission", "expectation_later", "inpatient_order"):
                lines.append(f"- {item.title}: {item.status_label}")
        lines.append("")
    lines.extend(_security(security))
    lines.append(BANNER)
    lines.append("")
    return "\n".join(lines)


def _p2p(p2p: P2PBrief) -> list[str]:
    lines = ["# Peer-to-peer outline", ""]
    lines.extend(_section(p2p.opening))
    return lines


def _section(section: Section) -> list[str]:
    if not section.sentences:
        return []
    title = section.title.strip() or section.key
    lines = [f"## {title}", ""]
    for sentence in section.sentences:
        lines.append(f"- {sentence.text}")
    lines.append("")
    return lines


def _security(security: list[dict[str, object]]) -> list[str]:
    if not security:
        return []
    lines = ["## Security", ""]
    for note in security:
        lines.append(str(note.get("line") or ""))
        detail = str(note.get("detail") or "").strip()
        if detail:
            lines.append(detail)
        lines.append("")
    return lines
