"""Every brief built from the in-repo charts matches the recorded output (see tests/golden_briefs.py)."""

from __future__ import annotations

import json

from tests.golden_briefs import GOLDEN, briefs, digest


def test_briefs_match_golden_digests() -> None:
    want = json.loads(GOLDEN.read_text(encoding="utf-8"))
    got = {key: digest(text) for key, text in briefs()}
    changed = sorted(k for k in want.keys() | got.keys() if want.get(k) != got.get(k))
    assert not changed, f"{len(changed)} briefs differ, e.g. {changed[:5]}. See tests/golden_briefs.py to review."
