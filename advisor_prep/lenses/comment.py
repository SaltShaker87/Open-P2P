"""PA comment (Epic one-line box) and full secondary review note. Built only after the advisor picks."""

from __future__ import annotations

from datetime import datetime

from advisor_prep.config import CONFIG_DIR, decisions_config
from advisor_prep.lenses.brief import S, _line_core, _strong_items
from advisor_prep.models import Sentence
from advisor_prep.pipeline import Brief
from advisor_prep.rules.engine import RuleEngine

LOWER_DECISIONS = {"observation", "outpatient", "accept denial", "emergency", "extended recovery"}

_ABBREV = [
    ("Oxygen ", "O2 "),
    (" by nasal cannula", " NC"),
    (" (maintenance rate)", ""),
    ("Normal saline", "NS"),
    ("Lactated Ringer's", "LR"),
]


def _short(text: str) -> str:
    out = _line_core(text)
    for a, b in _ABBREV:
        out = out.replace(a, b)
    return out


def pa_comment(brief: Brief, decision: str, advisor: str, engine: RuleEngine | None = None) -> tuple[str, list[str]]:
    """Return (comment, cited fact ids). The comment states the advisor's decision, never the app's."""
    engine = engine or RuleEngine()
    max_chars = int(decisions_config().get("pa_comment_max_chars", 250))
    head = f"PA 2nd review: {decision}."
    tail = f" -{advisor}" if advisor else ""
    ctx = brief.context()
    # The comment documents the advisor's pick: hospital-level decisions cite the latest strong days,
    # lower-level decisions cite the days without hospital-only care.
    lower = decision.lower() in LOWER_DECISIONS
    pieces: list[Sentence] = []
    if not lower:
        for row in [r for r in brief.grid.rows if r.rating == "strong"][-3:]:
            items = _strong_items(row)[:2]
            txt = f"D{row.day} " + ", ".join(_short(i.lines[0].text) for i in items) + "."
            pieces.append(S(txt, *[fid for i in items for fid in i.lines[0].fact_ids]))
    else:
        for row in [r for r in brief.grid.rows if r.rating in ("weak", "moderate")]:
            lower_items = row.lower[:1]
            extra = f" {_short(lower_items[0].lines[0].text)}." if lower_items else ""
            ids = lower_items[0].lines[0].fact_ids if lower_items else []
            text = f"D{row.day} no hospital-only care.{extra}"
            pieces.append(S(text, *ids) if ids else Sentence(text=text, framing=True))
    body: list[str] = []
    cited: list[str] = []
    budget = max_chars - len(head) - len(tail)
    for p in sorted(pieces, key=lambda s: _day_of(s.text)):
        if engine.check_sentence(p, ctx, "comment"):
            continue
        if len(" ".join([*body, p.text])) + 1 > budget:
            continue
        body.append(p.text)
        cited.extend(p.fact_ids)
    comment = " ".join([head, *body]).strip() + tail
    return comment[:max_chars], cited


def _day_of(text: str) -> int:
    try:
        return int(text.split()[0].lstrip("D"))
    except ValueError:
        return 0


def _render(sentences: list[Sentence]) -> str:
    return "\n".join(f"- {s.text}" for s in sentences) or "- None documented."


def full_note(brief: Brief, decision: str, advisor: str) -> str:
    tpl_path = CONFIG_DIR / "templates" / "secondary_review_note.txt"
    tpl = tpl_path.read_text()
    sec = brief.secondary
    grid_lines = "\n".join(
        f"- Day {r.day} ({r.date:%m/%d}) {r.rating.upper()}: "
        + ("; ".join(_line_core(i.lines[0].text) for i in r.inpatient) or "no hospital-only care documented")
        for r in brief.grid.rows
    )
    values = {
        "date": datetime.now().strftime("%m/%d/%Y"),
        "advisor": advisor,
        "decision": decision,
        "request_type": sec.header.request_type_label,
        "payer": f"{brief.payer} ({brief.payer_type.replace('_', ' ')})",
        "nurse_message": sec.header.nurse_message or "(none)",
        "hospital_day": str(sec.header.hospital_day),
        "midnights": str(sec.header.midnights),
        "day_grid": grid_lines,
        "supporting_inpatient": _render(sec.supporting_inpatient.sentences),
        "supporting_lower": _render(sec.supporting_lower.sentences),
        "diagnoses": _render(sec.diagnoses.sentences),
        "discharge": _render(sec.discharge.sentences),
        "gaps": _render(sec.documentation_gaps.sentences),
        "questions": _render(sec.questions_for_attending.sentences),
    }
    for k, v in values.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


def decision_options() -> list[str]:
    return list(decisions_config().get("decisions", []))
