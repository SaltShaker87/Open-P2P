"""NEWS2 and KDIGO AKI staging, calculated by code with missing inputs never filled in."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from advisor_prep.models import ChartBundle, Encounter, MedAdmin, Observation, Patient
from advisor_prep.packet import build_packet
from advisor_prep.scores import (
    ScoreComponent,
    compute_scores,
    kdigo_stage,
    lab_flags,
    news2_points,
    sofa_by_day,
    sofa_points,
)
from tests.conftest import brief_for

T0 = datetime(2026, 3, 1, 10, 0)


def _bundle(obs: list[Observation]) -> ChartBundle:
    return ChartBundle(
        source="synthetic",
        patient=Patient(name="Test, Pat", mrn="X1"),
        encounter=Encounter(encounter_id="E1", arrival=T0, discharge=T0 + timedelta(days=4)),
        observations=obs,
    )


def _o(oid: str, kind: str, value: str, minutes: int = 0, **kw: object) -> Observation:
    return Observation(
        obs_id=oid, kind=kind, name=kw.pop("name", kind), value=value, datetime=T0 + timedelta(minutes=minutes), **kw
    )  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("param", "value", "points"),
    [
        ("rr", 8, 3), ("rr", 9, 1), ("rr", 12, 0), ("rr", 20, 0), ("rr", 21, 2), ("rr", 25, 3),
        ("spo2", 91, 3), ("spo2", 92, 2), ("spo2", 94, 1), ("spo2", 96, 0),
        ("sbp", 90, 3), ("sbp", 91, 2), ("sbp", 101, 1), ("sbp", 111, 0), ("sbp", 219, 0), ("sbp", 220, 3),
        ("hr", 40, 3), ("hr", 41, 1), ("hr", 51, 0), ("hr", 91, 1), ("hr", 111, 2), ("hr", 131, 3),
        ("temp", 35.0, 3), ("temp", 35.1, 1), ("temp", 36.1, 0), ("temp", 38.1, 1), ("temp", 39.1, 2),
    ],
)  # fmt: skip
def test_news2_points_match_published_bands(param: str, value: float, points: int) -> None:
    assert news2_points(param, value) == points


def test_news2_complete_set_and_lower_bound() -> None:
    full = [
        _o("rr", "rr", "26"),
        _o("sp", "spo2", "90", 5),
        _o("o2", "o2", "4", -30, device="nasal cannula", unit="L/min"),
        _o("bp", "sbp", "98", 5),
        _o("hr", "hr", "118", 5),
        _o("tp", "temp", "101.3", 10, unit="F"),  # 38.5 C
        _o("cv", "avpu", "Alert", 10),
    ]
    day1 = compute_scores(_bundle(full)).news2[0]
    # RR 3 + SpO2 3 + O2 2 + SBP 2 + HR 2 + temp 1 + alert 0
    assert (day1.value, day1.complete, day1.label) == (13, True, "NEWS2 13")
    assert day1.band == "high (7 or more)"
    assert next(c for c in day1.components if c.name == "Temp").value == "38.5 C"

    no_avpu = compute_scores(_bundle(full[:-1]))
    assert no_avpu.news2[0].label == "NEWS2 ≥ 13" and not no_avpu.news2[0].complete
    assert "consciousness level (ACVPU) is not charted" in no_avpu.notes[0]

    # Fewer than 3 vitals charted together: no total at all (a lone SpO2 would read as a misleading score).
    sparse = compute_scores(_bundle([_o("sp", "spo2", "86"), _o("hr", "hr", "130", 200)]))
    assert sparse.news2 == []
    assert sparse.notes[0].startswith("NEWS2 not calculated")


def test_news2_takes_the_worst_set_each_day() -> None:
    obs = []
    for h, (rr, hr) in enumerate([(16, 80), (24, 125), (18, 90)]):
        m = h * 240
        obs += [_o(f"r{h}", "rr", str(rr), m), _o(f"h{h}", "hr", str(hr), m), _o(f"s{h}", "sbp", "120", m)]
    obs.append(_o("late", "rr", "30", 60 * 24 + 30))
    obs.append(_o("late2", "hr", "95", 60 * 24 + 30))
    obs.append(_o("late3", "spo2", "97", 60 * 24 + 30))
    sc = compute_scores(_bundle(obs)).news2
    assert [(s.day, s.value) for s in sc] == [
        (1, 4),
        (2, 4),
    ]  # day 1: RR 24 (2) + HR 125 (2); day 2: RR 30 (3) + HR 95 (1)
    assert sc[0].at == T0 + timedelta(minutes=240)


@pytest.mark.parametrize(
    ("cr", "base", "low48", "stage"),
    [
        (1.4, 1.1, 1.1, 1),  # +0.3 within 48 h
        (1.3, 1.1, 1.2, 0),
        (1.7, 1.1, None, 1),  # 1.5x
        (2.2, 1.1, None, 2),  # 2.0x
        (3.3, 1.1, None, 3),  # 3.0x
        (4.1, 2.6, 3.8, 3),  # >= 4.0 with acute rise
        (4.1, 4.0, 4.0, 0),  # >= 4.0 but no rise
    ],
)
def test_kdigo_stage_thresholds(cr: float, base: float, low48: float | None, stage: int) -> None:
    assert kdigo_stage(cr, base, low48) == stage


def test_kdigo_by_day_units_and_name_filter() -> None:
    obs = [
        _o("c1", "lab", "97", 0, name="Creatinine", unit="umol/L"),  # 1.1 mg/dL
        _o("c2", "lab", "2.4", 60 * 30, name="Creatinine, serum", unit="mg/dL", flag="H"),
        _o("ck", "lab", "900", 60 * 30, name="Creatine kinase", unit="U/L", flag="H"),
        _o("uc", "lab", "150", 60 * 30, name="Creatinine, urine", unit="mg/dL"),
    ]
    sc = compute_scores(_bundle(obs)).kdigo
    assert len(sc) == 1
    assert sc[0].day == 2 and sc[0].value == 2
    assert sc[0].note == "2.2x the lowest prior value 1.1; +1.3 mg/dL within 48 h"
    assert [c.obs_id for c in sc[0].components] == ["c2", "c1", "c1"]


def test_kdigo_reports_aki_present_on_arrival_without_staging_it() -> None:
    brief = brief_for("c06")  # creatinine 3.4 -> 2.6 -> 2.0
    assert all(s.value == 0 for s in brief.scores.kdigo)
    assert brief.scores.notes == [
        "First creatinine 3.4 mg/dL (Day 1) is 1.7x the later in-stay low of 2 (Day 3). Measured against "
        "that later value, the first result would be KDIGO stage 1; in-stay staging above compares only "
        "with earlier results."
    ]


def test_score_components_are_tagged_in_the_packet() -> None:
    from tests.conftest import bundle_for

    bundle, brief = bundle_for("c06"), brief_for("c06")
    p = build_packet(bundle, brief)
    section = p.text.split("=== CLINICAL SCORES")[1].split("===")[1]
    assert "No AKI stage by in-stay creatinine rise (down from 3.4) — Creatinine 2.6 mg/dL [LAB-" in section
    assert "would be KDIGO stage 1" in section


def _lab(oid: str, name: str, value: str, minutes: int = 0, unit: str | None = None, flag: str | None = None):
    return _o(oid, "lab", value, minutes, name=name, unit=unit, flag=flag)


def test_lab_flags_worst_result_and_highest_tier() -> None:
    obs = [
        _lab("la1", "Lactic acid", "2.6", 0, "mmol/L"),
        _lab("la2", "Lactate, whole blood", "4.4", 180, "mmol/L"),
        _lab("la3", "Lactic acid", "1.6", 60 * 26, "mmol/L"),
        _lab("ldh", "Lactate dehydrogenase", "900", 0, "U/L", "H"),
        _lab("na1", "Sodium", "124", 0, "mmol/L", "L"),
        _lab("una", "Sodium, urine", "10", 0, "mmol/L"),
        _lab("k1", "Potassium", "6.2", 0, "mmol/L", "H"),
        _lab("ph1", "pH, arterial", "7.28", 0),
        _lab("uph", "pH, urine", "5.0", 0),
        _lab("alp", "Alkaline phosphatase", "300", 0, "U/L", "H"),
        _lab("a1c", "Hemoglobin A1c", "11.2", 0, "%", "H"),
    ]
    flags, not_drawn = lab_flags(_bundle(obs))
    by = {f.key: f for f in flags}
    assert set(by) == {"lactate", "sodium_low", "potassium_high", "ph_low"}
    lac = by["lactate"]
    assert (lac.label, lac.threshold) == ("Lactate, whole blood 4.4 mmol/L", "4 mmol/L or more")
    assert "SEP-1" in lac.basis
    assert lac.note == "2 of 3 results past the cutoff, Day 1; latest 1.6 mmol/L on Day 2"
    assert [c.obs_id for c in lac.components] == ["la2", "la3"]
    assert by["potassium_high"].threshold == "6.0 mmol/L or more"
    assert by["ph_low"].label == "pH, arterial 7.28"
    assert not_drawn == ["hemoglobin", "troponin"]


def test_lab_flags_cutoff_edges_and_units() -> None:
    obs = [
        _lab("na", "Sodium", "125", 0, "mmol/L"),  # not below 125
        _lab("k", "Potassium", "2.5", 0, "mmol/L"),  # not below 2.5
        _lab("ph", "pH", "7.35", 0),  # not below 7.35
        _lab("la", "Lactate", "18", 0, "mg/dL"),  # 2.0 mmol/L, not above 2
        _lab("hb", "Hemoglobin", "69", 0, "g/L"),  # 6.9 g/dL
    ]
    flags, _ = lab_flags(_bundle(obs))
    assert [(f.key, f.label) for f in flags] == [("hgb_low", "Hemoglobin 6.9 g/dL")]


def test_hemoglobin_fall_within_48_hours() -> None:
    obs = [
        _lab("h1", "Hemoglobin", "10.4", 0, "g/dL"),
        _lab("h2", "Hemoglobin", "9.1", 60 * 12, "g/dL"),
        _lab("h3", "Hemoglobin", "8.2", 60 * 30, "g/dL"),  # 2.2 below h1 within 48 h
        _lab("h4", "Hemoglobin", "6.0", 60 * 24 * 5, "g/dL"),  # below 7, but h1-h3 are older than 48 h
    ]
    flags, _ = lab_flags(_bundle(obs))
    drop = next(f for f in flags if f.key == "hgb_drop")
    assert drop.day == 2 and drop.note == "down 2.2 g/dL from 10.4 g/dL on Day 1"
    assert [c.obs_id for c in drop.components] == ["h3", "h1"]
    assert next(f for f in flags if f.key == "hgb_low").label == "Hemoglobin 6 g/dL"


def test_troponin_only_when_lab_flags_it_and_critical_values() -> None:
    normal = [_lab("t1", "Troponin I", "0.01", 0, "ng/mL"), _lab("t2", "Troponin I", "0.02", 180, "ng/mL")]
    assert lab_flags(_bundle(normal))[0] == []

    obs = [
        _lab("t1", "Troponin I, high sensitivity", "18", 0, "ng/L", "H"),
        _lab("t2", "Troponin I, high sensitivity", "240", 180, "ng/L", "H"),
        _lab("k", "Potassium", "2.3", 0, "mmol/L", "LL"),
        _lab("ca", "Calcium", "6.1", 0, "mg/dL", "LL"),
    ]
    flags, _ = lab_flags(_bundle(obs))
    by = {f.key: f for f in flags}
    assert by["troponin"].label == "Troponin I, high sensitivity 240 ng/L"
    assert by["troponin"].note == "2 of 2 results flagged high; rose from 18 (Day 1) to 240 (Day 1)"
    assert by["potassium_low"].note.endswith("marked critical by the lab")
    assert by["critical"].label == "Calcium 6.1 mg/dL"  # no rule for calcium; the lab's flag still shows


def test_lab_flags_on_test_cases_and_in_packet() -> None:
    from tests.conftest import bundle_for

    k = brief_for("c07").scores.flags
    assert [(f.key, f.label) for f in k] == [("potassium_low", "Potassium 2.4 mmol/L")]
    assert [(f.key, f.label) for f in brief_for("c09").scores.flags] == [("hgb_low", "Hemoglobin 6.8 g/dL")]
    assert brief_for("c17").scores.flags == []  # troponins not flagged high: nothing to show

    p = build_packet(bundle_for("c07"), brief_for("c07"))
    section = p.text.split("=== CLINICAL SCORES")[1].split("===")[1]
    assert "Potassium 2.4 mmol/L, below 2.5 mmol/L (1 of 3 results past the cutoff, Day 1; latest 3.4" in section
    assert "— Potassium 2.4 mmol/L [LAB-" in section
    assert "Not in the gathered record (cannot be called normal): lactate, sodium, blood pH" in section


@pytest.mark.parametrize(
    ("system", "value", "points"),
    [
        ("Coagulation", 150, 0), ("Coagulation", 149, 1), ("Coagulation", 99, 2), ("Coagulation", 49, 3),
        ("Coagulation", 19, 4),
        ("Liver", 1.1, 0), ("Liver", 1.2, 1), ("Liver", 2.0, 2), ("Liver", 6.0, 3), ("Liver", 12.0, 4),
        ("Renal", 1.1, 0), ("Renal", 1.2, 1), ("Renal", 2.0, 2), ("Renal", 3.5, 3), ("Renal", 5.0, 4),
        ("CNS", 15, 0), ("CNS", 13, 1), ("CNS", 12, 2), ("CNS", 9, 3), ("CNS", 5, 4),
        ("Respiration", 400, 0), ("Respiration", 399, 1), ("Respiration", 299, 2), ("Respiration", 150, 2),
    ],
)  # fmt: skip
def test_sofa_points_match_the_published_table(system: str, value: float, points: int) -> None:
    assert sofa_points(system, value) == points


def test_sofa_respiration_needs_support_for_3_or_4() -> None:
    assert sofa_points("Respiration", 150, support=True) == 3
    assert sofa_points("Respiration", 90, support=True) == 4
    assert sofa_points("Respiration", 90, support=False) == 2


def _mar(aid: str, med: str, rate: str | None, minutes: int = 0, status: str = "given") -> MedAdmin:
    return MedAdmin(
        admin_id=aid, medication=med, route="IV", rate=rate, continuous=True, status=status,
        datetime=T0 + timedelta(minutes=minutes),
    )  # fmt: skip


def _sofa_bundle(obs: list[Observation], mar: list[MedAdmin] | None = None) -> ChartBundle:
    b = _bundle(obs)
    b.med_admins = mar or []
    return b


def test_sofa_by_day_worst_value_and_lower_bound() -> None:
    obs = [
        _lab("p1", "Platelets", "120", 0, "K/uL"),
        _lab("p2", "Platelet count", "45000", 300, "/uL"),  # 45 x10^3: 3 points, worst of the day
        _lab("mpv", "Mean platelet volume", "12", 0, "fL"),
        _lab("b1", "Bilirubin, total", "41", 0, "umol/L"),  # 2.4 mg/dL: 2 points
        _lab("db", "Bilirubin, direct", "9", 0, "mg/dL"),
        _lab("c1", "Creatinine", "1.0", 0, "mg/dL"),
        _o("s1", "sbp", "80", 60),
        _o("d1", "dbp", "50", 60),  # MAP 60: 1 point
    ]
    [day1], notes = sofa_by_day(_sofa_bundle(obs))
    by = {c.name: c for c in day1.components}
    assert (by["Platelets"].value, by["Platelets"].points) == ("45 x10^3/uL", 3)
    assert (by["Bilirubin"].value, by["Bilirubin"].points) == ("2.4 mg/dL", 2)
    assert (by["MAP"].value, by["MAP"].points, by["MAP"].obs_id) == ("60 mmHg", 1, "d1")
    assert by["Respiration"].points is None and by["CNS"].points is None
    assert (day1.value, day1.complete, day1.label) == (6, False, "SOFA ≥ 6")
    assert notes == []


def test_sofa_vasopressor_doses() -> None:
    base = [_lab("c1", "Creatinine", "1.0", 0), _lab("p1", "Platelets", "200", 0), _lab("b1", "Bilirubin", "0.8", 0)]

    def cv(*mar: MedAdmin) -> tuple[ScoreComponent, list[str]]:
        [day], notes = sofa_by_day(_sofa_bundle(base, list(mar)))
        return next(c for c in day.components if c.name in ("Vasopressor", "Cardiovascular")), notes

    c, _ = cv(_mar("m1", "norepinephrine", "0.08 mcg/kg/min"))
    assert (c.points, c.admin_id, c.at_least) == (3, "m1", False)
    c, _ = cv(_mar("m1", "norepinephrine", "0.08 mcg/kg/min"), _mar("m2", "norepinephrine", "0.2 mcg/kg/min", 60))
    assert (c.points, c.admin_id) == (4, "m2")
    assert cv(_mar("m1", "dopamine", "8 mcg/kg/min"))[0].points == 3
    assert cv(_mar("m1", "dobutamine", "5 mcg/kg/min"))[0].points == 2
    # Rate in mL/hr: any norepinephrine dose scores at least 3, shown as a lower bound.
    c, _ = cv(_mar("m1", "norepinephrine", "8 mL/hr"))
    assert (c.points, c.at_least) == (3, True)
    # A stopped drip does not count; vasopressin is not in the 1996 table and says so.
    c, notes = cv(
        _mar("m1", "norepinephrine", "0 mcg/kg/min", status="stopped"), _mar("v1", "vasopressin", "0.03 units/min")
    )
    assert c.points is None
    assert "vasopressin was given but is not in the 1996 SOFA table" in notes[0]


def test_sofa_respiration_uses_arterial_pao2_and_charted_fio2_only() -> None:
    base = [_lab("c1", "Creatinine", "1.0", 0), _lab("p1", "Platelets", "200", 0), _lab("b1", "Bilirubin", "0.8", 0)]
    vent = [
        _o("dev", "o2", "0", -120, device="ventilator"),
        _o("fi", "fio2", "60", -30, unit="%"),
        _lab("pa", "PaO2, arterial", "84", 0, "mmHg"),  # 84 / 0.6 = 140 on support: 3
        _lab("vp", "pO2, venous", "30", 0, "mmHg"),  # venous: ignored
    ]
    [day], _ = sofa_by_day(_sofa_bundle(base + vent))
    resp = next(c for c in day.components if c.name == "PaO2/FiO2")
    assert (resp.value, resp.points, resp.obs_id) == ("140 (PaO2 84 / FiO2 0.60, on support)", 3, "pa")

    nc = [_o("nc", "o2", "3", -30, device="nasal cannula", unit="L/min"), _lab("pa", "PaO2 arterial", "70", 0)]
    [day], notes = sofa_by_day(_sofa_bundle(base + nc))
    assert next(c for c in day.components if c.name == "Respiration").points is None
    assert "FiO2 is never estimated from the oxygen flow rate" in notes[0]

    ra = [_o("ra", "o2", "0", -30, device="room air"), _lab("pa", "ABG PaO2", "63", 0)]
    [day], _ = sofa_by_day(_sofa_bundle(base + ra))
    assert next(c for c in day.components if c.name == "PaO2/FiO2").value == "300 (PaO2 63 / FiO2 0.21)"


def test_sofa_needs_three_systems_and_reports_a_rise() -> None:
    assert sofa_by_day(_sofa_bundle([_lab("c1", "Creatinine", "2.5", 0), _lab("p1", "Platelets", "60", 0)]))[0] == []
    obs = [
        _lab("c1", "Creatinine", "1.0", 0), _lab("p1", "Platelets", "200", 0), _lab("b1", "Bilirubin", "0.8", 0),
        _lab("c2", "Creatinine", "2.1", 1440), _lab("p2", "Platelets", "90", 1440),
        _lab("b2", "Bilirubin", "0.8", 1440),
    ]  # fmt: skip
    days, _ = sofa_by_day(_sofa_bundle(obs))
    assert [(s.day, s.value) for s in days] == [(1, 0), (2, 4)]
    assert days[1].note == "3 of 6 organ systems charted; up 4 from Day 1"


def test_sofa_on_septic_shock_case_and_in_packet() -> None:
    from tests.conftest import bundle_for

    brief = brief_for("c21")
    assert [(s.day, s.label) for s in brief.scores.sofa] == [(1, "SOFA ≥ 10"), (2, "SOFA ≥ 7"), (3, "SOFA ≥ 3")]
    assert brief.scores.news2[0].label == "NEWS2 16"  # consciousness charted as C: complete
    p = build_packet(bundle_for("c21"), brief)
    section = p.text.split("=== CLINICAL SCORES")[1].split("===")[1]
    assert "- Day 1: SOFA ≥ 10 (5 of 6 organ systems charted) — Respiration not charted · Platelets 88" in section
    assert "Vasopressor norepinephrine 0.14 mcg/kg/min (4) [MED-" in section
    assert "FiO2 is never estimated" in section
