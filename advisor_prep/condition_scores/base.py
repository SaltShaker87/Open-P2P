"""Shared pieces for condition scores: the diagnosis gate, the presentation window, value readers,
note mentions, and the Card that turns components into a total with honest lower bounds and ranges.

Rules every condition score follows:
- Shown only when a physician documented the condition (non-negated, and not only as "history of").
- Worst values in the first 24 hours after arrival unless the score says otherwise.
- Note-only facts come from documented, non-negated mentions, quoted and cited to the note.
- A finding the note explicitly rules out ("no melena", "denies", "no history of stroke") counts as documented
  absence (0 points). Softer wording ("possible", "rule out", "concern for") stays unknown.
- Anything missing is unknown, never normal or absent. Totals then show as "≥ N", or as a range when an
  unknown item could lower the score.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from advisor_prep.config import rules_vocab
from advisor_prep.models import ChartBundle, Document, Observation
from advisor_prep.scores import NON_BLOOD, ScoreComponent, _analyte, _canonical, _fmt, _num, _temp_c
from advisor_prep.textutil import _negated, found_terms, split_sentences, term_pattern

PRESENTATION_WINDOW = timedelta(hours=24)
PRE_ARRIVAL_GRACE = timedelta(hours=1)  # triage labs are sometimes timed just before registration
EFFUSION_WINDOW = timedelta(hours=48)
EXCERPT_CHARS = 110
WINDOW_TEXT = "worst values in the first 24 hours after arrival"

DOC_ROLES_FOR_HISTORY = {"physician", "np", "pa"}
DOC_ROLES_FOR_EXAM = {"physician", "np", "pa", "nurse"}
DOC_ROLES_FOR_IMAGING = {"physician", "np", "pa", "radiology"}

HISTORY_CUE = re.compile(r"\b(history of|h/o|hx of|pmh|past medical history|prior|previous|family history)\b", re.I)

CONFUSION_TERMS = [
    "confused", "confusion", "disoriented", "disorientation", "altered mental status", "ams", "obtunded",
    "stupor", "stuporous", "unresponsive", "delirium", "delirious", "encephalopathy", "encephalopathic",
]  # fmt: skip
ORIENTED_RE = re.compile(
    r"\b(alert and oriented|a\s*&\s*o\s*x?\s*[34]|a\s*/\s*o\s*x?\s*[34]|aox[34]|oriented x\s*[34])\b", re.I
)
EFFUSION_TERMS = ["pleural effusion", "parapneumonic effusion", "effusion", "empyema"]
CANCER_TERMS = [
    "cancer", "malignancy", "carcinoma", "lymphoma", "leukemia", "myeloma", "sarcoma", "melanoma",
    "metastatic", "on chemotherapy", "receiving chemotherapy",
]  # fmt: skip
LIVER_TERMS = [
    "cirrhosis", "chronic liver disease", "liver disease", "hepatic disease", "chronic hepatitis", "liver failure",
    "hepatic failure",
]  # fmt: skip
HF_TERMS = ["heart failure", "chf", "hfref", "hfpef", "reduced ejection fraction"]
# Cues that document absence. Narrower than the diagnosis negation cues: "possible" or "rule out" is not absence.
ABSENCE_CUES = ["no", "denies", "denied", "without", "negative for", "no evidence of", "no history of", "not", "none"]
# Absence of a past problem needs history wording; "no signs of heart failure" describes today's exam.
HISTORY_ABSENCE = re.compile(r"\b(history|h/o|hx|pmh|prior|previous|known|ever)\b", re.I)
TROPONIN_HIGH_FLAGS = {"H", "HH", "A", "AA", "CRITICAL", "CRIT"}


class ConditionScore(BaseModel):
    kind: str  # curb65 / psi / gbs / ...
    name: str  # "CURB-65"
    condition: str  # "pneumonia"
    dx_doc_id: str | None = None
    dx_quote: str = ""
    value: int  # total points, or a class / grade index for tree and grade scores
    complete: bool = True
    label: str
    band: str | None = None
    window: str = ""
    basis: str = ""
    components: list[ScoreComponent] = Field(default_factory=list)
    note: str | None = None


# ------------------------------------------------------------------ notes


def excerpt(text: str) -> str:
    t = " ".join(text.split())
    return t if len(t) <= EXCERPT_CHARS else t[: EXCERPT_CHARS - 1].rstrip() + "…"


def negation_cues() -> list[str]:
    return list(rules_vocab().get("negation_cues", []))


def docs(
    bundle: ChartBundle, roles: set[str], start: datetime | None = None, end: datetime | None = None
) -> list[Document]:
    return sorted(
        (
            d
            for d in bundle.documents
            if d.author_role in roles and (start is None or d.datetime >= start) and (end is None or d.datetime <= end)
        ),
        key=lambda d: (d.datetime, d.doc_id),
    )


def sentences(ds: Iterable[Document]) -> Iterable[tuple[Document, str]]:
    for d in ds:
        for _, _, s in split_sentences(d.text):
            yield d, s


def find_mention(
    ds: Iterable[Document],
    terms: list[str],
    *,
    skip_history: bool = False,
    exclude: re.Pattern[str] | None = None,
) -> tuple[Document, str] | None:
    """First non-negated mention of any term, as (document, sentence). skip_history ignores mentions that
    follow "history of", "prior" and the like in the same sentence (a past problem, not this admission)."""
    neg = negation_cues()
    for d, s in sentences(ds):
        if exclude and exclude.search(s):
            continue
        for term in found_terms(s, terms, neg):
            if not skip_history:
                return d, s
            m = term_pattern(term).search(s)
            if m and not HISTORY_CUE.search(s[max(0, m.start() - 40) : m.start()]):
                return d, s
    return None


def find_pattern(
    ds: Iterable[Document],
    pattern: re.Pattern[str],
    *,
    need_history: bool = False,
    exclude: re.Pattern[str] | None = None,
) -> tuple[Document, str] | None:
    """First sentence where the pattern matches without a negation cue just before it."""
    neg = sorted({c.lower() for c in negation_cues()}, key=len, reverse=True)
    for d, s in sentences(ds):
        if exclude and exclude.search(s):
            continue
        for m in pattern.finditer(s):
            if _negated(s.lower(), m.start(), neg):
                continue
            if need_history and not HISTORY_CUE.search(s[: m.end()]):
                continue
            return d, s
    return None


def _absent_at(s: str, start: int, end: int, history: bool) -> bool:
    cues = sorted(ABSENCE_CUES, key=len, reverse=True)
    if not _negated(s.lower(), start, cues):
        return False
    # The history word may sit before the match or inside it ("no prior lower GI bleed").
    return not history or bool(HISTORY_ABSENCE.search(s[max(0, start - 60) : end]))


def find_absence(ds: Iterable[Document], terms: list[str], history: bool = False) -> tuple[Document, str] | None:
    """First sentence that explicitly documents a term as absent ("no melena", "denies syncope"). For a
    past problem (history=True) the wording must be about history ("no history of stroke")."""
    for d, s in sentences(ds):
        for term in found_terms(s, terms):
            m = term_pattern(term).search(s)
            if m and _absent_at(s, m.start(), m.end(), history):
                return d, s
    return None


def find_pattern_absence(
    ds: Iterable[Document], pattern: re.Pattern[str], history: bool = False
) -> tuple[Document, str] | None:
    for d, s in sentences(ds):
        for m in pattern.finditer(s):
            if _absent_at(s, m.start(), m.end(), history):
                return d, s
    return None


def mention_comp(
    ds: list[Document], name: str, terms: list[str], points: int, missing: str, history: bool = False
) -> ScoreComponent:
    """Points for a documented, non-negated mention; 0 when a note documents it absent; else unknown."""
    hit = find_mention(ds, terms)
    if hit:
        return note_comp(name, hit, points)
    absent = find_absence(ds, terms, history)
    if absent:
        return note_comp(name, absent, 0)
    return unknown(name, missing)


def pattern_comp(
    ds: list[Document], name: str, pattern: re.Pattern[str], points: int, missing: str, need_history: bool = False
) -> ScoreComponent:
    hit = find_pattern(ds, pattern, need_history=need_history)
    if hit:
        return note_comp(name, hit, points)
    absent = find_pattern_absence(ds, pattern, history=True)
    if absent:
        return note_comp(name, absent, 0)
    return unknown(name, missing)


def documented(
    bundle: ChartBundle, terms: list[str], exclude: re.Pattern[str] | None = None
) -> tuple[Document, str] | None:
    """The diagnosis gate: a physician's non-negated mention that is not only a past history item."""
    roles = set(rules_vocab().get("diagnosis_author_roles", ["physician"]))
    return find_mention(docs(bundle, roles), terms, skip_history=True, exclude=exclude)


