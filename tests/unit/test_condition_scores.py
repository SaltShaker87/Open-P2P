"""Condition scores: shown only for a physician-documented condition, missing inputs never counted as normal."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from advisor_prep.condition_scores import ConditionScore, condition_scores, psi_class
from advisor_prep.models import ChartBundle, Document, Encounter, Observation, Patient
from advisor_prep.packet import build_packet
from advisor_prep.scores import compute_scores
from tests.conftest import brief_for, bundle_for

T0 = datetime(2026, 3, 1, 10, 0)


def _doc(did: str, text: str, minutes: int = 60, role: str = "physician", dtype: str = "H&P") -> Document:
    return Document(
        doc_id=did, doc_type=dtype, author="Test, MD", author_role=role, datetime=T0 + timedelta(minutes=minutes),
        text=text,
    )  # fmt: skip


def _o(oid: str, kind: str, value: str, minutes: int = 30, name: str | None = None, unit: str | None = None):
    return Observation(
        obs_id=oid, kind=kind, name=name or kind, value=value, unit=unit, datetime=T0 + timedelta(minutes=minutes)
    )


def _lab(oid: str, name: str, value: str, unit: str | None = None, minutes: int = 45) -> Observation:
    return _o(oid, "lab", value, minutes, name=name, unit=unit)


def _bundle(docs: list[Document], obs: list[Observation], sex: str = "male") -> ChartBundle:
    return ChartBundle(
        source="synthetic",
        patient=Patient(name="Test, Pat", mrn="X1", birth_date=date(1950, 6, 1), sex=sex),
        encounter=Encounter(encounter_id="E1", arrival=T0, discharge=T0 + timedelta(days=4)),
        documents=docs,
        observations=obs,
    )


def _by_name(cs: ConditionScore) -> dict[str, object]:
    return {c.name: c for c in cs.components}


def _kinds(b: ChartBundle) -> dict[str, ConditionScore]:
    return {cs.kind: cs for cs in condition_scores(b)}


def _pneumonia(b: ChartBundle) -> tuple[ConditionScore, ConditionScore]:
    k = _kinds(b)
    return k["curb65"], k["psi"]


SICK_DOCS = [
    _doc(
        "d1",
        "Community acquired pneumonia.\nPatient lives in a nursing home.\n"
        "History of metastatic lung cancer on chemotherapy. No history of stroke.\n"
        "Chronic kidney disease stage 3. Heart failure with reduced ejection fraction.\n"
        "Patient is confused and disoriented.\nChest x-ray: right lower lobe consolidation. Right pleural effusion.",
    )
]
SICK_OBS = [
    _o("rr", "rr", "32"),
    _o("sbp", "sbp", "86"),
    _o("dbp", "dbp", "50"),
    _o("tp", "temp", "40.2", unit="C"),
    _o("hr", "hr", "130"),
    _o("sp", "spo2", "88"),
    _lab("ph", "pH, arterial", "7.30"),
    _lab("bun", "Urea", "12.5", "mmol/L"),  # BUN 35 mg/dL
    _lab("na", "Sodium", "128", "mmol/L"),
    _lab("glu", "Glucose", "260", "mg/dL"),
    _lab("hct", "Hematocrit", "28", "%"),
    _lab("pa", "PaO2, arterial", "55", "mmHg"),
]


def test_shown_only_for_a_physician_documented_diagnosis() -> None:
    # A heart failure history line in a pneumonia admission does not bring in the heart failure score.
    assert list(_kinds(_bundle(SICK_DOCS, SICK_OBS))) == ["curb65", "psi"]
    assert brief_for("c21").scores.condition == []  # pyelonephritis: no condition score applies
    for text in ("No pneumonia.", "History of pneumonia last year.", "Rule out pneumonia."):
        assert condition_scores(_bundle([_doc("d1", text)], [])) == [], text
    nurse = _doc("n1", "Pneumonia.", role="nurse")
    assert condition_scores(_bundle([nurse], [])) == []  # physician documentation only


def test_curb65_complete_and_cited() -> None:
    curb, _ = _pneumonia(_bundle(SICK_DOCS, SICK_OBS))
    assert (curb.label, curb.band, curb.complete) == ("CURB-65 5", "high (3-5)", True)
    by = _by_name(curb)
    assert by["Confusion"].doc_id == "d1" and "confused and disoriented" in by["Confusion"].value
    assert (by["BUN > 19 mg/dL (urea > 7 mmol/L)"].value, by["BUN > 19 mg/dL (urea > 7 mmol/L)"].obs_id) == (
        "35 mg/dL",
        "bun",
    )
    assert by["SBP < 90 or DBP ≤ 60"].obs_id == "sbp"
    assert curb.dx_doc_id == "d1" and curb.dx_quote == "Community acquired pneumonia."


def test_psi_points_from_vitals_labs_and_notes() -> None:
    _, psi = _pneumonia(_bundle(SICK_DOCS, SICK_OBS))
    by = _by_name(psi)
    expected = {
        "Age (women: age - 10)": 75,
        "Nursing home resident": 10,
        "Neoplastic disease": 30,
        "Liver disease": None,  # not found: unknown, not absent
        "Congestive heart failure": 10,
        "Cerebrovascular disease": 0,  # "No history of stroke": documented absence
        "Renal disease": 10,
        "Altered mental status": 20,
        "RR ≥ 30": 20,
        "SBP < 90": 20,
        "Temp < 35 or ≥ 40 C": 15,
        "Pulse ≥ 125": 10,
        "Arterial pH < 7.35": 30,
        "BUN ≥ 30 mg/dL": 20,
        "Sodium < 130": 20,
        "Glucose ≥ 250 mg/dL": 10,
        "Hematocrit < 30%": 10,
        "PaO2 < 60 or SpO2 < 90%": 10,
        "Pleural effusion": 10,
    }
    assert {k: by[k].points for k in expected} == expected
    assert (psi.value, psi.complete, psi.label, psi.band) == (330, False, "PSI ≥ 330", "class V")
    assert by["PaO2 < 60 or SpO2 < 90%"].value == "PaO2 55"


def test_women_subtract_ten_and_classes() -> None:
    _, psi = _pneumonia(_bundle(SICK_DOCS, SICK_OBS, sex="female"))
    assert _by_name(psi)["Age (women: age - 10)"].points == 65
    assert [psi_class(p) for p in (70, 71, 90, 91, 130, 131)] == ["II", "III", "III", "IV", "IV", "V"]


def test_missing_and_normal_inputs_stay_honest() -> None:
    docs = [_doc("d1", "Pneumonia.\nAlert and oriented x3, no confusion.\nNo pleural effusion.")]
    obs = [
        _o("sbp", "sbp", "124"),
        _o("rr", "rr", "18"),
        _lab("ph", "pH, venous", "7.25"),  # PSI uses arterial pH: venous left out
        _lab("late", "BUN", "40", "mg/dL", minutes=60 * 30),  # after the first 24 h
    ]
    curb, psi = _pneumonia(_bundle(docs, obs))
    by = _by_name(curb)
    assert (by["Confusion"].points, by["Confusion"].doc_id) == (0, "d1")
    assert by["SBP < 90 or DBP ≤ 60"].points is None
    assert by["SBP < 90 or DBP ≤ 60"].value == "SBP 124; other pressure not charted"
    assert by["BUN > 19 mg/dL (urea > 7 mmol/L)"].value == "not charted"
    # Confusion 0, RR 0, age 1; BUN and BP unknown: 1 to 3, so no band.
    assert (curb.label, curb.band) == ("CURB-65 ≥ 1", None)
    pby = _by_name(psi)
    assert pby["Arterial pH < 7.35"].points is None
    assert pby["Pleural effusion"].points == 0  # "No pleural effusion": documented absence
    assert psi.note and "count as unknown, not as normal" in psi.note


def test_curb65_lower_bound_band_when_already_high() -> None:
    obs = [_o("rr", "rr", "34"), _o("sbp", "sbp", "82"), _o("av", "avpu", "V")]
    curb, _ = _pneumonia(_bundle([_doc("d1", "Pneumonia.")], obs))
    assert (curb.label, curb.band) == ("CURB-65 ≥ 4", "high (3-5)")
    assert _by_name(curb)["Confusion"].value == "ACVPU V"


def test_pneumonia_case_scores_and_packet_tags() -> None:
    brief = brief_for("c03")
    curb, psi = brief.scores.condition
    assert (curb["label"], psi["label"], psi["band"]) == ("CURB-65 ≥ 1", "PSI ≥ 84", "class III or higher")
    p = build_packet(bundle_for("c03"), brief)
    section = p.text.split("=== CLINICAL SCORES")[1].split("===")[1]
    assert "CURB-65 (shown because a physician documented pneumonia [NOTE-01]" in section
    assert "PaO2 < 60 or SpO2 < 90%: SpO2 89% (10) [VIT-" in section
    assert "Not charted or not found (counted as unknown, not as normal): Nursing home resident" in section
    assert compute_scores(bundle_for("c03")).condition == brief.scores.condition


# ------------------------------------------------------------------ GI bleeding


def test_glasgow_blatchford_tables() -> None:
    from advisor_prep.condition_scores.gi_bleed import gbs_bun_points, gbs_hgb_points, gbs_sbp_points

    assert [gbs_bun_points(b) for b in (18.1, 18.2, 22.4, 28, 70, 71)] == [0, 2, 3, 4, 4, 6]
    assert [gbs_hgb_points(h, "male") for h in (13, 12.5, 11, 9.9)] == [0, 1, 3, 6]
    assert [gbs_hgb_points(h, "female") for h in (12, 11, 9.9)] == [0, 1, 6]
    assert [gbs_sbp_points(s) for s in (110, 105, 95, 89)] == [0, 1, 2, 3]


def test_glasgow_blatchford_high_and_very_low_risk() -> None:
    docs = [_doc("d1", "Upper GI bleed. Melena for 2 days. Passed out at home. History of cirrhosis.")]
    obs = [
        _lab("bun", "BUN", "30", "mg/dL"),
        _lab("hb", "Hemoglobin", "9.5", "g/dL"),
        _o("sbp", "sbp", "95"),
        _o("hr", "hr", "110"),
    ]
    gbs = _kinds(_bundle(docs, obs, sex="female"))["gbs"]
    by = _by_name(gbs)
    assert [by[n].points for n in ("BUN (urea)", "Hemoglobin (female)", "Systolic BP", "Pulse ≥ 100")] == [4, 6, 2, 1]
    assert [by[n].points for n in ("Melena", "Presented with syncope", "Hepatic disease")] == [1, 2, 2]
    assert by["Cardiac failure"].points is None
    assert (gbs.label, gbs.band) == ("Glasgow-Blatchford ≥ 18", "not very low risk (2 or more)")

    # Documented absence lets the score reach its main finding: very low risk.
    docs = [_doc("d1", "Upper GI bleed, hematemesis once. No melena. Denies syncope.\n"
                       "No history of liver disease or heart failure.")]  # fmt: skip
    obs = [_lab("bun", "BUN", "15", "mg/dL"), _lab("hb", "Hemoglobin", "14", "g/dL"), _o("s", "sbp", "130"),
           _o("h", "hr", "80")]  # fmt: skip
    gbs = _kinds(_bundle(docs, obs))["gbs"]
    assert (gbs.label, gbs.band, gbs.complete) == ("Glasgow-Blatchford 0", "very low risk (0-1)", True)


def test_oakland_and_unspecified_bleeding_site() -> None:
    docs = [_doc("d1", "GI bleed, bright red blood per rectum. Rectal exam with maroon stool and clots.\n"
                       "No prior lower GI bleed.")]  # fmt: skip
    obs = [_lab("hb", "Hemoglobin", "10.2", "g/dL"), _o("s", "sbp", "118"), _o("h", "hr", "96")]
    k = _kinds(_bundle(docs, obs))
    assert set(k) == {"gbs", "oakland"}  # site not stated: both, with a note saying so
    assert "Bleeding site not stated" in (k["oakland"].note or "")
    by = _by_name(k["oakland"])
    # Age 75: 2; male: 1; prior LGIB: documented no (0); DRE blood: 1; HR 96: 2; SBP 118: 4; Hgb 10.2: 13
    assert [by[n].points for n in ("Age", "Sex", "Previous lower GI bleeding admission", "Rectal exam: blood",
                                   "Heart rate", "Systolic BP", "Hemoglobin")] == [2, 1, 0, 1, 2, 4, 13]  # fmt: skip
    assert (k["oakland"].label, k["oakland"].band) == ("Oakland 23", "more than 8")
    lower_only = _kinds(_bundle([_doc("d1", "Lower GI bleed, likely diverticular.")], obs))
    assert set(lower_only) == {"oakland"}


def test_glasgow_blatchford_on_case() -> None:
    gbs = _kinds(bundle_for("c09"))["gbs"]
    assert (gbs.label, gbs.band) == ("Glasgow-Blatchford ≥ 7", "not very low risk (2 or more)")
    assert gbs.dx_quote == "Upper GI bleed."


# ------------------------------------------------------------------ heart failure and COPD


def test_adhere_tree() -> None:
    from advisor_prep.condition_scores.cardiopulm import adhere_group

    assert adhere_group(30, 120, None) == "low"
    assert adhere_group(30, 100, None) == "int_a"
    assert adhere_group(50, 120, None) == "int_b"
    assert adhere_group(50, 100, 2.0) == "int_c"
    assert adhere_group(50, 100, 3.0) == "high"
    assert adhere_group(50, 100, None) is None and adhere_group(None, 100, 1.0) is None

    docs = [_doc("d1", "Acute on chronic systolic heart failure.")]
    obs = [_lab("bun", "BUN", "52", "mg/dL"), _o("s", "sbp", "104"), _lab("cr", "Creatinine", "2.9", "mg/dL")]
    adhere = _kinds(_bundle(docs, obs))["adhere"]
    assert (adhere.label, adhere.band) == ("ADHERE high risk (21.9% in-hospital mortality)", "high risk")
    # A heart failure history line alone does not bring the score in.
    assert "adhere" not in _kinds(_bundle([_doc("d1", "Pneumonia. History of heart failure.")], obs))


def test_bap65_classes() -> None:
    docs = [_doc("d1", "COPD exacerbation. Patient is confused.")]
    obs = [_lab("bun", "BUN", "31", "mg/dL"), _o("h", "hr", "112")]
    bap = _kinds(_bundle(docs, obs))["bap65"]
    assert (bap.label, bap.band, bap.value) == ("BAP-65 class V", "14.1% in-hospital mortality", 5)
    calm = [_doc("d1", "Acute exacerbation of COPD. Alert and oriented x3.")]
    obs = [_lab("bun", "BUN", "12", "mg/dL"), _o("h", "hr", "88")]
    assert _kinds(_bundle(calm, obs))["bap65"].label == "BAP-65 class II"  # age 75, no factor
    assert _kinds(_bundle(calm, obs[:1]))["bap65"].label == "BAP-65 class II or higher"  # pulse not charted


# ------------------------------------------------------------------ DKA and pancreatitis


def test_dka_grades_and_note_fallback() -> None:
    from advisor_prep.condition_scores.metabolic import dka_bicarb_grade, dka_ph_grade

    assert [dka_ph_grade(v) for v in (7.31, 7.30, 7.25, 7.24, 7.00, 6.99)] == [0, 1, 1, 2, 2, 3]
    assert [dka_bicarb_grade(v) for v in (19, 18, 15, 14.9, 10, 9.9)] == [0, 1, 1, 2, 2, 3]
    docs = [_doc("d1", "Diabetic ketoacidosis.")]
    obs = [
        _lab("ph", "pH, venous", "7.18"),
        _lab("bic", "Bicarbonate", "13", "mmol/L"),
        _lab("na", "Sodium", "134", "mmol/L", minutes=45),
        _lab("cl", "Chloride", "98", "mmol/L", minutes=45),
    ]
    obs[1] = obs[1].model_copy(update={"datetime": obs[2].datetime})
    dka = _kinds(_bundle(docs, obs))["dka"]
    assert dka.label == "DKA severity: moderate (pH 7.18: moderate; bicarbonate 13 mmol/L: moderate)"
    gap = _by_name(dka)["Anion gap (Na - Cl - HCO3)"]
    assert (gap.value, gap.info) == ("23", True)
    case = _kinds(bundle_for("c13"))["dka"]
    assert case.label == "DKA severity: severe (bicarbonate 9 mmol/L: severe; pH not charted)"
    assert _by_name(case)["Bicarbonate (grade)"].doc_id == "d1"


def test_bisap_sirs_and_marshall() -> None:
    docs = [_doc("d1", "Acute pancreatitis, gallstone. Small left pleural effusion on CT.")]
    obs = [
        _lab("bun", "BUN", "28", "mg/dL"),
        _o("t", "temp", "38.6", unit="C"),
        _o("h", "hr", "104"),
        _o("r", "rr", "18"),
        _lab("cr1", "Creatinine", "2.1", "mg/dL", minutes=60),
        _lab("cr2", "Creatinine", "2.4", "mg/dL", minutes=60 * 30),
        _lab("cr3", "Creatinine", "2.0", "mg/dL", minutes=60 * 54),
        _o("s", "sbp", "112"),
    ]
    k = _kinds(_bundle(docs, obs))
    by = _by_name(k["bisap"])
    assert by["SIRS (2 or more criteria)"].points == 1  # temp and HR; WBC not needed
    assert (k["bisap"].label, k["bisap"].band) == ("BISAP ≥ 4", "higher risk (3-5)")  # mental status unknown
    m = k["marshall"]
    assert m.label == "Marshall organ failure (score 2 or more): renal (Days 1-3)"
    assert m.band and m.band.startswith("persistent over 48 h (renal)")
    assert "chronic" not in str(_kinds(_bundle([_doc("d1", "Chronic pancreatitis, stable.")], obs)))


# ------------------------------------------------------------------ chest pain, PE, syncope, alcohol


def test_heart_score_parts_and_case() -> None:
    docs = [_doc("d1", "Chest pain at rest. ECG with ST depression in V4-V6.\n"
                       "PMH hypertension, hyperlipidemia, type 2 diabetes. HEART score 7.")]  # fmt: skip
    obs = [_lab("t", "Troponin I", "0.09", "ng/mL")]
    obs[0] = obs[0].model_copy(update={"flag": "H"})
    heart = _kinds(_bundle(docs, obs))["heart"]
    by = _by_name(heart)
    assert by["ECG"].points == 2
    assert by["Risk factors: hypertension, hypercholesterolemia, diabetes"].points == 2
    assert (by["Troponin (HEART)"].points, by["Troponin (HEART)"].at_least) == (1, True)
    assert by["Physician-documented HEART score"].info
    # ECG 2 + age 2 + risk 2 + troponin >= 1; history unknown (+2) and troponin multiple (+1)
    assert (heart.label, heart.band) == ("HEART ≥ 7", "high (7-10)")
    case = _kinds(bundle_for("c17"))["heart"]
    assert (case.label, case.band) == ("HEART ≥ 2", None)
    assert "pleuritic" not in str(_kinds(_bundle([_doc("d1", "Pneumonia with pleuritic chest pain.")], [])).keys())
    assert "heart" not in _kinds(_bundle([_doc("d1", "Pneumonia with pleuritic chest pain.")], []))


def test_spesi() -> None:
    docs = [_doc("d1", "Pulmonary embolism. No history of cancer. No history of heart failure or COPD.")]
    obs = [_o("h", "hr", "96"), _o("s", "sbp", "128"), _o("o", "spo2", "95")]
    spesi = _kinds(_bundle(docs, obs))["spesi"]
    assert (spesi.label, spesi.band, spesi.complete) == ("sPESI 0", "low risk (0)", True)
    spesi = _kinds(_bundle(docs, [_o("h", "hr", "118")]))["spesi"]
    assert (spesi.label, spesi.band) == ("sPESI ≥ 1", "not low risk (1 or more)")


def test_canadian_syncope_range_with_negative_items() -> None:
    case = _kinds(bundle_for("c12"))["csrs"]
    by = _by_name(case)
    assert by["Predisposition to vasovagal symptoms"].points == -1  # standing in line
    assert by["Diagnosis: vasovagal syncope"].points == -2
    assert case.label == "Canadian Syncope ≥ -3"  # unknown items can only raise it
    docs = [_doc("d1", "Syncope. ECG with QTc 512 ms and left axis deviation.")]
    k = _kinds(_bundle(docs, [_o("s", "sbp", "84")]))["csrs"]
    by = _by_name(k)
    assert [by[n].points for n in ("QTc > 480 ms", "Abnormal QRS axis", "Any SBP < 90 or > 180")] == [2, 1, 2]
    # Unknown: vasovagal predisposition (-1), heart disease (+1), troponin (+2), QRS (+1), diagnosis (-2 to +2)
    assert k.label == "Canadian Syncope 5 from charted items (range 2 to 11 with unknown items)"


def test_pawss_items_and_case() -> None:
    case = _kinds(bundle_for("c08"))["pawss"]
    by = _by_name(case)
    assert by["Previous withdrawal seizures"].points == 1
    assert by["Previous alcohol withdrawal"].points == 1  # implied by the seizure history
    assert by["Previous delirium tremens"].points is None  # "No signs of DTs at this time" is today, not history
    assert case.label == "PAWSS ≥ 3"
    docs = [_doc("d1", "Alcohol withdrawal. History of DTs. No history of withdrawal seizures.\n"
                       "Has been to detox twice. Uses cocaine on weekends.\n"
                       "Also takes Xanax from a friend. Reports blackouts.")]  # fmt: skip
    obs = [_lab("bal", "Ethanol", "180", "mg/dL"), _o("h", "hr", "126")]
    k = _kinds(_bundle(docs, obs))["pawss"]
    assert (k.label, k.band, k.complete) == ("PAWSS 8", "high risk of complicated withdrawal (4 or more)", True)
    assert _by_name(k)["Previous withdrawal seizures"].points == 0
