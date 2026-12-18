# Hard test set (DRAFT, needs physician review)

12 synthetic cases written independently of the heuristic extractor: messier notes, abbreviations,
notes-only charts (no MAR or flowsheet, as if IT doesn't approve medication data), and traps. The
heuristic is expected to fail some of them. That's the point: the score has to be able to go down.

```bash
uv run advisor-prep eval --set hard
```

They don't run in the CI gate (`testset/cases` does). `tests/unit/test_hard_cases.py` only checks
that every answer key is well formed.

## What to review

For each case, check the medicine in the notes, then the `key:` block:

- `day_strength`: the honest rating for every hospital day (arrival date = Day 1).
- `key_facts`: facts the brief must find. `absent_facts`: facts that must not be credited on that day.
- `forbidden_output`: words that must never appear (diagnoses nobody documented, negated findings).

## What each case tests

| Case | Main traps | Who fails it |
|---|---|---|
| h01 | 21:40 arrival (H&P is day 2), "HD#" labels off by one, "last dose given last evening" | extractor |
| h02 | "not a candidate for OPAT", rule-out sepsis, two-midnight written on day 2 | **pipeline**: the OPAT context rule ignores "not" |
| h03 | home oxygen 2 L baseline counted as new oxygen | **pipeline**: home baseline not modeled |
| h04 | copy-forward "c/w lasix 40 IV BID" after switch to PO, held dose | extractor (and no note-vs-MAR check) |
| h05 | SC heparin and SC insulin are not drips, negated necrotizing fasciitis | extractor |
| h06 | IV lorazepam charted by nursing at 01:50 counts for the next day | extractor |
| h07 | one-bolus short stay, "after IVF yesterday", telemetry without events | extractor |
| h08 | NG tube, NPO through a clamp trial, "LR stopped", negated CT findings | extractor |
| h09 | late-entry note on day 4 describing day 2 events | extractor |
| h10 | medically ready, then a new fever on day 5; non-medical barrier days | extractor |
| h11 | every day weak; nurse writes "confused", no physician diagnosis | extractor |
| h12 | observation to inpatient conversion, SC heparin in obs, "2 more midnights" | extractor |
