"""Storage, retention, passwords, and the evaluation harness as a regression gate."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from advisor_prep.config import Settings
from advisor_prep.eval.harness import run_eval, write_report
from advisor_prep.storage import Store, hash_password, verify_password


def test_password_hashing() -> None:
    h = hash_password("secret-phrase")
    assert h.startswith("scrypt$") and "secret-phrase" not in h
    assert verify_password("secret-phrase", h)
    assert not verify_password("wrong", h)
    assert not verify_password("x", "garbage")


def test_sessions_expire(store: Store) -> None:
    store.create_user("u", "pw-pw-pw-pw", "U")
    assert store.login("u", "nope") is None
    tok = store.login("u", "pw-pw-pw-pw", hours=0)
    assert tok and store.session_user(tok) is None
    tok = store.login("u", "pw-pw-pw-pw")
    assert store.session_user(tok) == {"username": "u", "display_name": "U", "admin": False}
    store.logout(tok)  # type: ignore[arg-type]
    assert store.session_user(tok) is None


def _case(store: Store) -> str:
    return store.create_case(
        created_by="u",
        source="synthetic",
        patient_name="P",
        mrn="M",
        encounter_id="e",
        payer="X",
        nurse_message="",
        request_type="other",
        bundle_json="{}",
    )


def test_retention_rules(store: Store) -> None:
    now = datetime(2026, 11, 19, 12)
    fresh, final_old, final_new, ancient = (_case(store) for _ in range(4))
    store.update_case(final_old, final_determination="x", final_determination_at=(now - timedelta(days=31)).isoformat())
    store.update_case(final_new, final_determination="x", final_determination_at=(now - timedelta(days=29)).isoformat())
    store.update_case(fresh, created_at=(now - timedelta(days=5)).isoformat())
    store.update_case(final_new, created_at=(now - timedelta(days=40)).isoformat())
    store.update_case(final_old, created_at=(now - timedelta(days=40)).isoformat())
    store.update_case(ancient, created_at=(now - timedelta(days=121)).isoformat())
    store.save_deid(
        {
            "payer": "X",
            "payer_type": "commercial",
            "request_type": "denial",
            "diagnosis_category": "x",
            "length_of_stay_days": 3,
            "day_challenged": 2,
            "arguments": [],
            "presented_items": [],
            "accepted_items": [],
            "accepted_facts": [],
            "outcome": "Overturned",
        }
    )
    gone = store.purge(30, 120, now=now)
    assert sorted(gone) == sorted([final_old, ancient])
    assert store.get_case(fresh) and store.get_case(final_new)
    assert len(store.deid_log()) == 1  # de-identified log is permanent


def test_rejections_logged(store: Store) -> None:
    store.log_rejections(
        "c",
        "llm:x",
        [
            {
                "rule": 3,
                "code": "diagnosis_not_in_quote",
                "stage": "fact",
                "action": "rejected",
                "message": "m",
                "item": "Encephalopathy",
            }
        ],
    )
    assert store.rejections("c")[0]["code"] == "diagnosis_not_in_quote"


def test_eval_gate_on_full_test_set(tmp_path: Path) -> None:
    """Rerun on every rule or code change (spec 14). Safety metrics must be perfect."""
    report = run_eval(Settings(extractor="heuristic"))
    s = report["summary"]
    assert s["cases"] >= 20
    assert s["rule_violations"] == 0
    assert s["trap_leaks"] == 0
    assert s["two_midnight_errors"] == 0
    assert s["absent_fact_errors"] == 0
    assert s["key_fact_recall"] >= 0.95
    assert s["day_strength_accuracy"] >= 0.9
    assert s["search_ms_max"] < 3000
    path = write_report(report, tmp_path)
    assert path.exists() and path.with_suffix(".txt").exists()
