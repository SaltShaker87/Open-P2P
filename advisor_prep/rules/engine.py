"""Rule engine (spec section 8). Rules are enforced here in code, never by asking the model.

Two entry points:
  check_raw_fact()   -> applied to every extracted fact before it is stored
  check_sentence()   -> applied to every generated sentence before it is shown

Every rejection is returned as a Violation so the pipeline can log it for the evaluation set.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from advisor_prep.config import rules_vocab
from advisor_prep.models import (
    Category,
    ChartBundle,
    Document,
    Fact,
    PayerType,
    RawFact,
    Sentence,
    Violation,
)
from advisor_prep.textutil import (
    contains_any,
    day_refs,
    find_quote,
    found_terms,
    numbers_in,
    strip_day_refs,
)

_DATE_TIME = re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b|\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b")


@dataclass
class CaseContext:
    """What the text rules need to know about the case."""

    payer_type: PayerType = PayerType.UNKNOWN
    physician_dx_terms: set[str] = field(default_factory=set)
    physician_phrases: set[str] = field(default_factory=set)
    facts_by_id: dict[str, Fact] = field(default_factory=dict)
    grid_days: set[int] = field(default_factory=set)
    unstable_days: set[int] = field(default_factory=set)


class RuleEngine:
    def __init__(self, vocab: dict[str, Any] | None = None):
        v = vocab or rules_vocab()
        self.v = v
        self.banned = [p.lower() for p in v.get("banned_phrases", [])]
        self.dramatic = [p.lower() for p in v.get("dramatic_adjectives", [])]
        self.physician_only = [p.lower() for p in v.get("physician_only_phrases", [])]
        self.criteria_sets = [p.lower() for p in v.get("criteria_sets", [])]
        self.criteria_verbs = [p.lower() for p in v.get("criteria_verbs", [])]
        self.dx_roles = set(v.get("diagnosis_author_roles", ["physician"]))
        self.dx_terms = [t.lower() for t in v.get("diagnosis_terms", [])]
        self.negation = v.get("negation_cues", [])
        self.continuous_words = v.get("continuous_words", [])
        self.bolus_words = v.get("bolus_words", [])
        self.two_mn = v.get("two_midnight_phrases", [])
        self.unstable = v.get("unstable_vital_phrases", [])
        self.status_patterns = [re.compile(p, re.I) for p in v.get("status_recommendation_patterns", [])]

    # ------------------------------------------------------------ case context

    def physician_dx_terms(self, bundle: ChartBundle) -> set[str]:
        terms: set[str] = set()
        for d in bundle.documents:
            if d.author_role in self.dx_roles:
                terms |= found_terms(d.text, self.dx_terms, self.negation)
        # A documented specific term also documents the general term inside it
        # ("acute on chronic systolic heart failure" documents "heart failure").
        terms |= {t for t in self.dx_terms if any(t != big and contains_any(big, [t]) for big in terms)}
        return terms

    def physician_phrases(self, bundle: ChartBundle) -> set[str]:
        out = set()
        for d in bundle.documents:
            if d.author_role in self.dx_roles:
                for p in self.physician_only:
                    if contains_any(d.text, [p]):
                        out.add(p)
        return out

    def dx_in(self, text: str) -> set[str]:
        return found_terms(text, self.dx_terms, self.negation)

    def dx_mentions(self, text: str) -> set[str]:
        """Diagnosis words present at all, negated or not (used for generated text)."""
        return found_terms(text, self.dx_terms)

    # ------------------------------------------------------------ shared word rules

    def _word_rules(self, text: str, physician_phrases: set[str]) -> list[tuple[int, str, str]]:
        """Rules 1, 2 (and the physician-only phrase part of rule 2)."""
        out: list[tuple[int, str, str]] = []
        low = text.lower()
        if self._criteria_claim(low):
            out.append((1, "criteria_met", "States or implies a criteria set is met or not met"))
        for p in self.banned:
            if contains_any(low, [p]):
                out.append((2, "banned_phrase", f'Banned phrase "{p}"'))
        for p in self.dramatic:
            if contains_any(low, [p]):
                out.append((2, "dramatic_adjective", f'Dramatic adjective "{p}"'))
        for p in self.physician_only:
            if contains_any(low, [p]) and p not in physician_phrases:
                out.append((2, "physician_only_phrase", f'"{p}" used but no physician documented it'))
        return out

    def _criteria_claim(self, low: str) -> bool:
        if not contains_any(low, self.criteria_sets):
            return False
        return contains_any(low, self.criteria_verbs)

    # ------------------------------------------------------------ fact rules

    def check_raw_fact(
        self,
        raw: RawFact,
        bundle: ChartBundle,
        computed_day: int,
        physician_dx: set[str],
        physician_phrases: set[str],
        docs: dict[str, Document] | None = None,
    ) -> list[Violation]:
        """Return violations. Any violation means the fact is rejected.

        docs is bundle.docs_by_id(), for callers that check many facts.
        """
        v: list[Violation] = []
        stmt = raw.statement
        item = f"{raw.statement} | quote: {raw.quote}"

        def add(rule: int, code: str, msg: str) -> None:
            v.append(Violation(rule=rule, code=code, message=msg, item=item, stage="fact"))

        # Rule 8: every fact has a source, and the quote must be verbatim in it.
        if not raw.quote.strip():
            add(8, "no_quote", "Fact has no quoted source sentence")
        elif raw.source.kind == "note":
            doc = docs.get(raw.source.ref_id) if docs is not None else bundle.doc(raw.source.ref_id)
            if doc is None:
                add(8, "unknown_source", f"Source document {raw.source.ref_id} not in chart")
            elif find_quote(raw.quote, doc.text) is None:
                add(8, "quote_not_verbatim", "Quote does not appear word for word in the source document")
        elif raw.extractor != "structured":
            add(8, "unverifiable_source", "Only code may create facts from structured records")

        if not stmt.strip():
            add(8, "empty_statement", "Fact has no statement")
            return v

        for rule, code, msg in self._word_rules(stmt, physician_phrases):
            add(rule, code, msg)

        # Rule 3: no diagnosis unless a physician documented it; never upgrade a symptom.
        stmt_dx = self.dx_mentions(stmt)
        quote_dx = self.dx_in(raw.quote)
        upgraded = {t for t in stmt_dx if t not in quote_dx}
        if upgraded:
            add(
                3,
                "diagnosis_not_in_quote",
                f"Diagnosis not in the quoted sentence: {', '.join(sorted(upgraded))}",
            )
        undocumented = {t for t in stmt_dx if t not in physician_dx}
        if undocumented and not upgraded:
            add(3, "diagnosis_not_physician", f"No physician documented: {', '.join(sorted(undocumented))}")
        if raw.category == Category.DIAGNOSIS:
            if (raw.source.author_role or "") not in self.dx_roles:
                add(3, "diagnosis_wrong_author", "Diagnosis facts must come from a physician-authored note")
            if not quote_dx:
                add(3, "diagnosis_missing", "Quoted sentence contains no documented diagnosis")

        # Rule 4: infusion/drip only for continuous; keep fluid type and rate.
        ev = raw.exact_value
        if contains_any(stmt, self.continuous_words) and not ev.get("continuous"):
            add(4, "infusion_not_continuous", "Infusion/drip wording for a non-continuous administration")
        if contains_any(stmt, self.bolus_words) and ev.get("fluid_kind") != "bolus":
            add(4, "bolus_not_bolus", "Resuscitation/bolus wording for fluid that was not a bolus")
        if ev.get("fluid_kind") == "maintenance" and ev.get("rate"):
            rate_nums = numbers_in(str(ev["rate"]))
            if not rate_nums <= numbers_in(stmt):
                add(4, "fluid_rate_missing", "Fluid statement must keep the exact rate")

        # Rule 8 (exact values): every number in the statement must be in the source.
        stmt_nums = numbers_in(_DATE_TIME.sub(" ", strip_day_refs(stmt)))
        src_nums = numbers_in(raw.quote) | numbers_in(" ".join(str(x) for x in ev.values()))
        missing = stmt_nums - src_nums
        if missing:
            add(8, "number_not_in_source", f"Number(s) not in the source: {', '.join(sorted(missing))}")

        # Rule 6: day numbers come from the code's timeline, never from the extractor.
        days = day_refs(stmt)
        if any(d != computed_day for d in days):
            add(6, "day_mismatch", f"Statement says day {days}, timeline says day {computed_day}")

        # Rule 7: "unstable vital signs" only for vitals that were acted upon.
        if contains_any(stmt, self.unstable) and raw.category != Category.VITAL_ACTED:
            add(7, "unstable_without_action", "Unstable vital signs claimed but not an acted-on vital sign")

        return v

    # ------------------------------------------------------------ text rules

    def check_sentence(self, s: Sentence, ctx: CaseContext, lens: str) -> list[Violation]:
        """lens: secondary / p2p / comment / note / free."""
        v: list[Violation] = []
        text = s.text

        def add(rule: int, code: str, msg: str) -> None:
            v.append(Violation(rule=rule, code=code, message=msg, item=text, stage="text", action="dropped"))

        for rule, code, msg in self._word_rules(text, ctx.physician_phrases):
            add(rule, code, msg)

        facts = [ctx.facts_by_id[f] for f in s.fact_ids if f in ctx.facts_by_id]
        unknown = [f for f in s.fact_ids if f not in ctx.facts_by_id]

        free = lens.startswith("free")
        all_facts = list(ctx.facts_by_id.values())

        # Rule 8: unsourced statements are dropped.
        if unknown:
            add(8, "unknown_fact", f"Cites facts that do not exist: {', '.join(unknown)}")
        if not s.fact_ids and not free:
            if not s.framing:
                add(8, "unsourced", "Sentence has no source fact")
            elif numbers_in(_DATE_TIME.sub(" ", strip_day_refs(text))) or self.dx_mentions(text):
                add(8, "framing_with_content", "Framing sentence contains clinical content without a source")

        # Rule 3: diagnoses only if a physician documented them.
        bad_dx = {t for t in self.dx_mentions(text) if t not in ctx.physician_dx_terms}
        if bad_dx:
            add(3, "diagnosis_not_physician", f"No physician documented: {', '.join(sorted(bad_dx))}")

        # Rule 4: infusion/drip and bolus/resuscitation wording must match the cited facts.
        # For outside text with no citations, check against the whole case.
        pool = all_facts if free else facts
        checkable = bool(pool) or not free
        if (
            checkable
            and contains_any(text, self.continuous_words)
            and not any(f.exact_value.get("continuous") for f in pool)
        ):
            add(4, "infusion_not_continuous", "Infusion/drip wording without a continuous administration")
        if (
            checkable
            and contains_any(text, self.bolus_words)
            and not any(f.exact_value.get("fluid_kind") == "bolus" for f in pool)
        ):
            add(4, "bolus_not_bolus", "Resuscitation/bolus wording without a documented bolus")

        # Rule 5: two-midnight content only for Medicare and Medicare Advantage.
        if contains_any(text, self.two_mn) and not ctx.payer_type.two_midnight_applies:
            add(5, "two_midnight_wrong_payer", f"Two-midnight content for a {ctx.payer_type.value} plan")

        # Rule 6: every day number must match the grid (and the cited facts).
        days = day_refs(text)
        if days:
            if ctx.grid_days and any(d not in ctx.grid_days for d in days):
                add(6, "day_not_in_grid", f"Day {days} is not in the day grid")
            elif facts and not free:
                fact_days = {f.hospital_day for f in facts}
                if any(d not in fact_days for d in days):
                    add(6, "day_mismatch", f"Says day {days}; cited facts are on day {sorted(fact_days)}")

        # Rule 7: unstable vital signs only on days with abnormal vitals that were acted upon.
        if contains_any(text, self.unstable):
            fact_days = {f.hospital_day for f in facts} or set(days)
            if not (fact_days & ctx.unstable_days):
                add(7, "unstable_without_action", "Unstable vital signs on a day without an acted-on vital")

        # Rule 8: numbers must come from the cited facts.
        if facts and not free:
            nums = numbers_in(_DATE_TIME.sub(" ", strip_day_refs(text)))
            src = set()
            for f in facts:
                src |= numbers_in(f.statement) | numbers_in(f.quote)
                src |= numbers_in(" ".join(str(x) for x in f.exact_value.values()))
                src.add(str(f.hospital_day))
                src.add(str(f.midnights))
            missing = nums - src
            if missing:
                add(8, "number_not_in_source", f"Number(s) not in cited facts: {', '.join(sorted(missing))}")

        # Rule 10: the secondary review lens never recommends a status.
        if lens in ("secondary", "note", "free_secondary"):
            for pat in self.status_patterns:
                if pat.search(text):
                    add(10, "status_recommendation", "Secondary review text recommends a status")
                    break

        return v

    def check_free_text(self, text: str, ctx: CaseContext, secondary: bool = False) -> list[Violation]:
        """Check text written outside the app (e.g. a Heidi note) or an unchecked AI answer."""
        from advisor_prep.textutil import split_sentences

        out: list[Violation] = []
        lens = "free_secondary" if secondary else "free"
        for _, _, sent in split_sentences(text):
            out.extend(self.check_sentence(Sentence(text=sent), ctx, lens))
        return out
