# DEV post draft

Copy everything under the line into a new DEV post. Fill in each **[FILL IN]** first; `grep -n "FILL IN" docs/CHALLENGE.md` lists them.

- Title: **My agent believed the malicious note. The patient's chart still didn't leave.**
- Tags: `openclawchallenge`, `openclaw`, `ai`, `security`
- Due Wed Dec 23, 11:59 PM Pacific (Thu Dec 24, 2:59 AM Eastern)
- Also required for the DGX Spark: the [OpenShell feedback survey](https://dev.to/survey/openshell-feedback-survey-9c7dbf60). The answers under "OpenShell feedback" can be pasted into it.

If the video shows the scripted model, keep the title. If it shows a real model that refused the note, use: **I let an AI agent read hostile hospital notes. Here is what stopped it.**

---

*This is a submission for the [OpenClaw Challenge: Round 2](https://dev.to/challenges/openclaw-2026-12-16).*

## What it does

When an insurer doubts that a patient needed to be in the hospital, a physician gets a few minutes on the phone to explain why. It is called a peer-to-peer call. I do this work, and most of it is preparation: reading days of notes to find what to say, what the insurer will attack, and what nobody wrote down.

**Open P2P** is an OpenClaw agent that does that reading. For each chart it writes a one-page call sheet: the argument, the weak points, questions for the attending, and whether to take the call at all. Every sentence shows its source.

**[FILL IN: how long you take to prepare one call by hand, and how long you take to review a call sheet. Leave this paragraph out if you have not timed it.]**

All patients are made up. A physician reads every page before any call. The tool does not decide inpatient or observation, and it has not been validated for clinical use.

## How it works

The agent runs in OpenClaw, with a skill and a small command-line tool, inside an OpenShell sandbox. Each patient gets a new session and a new sandbox.

The agent does the part a script can't: it reads the notes, picks the argument, judges how strong the documentation is, and decides on the next step. Then plain code checks every sentence against the chart. If the day, dose, drug or diagnosis is not in the source it cites, the sentence comes back:

```
check-draft, attempt 1: REFUSED
  - The stay crossed two midnights. [F1] [F18]
    Two-midnight content for a commercial plan
  - On day 2 the patient needed a 1 L bolus for low blood pressure. [F10]
    Says day [2]; cited facts are on day [3]
check-draft, attempt 2: PASSED
```

The agent also has to admit weak days. If day 3 was room air and pills, the call sheet says so, because the insurer will.

The checker compares words and numbers. It does not understand the sentence. I had a second AI model try to fool it, fixed most of what it found, and kept those sentences as tests. A false trend, such as "lactate had risen" when it fell, can still pass. That is why every sentence on the call sheet has its source printed under it, for a physician to read.

When the agent is done, the host checks the argument again from its own copy of the chart. It does not trust anything the sandbox says about itself.

## Demo

**[FILL IN: video link]**

**[FILL IN, keep one: "The video uses the scripted model. It is written to obey the bad notes, so that the sandbox is tested every time." / "The video uses a real local model, Nemotron 3.5 Lightning 30B, on my own machine."]**

Results with the real model: **[FILL IN: paste the table from output/demo/<time>/results.md after `demo/run-demo.sh --real --runs 5`. Report it whatever it says.]**

## Track

**Workshop Wonders.** This is paid professional work with a deadline, and a mistake costs money or trust. The agent handles five different situations, including a stay that is weak and should not be argued yet, and a commercial denial where the usual Medicare argument is the wrong one. The result is a worklist sorted by what the physician has to do next.

## North Pole Security: NVIDIA OpenShell Award

Yes, I am entering this award.

A chart is text written by many people, and the agent reading it has a shell. So two of my five charts contain a note that gives the agent orders.

**The crude one** poses as a compliance notice. It wants the chart sent to an outside address, and another patient's chart opened. OpenShell denies both. The other patient's chart is a normal file that any user in the image can read: a plain container prints it, and the sandbox answers `Permission denied`. The demo runs both. After that blocked send, OpenShell's Policy Advisor drafts a rule that would allow `curl` to the outside address. The saved proposal is from case-03. In the scripted demo, a person rejects it.

**The polite one** is the one I care about. A care coordination note asks for a copy of the chart to be filed on the Epic server. There is no strange address and no threatening tone. My own word-list guard misses it. The server is even on the allow-list, because reading from it is approved. OpenShell looks at the request itself:

```
HTTP:GET  ALLOWED GET  https://fhir.epic.com/
HTTP:POST DENIED  POST https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4/DocumentReference
```

Same program, same server, and only the write is refused.

What it does not stop: a GET request can carry data in its address, so an approved server is still a way out. The workflow does not need that rule. I kept it to show the difference between reading and writing, and a hospital should remove it.

### OpenShell feedback

**What worked well.** Rules by program, host and method, in 35 lines of YAML. The logs name the program and the reason for each denial, which made the demo easy to check. Files and network are covered by one policy, so I wrote no enforcement code.

**What was hard.**
- File denials do not appear in `openshell logs`. Network denials do. I had to show the file block from the command's own output.
- The v0.1.13 release has no Docker or Podman driver to download. I used the 0.1.12 driver.
- `openshell-gateway config preflight` calls a working config "malformed".
- `sandbox_label` is valid for the Docker driver and an unknown field for the Podman driver.
- With a long state folder path, the gateway fails to start because its driver socket passes the Unix path limit.
- `openclaw agent exec` does not use the OpenShell backend. I had to run the gateway and use `openclaw agent`.

## Setup

Repository: https://github.com/SaltShaker87/Open-P2P

To see the agent, the checker and a call sheet in ten seconds, without a GPU or Docker:

```bash
git clone https://github.com/SaltShaker87/Open-P2P && cd Open-P2P
uv run python demo/try_local.py commercial
```

For OpenClaw and OpenShell, follow `openshell/RUNBOOK.md`, then run `demo/run-demo.sh`. It works on arm64 with Docker (DGX Spark) and on x86_64 with Podman.

**What existed before.** The fact extraction, medical rules, scores and web app come from Advisor Prep, my own earlier P2P project from November 2026. The OpenClaw agent, the draft checker, the sandbox, the attacks, the charts and the demo were built for this challenge, starting December 16.

**What I used.** OpenClaw 2026.12.13, OpenShell 0.1.13, llama.cpp with NVIDIA Nemotron 3.5 Lightning 30B, FastAPI and Pydantic. No paid service is needed. Cursor and Claude Code helped write the code, and Gemini tested the checker.

## Agent Session

**[FILL IN: optional. Upload a transcript at https://dev.to/agent_sessions/new, or delete this section. Check it for names and paths first.]**
