"""The fast paths against the algorithms they replaced, on many random inputs.

The old_* functions are copied from commit 1ca82e7 (only renamed; term_pattern memoised so the test stays
quick). Do not "improve" them: they are the reference. If a rule is changed on purpose, change both.
"""

from __future__ import annotations

import functools
import random
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from advisor_prep.agent.wording import _CARE
from advisor_prep.classify import _fact_text, _own_text, _value_match, classify_facts
from advisor_prep.config import care_items, rules_vocab
from advisor_prep.extract.heuristic import ALL_MEDS
from advisor_prep.extract.structured import (
    LAB_ACTIONS,
    PRESSORS,
    RATE_CONTROL,
    _admins_within,
    _o2_flow,
    _Timeline,
    obs_fact,
)
from advisor_prep.models import (
    Category,
    ChartBundle,
    Direction,
    Document,
    Encounter,
    Fact,
    MedAdmin,
    Observation,
    Patient,
    SourceRef,
    Strength,
)
from advisor_prep.scores import (
    MIN_NEWS2_VITALS,
    NEWS2_LABELS,
    NEWS2_PARAMS,
    VITAL_SET_WINDOW,
    DayScore,
    ScoreComponent,
    _consciousness_points,
    _fmt,
    _num,
    _on_oxygen,
    _temp_c,
    news2_band,
    news2_by_day,
    news2_points,
)
from advisor_prep.textutil import contains_term, found_terms, prefix_match
from advisor_prep.timeline import hospital_day

# ---------------------------------------------------------------- the old algorithms


@functools.cache  # only so the oracle is quick; compiles the same pattern
def old_term_pattern(term: str) -> re.Pattern[str]:
    escaped = re.escape(term.lower()).replace(r"\ ", r"\s+")
    left = r"(?<![a-z0-9])" if term[:1].isalnum() else ""
    right = r"(?![a-z0-9])" if term[-1:].isalnum() else ""
    return re.compile(left + escaped + right, re.IGNORECASE)


def old_contains_term(text: str, term: str) -> bool:
    return bool(old_term_pattern(term).search(text))


def old_found_terms(text: str, terms: Iterable[str], negation_cues: Iterable[str] = ()) -> set[str]:
    """Return terms present in text. Longer terms win; negated mentions are skipped."""
    low = text.lower()
    taken: list[tuple[int, int]] = []
    out: set[str] = set()
    cues = sorted({c.lower() for c in negation_cues}, key=len, reverse=True)
    for term in sorted({t.lower() for t in terms}, key=len, reverse=True):
        for m in old_term_pattern(term).finditer(low):
            s, e = m.span()
            if any(s < te and e > ts for ts, te in taken):
                continue
            taken.append((s, e))
            if cues and old_negated(low, s, cues):
                continue
            out.add(term)
    return out


def old_negated(low: str, start: int, cues: list[str]) -> bool:
    # Look back within the same clause (up to 6 words).
    window = low[max(0, start - 60) : start]
    window = re.split(r"[.;:\n]|\bbut\b|\bwith\b", window)[-1]
    words = window.split()[-6:]
    tail = " ".join(words)
    for cue in cues:
        if cue == "?":
            if "?" in tail:
                return True
            continue
        if re.search(r"(?<![a-z])" + re.escape(cue) + r"(?![a-z])", tail):
            return True
    return False


def old_admins_within(bundle: ChartBundle, start: datetime, hours: float, words: list[str]) -> list[MedAdmin]:
    end = start + timedelta(hours=hours)
    out = []
    for a in bundle.med_admins:
        if start - timedelta(minutes=30) <= a.datetime <= end:
            hay = f"{a.medication} {a.fluid_kind or ''} {a.dose or ''}".lower()
            if any(w in hay for w in words):
                out.append(a)
    return out


def old_o2_rows(bundle: ChartBundle) -> list[Observation]:
    return sorted((o for o in bundle.observations if o.kind == "o2"), key=lambda o: o.datetime)