def note_comp(name: str, hit: tuple[Document, str], points: int, **kw: object) -> ScoreComponent:
    d, s = hit
    return ScoreComponent(name=name, value=f'"{excerpt(s)}" ({d.doc_type})', points=points, doc_id=d.doc_id, **kw)


def unknown(name: str, why: str = "not charted") -> ScoreComponent:
    return ScoreComponent(name=name, value=why)


# ------------------------------------------------------------------ window and readers


class Window:
    """Observations in the presentation window, with value readers."""

    def __init__(self, bundle: ChartBundle, hours: float = 24):
        self.bundle = bundle
        self.arrival = bundle.encounter.arrival
        self.start = self.arrival - PRE_ARRIVAL_GRACE
        self.end = self.arrival + timedelta(hours=hours)
        self.obs = sorted(
            (o for o in bundle.observations if self.start <= o.datetime <= self.end),
            key=lambda o: (o.datetime, o.obs_id),
        )

    def rows(self, read: Callable[[Observation], float | None]) -> list[tuple[Observation, float]]:
        return [(o, v) for o in self.obs if (v := read(o)) is not None]

    def vital(self, kind: str) -> list[tuple[Observation, float]]:
        if kind == "temp":
            return self.rows(lambda o: _temp_c(o) if o.kind == "temp" else None)
        return self.rows(lambda o: _num(o.value) if o.kind == kind else None)

    def analyte(self, key: str) -> list[tuple[Observation, float]]:
        return self.rows(lambda o: _canonical(key, o) if _analyte(o) == key else None)

    def docs(self, roles: set[str], hours: float | None = None) -> list[Document]:
        end = self.arrival + timedelta(hours=hours) if hours else self.end
        return docs(self.bundle, roles, self.start, end)

    def age(self) -> int | None:
        return self.bundle.patient.age_on(self.arrival.date())

    def sex(self) -> str | None:
        s = (self.bundle.patient.sex or "").lower()
        return "female" if s in ("female", "f") else "male" if s in ("male", "m") else None


