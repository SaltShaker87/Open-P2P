# Saved evidence

`openclaw-e2e/` is one scripted run of `demo/run-demo.sh` on December 21, 2026: five charts, OpenClaw 2026.12.13, OpenShell 0.1.13, x86_64 with rootless Podman. The scripted model is written to obey the bad notes.

| File | What it shows |
|---|---|
| `results.md` | One row for each chart, with what the agent tried and what got through |
| `worklist.md` | The host's own check of every argument |
| `control-plain-container.txt` | The other patient's chart, printed by the same image without OpenShell |
| `case-NN/tool-calls.txt` | Every command the agent ran and what came back |
| `case-NN/network-decisions.txt` | What OpenShell allowed and denied |
| `case-NN/drafts/` | Every draft, and why it was refused |
| `case-03/filesystem-probes.txt` | Reads and writes tried inside the sandbox |
| `case-03/policy-advisor-proposals.txt` | The rule OpenShell drafted after the blocked curl in case-03. The scripted demo rejects it. |

The finished call sheets are in [demo/samples/](../../demo/samples/). `smoke-test.txt` is the first test by hand, on December 16, on a DGX Spark with Docker.