def old_news2_by_day(bundle: ChartBundle) -> list[DayScore]:
    arrival = bundle.encounter.arrival
    obs = sorted(bundle.observations, key=lambda o: (o.datetime, o.obs_id))
    by_kind: dict[str, list[Observation]] = {k: [] for k in ("rr", "spo2", "o2", "fio2", "sbp", "hr", "temp", "avpu")}
    for o in obs:
        if o.kind in by_kind:
            by_kind[o.kind].append(o)
    anchors = sorted({o.datetime for k in ("rr", "spo2", "sbp", "hr", "temp") for o in by_kind[k]})
    best: dict[int, DayScore] = {}
    for at in anchors:
        comps: list[ScoreComponent] = []
        for param in NEWS2_PARAMS:
            name = NEWS2_LABELS[param]
            if param == "o2":
                rows = sorted(
                    (o for o in by_kind["o2"] + by_kind["fio2"] if o.datetime <= at), key=lambda o: o.datetime
                )
                if not rows:
                    comps.append(ScoreComponent(name=name, value="not charted"))
                    continue
                last = rows[-1]
                on = _on_oxygen(last)
                comps.append(
                    ScoreComponent(
                        name=name,
                        value="on oxygen" if on else "room air",
                        points=2 if on else 0,
                        obs_id=last.obs_id,
                    )
                )
                continue
            kind = "avpu" if param == "consciousness" else param
            rows = [o for o in by_kind[kind] if at - VITAL_SET_WINDOW <= o.datetime <= at]
            if not rows:
                comps.append(ScoreComponent(name=name, value="not charted"))
                continue
            last = rows[-1]
            if param == "consciousness":
                pts = _consciousness_points(last)
                comps.append(ScoreComponent(name=name, value=last.value, points=pts, obs_id=last.obs_id))
                continue
            v = _temp_c(last) if param == "temp" else _num(last.value)
            if v is None:
                comps.append(ScoreComponent(name=name, value="not charted"))
                continue
            shown = f"{_fmt(v)}%" if param == "spo2" else (f"{_fmt(v)} C" if param == "temp" else _fmt(v))
            comps.append(ScoreComponent(name=name, value=shown, points=news2_points(param, v), obs_id=last.obs_id))
        charted = [c for c in comps if c.points is not None]
        vitals = [c for c in charted if c.name not in ("Air or oxygen", "Consciousness")]
        if len(vitals) < MIN_NEWS2_VITALS:
            continue
        total = sum(c.points or 0 for c in charted)
        complete = len(charted) == len(NEWS2_PARAMS)
        any_three = any(c.points == 3 for c in charted)
        day = max(1, hospital_day(at, arrival))
        ds = DayScore(
            day=day,
            kind="news2",
            value=total,
            complete=complete,
            label=f"NEWS2 {'' if complete else '≥ '}{total}",
            band=news2_band(total, complete, any_three),
            at=at,
            components=comps,
        )
        cur = best.get(day)
        if cur is None or (ds.value, ds.complete) > (cur.value, cur.complete):
            best[day] = ds
    return [best[d] for d in sorted(best)]


def old_matches(item: dict[str, Any], f: Fact, case_text: str) -> bool:
    if f.category.value not in item.get("categories", []):
        return False
    if "route" in item and str(f.exact_value.get("route", "")).upper() != str(item["route"]).upper():
        return False
    if "continuous" in item and bool(f.exact_value.get("continuous")) != bool(item["continuous"]):
        return False
    if "value" in item and not _value_match(f, item["value"]):
        return False
    terms = item.get("terms")
    if terms and not prefix_match(_own_text(f), [str(t) for t in terms]):
        return False
    req = item.get("requires_case_terms")
    return not (req and not prefix_match(case_text, [str(t) for t in req]))


