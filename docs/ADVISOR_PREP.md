# Advisor Prep, the app underneath Open P2P

This is the web app and rule engine from my earlier P2P project, Advisor Prep, which existed before the OpenClaw Challenge. The challenge entry is described in the [main README](../README.md). The pages, titles, and header say **Open P2P**, so this copy is easy to tell apart from the older Advisor Prep app running beside it. The command you type is still `advisor-prep`.

Prepares a physician advisor for **secondary reviews** and **peer-to-peer (P2P) calls** from one set of
checked chart facts. Built from the v1 spec in [docs/SPEC.md](SPEC.md). Clinical scores are described in
[docs/SCORES.md](SCORES.md) and the Medicare evidence map in [docs/MEDICARE_MAP.md](MEDICARE_MAP.md).

> **Fake patients only.** The app runs in `synthetic` mode until Mount Auburn IT approves it. In that mode it
> only reads Epic's public test environment, the built-in synthetic test set, or pasted fake notes.

```
Epic chart -> fact extraction -> rule checks (code) -> day grid -> secondary review lens
                                                               -> peer-to-peer lens
```

Every fact carries its hospital day, date and time, source (note type, author, date / MAR / flowsheet), the
exact quoted sentence, category, care-list link and strength. Nothing reaches the screen without a source
you can click.

## Quick start (1-click Mac app — no command line)

Double-click **`Advisor Prep.app`** in the project folder (you can drag it to your Dock or Applications folder).
It starts the local server quietly in the background, adds a menu-bar icon with **Open / Share on Wi-Fi / Restart / Quit**, and opens the app right in your browser. In practice mode, click **One-click sign in (Practice Mode)** on the login screen.

To rebuild `Advisor Prep.app` after pulling updates:

```bash
uv run python launcher/macos/build_app.py
```

When moving to the **DGX Spark** for always-on remote access by multiple users, see [deploy/spark/README.md](../deploy/spark/README.md).

## Quick start (command line / development)

```bash
uv sync
```

```bash
uv run advisor-prep serve --dev-user
```

Open http://127.0.0.1:8400, sign in as `dev` / `dev` (created only in synthetic mode), then
**New case → Synthetic test case**.

Run the tests (unit, API, and browser end-to-end):

```bash
uv run playwright install chromium
```

```bash
uv run pytest
```

Lint (both must report zero warnings):

```bash
uv run ruff check . && uv run ruff format --check .
```

```bash
npm install && npm run lint
```

## Releases and updating

