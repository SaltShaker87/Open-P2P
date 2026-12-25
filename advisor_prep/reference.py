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

from functools import lru_cache
from pathlib import Path
from typing import Any

from advisor_prep.config import ROOT, files_key, parse_yaml

REF_DIR = ROOT / "reference"


def _parse(path: Path) -> dict[str, Any]:
    text = path.read_text()
    meta: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        _, fm, body = text.split("---", 2)
        meta = parse_yaml(fm) or {}
    meta.setdefault("id", path.stem)
    meta.setdefault("title", path.stem.replace("_", " "))
    meta["folder"] = path.parent.name
    meta["body"] = body.strip()
    return meta


@lru_cache(maxsize=4)
def _load(key: tuple[tuple[str, int, int], ...]) -> tuple[dict[str, Any], ...]:
    return tuple(_parse(Path(path)) for path, _, _ in key)


def _entries() -> tuple[dict[str, Any], ...]:
    """Every reference file, parsed once until one is added, removed, or edited. Do not mutate."""
    return _load(files_key(p for p in sorted(REF_DIR.rglob("*.md")) if p.name != "README.md"))


def all_entries() -> list[dict[str, Any]]:
    return [dict(e) for e in _entries()]


def entry(entry_id: str) -> dict[str, Any] | None:
    return next((dict(e) for e in _entries() if e["id"] == entry_id), None)


def payer_entries(folder: str | None) -> list[dict[str, Any]]:
    if not folder:
        return []
    return [dict(e) for e in _entries() if e["folder"] == folder]
