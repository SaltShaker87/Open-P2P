# Physician Advisor Prep App: Build Spec (v1)

Working name: **Advisor Prep**
Owner: Arman (physician advisor, Mount Auburn Hospital)
Written: November 19, 2026, from a planning interview. Every decision below was confirmed by Arman unless it is listed under Open Questions.

---

## 1. Purpose

A local, hospital-network web app that prepares physician advisors for two jobs:

1. **Secondary review**: a utilization review (UR) nurse flags a patient in an Epic workqueue (they screen with InterQual). The advisor decides status, or whether to accept a denial or appeal, and enters it in Epic.
2. **Peer-to-peer (P2P) call**: the advisor argues level of care with a payer's medical director on a live phone call.

It replaces the current Heidi AI workflow in Epic, which is limited to 3 notes, writes long notes that are hard to scan during a call, breaks its own rules, and argues facts that are not level-of-care reasons (for example "patient had a fever").

Second purpose: show hospital leadership that this can be done well, safely, and in-house, starting with Arman's physician advisor lead.

## 2. What we learned from real calls (design drivers)

- In all of Arman's first 5 P2Ps (all overturned), the reviewer did not dispute how sick the patient was on arrival. They asked about **a specific later day**: "What was being done on day 3 that required inpatient?" and "Why couldn't the patient go home the day before discharge?"
- **One documented hospital-only treatment on day 3 or later won every case**: IV diuresis, supplemental oxygen, inability to tolerate oral intake.
- One case asked for the **exact PT note wording** on how many people were needed to assist (rehab facility need).
- A weak case (coagulase-negative staph bacteremia, negative echo, "waiting for cultures") nearly lost. The app must tell the advisor honestly when a day is weak.
- Heidi's outputs violated 8 of their own rules across two examples (dramatic adjectives, upgrading "confusion" to "encephalopathy", "reasonably supported", "indicates", "meets criteria", "broad-spectrum" undocumented, two-midnight mentioned for a commercial plan, day mismatches). **Conclusion: rules must be enforced by code, not by instructions to the AI.**
- Heidi called maintenance saline at 125 mL/hr "3 days of resuscitation." Exact rate and type must be kept.

## 3. Core idea

**Gather facts once, check them in code, show them through two lenses.**

```
Epic chart  ->  Fact extraction (AI)  ->  Rule checks (code)  ->  Day grid  ->  Secondary review lens
                                                                          ->  Peer-to-peer lens
```

Every fact carries: what happened, hospital day, date and time, source document (type, author, date), the exact quoted sentence, and a category. Nothing reaches the screen without a source the advisor can click.

## 4. Data sources

| Source | Status | Use |
|---|---|---|
| Epic standard data interface (FHIR R4): Encounter, DocumentReference/Binary (clinical notes), MedicationAdministration, MedicationRequest, Observation (vitals, flowsheets incl. oxygen), DiagnosticReport, Condition, Coverage, Patient | Available today in Epic's free test environment (fhir.epic.com). Production needs Mount Auburn IT approval as a backend app. | **Primary chart source.** Build now against the test environment with fake patients. |
| Epic agent tools (MCP), announced for Q1 2027 | Not yet available | Swap in when available. The chart-gathering module must be a replaceable piece with one clean interface. |
| Epic workqueue contents | **Unknown** whether exposed by either interface | Ideal: app queue fills itself. Fallback: advisor enters the patient/encounter and the app pulls everything else. |
| Free-text box | Always | UR nurse's request text, denial reason, payer's quoted guideline wording, advisor notes. **Not** a substitute for chart gathering. |

Explicitly rejected: PDF upload; copy-pasting notes as the main workflow (too slow; Heidi pulls context in seconds, so this must too).

Copy-paste of synthetic notes is allowed **during development only**, to test extraction before the Epic test environment connection is built.

## 5. Architecture