def _lab_name(o: Observation, pattern: str, exclude: str | None = None) -> bool:
    n = o.name.lower()
    return (
        o.kind == "lab"
        and not NON_BLOOD.search(n)
        and re.search(pattern, n) is not None
        and not (exclude and re.search(exclude, n))
    )


def bun_mg_dl(o: Observation) -> float | None:
    if not _lab_name(o, r"\bbun\b|urea", r"ratio"):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 2.8, 1) if "mmol" in (o.unit or "").lower() else v  # urea mmol/L -> BUN mg/dL


def glucose_mg_dl(o: Observation) -> float | None:
    if not _lab_name(o, r"glucose", r"tolerance|a1c|mean"):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 18) if "mmol" in (o.unit or "").lower() else v


def hematocrit(o: Observation) -> float | None:
    if not _lab_name(o, r"hematocrit|haematocrit|\bhct\b"):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v * 100, 1) if v <= 1 else v


def bicarbonate(o: Observation) -> float | None:
    if not _lab_name(o, r"bicarb|\bhco3|\bco2\b|carbon dioxide|total co2", r"pco2|partial|pressure"):
        return None
    return _num(o.value)


def chloride(o: Observation) -> float | None:
    return _num(o.value) if _lab_name(o, r"chloride|^cl\b") else None


