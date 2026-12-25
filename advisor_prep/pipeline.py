"""Gather once, check in code, show through two lenses (spec sections 3 and 6)."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import BaseModel, Field

from advisor_prep.classify import classify_facts
from advisor_prep.config import Settings, load_settings
from advisor_prep.grid import Grid, build_grid
from advisor_prep.lenses.brief import P2PBrief, SecondaryBrief, _query_facts, build_p2p, build_secondary
from advisor_prep.lenses.brief import _Facts as FactIndex
from advisor_prep.medicare_map import MedicareMap, build_medicare_map
from advisor_prep.models import (
    Category,
    ChartBundle,
    Fact,
    RawFact,
    RequestType,
    Section,
    Sentence,
    Violation,
)
from advisor_prep.payers import resolve_payer
from advisor_prep.rules.engine import CaseContext, RuleEngine
from advisor_prep.scores import Scores, compute_scores
from advisor_prep.timeline import hospital_day, midnights_passed


class Extractor(Protocol):
    name: str

    def extract(self, bundle: ChartBundle) -> list[RawFact]: ...


class Brief(BaseModel):
    built_at: datetime
    extractor: str
    build_seconds: float
    payer: str
    payer_type: str
    payer_folder: str | None
    request_type: RequestType
    facts: list[Fact]
    query_fact_ids: list[str] = Field(default_factory=list)
    rejections: list[Violation] = Field(default_factory=list)
    grid: Grid
    secondary: SecondaryBrief
    p2p: P2PBrief
    physician_dx: list[str] = Field(default_factory=list)
    physician_phrases: list[str] = Field(default_factory=list)
    extraction_errors: list[str] = Field(default_factory=list)
    gather_warnings: list[str] = Field(default_factory=list)
    scores: Scores = Field(default_factory=Scores)
    medicare_map: MedicareMap | None = None  # Medicare and Medicare Advantage only

    def fact(self, fact_id: str) -> Fact | None:
        return next((f for f in self.facts if f.fact_id == fact_id), None)

    def visible_facts(self) -> list[Fact]:
        hidden = set(self.query_fact_ids)
        return [f for f in self.facts if f.fact_id not in hidden]

    def context(self) -> CaseContext:
        from advisor_prep.models import PayerType

        return CaseContext(
            payer_type=PayerType(self.payer_type),
            physician_dx_terms=set(self.physician_dx),
            physician_phrases=set(self.physician_phrases),
            facts_by_id={f.fact_id: f for f in self.facts},
            grid_days=self.grid.days,
            unstable_days={f.hospital_day for f in self.facts if f.category == Category.VITAL_ACTED},
        )


def fact_id(raw: RawFact) -> str:
    key = "|".join([raw.source.kind, raw.source.ref_id, raw.category.value, raw.statement.lower(), raw.quote.lower()])
    return "F" + hashlib.sha1(key.encode()).hexdigest()[:10]


def finalize_facts(
    raws: list[RawFact],
    bundle: ChartBundle,
    engine: RuleEngine,
    settings: Settings,
    physician_dx: set[str],
    physician_phrases: set[str],
    now: datetime | None = None,
) -> tuple[list[Fact], list[Violation]]:
    """Pipeline steps 3 and 4: normalize time, then reject facts that break a rule."""
    enc = bundle.encounter
    end = (enc.discharge or now or datetime.now()) + timedelta(days=1)
    facts: dict[str, Fact] = {}
    rejections: list[Violation] = []
    window = timedelta(hours=settings.admission_window_hours)
    docs = bundle.docs_by_id()
    for raw in raws:
        when = raw.datetime or raw.source.datetime
        if when is None:
            rejections.append(Violation(rule=8, code="no_time", message="Fact has no date or time", item=raw.statement))
            continue
        # Events reported by the model must fall inside the stay; otherwise use the note time.
        if raw.datetime and raw.source.datetime and not (enc.arrival - timedelta(hours=12) <= raw.datetime <= end):
            when = raw.source.datetime
        day = hospital_day(when, enc.arrival)
        if day < 1:
            if when >= enc.arrival - timedelta(hours=12):
                day = 1
            else:
                rejections.append(
                    Violation(
                        rule=6,
                        code="before_arrival",
                        message="Fact is dated before arrival",
                        item=raw.statement,
                    )
                )
                continue
        problems = engine.check_raw_fact(raw, bundle, day, physician_dx, physician_phrases, docs)
        if problems:
            rejections.extend(problems)
            continue
        ev = dict(raw.exact_value)
        if raw.category == Category.TWO_MIDNIGHT:
            doc_time = raw.source.datetime or when
            if enc.admit_order_time is None:
                ev["timing"] = "unknown"
            else:
                ev["timing"] = "at_admission" if doc_time <= enc.admit_order_time + window else "later"
        f = Fact(
            fact_id=fact_id(raw),
            hospital_day=max(day, 1),
            midnights=midnights_passed(when, enc.arrival),
            datetime=when,
            category=raw.category,
            statement=raw.statement,
            exact_value=ev,
            source=raw.source,
            quote=raw.quote,
            extractor=raw.extractor,
        )
        facts.setdefault(f.fact_id, f)
    return sorted(facts.values(), key=lambda f: (f.datetime, f.fact_id)), rejections


def _check_sections(
    sections: list[Section],
    ctx: CaseContext,
    engine: RuleEngine,
    lens: str,
    rejections: list[Violation],
    exclude_ids: set[str],
) -> None:
    """Pipeline step 7: re-check every generated sentence; drop the ones that fail."""
    for sec in sections:
        kept: list[Sentence] = []
        for s in sec.sentences:
            if exclude_ids and set(s.fact_ids) & exclude_ids:
                rejections.append(
                    Violation(
                        rule=9,
                        code="query_item_elsewhere",
                        stage="text",
                        action="dropped",
                        message="Physician query item may not appear in other sections",
                        item=s.text,
                    )
                )
                continue
            problems = engine.check_sentence(s, ctx, lens)
            if problems:
                rejections.extend(problems)
                continue
            kept.append(s)
        sec.sentences = kept


def build_brief(
    bundle: ChartBundle,
    extractor: Extractor,
    request_type: RequestType,
    settings: Settings | None = None,
    engine: RuleEngine | None = None,
    now: datetime | None = None,
) -> Brief:
    t0 = time.monotonic()
    now = now or bundle.as_of
    settings = settings or load_settings()
    engine = engine or RuleEngine()
    payer = resolve_payer(bundle.coverage)
    physician_dx = engine.physician_dx_terms(bundle)
    physician_phrases = engine.physician_phrases(bundle)

    # 1-2. Gather (already done) and extract. Structured data needs no AI.
    from advisor_prep.extract.structured import structured_facts

    raws = structured_facts(bundle) + extractor.extract(bundle)

    # 3-4. Normalize time and check every fact.
    facts, rejections = finalize_facts(raws, bundle, engine, settings, physician_dx, physician_phrases, now)

    # Rule 5: two-midnight facts are only shown for Medicare and Medicare Advantage.
    if not payer.payer_type.two_midnight_applies:
        hidden = [f for f in facts if f.category == Category.TWO_MIDNIGHT]
        for f in hidden:
            rejections.append(
                Violation(
                    rule=5,
                    code="two_midnight_wrong_payer",
                    stage="fact",
                    action="hidden",
                    message=f"Two-midnight fact hidden for a {payer.payer_type.value} plan",
                    item=f.statement,
                )
            )
        facts = [f for f in facts if f.category != Category.TWO_MIDNIGHT]

    # 5. Classify against the hospital-only care list.
    doc_days: dict[int, str] = {}
    for d in bundle.documents:
        day = max(1, hospital_day(d.datetime, bundle.encounter.arrival))
        doc_days[day] = doc_days.get(day, "") + "\n" + d.text
    facts = classify_facts(facts, doc_text_by_day=doc_days)

    # Rule 9: possible physician query items appear nowhere else (not in the grid, search or lenses).
    query_ids = {f.fact_id for f in _query_facts(FactIndex(facts), physician_dx)}
    shown = [f for f in facts if f.fact_id not in query_ids]

    # 6. Day grid.
    grid = build_grid(shown, bundle.encounter, now)

    # 7. Lenses, then re-check all generated text.
    sec = build_secondary(
        facts,
        grid,
        bundle.encounter,
        payer.display,
        payer.payer_type,
        request_type,
        bundle.nurse_message,
        physician_dx,
        now,
    )
    p2p = build_p2p(shown, grid, bundle.encounter, payer.display, payer.payer_type, physician_dx)
    ctx = CaseContext(
        payer_type=payer.payer_type,
        physician_dx_terms=physician_dx,
        physician_phrases=physician_phrases,
        facts_by_id={f.fact_id: f for f in facts},
        grid_days=grid.days,
        unstable_days={f.hospital_day for f in facts if f.category == Category.VITAL_ACTED},
    )
    _check_sections(
        [s for s in sec.sections() if s.key != "physician_queries"],
        ctx,
        engine,
        "secondary",
        rejections,
        query_ids,
    )
    _check_sections([sec.physician_queries], ctx, engine, "secondary", rejections, set())
    _check_sections(p2p.sections(), ctx, engine, "p2p", rejections, query_ids)

    scores = compute_scores(bundle)
    mmap = build_medicare_map(bundle, shown, scores, payer.payer_type, settings.admission_window_hours, now)

    return Brief(
        built_at=datetime.now(),
        extractor=getattr(extractor, "name", "unknown"),
        build_seconds=round(time.monotonic() - t0, 3),
        payer=payer.display,
        payer_type=payer.payer_type.value,
        payer_folder=payer.folder,
        request_type=request_type,
        facts=facts,
        query_fact_ids=sorted(query_ids),
        rejections=rejections,
        grid=grid,
        secondary=sec,
        p2p=p2p,
        physician_dx=sorted(physician_dx),
        physician_phrases=sorted(physician_phrases),
        extraction_errors=list(getattr(extractor, "errors", [])),
        gather_warnings=list(bundle.gather_warnings),
        scores=scores,
        medicare_map=mmap,
    )
