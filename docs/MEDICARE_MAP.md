# Medicare evidence map

Shown only for Medicare and Medicare Advantage patients (spec rule 5), on the secondary review screen.
The checklist, its citations, and every word list it matches are in `config/medicare_map.yaml` and can be
edited without code. Nothing in it comes from InterQual or MCG, and no status ever says a rule is met.

## Two passes

1. **Code (always, no AI).** `advisor_prep/medicare_map.py` builds the map with each brief from the checked
   facts, the scores and the notes.
2. **AI (button: Medicare Evidence Map).** The model reads the notes for the items that need reading and
   returns JSON (`advisor_prep/medicare_ai.py`). Code then checks every answer before it is shown.

## Items

| Item | Basis | Code pass | AI pass |
|---|---|---|---|
| Inpatient order | 42 CFR 412.3(a)-(c) | Encounter order time and status | — |
| Expectation of care across 2+ midnights, at the admission decision | 412.3(d)(1) | Two-midnight facts written by the window end | Quotes every expected-stay statement; code sets the timing |
| Expectation documented later | 412.3(d)(1) | Two-midnight facts after the window | (same item as above) |
| Reasons for admission | 412.3(d)(1) | Admission-rationale facts in the ED note or H&P | Yes |
| Severity of signs and symptoms | 412.3(d)(1), (d)(3); MBPM Ch. 1 §10 | Acted-on abnormal vitals and labs; NEWS2, SOFA and lab flags as context | Yes |
| Current medical needs | same | Strong or depends hospital-only care from the grid | Yes |
| Risk of an adverse event | same | Risk wording in practitioner notes; condition scores as context | Yes |
| History and comorbidities | same | History wording in practitioner notes | Yes |
| Unforeseen circumstance | 412.3(d)(1) | Only for stays under 2 midnights: death, transfer, AMA, hospice, faster recovery | Yes |
| Inpatient-only procedure | 412.3(d)(2); 419.22(n) | Procedure names matched against a seed list; other operations flagged to check | — |

Medicare Advantage adds four call points (42 CFR 422.101(b)(2), 422.101(b)(6), 422.138(c), 422.566(d)), also
shown on the P2P call screen's payer panel.

## Rules the code enforces

- **"At the admission decision"** means a note written no later than `timeline.admission_window_hours`
  (settings, default 12) after the admission order. Timing always comes from the note's time, never the model.
- **Practitioner notes only** (physician, NP, PA) count for the expectation, reasons, risk and history.
  Nursing and case management notes are shown and flagged.
- **Code word match misses are labeled as such** ("Not found by the app's word match"), not "Not documented",
  for the items that need reading notes.
- **AI answers:** every checklist item must be answered (missing items show as unclear); every tag must exist;
  every quote must appear word for word in the tagged record; UR messages are not evidence; quotes written
  after the decision window do not count for the admission-decision items; DOCUMENTED needs at least one
  quote that passed every check; and when the code pass found a quote the model missed, the item is flagged.
- **Calculated scores are context**, never the practitioner's documentation of severity or risk.

## Known limits

- The inpatient-only list is matched by procedure name, not CPT code. CMS is phasing the list out (285
  services removed in CY 2026, 637 in CY 2027, complete by 2029). Update the seed list each January and
  always confirm the CPT code in the current OPPS Addendum E.
- Who wrote and signed the admission order is not in the gathered record yet.
- The 422.138(c) and 422.566(d) call points are summaries; verify the current text before quoting them.
- The code pass's word lists are tuned to the synthetic notes; real Epic notes will need more phrasings, which
  is what the AI pass is for.