def anion_gap(o: Observation) -> float | None:
    return _num(o.value) if _lab_name(o, r"anion gap") else None


def wbc(o: Observation) -> float | None:
    if not _lab_name(o, r"\bwbc\b|white blood cell|white cell count|leukocyte count|^leukocytes\b", r"esterase"):
        return None
    v = _num(o.value)
    if v is None:
        return None
    return round(v / 1000, 1) if v > 500 else v  # per uL -> x10^3/uL


def any_ph(o: Observation) -> float | None:
    return _canonical("ph", o) if _analyte(o) == "ph" else None


def arterial_ph(o: Observation) -> float | None:
    if _analyte(o) != "ph" or re.search(r"ven|vbg|mixed|cap", o.name.lower()):
        return None
    return _canonical("ph", o)


def creatinine(o: Observation) -> float | None:
    from advisor_prep.scores import _cr_mg_dl, _is_creatinine

    return _cr_mg_dl(o) if _is_creatinine(o) else None


def threshold_comp(
    name: str,
    rows: list[tuple[Observation, float]],
    hit: Callable[[float], bool],
    points: int,
    shown: Callable[[float], str],
    extreme: Callable[[tuple[Observation, float]], float],
) -> ScoreComponent:
    """Points if any row in the window crosses the cutoff; the worst row is the cited source either way."""
    if not rows:
        return unknown(name)
    crossing = [r for r in rows if hit(r[1])]
    o, v = max(crossing or rows, key=extreme)
    return ScoreComponent(name=name, value=shown(v), points=points if crossing else 0, obs_id=o.obs_id)


def banded_comp(
    name: str,
    rows: list[tuple[Observation, float]],
    points: Callable[[float], int],
    shown: Callable[[float], str],
    worst: str,
) -> ScoreComponent:
    """Points from a band table, using the worst row (worst = 'high' or 'low')."""
    if not rows:
        return unknown(name)
    o, v = (max if worst == "high" else min)(rows, key=lambda r: r[1])
    return ScoreComponent(name=name, value=shown(v), points=points(v), obs_id=o.obs_id)


def mental_status(win: Window, name: str, points: int, gcs_below: int | None = None) -> ScoreComponent:
    """Altered mental status from an ACVPU row other than Alert, a GCS under the cutoff, or a documented,
    non-negated mention in the first 24 h. Alert, GCS 15 or 'alert and oriented' counts as documented absence."""
    from advisor_prep.scores import _gcs

    for o in win.obs:
        if o.kind == "avpu" and o.value.strip().lower() not in ("a", "alert"):
            return ScoreComponent(name=name, value=f"ACVPU {o.value}", points=points, obs_id=o.obs_id)
        if gcs_below is not None and (g := _gcs(o)) is not None and g < gcs_below:
            return ScoreComponent(name=name, value=f"GCS {_fmt(g)}", points=points, obs_id=o.obs_id)
    ds = win.docs(DOC_ROLES_FOR_EXAM)
    hit = find_mention(ds, CONFUSION_TERMS)
    if hit:
        return note_comp(name, hit, points)
    absent = find_absence(ds, CONFUSION_TERMS)
    if absent:
        return note_comp(name, absent, 0)
    for o in win.obs:
        if o.kind == "avpu":
            return ScoreComponent(name=name, value=f"ACVPU {o.value} (alert)", points=0, obs_id=o.obs_id)
        if (g := _gcs(o)) is not None and g == 15:
            return ScoreComponent(name=name, value="GCS 15", points=0, obs_id=o.obs_id)
    for d, s in sentences(ds):
        if ORIENTED_RE.search(s):
            return note_comp(name, (d, s), 0)
    return unknown(name, "not documented in the first 24 h")


