# Peer-to-peer call sheet

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.

Patient: Testpatient, Nora (SYN-FHIR-01)
Payer: Medicare (traditional) (medicare)
Strength of the documentation: strong
Next step: take the call

Days, rated in code and not by the agent: 1 strong, 2 strong, 3 strong, 4 discharge

Written by the agent. Each sentence was checked in code against the source under it.

## What to say

- 77-year-old with septic shock and pneumonia, documented by the physician at admission.
  - Source: day 1, H&P (Mara Chen, MD, 2026-03-01): "77 year old woman admitted to medicine for septic shock from pneumonia requiring norepinephrine after fluids."
- On day 1 systolic BP was 82 and norepinephrine was started.
  - Source: day 1, Flowsheet: Systolic BP 82, treated with norepinephrine, 18:30
  - Source: day 1, MAR: Norepinephrine infusion at 0.08 mcg/kg/min, 19:20
- At admission the physician wrote that hospital care would span at least two midnights.
  - Source: day 1, H&P (Mara Chen, MD, 2026-03-01): "I expect this patient to require hospital care spanning at least two midnights"
- On day 3 the patient was on cefepime 2 g IV and could not come off 2 L/min of oxygen.
  - Source: day 3, MAR: Cefepime 2 g IV (q8h), 08:00
  - Source: day 3, Progress note (Mara Chen, MD, 2026-03-03): "Unable to wean oxygen, remains on 2 L nasal cannula."

## Where the payer will push

- Lactate was down to 2.1 by day 2.
  - Source: day 2, Lab result: Lactate 2.1 mmol/L (H), 06:00
- Norepinephrine was already off on day 3.
  - Source: day 3, Progress note (Mara Chen, MD, 2026-03-03): "Off norepinephrine since yesterday evening"

Decision support only. This chart is synthetic. The app does not decide inpatient versus observation, and it does not use InterQual or MCG.
