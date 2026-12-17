"""Chest pain: HEART (Six 2008; Backus 2013). Pulmonary embolism: sPESI (Jimenez 2010). Syncope: Canadian
Syncope Risk Score (Thiruganasambandamoorthy 2016). Alcohol withdrawal: PAWSS (Maldonado 2014).

These lean on notes more than the other scores (history, ECG reading, risk factors), so they are usually
lower bounds or ranges. A HEART score a physician wrote in a note is shown alongside, never replaced.
"""

from __future__ import annotations

import re

from advisor_prep.condition_scores.base import (
    CANCER_TERMS,
    DOC_ROLES_FOR_EXAM,
    DOC_ROLES_FOR_HISTORY,
    HF_TERMS,
    Card,
    ConditionScore,
    Window,
    docs,
    documented,
    find_mention,
    find_pattern,
    finish,
    history_comp,
    note_comp,
    note_number,
    pattern_comp,
    sentences,
    threshold_comp,
    troponin_high,
    troponin_rows,
    unknown,
)
from advisor_prep.models import ChartBundle
from advisor_prep.scores import NON_BLOOD, ScoreComponent, _fmt, _num

# ------------------------------------------------------------------ HEART

CHEST_PAIN = ["chest pain", "chest pressure", "chest tightness", "chest discomfort", "angina", "unstable angina"]
PLEURITIC = re.compile(r"\bpleuritic\b", re.I)
ECG_RE = re.compile(r"\b(ecg|ekg|electrocardiogram)\b", re.I)
ECG_ST = re.compile(r"\bst(-segment)? (elevation|depression)s?\b|\bst (deviation|changes)\b", re.I)
ECG_NONSPECIFIC = re.compile(
    r"\b(nonspecific|non-specific|t[- ]wave inversions?|lbbb|left bundle branch block|lvh|left ventricular "
    r"hypertrophy|paced rhythm|repolarization)\b",
    re.I,
)
ECG_NORMAL = re.compile(
    r"\b(normal|unremarkable|no acute|without (acute )?(ischemic )?changes|no ischemic|no st changes|"
    r"sinus rhythm|without ischemic)\b",
    re.I,
)
RISK_FACTORS = {
    "hypertension": ["hypertension", "htn"],
    "hypercholesterolemia": ["hyperlipidemia", "hypercholesterolemia", "dyslipidemia", "hld"],
    "diabetes": ["diabetes", "diabetes mellitus", "t2dm", "dm2", "type 2 diabetes", "type 1 diabetes"],
    "obesity": ["obesity", "obese"],
    "current smoking": ["current smoker", "smoker", "smokes", "tobacco use", "active smoker"],
    "family history": ["family history of coronary", "family history of cad", "family history of premature",
                       "family history of mi", "family history of heart disease"],
}  # fmt: skip
FORMER_SMOKER = re.compile(
    r"\b(former|ex-?|quit|remote|prior)\b.{0,20}\bsmok|\bsmok\w*\b.{0,20}\b(quit|former)\b", re.I
)
ATHERO = [
    "coronary artery disease", "cad", "prior mi", "myocardial infarction", "pci", "coronary stent", "stent",
    "cabg", "peripheral arterial disease", "peripheral artery disease", "pad", "stroke", "cva", "tia",
]  # fmt: skip
DOCUMENTED_HEART = re.compile(r"\bheart score\b\D{0,15}(\d{1,2})\b", re.I)


def heart_band(total: int) -> str:
    if total <= 3:
        return "low (0-3)"
    return "moderate (4-6)" if total <= 6 else "high (7-10)"


def _ecg(win: Window) -> ScoreComponent:
    name = "ECG"
    neg = re.compile(r"\b(no|without|not)\b[^.]{0,25}$", re.I)
    for d, s in sentences(win.docs(DOC_ROLES_FOR_HISTORY)):
        if not ECG_RE.search(s):
            continue
        st = ECG_ST.search(s)
        if st and not neg.search(s[: st.start()]):
            return note_comp(name, (d, s), 2)
        ns = ECG_NONSPECIFIC.search(s)
        if ns and not neg.search(s[: ns.start()]):
            return note_comp(name, (d, s), 1)
        if ECG_NORMAL.search(s):
            return note_comp(name, (d, s), 0)
    return unknown(name, "ECG reading not documented in the first 24 h")


