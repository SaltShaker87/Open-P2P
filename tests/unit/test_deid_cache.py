"""The learning numbers are cached between post-call logs: they must never be stale."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from advisor_prep.postcall import learning_stats
from advisor_prep.storage import Store
from tests.unit.test_api import new_case


def record(payer: str = "Aetna", accepted: bool = True) -> dict[str, Any]:
    return {
        "payer": payer,
        "payer_type": "commercial",
        "request_type": "denial",
        "diagnosis_category": "cardiac",
        "length_of_stay_days": 4,
        "day_challenged": 2,
        "arguments": [],
        "presented_items": ["iv_diuretic", "oxygen"],
        "accepted_items": ["iv_diuretic"] if accepted else [],
        "accepted_facts": [],
        "outcome": "Overturned",
    }


def expected_items(store: Store) -> dict[str, Any]:
    """The uncached answer, in the shape JSON gives back (tuples and lists alike)."""
    return learning_stats(store.deid_log())


def test_stats_follow_save_deid(store: Store) -> None:
    assert store.deid_derived(learning_stats) == ({}, 0)
    for n, rec in enumerate([record(), record("Cigna", accepted=False), record()], start=1):
        store.save_deid(rec)
        stats, records = store.deid_derived(learning_stats)
        assert records == n and stats == expected_items(store)
    assert stats["iv_diuretic"]["by_payer"] == {"Aetna": [2, 2], "Cigna": [0, 1]}


def test_log_is_read_once_until_it_changes(store: Store) -> None:
    builds: list[int] = []

    def build(rows: list[dict[str, Any]]) -> int:
        builds.append(len(rows))
        return len(rows)

    store.save_deid(record())
    assert store.deid_derived(build) == store.deid_derived(build) == (1, 1)
    store.save_deid(record())
    assert store.deid_derived(build) == (2, 2)
    assert builds == [1, 2]


def test_writes_by_another_connection_are_seen(tmp_path: Path) -> None:
    ours, theirs = Store(tmp_path / "a.sqlite3"), Store(tmp_path / "a.sqlite3")
    assert ours.deid_derived(len) == (0, 0)
    theirs.save_deid(record())
    theirs.save_deid(record())
    assert ours.deid_derived(len) == (2, 2)
    ours.close()
    theirs.close()


def test_open_case_and_learning_match_the_uncached_log(client: TestClient, store: Store) -> None:
    cid = new_case(client)
    before = client.get(f"/api/cases/{cid}").json()
    assert before["learning"] == {}
    for payer in (before["payer"], "Cigna"):
        store.save_deid(record(payer))
    after = client.get(f"/api/cases/{cid}").json()
    stats = {
        k: {**v, "by_payer": {p: list(n) for p, n in v["by_payer"].items()}} for k, v in expected_items(store).items()
    }
    assert after["learning"] == stats
    assert {**after, "learning": {}} == before  # nothing else depends on the log
    learning = client.get("/api/learning").json()
    assert learning["records"] == 2
    assert {i["id"]: {k: i[k] for k in ("accepted", "presented", "by_payer")} for i in learning["items"]} == stats
    assert [i["id"] for i in learning["items"]] == sorted(stats)
