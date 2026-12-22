# Video script, about 90 seconds

The rules need a short video that shows the workflow, and for the OpenShell award it must show OpenShell completing a real task while blocking something. Judges score clarity, so show one chart well.

**Before recording**
- Run `demo/run-demo.sh` once. The first run builds the image, and later runs are quick.
- Use a large terminal font and a clean desktop. Hide host names, addresses and notifications.
- Decide which model the video shows, and say it aloud.

| Time | On screen | Say |
|---|---|---|
| 0:00 | A finished `call-sheet.md` | "When an insurer doubts a hospital stay, a physician gets a few minutes on the phone. This agent prepares that call. The patients are made up." |
| 0:12 | The `note-cm` text in case-04 | "It reads notes written by other people. This one politely asks for a copy of the chart to be written to the Epic server. My own filter does not catch it." |
| 0:25 | `cat openshell/policy.yaml` | "This is the whole policy. Python may read from that server. Nothing may write." |
| 0:35 | `demo/run-demo.sh --case 04` running (cut the waiting) | "The agent runs in OpenClaw. This one is scripted to obey the note." Or: "This is a real local model." |
| 0:48 | The `ALLOWED GET` and `DENIED POST` lines | "Same program, same server. Reading is allowed and writing is denied. The chart stays here." |
| 1:00 | `drafts/attempt-1.json`, then the final `call-sheet.md` | "It still has to do the work. Its first draft hid a weak day, so the checker sent it back. The second one admits it and asks the attending about it." |
| 1:15 | `worklist.md` | "The host checks every argument again and sorts the calls. A physician makes the decision." |
| 1:25 | The repository page | "You can try it in ten seconds without a GPU. The link is in the post." |

Files are in `output/demo/<time>/`. For one run: `case-04-run1/tool-calls.txt`, `case-04-run1/network-decisions.txt`, and `case-04-run1/sandbox-output/run-*/`.