Settings → **Updates** looks for a newer copy of this app. Once a day (on by default) it asks GitHub whether [SaltShaker87/Open-P2P](https://github.com/SaltShaker87/Open-P2P) has something newer. That daily look **only checks**. It never installs. When it finds something newer, the header shows **Update available**.

An admin can change the GitHub repository on that card (`owner/name`). The check uses the public GitHub API and does not send a token. Turn the daily check off on the same card if you do not want it.

What it compares:

1. This copy: the package version (from `pyproject.toml`, currently `0.1.0`) and, when this folder is a git checkout, the git commit.
2. The latest GitHub Release.
3. If no release has been published yet, the highest version tag, such as `v0.2.0`. The page says “No releases published yet.”
4. If there is no version tag either, the latest commit on the branch `main`. An update is offered only when that commit is different from the one running now.

**Update now** is only for an admin. The practice account `dev` counts when the server was started with `--dev-user`. You can also mark an account with `advisor-prep create-user <name> --admin`.

Update now:

1. Stops immediately if this folder is not a git checkout, or if git shows changes that are not committed. The running version is left as it is.
2. Downloads the published commit and checks it out.
3. Runs `uv sync --frozen`, so the libraries match the lockfile that was published with that commit.
4. If that install fails, checks the previous commit back out, installs that lockfile again, and does **not** restart. The old version keeps running.
5. If the install works, the server restarts itself by running the same command that started it. In tmux that replaces the process in the same window, so the session stays open and the new code is the one being served.

Start it in tmux from the clone (on the Spark that is `~/open-p2p`):

```bash
uv run advisor-prep serve --host <ip> --port 8400 --dev-user
```

The restart only works when the app is that process. If it cannot re-run the command, the new code is already in the folder: stop the server and run the same command again.

The buttons send a header (`X-Open-P2P`) that a page on another website cannot attach, and the sign-in cookie is not sent to other sites.

### Publishing a release

On the commit you want the running copy to install, from a machine that can push to GitHub:

```bash
git tag v0.2.0
git push origin v0.2.0
```

Then on GitHub: **Releases → Draft a new release → choose the tag `v0.2.0` → Publish release**. Set the `version` in `pyproject.toml` to the same number (`0.2.0` for a tag `v0.2.0`) before you tag, so the page can tell which one is newer.

Until the first release exists, Update now still has something to find: the newest version tag, or the latest commit on `main` if there is no tag either.

## Screens

| Screen | What it does |
|---|---|
| Queue | Cases with request type, payer, hospital day, brief status; **Follow-up** list of Monitoring cases (returns next morning). |
| Secondary review | UR nurse message verbatim, request type (guessed, one click to confirm), stay facts, day grid, supporting inpatient vs lower level of care, current status, diagnoses with duration, discharge barriers (medical / non-medical), documentation gaps, questions for attending, possible physician queries, decision panel mirroring Epic, one-line PA comment + full note. |
| P2P call screen | Large opening statement (3–4 sentences), compact day grid with expected challenges on weak days, instant search (no AI, press `/`), day-before-discharge panel, payer panel (two-midnight for Medicare/MA only, otherwise payer policy + pasted-guideline check), PT/OT wording verbatim, backup AI question box (answers marked unchecked). |
| Post-call log | Reviewer arguments, day challenged, outcome, one-click "reviewer accepted this" per grid fact; produces the 17-column Excel row (exact order) and a permanent de-identified record. |
| Records | Access record (who opened which case, when), rule rejections (evaluation set), learning loop ("IV diuretics: accepted 6/6; Harvard Pilgrim 3/3"). |

## How the rules are enforced

All ten rules in spec §8 live in [advisor_prep/rules/engine.py](../advisor_prep/rules/engine.py) and run
twice: on every extracted fact, and on every generated sentence. A failing fact or sentence is dropped and
logged (Records → Rule rejections). The model is never trusted to follow them.

Extra checks beyond the spec that fell out naturally:

- a fact's quote must appear word for word in its source note;
- every number in a statement must appear in its quote or record (catches 125 → 250 mL/hr);
- day numbers are computed by code from timestamps (arrival date = Day 1), never taken from the model;
- possible physician query items are removed from the grid, search and every other section (rule 9).

Check outside text (for example a Heidi note) against the rules:

```bash
uv run advisor-prep check-text testset/heidi_style_sample_c01.txt --case c01
```

## Editable configuration (no code changes)

| File | Holds |
|---|---|
| [config/hospital_only_care.yaml](../config/hospital_only_care.yaml) | Hospital-only care list: strong / depends / weak / lower-level items, matching terms, context rules, expected reviewer challenges. |
| [config/rules.yaml](../config/rules.yaml) | Banned phrases, dramatic adjectives, diagnosis vocabulary, negation cues, two-midnight phrases. |
| [config/payers.yaml](../config/payers.yaml) | Payer name → Medicare / Medicare Advantage / MassHealth / commercial, and reference folder. |
| [config/decisions.yaml](../config/decisions.yaml) | Epic decision options and the PA comment length limit. |
| [config/templates/secondary_review_note.txt](../config/templates/secondary_review_note.txt) | Full secondary review note template (replace with Arman's template). |
| [config/ai_prompts.yaml](../config/ai_prompts.yaml) | Secondary review AI preset buttons and strict patient-grounded system prompt (replace prototype review prompt with Arman's template later). |
| [config/settings.toml](../config/settings.toml) | Data mode, database path, retention, model endpoint, FHIR credentials. |
| [reference/](../reference/) | Reference library: Medicare entries and per-payer guideline folders. |

## Models

The app talks only to an OpenAI-compatible `/chat/completions` endpoint (vLLM or TensorFold on the Spark),
so models swap with a config change:

```toml
[model]
extractor = "llm"
base_url = "http://127.0.0.1:8000/v1"
model = "nvidia/Nemotron-3.5-Bolt-74B-A9B"
```

### Connecting to the DGX Spark (`ZGX-spark`)

- **Spark addresses:** SSH alias `ZGX-spark`, or its Tailscale address (`<spark-address>` below).
- **Primary runtime — vLLM in Docker (`~/advisor-prep-vllm` on the Spark, spec target):**
  1. Start the container on the Spark (binds to `127.0.0.1:8000` only):
     ```bash
     ssh ZGX-spark '~/advisor-prep-vllm/start.sh'
     ```
     (Check with `ssh ZGX-spark '~/advisor-prep-vllm/status.sh'`, stop with `ssh ZGX-spark '~/advisor-prep-vllm/stop.sh'`.)
  2. When running Advisor Prep on your Mac, tunnel port `8000` from the Spark:
     ```bash
     ssh -N -L 8000:127.0.0.1:8000 ZGX-spark
     ```
  3. In Advisor Prep **Settings → AI model**, use:
     - **Base URL:** `http://127.0.0.1:8000/v1`
     - **Model:** `nvidia/Nemotron-3.5-Bolt-74B-A9B`
- **Quick smoke-test option (already running on the Spark) — Ollama via Token Annihilator proxy:**
  - **Base URL:** `http://<spark-address>:11435/v1` (no SSH tunnel needed; direct Ollama is `:11434/v1`, dashboard is `http://<spark-address>:11480`).
  - **Models:** click **Load models** in Settings (e.g., `nemotron-3.5-bolt:latest`, `qwen3.8:27b`, `nemotron-3.5-lightning:latest`).
  - Per [docs/SPEC.md](SPEC.md), use **vLLM** above for evaluations and production rather than Ollama.

`extractor = "heuristic"` is a pattern-based, no-AI note extractor. It runs offline, keeps the tests
deterministic, and is the baseline a model must beat. Structured data (MAR, flowsheets, labs, encounter) is
always turned into facts by code, without AI. In `real` data mode the client refuses any model endpoint that
is not on the local network.

## Evaluation (spec §14)

```bash
uv run advisor-prep eval
```

```bash
uv run advisor-prep eval --extractor llm --base-url http://spark:8000/v1 --model <model-name>
```

21 synthetic cases in [testset/cases/](../testset/cases/) with answer keys: key late-day facts, facts that must
*not* appear (oral vs IV, maintenance vs bolus, drip vs SC), day strength per day, two-midnight applicability
and timing, and forbidden output strings (symptom-to-diagnosis upgrades, negated diagnoses, commercial-plan
two-midnight bait, criteria-met bait). Reports go to `eval_runs/`. The bar is in
[advisor_prep/eval/harness.py](../advisor_prep/eval/harness.py); `uv run pytest` fails if safety metrics
regress.

Note: the heuristic baseline and the test set were written together, so its perfect score shows the harness
and rules work, not that the heuristic generalizes. The test set's job is to compare models on the Spark.

A second, harder set in [testset/hard/](../testset/hard/) (12 cases, draft) was written independently of the
heuristic, with messier notes and notes-only charts. It is not part of the CI gate:

```bash
uv run advisor-prep eval --set hard
```

## Epic (FHIR R4) chart gatherer

[advisor_prep/gather/fhir.py](../advisor_prep/gather/fhir.py) implements the SMART backend-services flow
(RS384-signed JWT) and reads Patient, Encounter, DocumentReference + Binary, MedicationAdministration +
MedicationRequest, Observation (vitals, oxygen, labs) and Coverage. It is read-only. To use the Epic test
environment, register a backend app at fhir.epic.com and set `[fhir] client_id` and `private_key_path`.
Data categories that cannot be read are recorded instead of failing the case (open question 7).

All gatherers return the same `ChartBundle` ([gather/base.py](../advisor_prep/gather/base.py)), so Epic's agent
tools (MCP, Q1 2027) can replace FHIR by adding one class.

## Privacy and storage

- SQLite database on the Spark (`data/`), never in the browser: API responses are `Cache-Control: no-store`.
- Case files deleted 30 days after a final determination, 120 days maximum; manual delete anytime.
  The retention job runs every 6 hours (`advisor-prep purge` runs it now).
- The de-identified post-call log is permanent: payer, diagnosis category, length of stay, day challenged,
  argument picks, accepted care-list items, outcome. No names, MRNs, dates, quotes or free text.
- Access record of every case open, source view, decision, log and delete.
- Sign-in with local accounts (scrypt-hashed) until IT picks a method: `advisor-prep create-user <name>`.

## Not done yet (by design or blocked)

- **Real Epic connection**: needs a fhir.epic.com app registration (stage 5) and later IT approval.
- **Workqueue auto-fill**: unknown whether Epic exposes it (open question 3); cases are entered manually.
- **AI-written lens text**: lens text is built from checked facts by templates, which guarantees rule
  compliance. An AI writer can be added behind the same sentence checks.
- **Reference texts**: Medicare entries are orientation summaries with source links, marked
  "verify against official text". Replace with official wording before quoting on a call.
  Payer folders are empty until posted guidelines are saved.
- **AEP criteria** (open question 5), **M1** meaning (1), **recertification threshold** (4, default 12,
  unconfirmed), home-oxygen baseline (oxygen at the home flow rate is still rated strong).
- Head-to-head vs Heidi (stage 6): use `check-text` on Heidi output plus the eval set.
