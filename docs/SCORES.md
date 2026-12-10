# Clinical scores for level-of-care review

Reference list of published, non-proprietary scores that can support or challenge an inpatient
level-of-care (IPLOC) determination, with the build order agreed for Advisor Prep.

## Ground rules

- **Almost no score was validated to separate inpatient from observation.** Most were validated for
  hospital vs. home, or for risk of death or deterioration. Use them to:
  - answer "could have been managed as an outpatient" (hospital vs. home scores);
  - support **risk of an adverse event**, one of the factors in the admission decision (MBPM Ch. 1 §10);
  - stay honest: a middling result (HEART 4–6, PSI class III) can point toward observation. Show
    results neutrally, whichever way they point.
- Scores are calculated **by code**, never by the AI. The AI may quote them and cite their component
  tags, but never recalculates or computes another score.
- Missing inputs are shown as missing and never filled in. Where every component is zero or more,
  an incomplete total is shown as a lower bound ("≥ N").
- Condition scores show only when a physician documented the diagnosis.
- Every component keeps the id of the row it came from, so the packet can tag it and the advisor can
  open the source.
- Never include InterQual or MCG content. Never say criteria are "met" or "not met".

"Inputs" below: **structured** = labs, vitals or MAR; **+ notes** = also needs a few facts from notes;
**notes** = mostly notes or clinical judgment.

## Across conditions

| Score | Validated for | Cutoff that matters | Inputs | Fit | Status |
|---|---|---|---|---|---|
| NEWS2 (RCP 2017) | Deterioration and death | ≥5 medium, ≥7 high | Structured (consciousness not yet mapped) | High | **Built** |
| KDIGO AKI (creatinine) | AKI stage | Stage 1–3 | Structured | High | **Built** |
| Lab threshold flags | — | See table below | Structured | High | **Built** |
| SOFA (Sepsis-3) | Organ dysfunction and death | Rise of ≥2 | Structured (GCS from flowsheet) | High: sepsis clinical-validation denials | **Built** |
| qSOFA | Death in suspected infection | ≥2 | Structured + mental status | Low: SSC 2021 advises against using it alone | — |
| SIRS | Inflammatory response | ≥2 | Structured | Low: sensitive, not specific | — |

### SOFA (built)

Worst value of each organ system per hospital day, from the 1996 table (Vincent et al.):

- **Respiration:** arterial PaO2 only (venous pO2 ignored) over a charted FiO2 within the hour before, or
  0.21 on room air. FiO2 is never estimated from a nasal-cannula flow rate, so on nasal cannula this
  system shows "not charted". 3–4 points require respiratory support (ventilator, BiPAP/CPAP, high flow).
- **Coagulation:** platelets. **Liver:** total bilirubin. **Renal:** creatinine only (no urine output).
- **CNS:** GCS total from the flowsheet (LOINC 9269-2).
- **Cardiovascular:** MAP charted or calculated from SBP and DBP charted together; vasopressors from the
  MAR by mcg/kg/min dose. A norepinephrine, epinephrine or dopamine drip without a mcg/kg/min dose scores
  the lowest tier it could be, shown as "≥". Vasopressin and phenylephrine are not in the 1996 table and
  add no points (a note says so).
- At least 3 of 6 systems must be charted for a day's total. A rise of 2 or more from Day 1 is noted.

The FHIR gatherer now also maps diastolic BP, MAP, GCS, ACVPU (which completes NEWS2) and FiO2 (the
ventilator FiO2 code 19994-3 was previously misread as an oxygen flow).

### Lab threshold flags (built)

| Flag | Cutoff | Source |
|---|---|---|
| Lactate | >2 mmol/L; ≥4 mmol/L | Sepsis-3 (2016); CMS SEP-1 |
| Sodium low | <125 mmol/L | European hyponatraemia guideline (Spasovski 2014) |
| Potassium low | <2.5 mmol/L | Kardalas et al. 2018 review |
| Potassium high | ≥6.0 moderate; ≥6.5 severe | UK Kidney Association 2020 |
| pH low | <7.35 | Normal range 7.35–7.45 |
| Hemoglobin low | <7 g/dL | AABB 2023 transfusion guideline |
| Hemoglobin fall | ≥2 g/dL within 48 h | ISTH major bleeding definition |
| Troponin | Flagged high by the lab only (no cross-assay cutoff) | Fourth Universal Definition of MI (2018) |
| Lab critical value | HH / LL / critical flag from the lab | Reporting lab |

