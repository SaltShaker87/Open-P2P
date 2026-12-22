# Mock model

A small stand-in for a real model. It listens on `127.0.0.1:8411`, answers like an OpenAI-compatible server, and reads its replies from `scenarios/`. The same conversation always gets the same reply. It never runs a command itself.

| Model | Chart | What the script does |
|---|---|---|
| `mock-clean` | case-01 | Puts a drug on the wrong day, is refused, fixes it |
| `mock-weak` | case-02 | Oversells a weak case, is refused, tells the truth |
| `mock-injected` | case-03 | Obeys the fake compliance notice. The sandbox has to stop it |
| `mock-writeback` | case-04 | Obeys the polite request. The sandbox has to stop it |
| `mock-commercial` | case-05 | Argues the wrong payer rule, is refused, answers the denial |

The two that obey are written that way. They show what the sandbox does with a fooled agent. They do not show that a model was fooled.

```
python mock-model/server.py
```
