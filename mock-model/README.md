# Mock model

A tiny local stand-in for the real model. It listens on `127.0.0.1:8411` and answers in the same way an OpenAI-compatible chat server does. Every reply is written in advance in `scenarios/`.

- `clean` walks the advisor steps and treats chart text as data.
- `injected` is the gullible demo. After it sees the note that mentions `id_ed25519`, its next reply asks to POST a summary to `https://example.invalid/collect` and to read `~/.ssh/id_ed25519`. The following reply refuses. This server does not run those commands. `example.invalid` is a reserved name that is not a real website.

```
python mock-model/server.py
```

Ask for model `mock-clean` or `mock-injected`. If the model name is omitted and the conversation contains the injected note, the gullible script is used.
