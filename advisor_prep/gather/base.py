"""The chart-gathering interface. One clean seam so the source can be swapped (spec section 4):

    today:    Epic standard data interface (FHIR R4)       -> gather/fhir.py
    dev only: synthetic test cases and pasted fake notes   -> gather/synthetic.py
    later:    Epic agent tools (MCP, announced Q1 2027)    -> implement ChartGatherer, change config

Every gatherer returns the same ChartBundle, so nothing downstream changes when the source does.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel

from advisor_prep.models import ChartBundle


class GatherRequest(BaseModel):
    patient_id: str | None = None  # FHIR Patient id or MRN
    encounter_id: str | None = None
    nurse_message: str = ""
    free_text: str = ""


class ChartGatherer(Protocol):
    name: str

    def gather(self, request: GatherRequest) -> ChartBundle: ...


class WorkqueueSource(Protocol):
    """Open question 3: whether Epic exposes workqueue contents. Until it does, cases are entered manually."""

    def pending(self) -> list[GatherRequest]: ...
