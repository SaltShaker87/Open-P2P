"""Acute heart failure: the ADHERE risk tree (Fonarow 2005). COPD exacerbation: BAP-65 (Shorr 2011)."""

from __future__ import annotations

from advisor_prep.condition_scores.base import (
    WINDOW_TEXT,
    Card,
    ConditionScore,
    Window,
    bun_mg_dl,
    creatinine,
    documented,
    excerpt,
    mental_status,
    threshold_comp,
    unknown,
)
from advisor_prep.models import ChartBundle
from advisor_prep.scores import ScoreComponent, _fmt

# Acute wording only: a heart failure or COPD history line in another admission does not trigger these.
HF_ACUTE = [
    "acute on chronic heart failure", "acute on chronic systolic heart failure",
    "acute on chronic diastolic heart failure", "acute heart failure", "acute systolic heart failure",
    "acute diastolic heart failure", "acute decompensated heart failure", "decompensated heart failure",
    "heart failure exacerbation", "chf exacerbation", "adhf", "acute on chronic hfref", "acute on chronic hfpef",
]  # fmt: skip
COPD_ACUTE = [
    "copd exacerbation", "acute exacerbation of copd", "exacerbation of copd", "aecopd",
    "copd with acute exacerbation", "acute copd exacerbation",
]  # fmt: skip

# Fonarow et al. 2005 (JAMA), in-hospital mortality in the derivation cohort.
ADHERE_GROUPS = {
    "low": ("low risk", "2.1%"),
    "int_a": ("intermediate risk", "5.5%"),
    "int_b": ("intermediate risk", "6.4%"),
    "int_c": ("intermediate risk", "12.4%"),
    "high": ("high risk", "21.9%"),
}
ADHERE_ORDER = ["low", "int_a", "int_b", "int_c", "high"]


def adhere_group(bun: float | None, sbp: float | None, cr: float | None) -> str | None:
    if bun is None or sbp is None:
        return None
    if bun < 43:
        return "low" if sbp >= 115 else "int_a"
    if sbp >= 115:
        return "int_b"
    if cr is None:
        return None
    return "int_c" if cr < 2.75 else "high"


def adhere(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    bun_rows, sbp_rows, cr_rows = win.rows(bun_mg_dl), win.vital("sbp"), win.rows(creatinine)
    bun = max(bun_rows, key=lambda r: r[1]) if bun_rows else None
    sbp = min(sbp_rows, key=lambda r: r[1]) if sbp_rows else None
    cr = max(cr_rows, key=lambda r: r[1]) if cr_rows else None

    def comp(name: str, row: tuple | None, yes: bool | None, unit: str) -> ScoreComponent:
        if row is None:
            return unknown(name)
        return ScoreComponent(
            name=name,
            value=f"{_fmt(row[1])}{unit} ({'yes' if yes else 'no'})",
            points=int(bool(yes)),
            obs_id=row[0].obs_id,
        )

    comps = [
        comp("BUN ≥ 43 mg/dL", bun, bun and bun[1] >= 43, " mg/dL"),
        comp("SBP < 115 mmHg", sbp, sbp and sbp[1] < 115, ""),
        comp("Creatinine ≥ 2.75 mg/dL", cr, cr and cr[1] >= 2.75, " mg/dL"),
    ]
    group = adhere_group(bun[1] if bun else None, sbp[1] if sbp else None, cr[1] if cr else None)
    if group:
        risk, pct = ADHERE_GROUPS[group]
        label, band, value = f"ADHERE {risk} ({pct} in-hospital mortality)", risk, ADHERE_ORDER.index(group)
        # Creatinine only matters on one branch; mark it informational elsewhere.
        if group in ("low", "int_a", "int_b") and comps[2].points is None:
            comps[2] = comps[2].model_copy(update={"value": "not needed on this branch", "info": True})
    else:
        need = [n for n, c in zip(("BUN", "SBP"), comps[:2], strict=True) if c.points is None] or ["creatinine"]
        label, band, value = f"ADHERE not determinable ({', '.join(need)} not charted)", None, -1
    return ConditionScore(
        kind="adhere",
        name="ADHERE risk tree",
        condition="acute heart failure",
        dx_doc_id=dx[0].doc_id,
        dx_quote=excerpt(dx[1]),
        value=value,
        complete=group is not None,
        label=label,
        band=band,
        window=WINDOW_TEXT,
        basis="Fonarow et al. 2005 (JAMA), ADHERE registry: BUN 43 mg/dL or more, then SBP under 115, then "
        "creatinine 2.75 mg/dL or more split patients into risk groups for in-hospital mortality.",
        components=comps,
    )


BAP_MORTALITY = {1: "0.3%", 2: "1.0%", 3: "2.2%", 4: "6.4%", 5: "14.1%"}
ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V"}


def bap65_class(count: int, age65: bool) -> int:
    return count + 2 if count else (2 if age65 else 1)


def bap65(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    card.add(
        threshold_comp(
            "BUN ≥ 25 mg/dL", win.rows(bun_mg_dl), lambda v: v >= 25, 1, lambda v: f"{_fmt(v)} mg/dL", lambda r: r[1]
        ),
        hi=1,
    )
    card.add(mental_status(win, "Altered mental status (GCS < 14 or disoriented)", 1, gcs_below=14), hi=1)
    card.add(threshold_comp("Pulse ≥ 109", win.vital("hr"), lambda v: v >= 109, 1, _fmt, lambda r: r[1]), hi=1)
    age = win.age()
    age_comp = (
        ScoreComponent(name="Age ≥ 65", value=f"{age} years ({'yes' if age >= 65 else 'no'})", info=True)
        if age is not None
        else unknown("Age ≥ 65", "not recorded")
    )
    card.comps.append(age_comp)
    count, unknown_n = card.total, card.hi
    if age is None:
        lo_cls, hi_cls = bap65_class(count, False), bap65_class(count + unknown_n, True)
    else:
        lo_cls, hi_cls = bap65_class(count, age >= 65), bap65_class(count + unknown_n, age >= 65)
    if lo_cls == hi_cls:
        label, band = f"BAP-65 class {ROMAN[lo_cls]}", f"{BAP_MORTALITY[lo_cls]} in-hospital mortality"
    else:
        label, band = f"BAP-65 class {ROMAN[lo_cls]} or higher", None
    return ConditionScore(
        kind="bap65",
        name="BAP-65",
        condition="COPD exacerbation",
        dx_doc_id=dx[0].doc_id,
        dx_quote=excerpt(dx[1]),
        value=lo_cls,
        complete=lo_cls == hi_cls,
        label=label,
        band=band,
        window=WINDOW_TEXT,
        basis="Shorr et al. 2011 (Chest): class I under 65 with no factor, II 65 or older with no factor, "
        "III-V one to three of BUN 25 or more, altered mental status, pulse 109 or more. In-hospital "
        "mortality 0.3% (I) to 14.1% (V); higher classes also needed mechanical ventilation more often.",
        components=card.comps,
        note=None if lo_cls == hi_cls else "Items not charted or not found count as unknown, not as normal.",
    )


def scores(bundle: ChartBundle) -> list[ConditionScore]:
    out: list[ConditionScore] = []
    win = Window(bundle)
    if hf := documented(bundle, HF_ACUTE):
        out.append(adhere(bundle, win, hf))
    if copd := documented(bundle, COPD_ACUTE):
        out.append(bap65(bundle, win, copd))
    return out