def _risk_factors(bundle: ChartBundle) -> ScoreComponent:
    name = "Risk factors"
    hist = docs(bundle, DOC_ROLES_FOR_HISTORY)
    athero = find_mention(hist, ATHERO)
    if athero:
        return note_comp(f"{name} (known atherosclerotic disease)", athero, 2)
    found = []
    first = None
    for factor, terms in RISK_FACTORS.items():
        hit = find_mention(hist, terms, exclude=FORMER_SMOKER if factor == "current smoking" else None)
        if hit:
            found.append(factor)
            first = first or hit
    if len(found) >= 3:
        return note_comp(f"{name}: {', '.join(found)}", first, 2)
    if found:
        return note_comp(f"{name}: {', '.join(found)}", first, 1, at_least=True)
    return unknown(name, "none found in the gathered notes")


def _troponin(win: Window, points_if_high: int, name: str) -> tuple[ScoreComponent, int]:
    """(component, how much higher it could be). Without the assay's limit the multiple is unknown."""
    rows = troponin_rows(win)
    if not rows:
        return unknown(name), points_if_high
    high = troponin_high(rows)
    if high:
        o, _ = high
        unit = f" {o.unit}" if o.unit else ""
        at_least = points_if_high == 2 and name.startswith("Troponin (HEART)")
        value = f"{o.value}{unit}, flagged high by the lab"
        if at_least:
            value += " (multiple of the limit not available)"
        pts = 1 if at_least else points_if_high
        return ScoreComponent(
            name=name, value=value, points=pts, obs_id=o.obs_id, at_least=at_least
        ), 1 if at_least else 0
    o, _ = max(rows, key=lambda r: r[1])
    unit = f" {o.unit}" if o.unit else ""
    return ScoreComponent(name=name, value=f"{o.value}{unit}, not flagged high", points=0, obs_id=o.obs_id), 0


