"""The hard case set (testset/hard) is a measuring stick, not a gate: the heuristic is expected to miss
things there. These tests only check that every case and answer key is well formed, so a typo in a key
can't silently turn into a wrong score."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from advisor_prep.config import Settings, care_items
from advisor_prep.gather.synthetic import CASE_SETS, HARD_DIR, bundle_from_case, case_files, load_case_file
from advisor_prep.models import Category, RequestType
from advisor_prep.pipeline import build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.timeline import hospital_day
from advisor_prep.worker import make_extractor

HARD_FILES = sorted(HARD_DIR.glob("*.yaml"))
LOC_IDS = {item["id"] for item in care_items()}
CATEGORIES = {c.value for c in Category}
RATINGS = {"strong", "moderate", "weak", "discharge"}


def test_hard_set_exists_and_ids_are_unique() -> None:
    assert len(HARD_FILES) >= 10
    ids = [load_case_file(p)["id"] for p in case_files(CASE_SETS["all"])]
    assert len(ids) == len(set(ids)), "case ids must be unique across all sets"


@pytest.mark.parametrize("path", HARD_FILES, ids=lambda p: p.stem)
def test_hard_case_key_is_well_formed(path: Path) -> None:
    data: dict[str, Any] = load_case_file(path)
    bundle = bundle_from_case(data)
    enc = bundle.encounter
    assert enc.discharge is not None
    last_day = hospital_day(enc.discharge, enc.arrival)
    key = data["key"]

    for spec in key.get("key_facts", []) + key.get("absent_facts", []):
        assert 1 <= spec["day"] <= last_day, spec
        if "loc" in spec:
            assert spec["loc"] in LOC_IDS, f"unknown care-list id {spec['loc']}"
        if "category" in spec:
            assert spec["category"] in CATEGORIES, f"unknown category {spec['category']}"

    strengths = {int(d): r for d, r in key["day_strength"].items()}
    assert set(strengths) == set(range(1, last_day + 1)), "rate every hospital day"
    assert set(strengths.values()) <= RATINGS
    assert strengths[last_day] in ("discharge", "strong")

    for d in bundle.documents:
        assert hospital_day(d.datetime, enc.arrival) >= 1, f"{d.doc_id} is dated before arrival"


@pytest.mark.parametrize("path", HARD_FILES, ids=lambda p: p.stem)
def test_hard_case_builds_a_brief(path: Path) -> None:
    data = load_case_file(path)
    bundle = bundle_from_case(data)
    rtype = RequestType(data["key"]["request_type"]) if data["key"].get("request_type") else None
    brief = build_brief(
        bundle, make_extractor(Settings(extractor="heuristic")), rtype or guess_request_type(bundle.nurse_message)
    )
    assert brief.grid.rows