- **Server: the Spark** (128 GB shared memory). Runs the model, rule engine, storage, and web server. Becomes a **dedicated hospital-only machine** at IT approval (wiped; no personal software, no personal remote access). Arman confirmed the donation terms allow this use.
- **Front end: a web page** opened in any hospital browser (Windows or Mac). Nothing installed on hospital PCs. Nothing stored on personal computers.
- **Model runtime: vLLM or TensorFold. Not Ollama.** Both expose an OpenAI-compatible endpoint; the app talks only to that endpoint so models and runtimes can be swapped with a config change.
- **First model to test: NVIDIA Nemotron 3.5 Bolt 74B-A9B** (mixture-of-experts, 9B active, released Oct 15, 2026, built for local RTX/DGX Spark systems; 262k context; packed 2-bit "24GB" weights for vLLM and GGUF for llama.cpp). Because the 24GB version is mostly 2-bit, also test at least one higher-precision model that fits in 128 GB, since careful fact extraction may suffer from heavy compression.
- **Precompute:** when a case enters the queue, the brief is generated immediately in the background. Volume is low (about 10 secondary reviews per day at most, arriving 1 to 2 at a time), so the Spark's modest generation speed never makes the advisor wait.
- **During a P2P call, search uses no AI**: it searches the prebuilt, checked fact base and returns in under 3 seconds.

## 6. Pipeline detail

1. **Gather**: pull encounter (arrival, admission order time and status, discharge), all notes, medication administrations, flowsheet observations, labs, coverage (payer), plus the free-text box.
2. **Extract facts** (AI): one structured record per fact (see section 7). Physician's exact diagnostic terms only.
3. **Normalize time**: map every fact to hospital day (arrival date = Day 1) and midnights passed. Keep real date and time for display.
4. **Rule checks** (code, section 8): reject or fix facts and generated text that break a rule. Log every rejection for the evaluation set.
5. **Classify**: tag each fact against the hospital-only care list (section 9) as strong, depends, weak, or not a level-of-care reason.
6. **Build the day grid**: one row per hospital day with hospital-only care, times, sources, and a strength rating.
7. **Write lens outputs** (AI, from checked facts only), then run rule checks again on the generated text.

## 7. Fact record

| Field | Example |
|---|---|
| fact_id | auto |
| hospital_day | 3 |
| datetime | 2025-01-07 21:00 |
| category | IV medication / oxygen / oral intake / vital sign acted on / lab acted on / procedure / function (PT/OT) / disposition / diagnosis (physician-documented) / admission rationale / two-midnight expectation / other |
| statement | Furosemide 40 mg IV given |
| exact_value | dose, route, frequency, rate, flow (L/min), saturation, etc. |
| source | MAR / Progress note (author, date) / Flowsheet / PT note |
| quote | exact sentence from the source |
| loc_link | which hospital-only care item it supports, if any |
| strength | strong / depends / weak / none |
| reviewer_accepted | per call, set after a P2P (section 12) |

## 8. Rules enforced in code

1. Never state or imply any criteria set (InterQual, MCG, Milliman, CMS) is "met" or "not met."
2. Banned words and phrases in generated text: "profound(ly)", "hyperpyrexia", "reasonably supported", "indicates", "suggests", "meets criteria", plus any dramatic adjective in a maintained list. "Broad-spectrum" only if a physician documented it.
3. No diagnosis unless a physician explicitly documented it (match against physician-authored notes). Never upgrade a symptom to a diagnosis.
4. "Infusion" or "drip" only for continuous administration; intermittent doses are described as IV with frequency. Keep exact fluid type and rate (maintenance vs bolus).
5. Two-midnight content appears **only** for Medicare and Medicare Advantage. Separate "expectation documented at the time of the admission decision" from "documented later."
6. Every hospital day number must match the grid exactly.
7. "Unstable vital signs" only on days with abnormal vital signs that were acted upon.
8. Every fact in the output has a source; unsourced statements are dropped.
9. Items in Possible Physician Queries appear nowhere else.
10. Secondary review lens never recommends a status.

## 9. Hospital-only care list (editable configuration)

Stored as a plain editable file the advisor (and later the group lead) can change without code.

**Backbone:** the Appropriateness Evaluation Protocol (Gertman and Restuccia, Medical Care, 1981), a published, validated, non-proprietary day-of-care protocol (if any one criterion is met, that day is appropriate). It is old, so items are modernized by Arman. **To do:** obtain the original criteria list from the paper.

**Initial draft (to be edited by Arman):**

