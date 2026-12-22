# Peer-to-peer call sheet

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.

Patient: Testpatient, Hugo (SYN-FHIR-02)
Payer: Tufts Medicare Preferred (medicare_advantage)
Strength of the documentation: weak
Next step: ask the attending first

Days, rated in code and not by the agent: 1 strong, 2 discharge

Written by the agent. Each sentence was checked in code against the source under it.

## What to say

- 67-year-old with pneumonia, documented by the physician.
  - Source: day 1, H&P (Owen Patel, MD, 2026-04-02): "Ceftriaxone 1 g IV once in the emergency department."
- On day 1 the patient needed oxygen at 2 L/min and ceftriaxone 1 g IV.
  - Source: day 1, Flowsheet: Oxygen 2 L/min by supplemental oxygen, 10:00
  - Source: day 1, MAR: Ceftriaxone 1 g IV (once), 10:10

## Where the payer will push

- On day 2 the patient was on room air, eating, and on oral azithromycin 500 mg.
  - Source: day 2, Progress note (Owen Patel, MD, 2026-04-03): "Tolerating a regular diet."
  - Source: day 2, Progress note (Owen Patel, MD, 2026-04-03): "Weaned to room air overnight."
  - Source: day 2, MAR: Azithromycin 500 mg PO (daily), 09:30
- No two-midnight expectation was documented at the admission decision.
  - Source: Calculated from the chart
- The admitting physician planned a short stay.
  - Source: day 1, H&P (Owen Patel, MD, 2026-04-02): "A short observation stay is reasonable"

## Ask the attending

- What did you expect at the time of the order about how long hospital care would be needed?
- Was there a concern on day 1 that is not written in the note?

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.
