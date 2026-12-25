"""The shortcuts that keep brief builds fast on long stays must not change what is found."""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta

from advisor_prep.extract.structured import _admins_within, _Timeline, obs_fact
from advisor_prep.models import ChartBundle, Document, Encounter, MedAdmin, Observation, Patient
from advisor_prep.scores import news2_by_day
from advisor_prep.textutil import contains_term, found_terms, term_pattern

T0 = datetime(2025, 1, 5, 12, 0)
TICK = timedelta(microseconds=1)


def _med(admin_id: str, at: datetime, medication: str = "Norepinephrine") -> MedAdmin:
    return MedAdmin(admin_id=admin_id, medication=medication, route="IV", datetime=at)


def _obs(obs_id: str, kind: str, value: str, at: datetime) -> Observation:
    return Observation(obs_id=obs_id, kind=kind, name=kind, value=value, datetime=at)


def _bundle(obs: list[Observation] | None = None, meds: list[MedAdmin] | None = None) -> ChartBundle:
    return ChartBundle(
        source="synthetic",
        patient=Patient(name="Test", mrn="m"),
        encounter=Encounter(encounter_id="e", arrival=T0 - timedelta(hours=6)),
        observations=obs or [],
        med_admins=meds or [],
    )


# ---- term prefilter


def test_prefilter_assumption_holds_for_every_character() -> None:
    """Only İ ı ſ may match an ASCII character without lowercasing to it, on this Python."""
    everything = "".join(map(chr, range(sys.maxunicode + 1)))
    odd = set()
    for code in range(128):
        ch = chr(code).lower()
        odd |= {m for m in re.findall(re.escape(ch), everything, re.IGNORECASE) if m.lower() != ch}
    assert odd == {"\u0130", "\u0131", "\u017f"}


def test_prefilter_agrees_with_the_regex() -> None:
    texts = [
        "",
        "Sepsis from pneumonia",
        "SEPSIS",
        "\u017fepsis suspected",  # long s
        "acute \u212aidney injury",  # Kelvin sign
        "ac\u0130dosis and ac\u0131dosis",  # dotted capital I, dotless i
        "acute\n  kidney\tinjury",
        "temp 38.5 °C, K 3.1 — stable",
        "Ménière disease",
        "no match here",
    ]
    terms = ["sepsis", "Sepsis", "kidney", "acute kidney injury", "acidosis", "°c", "ménière", "\u017fepsis", "?"]
    for text in texts:
        for term in terms:
            expected = term_pattern(term).search(text) is not None
            assert contains_term(text, term) == expected, (text, term)
            low_hit = term_pattern(term).search(text.lower()) is not None
            assert bool(found_terms(text, [term])) == low_hit, (text, term)


def test_prefilter_keeps_odd_case_folds() -> None:
    assert contains_term("\u017fepsis", "sepsis")
    assert found_terms("acute \u212aidney injury", ["kidney injury"]) == {"kidney injury"}


# ---- time-indexed lookups


def test_admins_window_includes_both_edges() -> None:
    start, end = T0 - timedelta(minutes=30), T0 + timedelta(hours=3)
    meds = [_med("late", end + TICK), _med("end", end), _med("start", start), _med("early", start - TICK)]
    found = _admins_within(_Timeline(_bundle(meds=meds)), T0, 3, ["norepinephrine"])
    assert [a.admin_id for a in found] == ["end", "start"]  # chart order, not time order


def test_admins_window_empty_and_word_filter() -> None:
    assert _admins_within(_Timeline(_bundle()), T0, 3, ["norepinephrine"]) == []
    assert _admins_within(_Timeline(_bundle(meds=[_med("a", T0, "Aspirin")])), T0, 3, ["norepinephrine"]) == []


def _spo2_fact(o2: list[Observation]) -> dict:  # type: ignore[type-arg]
    low = _obs("s", "spo2", "85", T0)
    fact = obs_fact(low, _Timeline(_bundle([*o2, low])))
    assert fact
    return fact.exact_value


def test_oxygen_window_edges_with_unsorted_rows() -> None:
    at_edge = _obs("after", "o2", "4", T0 + timedelta(hours=2))
    baseline = _obs("now", "o2", "2", T0)  # charted at the reading: it is the flow before, not a response
    older = _obs("older", "o2", "6", T0 - timedelta(hours=1))
    assert _spo2_fact([at_edge, baseline, older]) == {"spo2": "85", "acted_on": True, "flow": "4 L/min"}
    assert _spo2_fact([_obs("late", "o2", "4", T0 + timedelta(hours=2) + TICK), baseline])["acted_on"] is False
    assert _spo2_fact([])["acted_on"] is False


def _news2_points(obs: list[Observation]) -> dict[str, int | None]:
    scores = news2_by_day(_bundle(obs))
    return {c.name: c.points for c in scores[-1].components} if scores else {}


def test_news2_vital_set_window_edges_with_unsorted_rows() -> None:
    anchor = [_obs("hr", "hr", "80", T0), _obs("sbp", "sbp", "120", T0)]
    edge = T0 - timedelta(minutes=60)
    assert _news2_points([*anchor, _obs("rr", "rr", "30", edge)])["RR"] == 3
    assert _news2_points([*anchor, _obs("rr", "rr", "30", edge - TICK)]) == {}  # only two vitals in the set
    latest = [_obs("rr2", "rr", "16", T0), *anchor, _obs("rr1", "rr", "30", edge)]
    assert _news2_points(latest)["RR"] == 0
    air = [_obs("o2", "o2", "2", T0 - timedelta(days=1)), _obs("rr", "rr", "16", T0)]
    assert _news2_points([*anchor, *air])["Air or oxygen"] == 2  # oxygen rows do not expire
    assert news2_by_day(_bundle()) == []


def test_docs_by_id_matches_doc_and_is_never_stale() -> None:
    def note(text: str) -> Document:
        return Document(doc_id="d", doc_type="Note", author="a", author_role="nurse", datetime=T0, text=text)

    bundle = _bundle().model_copy(update={"documents": [note("first"), note("second")]})
    assert bundle.docs_by_id()["d"] is bundle.doc("d")
    assert bundle.model_copy(update={"documents": [note("new")]}).docs_by_id()["d"].text == "new"