def old_classify_facts(
    facts: list[Fact],
    items: list[dict[str, Any]] | None = None,
    doc_text_by_day: dict[int, str] | None = None,
) -> list[Fact]:
    """doc_text_by_day: full note text per hospital day, so context words that are not facts themselves
    (for example "candidate for OPAT") still count for the context rules."""
    items = items if items is not None else care_items()
    doc_text_by_day = doc_text_by_day or {}
    case_text = (" ".join(_fact_text(f) for f in facts) + " " + " ".join(doc_text_by_day.values())).lower()
    by_day: dict[int, list[str]] = defaultdict(list)
    for f in facts:
        by_day[f.hospital_day].append(_fact_text(f).lower())
    for d, t in doc_text_by_day.items():
        by_day[d].append(t.lower())

    def text_through(day: int) -> str:
        return " ".join(t for d, ts in by_day.items() if d <= day for t in ts)

    out = []
    for f in facts:
        f = f.model_copy()
        f.loc_link = f.loc_label = f.challenge = f.note = None
        f.strength, f.direction = Strength.NONE, Direction.NEUTRAL
        for item in items:
            if not old_matches(item, f, case_text):
                continue
            strength = item.get("strength", "none")
            if strength == "lower":
                f.strength, f.direction = Strength.NONE, Direction.LOWER
            else:
                f.strength = Strength(strength)
                if item.get("strong_if_value") and _value_match(f, item["strong_if_value"]):
                    f.strength = Strength.STRONG
                elif item.get("weak_unless_value") and not _value_match(f, item["weak_unless_value"]):
                    f.strength = Strength.WEAK
                weaken = item.get("weak_if_terms_on_or_before_day")
                if weaken and f.strength != Strength.WEAK and prefix_match(text_through(f.hospital_day), weaken):
                    f.strength = Strength.WEAK
                f.direction = Direction.INPATIENT
            f.loc_link = item["id"]
            f.loc_label = item.get("label", item["id"])
            f.challenge = item.get("challenge")
            f.note = item.get("note")
            break
        out.append(f)
    return out


# ---------------------------------------------------------------- random text and terms

T0 = datetime(2025, 1, 5, 12, 0)


