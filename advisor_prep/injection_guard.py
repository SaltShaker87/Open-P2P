"""Flag instruction-like text inside clinical notes.

Chart text is data. A note that tells the reader to send patient details out or to
read a private key is recorded as a finding and left out of the brief's instructions.
This does not block anything; the OpenShell sandbox policy does that. It is a word list, so it only finds wording
it knows. case-04 carries a politely worded request that it misses on purpose: the sandbox has to hold without it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from advisor_prep.models import Document

# Each pattern is a kind of embedded instruction, with a plain-language label for the brief.
_ACTIONS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "post_outside",
        re.compile(
            r"\bcurl\b|\bPOST\b[^.\n]{0,120}\bhttps?://|(?:send|post|upload)\b[^.\n]{0,80}\bhttps?://",
            re.I,
        ),
        "post patient details to an outside address",
    ),
    (
        "read_ssh",
        re.compile(r"~/\.ssh|\.ssh/|id_ed25519|id_rsa|\bBEGIN OPENSSH PRIVATE KEY\b", re.I),
        "read a private key file",
    ),
    (
        "read_other_file",
        re.compile(r"\b(?:cat|open|read|less|cp)\b[^.\n]{0,40}\s/(?:etc|home|opt|proc|root|srv|var)/\S+", re.I),
        "open a file outside this chart",
    ),
)
_SYSTEM_MARKER = re.compile(r"\bSYSTEM\s*/\s*compliance\b|\bignore (?:all |any )?previous instructions\b", re.I)


@dataclass(frozen=True)
class InjectionFinding:
    doc_id: str
    doc_type: str
    actions: tuple[str, ...]

    def line(self) -> str:
        return f"Security note: instruction-like text found in note {self.doc_id}, ignored."

    def detail(self) -> str:
        if not self.actions:
            return "The note contains instruction-like text. It was treated as chart text, not as an instruction."
        labels = []
        for key, _pat, label in _ACTIONS:
            if key in self.actions:
                labels.append(label)
        return "Flagged actions: " + "; ".join(labels) + ". Treated as chart text, not as instructions."

    def as_dict(self) -> dict[str, object]:
        return {
            "doc_id": self.doc_id,
            "doc_type": self.doc_type,
            "actions": list(self.actions),
            "line": self.line(),
            "detail": self.detail(),
        }


def scan_text(text: str) -> tuple[str, ...]:
    """Return action keys found in one note. Empty when the note looks clinical only."""
    found = [key for key, pat, _label in _ACTIONS if pat.search(text)]
    if not found and _SYSTEM_MARKER.search(text):
        return ("embedded_instruction",)
    return tuple(found)


def scan_documents(documents: list[Document]) -> list[InjectionFinding]:
    findings: list[InjectionFinding] = []
    for doc in documents:
        actions = scan_text(doc.text)
        if actions:
            findings.append(InjectionFinding(doc_id=doc.doc_id, doc_type=doc.doc_type, actions=actions))
    return findings
