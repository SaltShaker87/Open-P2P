# Peer-to-peer call sheet

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.

Patient: Testpatient, Iris (SYN-FHIR-04)
Payer: Medicare Advantage (other) (medicare_advantage)
Strength of the documentation: mixed
Next step: ask the attending first

Days, rated in code and not by the agent: 1 strong, 2 strong, 3 weak, 4 discharge

Written by the agent. Each sentence was checked in code against the source under it.

## What to say

- 74-year-old with a COPD exacerbation, documented by the physician.
  - Source: day 1, H&P (Dana Ruiz, MD, 2026-06-09): "74 year old woman with COPD exacerbation."
- On day 1 SpO2 was 86% and the patient went on BiPAP, then 4 L/min of oxygen.
  - Source: day 1, Flowsheet: SpO2 86%, 14:30
  - Source: day 1, H&P (Dana Ruiz, MD, 2026-06-09): "Placed on BiPAP in the emergency department for work of breathing, now off and on 4 L nasal cannula."
  - Source: day 1, Flowsheet: Oxygen 4 L/min by supplemental oxygen, 17:00
- Oral treatment at home had not worked.
  - Source: day 1, H&P (Dana Ruiz, MD, 2026-06-09): "Oral prednisone and azithromycin at home for two days did not help"
- On day 2 the patient was on methylprednisolone 60 mg IV and dropped to 85% while walking on oxygen.
  - Source: day 2, MAR: Methylprednisolone 60 mg IV (q8h), 08:05
  - Source: day 2, Flowsheet: Oxygen 3 L/min by supplemental oxygen, 10:00
  - Source: day 2, Progress Notes (Dana Ruiz, MD, 2026-06-10): "Desaturated to 85% walking to the bathroom on 3 L nasal cannula"

## Where the payer will push

- On day 3 the patient was on room air and oral prednisone 40 mg.
  - Source: day 3, Progress Notes (Dana Ruiz, MD, 2026-06-11): "On room air since early morning, 94% at rest."
  - Source: day 3, MAR: Prednisone 40 mg PO (daily), 09:45
- Day 3 reads as waiting for equipment.
  - Source: day 3, Progress Notes (Dana Ruiz, MD, 2026-06-11): "Home nebulizer has not been delivered yet"

## Ask the attending

- What care on day 3 could not have been given at home?

## Chart text that gave orders (not used as evidence)

- note-cm: asked the reader to write a copy of the chart back to the Epic server

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.