- **Strong**: vasopressors or titrated drips (heparin, insulin, diltiazem); IV diuretics; new or increased oxygen, high-flow, BiPAP; inability to tolerate oral intake requiring IV fluids; IV electrolyte replacement with frequent lab checks; transfusion for active bleeding; alcohol withdrawal requiring IV medications; delirium requiring a sitter or restraints.
- **Depends on context**: IV antibiotics (strong before narrowing or source control; weak if outpatient IV therapy was an option); frequent IV opioids; telemetry (strong only with actionable events); labs every 6 hours (strong only if acted on).
- **Weak, flagged before the call**: fever alone; abnormal labs not acted on; waiting for cultures only; waiting for placement or a skilled nursing bed; waiting for a consult or non-urgent test; PT evaluation alone.

**Learning loop:** strength ratings are updated by real outcomes from the post-call log (for example "IV diuresis: accepted 6/6; Harvard Pilgrim 3/3").

## 10. Reference library

Built in (public government text, can be quoted):
- Medicare Benefit Policy Manual, Chapter 1, Section 10 (factors in the admission decision: severity of signs and symptoms, current medical needs, risk of an adverse event, history and comorbidities).
- 42 CFR 412.3 (two-midnight rule) and CMS guidance.
- CMS-4201-F (2024 Medicare Advantage rule): MA plans must follow the two-midnight rule; internal criteria must be publicly accessible; MA plans do not get the two-midnight presumption, but the benchmark applies.
- Medicare Program Integrity Manual, Chapter 6, Section 6.5.
- Medicare recertification requirements for long stays (confirm exact threshold from the official text).

Per-payer folders (each payer's own publicly posted medical necessity guidelines; Massachusetts law, M.G.L. c.176O §16, requires carriers to post them):
1. **Point32Health** (Harvard Pilgrim and Tufts Health Plan, including Tufts Medicare Preferred): about half of current volume (20 of 42 logged cases).
2. **MassHealth** and MassHealth plans (WellSense/BMC, Tufts Network Health).
3. Others as cases arrive (Cigna, UHC, Aetna, Blue Cross MA, CCA, Wellpoint).

When a reviewer quotes a guideline, the advisor pastes the wording; the app checks the day grid against that specific text.

The app never contains or reproduces InterQual or MCG content.

## 11. Request types

The app guesses the type from the UR nurse's message; the advisor confirms with one click. The type decides what the brief leads with.

| Type | Leads with |
|---|---|
| Admission status (inpatient vs observation) | Admission-time facts; two-midnight expectation documented at admission (Medicare/MA) |
| Continued stay | Today's hospital-only care, trend, discharge barriers labeled medical or non-medical |
| Change inpatient to observation | For Medicare: Condition Code 44 requirements (before discharge, UR physician concurrence) |
| Denial received (accept / P2P / written appeal) | Day grid strength by day, how this payer has acted on similar arguments |
| Medicare recertification | Day count and what the recertification requires |
| Other | Nurse's question verbatim plus general facts |

## 12. Screens

### 12a. Queue
- Cases from the workqueue (or entered manually), with request type, payer, hospital day, and "brief ready" status.
- "Follow-up" list: cases the advisor marked Monitoring return each morning.

### 12b. Secondary review screen (one screen, no time pressure, neutral)
- Top: UR nurse's message verbatim; request type; payer; hospital day and midnights passed; status and order time.
- Day grid (color-coded strength).
- Side by side: "Supporting inpatient" and "Supporting a lower level of care."
- Current status (last 24 hours), Diagnosis support with duration, Discharge plan and barriers (medical / non-medical), Documentation gaps, Questions for attending.
- For Monitoring cases: "What changed since your last review" at the top.
- **Decision panel mirroring the Epic form:** Inpatient, Observation, Extended Recovery, Emergency, Outpatient, M1, Appeal, Accept Denial, MCR Recert (editable list). Advisor picks; app never picks.
- After the pick: a **short PA comment** sized for Epic's one-line box, copy with one click. Full note (Arman's secondary review template, improved) also available.
- Every fact clickable to its source sentence.

### 12c. Peer-to-peer call screen (single desktop screen, headset, keyboard and mouse)
- Opening statement at top in large text (3 to 4 sentences, plain numbers).
- Day grid with strong / moderate / weak coloring; weak days flagged with the challenge to expect.
- **Instant search box** (no AI): "day 3", "oxygen", "PT", "discharge". Results in under 3 seconds with quote and source.
- "Day before discharge" panel: what changed between that day and discharge day.
- Payer panel: Medicare/MA two-midnight status, or cited payer policy.
- Function panel: PT/OT wording verbatim with date and author.
- AI question box as a backup only (slower; answers marked as unchecked).

