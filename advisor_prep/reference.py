"""Reference library (spec section 10): public government text and each payer's posted guidelines.

Files live under reference/ as Markdown with a small front matter block:

    ---
    id: two_midnight_rule
    title: 42 CFR 412.3 two-midnight rule
    source: https://www.ecfr.gov/...
    status: summary (verify against official text)
    ---

The app never contains or reproduces InterQual or MCG content.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from advisor_prep.config import ROOT

REF_DIR = ROOT / "reference"


def _parse(path: Path) -> dict[str, Any]:
    text = path.read_text()
    meta: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        _, fm, body = text.split("---", 2)
        meta = yaml.safe_load(fm) or {}
    meta.setdefault("id", path.stem)
    meta.setdefault("title", path.stem.replace("_", " "))
    meta["folder"] = path.parent.name
    meta["body"] = body.strip()
    return meta


def all_entries() -> list[dict[str, Any]]:
    return [_parse(p) for p in sorted(REF_DIR.rglob("*.md")) if p.name != "README.md"]


def entry(entry_id: str) -> dict[str, Any] | None:
    return next((e for e in all_entries() if e["id"] == entry_id), None)


def payer_entries(folder: str | None) -> list[dict[str, Any]]:
    if not folder:
        return []
    return [e for e in all_entries() if e["folder"] == folder]