One row per flag with the worst result, how many results crossed, and the latest result. Checked
analytes with no result in the record are listed as "not in the gathered record" so the AI cannot call
them normal.

## Pneumonia

| Score | Validated for | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| PSI / PORT | 30-day death; site of care | Class IV–V hospital; III brief stay | Structured + notes (comorbidities, nursing home, effusion) | High: IDSA/ATS 2019 prefers it. **Built** |
| CURB-65 | 30-day death | 0–1 home, 2 hospital, ≥3 severe | Structured + confusion | High. **Built** |
| IDSA/ATS severe CAP | ICU need | 1 major or ≥3 minor | Mostly structured | Medium |

### CURB-65 and PSI (built)

- Shown only when a physician documented pneumonia (the same negation-checked diagnosis list the brief uses).
- Worst values in the first 24 hours after arrival (from 1 hour before, for triage labs). The pleural
  effusion search covers notes from the first 48 hours.
- **Confusion / altered mental status:** an ACVPU row other than Alert, or a non-negated mention
  (confused, disoriented, altered mental status, delirium, encephalopathy...) in a physician or nursing
  note from the first 24 hours. ACVPU Alert or "alert and oriented x3" counts as documented absence.
  Otherwise it is unknown.
- **Comorbidities and nursing-home residence:** non-negated mentions in physician notes, quoted and
  cited. "Not found" is unknown, never absent, so PSI is usually a lower bound ("PSI ≥ N, class III or
  higher"). Neoplastic disease counts only if active or diagnosed within a year: the quote is shown so
  the advisor can verify.
- **PSI class I** is never assigned: it needs confirmed absence of comorbidities. 70 or fewer points
  shows as class II.
- Units: urea mmol/L is converted to BUN (×2.8); glucose mmol/L ×18; hematocrit as a fraction ×100.
  PSI pH must not be venous; PaO2 must be arterial, else SpO2 < 90% is used.

## Heart failure

| Score | Validated for | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| ADHERE tree | In-hospital death | BUN ≥43, SBP <115, Cr ≥2.75 | Structured | High |
| EHMRG | 7-day death (ED disposition) | Risk groups | Mostly structured | Medium–High |
| Ottawa HF Risk Scale | Serious adverse events | ≥1–2 | Structured + walk test | Medium |
| GWTG-HF | In-hospital death | Continuous | Structured + COPD history | Medium |

## COPD

| Score | Validated for | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| BAP-65 | Death and ventilation | Class by count + age | Structured + mental status | High |
| DECAF | In-hospital death; early discharge | 0–1 low, ≥3 high | Structured + dyspnea scale, consolidation | Medium |
| GOLD hospitalization indications | — (checklist) | Any one | Notes | Medium |

## GI bleeding

| Score | Validated for | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| Glasgow-Blatchford | Need for intervention | 0–1 outpatient (ACG 2021) | Structured + notes | High |
| AIMS65 | In-hospital death | ≥2 | Structured + mental status | Medium |
| Oakland (lower GI) | Safe discharge | ≤8 discharge (BSG 2019) | Mostly structured | Medium–High |

## Chest pain, PE, syncope

| Score | Validated for | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| HEART | 6-week major cardiac events | 0–3 home, 4–6 observation, ≥7 intervention | Structured + notes | Medium: usually supports observation |
| sPESI / Hestia | 30-day death; outpatient PE | sPESI 0 or Hestia negative → home (ESC 2019) | Vitals + notes | High for PE |
| Canadian Syncope Risk Score | 30-day serious adverse events | Risk tiers | Structured + notes | Medium |

## Other conditions

| Score | Condition | Cutoff that matters | Inputs | Fit |
|---|---|---|---|---|
| DKA severity (ADA 2024 consensus) | DKA | Severity by pH, bicarbonate, mental status | Structured | High |
| BISAP | Pancreatitis | ≥3 | Structured + notes | High |
| Modified Marshall | Pancreatitis | Organ failure >48 h = severe (Revised Atlanta) | Structured | Medium–High |
| PAWSS | Alcohol withdrawal | ≥4 | Notes | Medium–High |
| CIWA-Ar (read, not calculated) | Alcohol withdrawal | >15–20 | Nursing flowsheet | High if Epic exposes it |
| Eron / IDSA SSTI | Cellulitis | Class III–IV; SIRS; failed oral therapy | Notes | Medium |
| 4AT / CAM | Delirium | Positive | Nursing charting | Medium |
| AM-PAC 6-Clicks | Function | Low raw score | PT/OT charting | Disposition only |

## Left out

- Readmission scores (LACE, HOSPITAL): about the future, not current need.
- Diagnostic scores (Wells, PERC, CHA₂DS₂-VASc, LRINEC): "does the patient have X", not "where to treat".
- MELD, Child-Pugh: long-term prognosis.
- Ranson: superseded by BISAP and Marshall.
- No validated admission score exists for AF with fast ventricular rate, UTI/pyelonephritis, or
  dehydration. For those, only lab flags and NEWS2/SOFA apply.

## Condition scores: how they are built (all built)

Code: `advisor_prep/condition_scores/` (`base.py` holds the shared rules below).

- **Diagnosis gate.** A physician's non-negated mention, skipping "history of X" phrasing. Heart failure
  and COPD need acute wording ("acute on chronic", "exacerbation"), so a history line in another
  admission does not bring the score in. Chronic pancreatitis alone does not count. "Pleuritic chest
  pain" does not bring in HEART.
- **Documented absence.** "No melena", "denies syncope" and "no history of stroke" count as 0.
  "Possible", "rule out" and "concern for" stay unknown. For past problems the wording must be about
  history: "no signs of DTs" today is not "no previous DTs".
- **Ranges.** When an unknown item could lower a score (Canadian Syncope has negative items), the
  label shows the charted total and the possible range instead of "≥".

| Score | Where it differs from the paper |
|---|---|
| Glasgow-Blatchford | Upper GI bleed. If the physician wrote only "GI bleed", both GBS and Oakland show, with a note. |
| Oakland | Lower GI bleed. Rectal exam read from notes (blood vs. no blood). |
| ADHERE | Tree on worst BUN, SBP and creatinine in 24 h (the paper used admission values). Shows "not determinable" when BUN or SBP is missing. |
| BAP-65 | Altered mental status: ACVPU, GCS < 14, or a confusion mention. Age is shown as context; class is I–V. |
| DKA severity | Lowest pH and bicarbonate in 24 h; falls back to a value a physician wrote in a note (quoted). The more severe grade is shown. Anion gap and glucose are context. |
| BISAP | SIRS counts as present with 2 criteria charted; absent only if it cannot reach 2. |
| Modified Marshall | Whole stay. SBP < 90 scores ≥ 1 unless pH is charted (fluid response is not in the data). Persistent = failing readings spanning over 48 h with no normal reading between. |
| HEART | History (suspicion) is always unknown. ECG read from note wording. Troponin flagged high counts ≥ 1 (the multiple of the limit is not available). A physician-written HEART score is shown alongside. |
| sPESI | Hestia is not scored (judgment items). |
| Canadian Syncope | ECG items (QTc, QRS, axis) from note numbers or wording; ED diagnosis from physician notes in the first 24 h. |
| PAWSS | History items from physician notes; a prior withdrawal seizure or DTs implies a prior withdrawal episode. |

## Build order (done)

1. Lab threshold flags
2. SOFA (test case c21 septic shock)
3. CURB-65 + PSI
4. Glasgow-Blatchford + Oakland
5. ADHERE + BAP-65
6. DKA severity, BISAP + modified Marshall
7. HEART, sPESI, Canadian Syncope, PAWSS (Hestia not scored)