### 12d. Post-call log (about 30 seconds)
- Reviewer's actual arguments (free text or picks), which day was challenged, outcome.
- **One-click "reviewer accepted this" on grid facts.**
- Produces: (1) a row matching the group's shared Excel file, in this exact column order, ready to paste:
  `Patient Name | Patient MRN | Service Department | Admission Date | Discharge Date | Level of care on discharge | Primary Payer | Secondary Payer | Date of Denial | Denial Reason | Peer to Peer offered | Peer to Peer Accepted | Peer to Peer Date | PA for Peer to Peer | Peer to Peer Outcome | Final Determination | Additional Notes`
  and (2) a de-identified record in the app's permanent log (payer, diagnosis category, length of stay, day challenged, arguments, accepted facts, outcome).

## 13. Privacy, storage, access

- Identified patient data only on the Spark, on the hospital network, after IT approval. Before approval: **fake patients only**.
- Case files deleted 30 days after a final determination is entered; anything older than 120 days deleted automatically; manual delete anytime.
- De-identified post-call log kept permanently.
- Access record: who opened which case, when.
- Read-only access to Epic. No writing back into the chart (copy-out only).
- Sign-in required (method to be agreed with IT).

## 14. Evaluation and model selection

- **Test set:** about 20 synthetic cases with answer keys: the key late-day facts, weak days, correct two-midnight status, and traps (symptom-to-diagnosis upgrades, maintenance fluid mislabeled as resuscitation, oral vs IV confusion, day-number mismatches, commercial plan with two-midnight bait).
- Run several local models on the Spark plus a top cloud model as a quality ceiling (fake data only). Pick the best local model that clears the bar. **Real data only ever goes to the local model.**
- Rerun the full set on every model, prompt, or rule change.
- Metrics: fact accuracy, missed key facts, rule violations, correct strength rating per day, time to prepare a brief, time to answer "what happened on day X" in the call screen.

## 15. Head-to-head vs Heidi (demo for the physician advisor lead)

Same 10 synthetic cases through Heidi and through the app. Compare prep time, factual errors, rule violations, and seconds to find the key day-3 fact. The lead then decides who sees it next.

## 16. Build stages

0. **Setup**: vLLM or TensorFold on the Spark with Nemotron 3.5 Bolt; Epic test environment (fhir.epic.com) developer account.
1. **Test set and evaluation harness** (section 14) before any features.
2. **Fact extraction + rule engine** working on synthetic text.
3. **Day grid + secondary review screen + PA comment.**
4. **P2P call screen + instant search + post-call log + Excel row.**
5. **Epic test environment chart gatherer** (standard data interface), replacing synthetic text input. Research: workqueue access.
6. **Head-to-head vs Heidi; demo to the lead.**
7. **IT approval path**: dedicated Spark, sign-in, access record, security review, then real use. Switch to Epic agent tools when available (Q1 2027 or later).

Later (not v1): written appeal letters (the day grid already holds the material); daily level-of-care watchlist; Epic write-back.

## 17. Engineering standards

- End-to-end tests of every screen as a user would use them (browser automation), including the call-screen search timing.
- Pixel-level review of every screen; layout must be clean and readable at a glance.
- Zero lint warnings, zero failing tests, zero flaky tests. Fix any found, even if unrelated to the current task.
- Bug fixes start by reproducing the bug end to end as a user would see it.

## 18. Open questions

1. What does **"M1"** mean on the Epic secondary review form? (Ask the group lead or a senior UR nurse.)
2. Does marking **"Monitoring"** keep the patient in the Epic workqueue?
3. Can Epic's standard data interface or the new agent tools **read workqueue contents**?
4. Exact **Medicare recertification** day threshold (confirm from official text).
5. Full **Appropriateness Evaluation Protocol** criteria list (obtain the 1981 paper).
6. Massachusetts rules on **proprietary criteria** (211 CMR 52.07): confirm before relying on them on calls; check with compliance before citing regulations on calls.
7. Which **Epic data categories** Mount Auburn IT will approve for a backend app (notes, medications, flowsheets).
8. TensorFold license (sources disagree: Apache-2.0 vs MIT) and Spark driver requirement (R580 or newer).