def history_comp(bundle: ChartBundle, name: str, terms: list[str], points: int) -> ScoreComponent:
    return mention_comp(
        docs(bundle, DOC_ROLES_FOR_HISTORY), name, terms, points, "not found in the gathered notes", history=True
    )


def effusion_comp(win: Window, points: int, hours: float = 48) -> ScoreComponent:
    return mention_comp(
        win.docs(DOC_ROLES_FOR_IMAGING, hours),
        "Pleural effusion",
        EFFUSION_TERMS,
        points,
        f"not found in notes from the first {hours:g} h",
    )


def troponin_rows(win: Window) -> list[tuple[Observation, float]]:
    return win.analyte("troponin")


def troponin_high(rows: list[tuple[Observation, float]]) -> tuple[Observation, float] | None:
    flagged = [r for r in rows if (r[0].flag or "").upper() in TROPONIN_HIGH_FLAGS]
    return max(flagged, key=lambda r: r[1]) if flagged else None


def note_number(
    win: Window, pattern: re.Pattern[str], roles: set[str] = DOC_ROLES_FOR_HISTORY
) -> tuple[Document, str, float] | None:
    """A value a physician wrote in a note in the window (fallback when no lab row exists)."""
    for d, s in sentences(win.docs(roles)):
        m = pattern.search(s)
        if m:
            return d, s, float(m.group(1))
    return None


# ------------------------------------------------------------------ totals


class Card:
    """Collects components and tracks how much unknown or lower-bound items could still move the total."""

    def __init__(self) -> None:
        self.comps: list[ScoreComponent] = []
        self.lo = 0
        self.hi = 0

    def add(self, comp: ScoreComponent, hi: int = 0, lo: int = 0) -> ScoreComponent:
        """hi / lo: how far an unknown (or lower-bound) item could raise / lower the total."""
        self.comps.append(comp)
        if comp.points is None or comp.at_least:
            self.hi += hi
            self.lo += lo
        return comp

    @property
    def total(self) -> int:
        return sum(c.points or 0 for c in self.comps if not c.info)

    @property
    def complete(self) -> bool:
        return all((c.points is not None and not c.at_least) or c.info for c in self.comps)


def band_for_range(lo: int, hi: int, band: Callable[[int], str], lowest: str | None) -> str | None:
    """The band when every possible total falls in one band; 'at least' the lower band when only higher
    totals are possible; otherwise none."""
    b_lo, b_hi = band(lo), band(hi)
    if b_lo == b_hi:
        return b_lo
    return None if b_lo == lowest else f"at least {b_lo}"


def finish(
    card: Card,
    *,
    kind: str,
    name: str,
    short: str,
    condition: str,
    dx: tuple[Document, str] | None,
    basis: str,
    band: Callable[[int], str],
    lowest: str | None,
    window: str = WINDOW_TEXT,
    range_band: Callable[[int, int], str | None] | None = None,
    note: str | None = None,
) -> ConditionScore:
    total, complete = card.total, card.complete
    lo_t, hi_t = total + card.lo, total + card.hi
    if complete:
        label, b = f"{short} {total}", band(total)
    else:
        b = range_band(lo_t, hi_t) if range_band else band_for_range(lo_t, hi_t, band, lowest)
        if card.lo == 0:
            label = f"{short} ≥ {total}"
        else:
            label = f"{short} {total} from charted items (range {lo_t} to {hi_t} with unknown items)"
    return ConditionScore(
        kind=kind,
        name=name,
        condition=condition,
        dx_doc_id=dx[0].doc_id if dx else None,
        dx_quote=excerpt(dx[1]) if dx else "",
        value=total,
        complete=complete,
        label=label,
        band=b,
        window=window,
        basis=basis,
        components=card.comps,
        note=note
        if complete
        else " ".join(filter(None, [note, "Items not charted or not found count as unknown, not as normal."])),
    )