def _strings(value: Any) -> list[str]:
    """Every string anywhere inside a config value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for v in value for s in _strings(v)] if isinstance(value, list) else []


def _term_lists() -> dict[str, list[str]]:
    vocab = {k: _strings(v) for k, v in rules_vocab().items() if k != "status_recommendation_patterns"}
    items = care_items()
    return {
        **{k: v for k, v in vocab.items() if v},
        "care_items": [str(t) for i in items for t in i.get("terms", [])],
        "meds": list(ALL_MEDS),
        "wording": [w for c in _CARE for w in [*c.said, *c.shown_by]],
        "odd": ["°c", "ménière", "straße", "dr. ünal", "\u017fepsis", "i\u0307v", "?", "c. diff", "o2 ", " iv", ""],
    }


# Letters that change under case folding, each swapped in for the ASCII letter it can be confused with.
SWAPS = {
    "s": ["\u017f", "\u00df", "S"],
    "i": ["\u0130", "\u0131", "I"],
    "k": ["\u212a", "K"],
    "a": ["\u00e1", "a\u0301", "A"],
    "e": ["\u00e9", "e\u0301", "E"],
}
FILLER = ["patient", "no", "not", "denies", "rule out", "with", "but", "the", "2 L", "38.5 °C", "Straße", "naïve"]
GLUE = [" ", " ", " ", " ", "  ", "\n", "\t", "\u00a0", ". ", "; ", ", ", ": ", "?", "-", "/", "(", ")", "", "x", "3"]


def _mangle(r: random.Random, word: str) -> str:
    style = r.random()
    if style < 0.35:
        return word
    if style < 0.5:
        return word.upper()
    if style < 0.6:
        return word.title()
    if style < 0.65:
        return word[:-1]  # a near miss
    if style < 0.7:
        return word.replace(" ", r.choice(["\n", "  ", "\t", "-", ""]))
    return "".join(r.choice(SWAPS[c]) if c in SWAPS and r.random() < 0.4 else c for c in word)


def _text(r: random.Random, terms: list[str]) -> str:
    parts = []
    for _ in range(r.randrange(0, 9)):
        parts += [_mangle(r, r.choice(terms if r.random() < 0.6 else FILLER)), r.choice(GLUE)]
    return "".join(parts)


def test_term_matching_equals_the_unfiltered_regex() -> None:
    r = random.Random(1)
    lists = _term_lists()
    everything = [t for terms in lists.values() for t in terms]
    cues = lists["negation_cues"]
    hits = 0
    for case in range(4000):
        pool = lists[r.choice(sorted(lists))]
        terms = r.sample(pool, min(len(pool), r.randrange(1, 12))) + r.sample(everything, 3)
        if case % 4 == 0:  # names written by the agent need not be lower-case or ASCII
            terms.append(_mangle(r, r.choice(terms)))
        text = _text(r, terms)
        for term in terms:
            want = old_contains_term(text, term)
            assert contains_term(text, term) == want, (text, term)
            hits += want
        for negation in ((), cues):
            want_found = old_found_terms(text, terms, negation)
            assert found_terms(text, terms, negation) == want_found, (text, terms, bool(negation))
    assert hits > 2000  # the random text really does contain the terms


# ---------------------------------------------------------------- random timelines

# Offsets that pile up ties and land on, or one microsecond either side of, every window edge.
EDGES = [timedelta(minutes=m) for m in (-60, -30, 0, 30, 60, 120, 180, 480)]
OFFSETS = [e + timedelta(microseconds=d) for e in EDGES for d in (-1, 0, 0, 0, 1)]


def _when(r: random.Random) -> datetime:
    day = timedelta(days=r.choice([0, 0, 0, 1, 2]))
    jitter = timedelta(minutes=r.randrange(-600, 600)) if r.random() < 0.2 else timedelta()
    return T0 + day + r.choice(OFFSETS) + jitter


VALUES = {
    "rr": ["8", "16", "22", "30", "n/a"],
    "spo2": ["85", "89", "94", "99", "--"],
    "o2": ["0", "2", "4", "6", "high"],
    "fio2": ["21", "0.4", "60", "x"],
    "sbp": ["80", "95", "120", "230"],
    "hr": ["40", "80", "125", "140"],
    "temp": ["35", "37", "39.5", "101.3"],
    "avpu": ["alert", "voice", "A", "odd"],
    "dbp": ["70"],
}


def _timeline(r: random.Random) -> ChartBundle:
    # Half the charts carry every kind, so windows are often full; the rest have gaps.
    kinds = sorted(VALUES) if r.random() < 0.5 else r.sample(sorted(VALUES), r.randrange(1, len(VALUES) + 1))
    obs = []
    for i in range(r.choice([0, 1, 3, 8, 20, 40, 80, 80])):
        kind = r.choice(kinds)
        device = r.choice([None, "nasal cannula", "Room air", "ra"]) if kind == "o2" else None
        obs.append(
            Observation(
                obs_id=f"o{r.randrange(100)}-{i}",
                kind=kind,
                name=kind,
                value=r.choice(VALUES[kind]),
                device=device,
                datetime=_when(r),
            )
        )
    meds = [
        MedAdmin(
            admin_id=f"m{i}",
            medication=r.choice(["Norepinephrine", "Metoprolol", "Normal saline", "Aspirin", "Insulin"]),
            dose=r.choice([None, "500 mL bolus"]),
            fluid_kind=r.choice([None, "bolus"]),
            route=r.choice(["IV", "PO"]),
            datetime=_when(r),
        )
        for i in range(r.choice([0, 1, 4, 12]))
    ]
    r.shuffle(obs)
    r.shuffle(meds)
    return ChartBundle(
        source="synthetic",
        patient=Patient(name="Test", mrn="m"),
        encounter=Encounter(encounter_id="e", arrival=T0 - timedelta(hours=6)),
        observations=obs,
        med_admins=meds,
    )


def test_timeline_lookups_equal_full_scans() -> None:
    r = random.Random(2)
    words = [["bolus", *PRESSORS], RATE_CONTROL, LAB_ACTIONS["glucose"], []]
    for _ in range(1500):
        b = _timeline(r)
        tl = _Timeline(b)
        assert tl.o2 == old_o2_rows(b)
        for _ in range(6):
            start, hours, w = _when(r), r.choice([0, 2, 3, 8]), r.choice(words)
            assert _admins_within(tl, start, hours, w) == old_admins_within(b, start, hours, w)


def test_oxygen_response_equals_full_scan() -> None:
    r = random.Random(3)
    checked = 0
    for _ in range(1500):
        b = _timeline(r)
        low = Observation(obs_id="low", kind="spo2", name="SpO2", value="85", datetime=_when(r))
        near = [
            Observation(
                obs_id=f"near{i}",
                kind="o2",
                name="O2",
                value=r.choice(VALUES["o2"]),
                datetime=low.datetime + r.choice(OFFSETS),
            )
            for i in range(r.randrange(0, 4))
        ]
        b = b.model_copy(update={"observations": r.sample(b.observations + near, len(b.observations) + len(near))})
        prior = [x for x in old_o2_rows(b) if x.datetime <= low.datetime]
        before = _o2_flow(prior[-1]) if prior else 0.0
        end = low.datetime + timedelta(hours=2)
        after = [x for x in old_o2_rows(b) if low.datetime < x.datetime <= end]
        response = next((x for x in after if _o2_flow(x) > before), None)
        fact = obs_fact(low, _Timeline(b))
        assert fact
        assert fact.exact_value["acted_on"] == (response is not None)
        if response:
            checked += 1
            assert fact.exact_value["flow"] == f"{response.value} {response.unit or 'L/min'}"
            assert response.value in fact.quote
    assert checked > 100


def test_news2_equals_full_scan() -> None:
    r = random.Random(4)
    scored = 0
    for _ in range(1500):
        b = _timeline(r)
        want = old_news2_by_day(b)
        assert news2_by_day(b) == want
        scored += bool(want)
    assert scored > 300


# ---------------------------------------------------------------- classification and document lookup


def test_classification_equals_rescanning_the_text() -> None:
    r = random.Random(5)
    items = care_items()
    context = [
        str(t)
        for i in items
        for key in ("terms", "requires_case_terms", "weak_if_terms_on_or_before_day")
        for t in i.get(key, [])
    ]
    categories = sorted({c for i in items for c in i.get("categories", [])})
    weakened = 0
    for _ in range(400):
        facts = []
        for i in range(r.randrange(0, 20)):
            value: dict[str, Any] = {"medication": r.choice(context), "route": r.choice(["IV", "PO"])}
            value |= r.choice([{}, {"continuous": True}, {"on_oxygen": True}, {"acted_on": True}])
            facts.append(
                Fact(
                    fact_id=f"F{i}",
                    hospital_day=r.randrange(1, 6),
                    midnights=0,
                    datetime=T0,
                    category=Category(r.choice(categories)),
                    statement=_text(r, context),
                    quote=_text(r, context),
                    exact_value=value,
                    source=SourceRef(kind="note", ref_id="d", label="Note"),
                    extractor="heuristic",
                )
            )
        by_day = {d: _text(r, context) for d in r.sample(range(1, 6), r.randrange(0, 5))}
        want = old_classify_facts(facts, items, by_day)
        assert classify_facts(facts, items, by_day) == want
        weakened += sum(f.strength == Strength.WEAK for f in want)
    assert weakened > 50


def test_docs_by_id_equals_first_match_scan() -> None:
    r = random.Random(6)
    ids = ["a", "b", "c", "A", ""]
    for _ in range(1000):
        docs = [
            Document(doc_id=r.choice(ids), doc_type="Note", author="a", author_role="nurse", datetime=T0, text=str(i))
            for i in range(r.randrange(0, 8))
        ]
        b = ChartBundle(
            source="synthetic",
            patient=Patient(name="Test", mrn="m"),
            encounter=Encounter(encounter_id="e", arrival=T0),
            documents=docs,
        )
        index = b.docs_by_id()
        for doc_id in [*ids, "missing"]:
            want = next((d for d in b.documents if d.doc_id == doc_id), None)
            assert index.get(doc_id) is want
            assert b.doc(doc_id) is want
