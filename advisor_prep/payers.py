"""Payer lookup: coverage name -> payer type and reference-library folder."""

from __future__ import annotations

from dataclasses import dataclass

from advisor_prep.config import payer_table
from advisor_prep.models import Coverage, PayerType
from advisor_prep.textutil import contains_any


@dataclass
class PayerInfo:
    display: str
    payer_type: PayerType
    folder: str | None


def resolve_payer(coverage: Coverage) -> PayerInfo:
    # The carrier name decides first; the plan name is only a fallback (plan names can mention other products).
    for hay in (coverage.payer_name, coverage.plan_name or ""):
        for row in payer_table():
            if hay and contains_any(hay, [str(m) for m in row.get("match", [])]):
                return PayerInfo(row["name"], PayerType(row["type"]), row.get("folder"))
    return PayerInfo(coverage.payer_name, PayerType.UNKNOWN, None)


PAYER_TYPE_LABELS = {
    PayerType.MEDICARE: "Medicare",
    PayerType.MEDICARE_ADVANTAGE: "Medicare Advantage",
    PayerType.MEDICAID: "MassHealth / Medicaid plan",
    PayerType.COMMERCIAL: "Commercial",
    PayerType.UNKNOWN: "Unknown plan type",
}
