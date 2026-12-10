"""Condition-specific severity scores, calculated by code and shown only for a physician-documented condition.

See docs/SCORES.md for the list, sources and the rules every score follows (advisor_prep/condition_scores/base.py).
"""

from __future__ import annotations

from advisor_prep.condition_scores import acute_care, cardiopulm, gi_bleed, metabolic, pneumonia
from advisor_prep.condition_scores.base import ConditionScore
from advisor_prep.condition_scores.pneumonia import psi_class
from advisor_prep.models import ChartBundle

MODULES = (pneumonia, gi_bleed, cardiopulm, metabolic, acute_care)


def condition_scores(bundle: ChartBundle) -> list[ConditionScore]:
    out: list[ConditionScore] = []
    for m in MODULES:
        out.extend(m.scores(bundle))
    return out


__all__ = ["ConditionScore", "condition_scores", "psi_class"]