def heart(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    card.add(unknown("History (suspicion level)", "clinical judgment, not scored from the chart"), hi=2)
    card.add(_ecg(win), hi=2)
    age = win.age()
    card.add(
        ScoreComponent(name="Age", value=f"{age} years", points=0 if age < 45 else 1 if age < 65 else 2)
        if age is not None
        else unknown("Age", "not recorded"),
        hi=2,
    )
    rf = _risk_factors(bundle)
    card.add(rf, hi=1 if rf.at_least else 2)
    trop, more = _troponin(win, 2, "Troponin (HEART)")
    card.add(trop, hi=more)
    hit = next(
        ((d, s, m) for d, s in sentences(docs(bundle, DOC_ROLES_FOR_HISTORY)) if (m := DOCUMENTED_HEART.search(s))),
        None,
    )
    if hit:
        d, s, m = hit
        card.comps.append(
            note_comp("Physician-documented HEART score", (d, s), int(m.group(1))).model_copy(update={"info": True})
        )
    return finish(
        card,
        kind="heart",
        name="HEART score",
        short="HEART",
        condition="chest pain",
        dx=dx,
        basis="Six et al. 2008; Backus et al. 2013 (Int J Cardiol): 0-3 low (major cardiac events 1.7% at 6 "
        "weeks, early discharge considered), 4-6 moderate (16.6%, observation and further testing), 7-10 high "
        "(50.1%, early invasive strategy).",
        band=heart_band,
        lowest="low (0-3)",
    )


# ------------------------------------------------------------------ sPESI

PE_TERMS = [
    "pulmonary embolism",
    "pulmonary emboli",
    "pulmonary embolus",
    "saddle embolus",
    "saddle pulmonary embolism",
]
CARDIOPULM = [
    *HF_TERMS,
    "copd", "chronic obstructive pulmonary disease", "emphysema", "interstitial lung disease", "pulmonary fibrosis",
    "chronic lung disease", "home oxygen",
]  # fmt: skip


def spesi(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    age = win.age()
    card.add(
        ScoreComponent(name="Age > 80", value=f"{age} years", points=1 if age > 80 else 0)
        if age is not None
        else unknown("Age > 80", "not recorded"),
        hi=1,
    )
    card.add(history_comp(bundle, "Cancer", CANCER_TERMS, 1), hi=1)
    card.add(history_comp(bundle, "Chronic heart failure or chronic lung disease", CARDIOPULM, 1), hi=1)
    card.add(threshold_comp("Pulse ≥ 110", win.vital("hr"), lambda v: v >= 110, 1, _fmt, lambda r: r[1]), hi=1)
    card.add(threshold_comp("SBP < 100", win.vital("sbp"), lambda v: v < 100, 1, _fmt, lambda r: -r[1]), hi=1)
    card.add(
        threshold_comp("SpO2 < 90%", win.vital("spo2"), lambda v: v < 90, 1, lambda v: f"{_fmt(v)}%", lambda r: -r[1]),
        hi=1,
    )
    band = lambda t: "low risk (0)" if t == 0 else "not low risk (1 or more)"  # noqa: E731
    return finish(
        card,
        kind="spesi",
        name="Simplified PESI (sPESI)",
        short="sPESI",
        condition="pulmonary embolism",
        dx=dx,
        basis="Jimenez et al. 2010 (Arch Intern Med): sPESI 0 had 1.1% 30-day mortality. ESC 2019: sPESI 0 is low "
        "risk; early discharge or home treatment can be considered when the Hestia criteria are also absent "
        "(Hestia is clinical judgment and is not scored here).",
        band=band,
        lowest="low risk (0)",
        range_band=lambda lo, hi: band(lo) if band(lo) == band(hi) else None,
    )


# ------------------------------------------------------------------ Canadian Syncope Risk Score

SYNCOPE_TERMS = ["syncope", "syncopal episode", "vasovagal syncope", "cardiac syncope"]
VASOVAGAL_TRIGGERS = re.compile(
    r"\b(prolonged standing|standing (in (a )?line|for a long)|warm (place|room|environment)|crowded|hot "
    r"(room|place|environment|shower)|emotional (stress|distress|upset)|fear|sight of blood|blood draw|"
    r"venipuncture|needle stick)\b",
    re.I,
)
HEART_DISEASE = [
    *HF_TERMS,
    "coronary artery disease", "cad", "atrial fibrillation", "afib", "a-fib", "atrial flutter", "valvular",
    "aortic stenosis", "mitral regurgitation", "mitral stenosis", "aortic regurgitation", "cardiomyopathy",
]  # fmt: skip
QTC_RE = re.compile(r"\bqtc\b\D{0,15}(\d{3})\b", re.I)
QRS_RE = re.compile(r"\bqrs\b(?: duration| width)?\D{0,12}(\d{2,3})\s*(?:ms|msec)?\b", re.I)
AXIS_ABN = re.compile(r"\b(left|right) axis deviation\b", re.I)
AXIS_NORMAL = re.compile(r"\bnormal axis\b", re.I)


def csrs_band(total: int) -> str:
    if total <= -2:
        return "very low (-3 to -2)"
    if total <= 0:
        return "low (-1 to 0)"
    if total <= 3:
        return "medium (1 to 3)"
    return "high (4 to 5)" if total <= 5 else "very high (6 or more)"


def canadian_syncope(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    early = win.docs(DOC_ROLES_FOR_EXAM)
    trig = find_pattern(early, VASOVAGAL_TRIGGERS)
    card.add(
        note_comp("Predisposition to vasovagal symptoms", trig, -1)
        if trig
        else unknown("Predisposition to vasovagal symptoms", "not documented in the first 24 h"),
        lo=-1,
    )
    card.add(history_comp(bundle, "History of heart disease", HEART_DISEASE, 1), hi=1)
    card.add(
        threshold_comp(
            "Any SBP < 90 or > 180",
            win.vital("sbp"),
            lambda v: v < 90 or v > 180,
            2,
            _fmt,
            lambda r: abs(r[1] - 130),
        ),
        hi=2,
    )
    trop, more = _troponin(win, 2, "Troponin above the 99th percentile")
    card.add(trop, hi=more if trop.points is not None else 2)
    md = win.docs(DOC_ROLES_FOR_HISTORY)
    axis_abn, axis_ok = find_pattern(md, AXIS_ABN), find_pattern(md, AXIS_NORMAL)
    card.add(
        note_comp("Abnormal QRS axis", axis_abn, 1)
        if axis_abn
        else note_comp("Abnormal QRS axis", axis_ok, 0)
        if axis_ok
        else unknown("Abnormal QRS axis", "not documented"),
        hi=1,
    )
    for name, pattern, cut, pts in (("QRS > 130 ms", QRS_RE, 130, 1), ("QTc > 480 ms", QTC_RE, 480, 2)):
        hit = note_number(win, pattern)
        if hit:
            d, s, v = hit
            card.add(note_comp(name, (d, s), pts if v > cut else 0), hi=pts)
        else:
            card.add(unknown(name, "not documented"), hi=pts)
    vaso = find_mention(md, ["vasovagal", "vasovagal syncope", "neurocardiogenic", "reflex syncope"])
    cardiac = find_mention(md, ["cardiac syncope", "arrhythmic syncope", "arrhythmogenic syncope"])
    if cardiac:
        card.add(note_comp("Diagnosis: cardiac syncope", cardiac, 2))
    elif vaso:
        card.add(note_comp("Diagnosis: vasovagal syncope", vaso, -2))
    else:
        card.add(
            unknown("Diagnosis: vasovagal (-2) or cardiac (+2)", "neither documented in the first 24 h"), hi=2, lo=-2
        )
    return finish(
        card,
        kind="csrs",
        name="Canadian Syncope Risk Score",
        short="Canadian Syncope",
        condition="syncope",
        dx=dx,
        basis="Thiruganasambandamoorthy et al. 2016 (CMAJ): risk of serious adverse events within 30 days, "
        "from very low (-3 to -2) through low, medium and high to very high (6 or more). The ED diagnosis item "
        "is read from physician notes in the first 24 hours.",
        band=csrs_band,
        lowest=None,
        range_band=lambda lo, hi: csrs_band(lo) if csrs_band(lo) == csrs_band(hi) else None,
    )


# ------------------------------------------------------------------ PAWSS

ALCOHOL_TERMS = [
    "alcohol withdrawal", "etoh withdrawal", "delirium tremens", "alcohol use disorder", "alcohol dependence",
    "alcohol withdrawal syndrome",
]  # fmt: skip
PAWSS_HISTORY = [
    ("Previous alcohol withdrawal", re.compile(r"\bwithdrawal\b", re.I), True),
    (
        "Previous withdrawal seizures",
        re.compile(r"\bwithdrawal seizures?\b|\bseizures? (from|during|with|due to) (alcohol )?withdrawal\b|"
                   r"\balcohol(-related)? seizures?\b", re.I),
        True,
    ),
    ("Previous delirium tremens", re.compile(r"\bdelirium tremens\b|\bdts\b", re.I), True),
    ("Previous alcohol rehabilitation", re.compile(r"\b(rehab|rehabilitation|detox|residential treatment|"
                                                   r"alcoholics anonymous)\b", re.I), False),
    ("Previous blackouts", re.compile(r"\bblack(ed)? ?outs?\b", re.I), False),
    (
        "Alcohol combined with downers (benzodiazepines, barbiturates)",
        re.compile(r"\b(uses|using|abuses|misuses|takes|taking|recreational|street)\b[^.]{0,40}\b(benzodiazepines?|"
                   r"benzos?|xanax|alprazolam|klonopin|clonazepam|valium|diazepam|barbiturates?)\b", re.I),
        False,
    ),
    (
        "Other substance use",
        re.compile(r"\b(cocaine|heroin|methamphetamine|marijuana|cannabis|thc|fentanyl|polysubstance|"
                   r"opioid use disorder|iv drug use|ivdu)\b", re.I),
        False,
    ),
]  # fmt: skip
AUTONOMIC = ["tremor", "tremulous", "tremors", "diaphoretic", "diaphoresis", "sweating", "agitated", "agitation",
             "nausea"]  # fmt: skip
BAL_RE = re.compile(r"ethanol|\balcohol\b|\bbal\b|\betoh\b", re.I)


def pawss_band(total: int) -> str:
    return "high risk of complicated withdrawal (4 or more)" if total >= 4 else "lower risk (under 4)"


def pawss(bundle: ChartBundle, win: Window, dx: tuple) -> ConditionScore:
    card = Card()
    hist = docs(bundle, DOC_ROLES_FOR_HISTORY)
    comps = {
        name: pattern_comp(hist, name, pattern, 1, "not found in the gathered notes", need_history=need_history)
        for name, pattern, need_history in PAWSS_HISTORY
    }
    # A previous withdrawal seizure or DTs is itself a previous withdrawal episode.
    if comps["Previous alcohol withdrawal"].points != 1:
        for implied in (comps["Previous withdrawal seizures"], comps["Previous delirium tremens"]):
            if implied.points == 1:
                comps["Previous alcohol withdrawal"] = implied.model_copy(
                    update={"name": "Previous alcohol withdrawal"}
                )
                break
    for comp in comps.values():
        card.add(comp, hi=1)
    bal = [
        (o, v)
        for o in win.obs
        if o.kind == "lab" and BAL_RE.search(o.name) and not NON_BLOOD.search(o.name.lower())
        for v in [0.0 if o.value.strip().startswith("<") else _num(o.value)]
        if v is not None
    ]
    if bal:
        o, v = max(bal, key=lambda r: r[1])
        shown = f"{o.value} {o.unit or ''}".strip()
        card.add(
            ScoreComponent(
                name="Positive blood alcohol on presentation", value=shown, points=1 if v > 0 else 0, obs_id=o.obs_id
            )
        )
    else:
        card.add(unknown("Positive blood alcohol on presentation"), hi=1)
    hr = [r for r in win.vital("hr") if r[1] > 120]
    signs = find_mention(win.docs(DOC_ROLES_FOR_EXAM), AUTONOMIC)
    name = "Autonomic hyperactivity (HR > 120, tremor, sweating, agitation, nausea)"
    if hr:
        o, v = max(hr, key=lambda r: r[1])
        card.add(ScoreComponent(name=name, value=f"HR {_fmt(v)}", points=1, obs_id=o.obs_id))
    elif signs:
        card.add(note_comp(name, signs, 1))
    else:
        card.add(unknown(name, "not documented in the first 24 h"), hi=1)
    return finish(
        card,
        kind="pawss",
        name="PAWSS (Prediction of Alcohol Withdrawal Severity Scale)",
        short="PAWSS",
        condition="alcohol withdrawal",
        dx=dx,
        window="history from physician notes; presentation items from the first 24 hours",
        basis="Maldonado et al. 2014 and 2015 (Alcohol Alcohol): 4 or more identifies high risk of complicated "
        "alcohol withdrawal (seizures, delirium tremens).",
        band=pawss_band,
        lowest="lower risk (under 4)",
    )


def scores(bundle: ChartBundle) -> list[ConditionScore]:
    out: list[ConditionScore] = []
    win = Window(bundle)
    if d := documented(bundle, CHEST_PAIN, exclude=PLEURITIC):
        out.append(heart(bundle, win, d))
    if d := documented(bundle, PE_TERMS):
        out.append(spesi(bundle, win, d))
    if d := documented(bundle, SYNCOPE_TERMS):
        out.append(canadian_syncope(bundle, win, d))
    if d := documented(bundle, ALCOHOL_TERMS):
        out.append(pawss(bundle, win, d))
    return out
