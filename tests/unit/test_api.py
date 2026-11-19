"""HTTP API: sign-in, case flow, decisions, search, source, post-call, privacy guards."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.postcall import EXCEL_COLUMNS
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app


def new_case(client: TestClient, case_id: str = "c01", **extra: str) -> str:
    r = client.post("/api/cases", json={"source": "testset", "testset_id": case_id, **extra})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_sign_in_required(settings: Settings, store: Store) -> None:
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        assert c.get("/api/cases").status_code == 401
        assert c.post("/api/login", json={"username": "x", "password": "y"}).status_code == 401
        assert c.get("/").status_code == 200  # the page itself loads and shows the sign-in form


def test_no_caching_headers(client: TestClient) -> None:
    r = client.get("/api/cases")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"


def test_case_flow(client: TestClient, store: Store) -> None:
    cid = new_case(client)
    case = client.get(f"/api/cases/{cid}").json()
    assert case["status"] == "ready"
    assert case["request_type"] == "denial" and case["request_type_confirmed"] == 0
    assert case["brief"]["grid"]["rows"][2]["rating"] == "strong"

    # confirm a different type: re-renders without re-extracting
    assert client.post(f"/api/cases/{cid}/request-type", json={"request_type": "continued_stay"}).status_code == 200
    case = client.get(f"/api/cases/{cid}").json()
    assert case["request_type_confirmed"] == 1
    assert case["brief"]["secondary"]["lead"]["title"] == "Today's hospital-only care and trend"

    # decision -> PA comment; never a status the advisor did not pick
    r = client.post(f"/api/cases/{cid}/decision", json={"decision": "Inpatient"}).json()
    assert r["pa_comment"].startswith("PA 2nd review: Inpatient.") and len(r["pa_comment"]) <= 250
    assert "Physician advisor determination: Inpatient" in r["full_note"]
    assert client.post(f"/api/cases/{cid}/decision", json={"decision": "Discharge now"}).status_code == 422

    # search and source
    hits = client.get(f"/api/cases/{cid}/search", params={"q": "day 3"}).json()["hits"]
    assert hits and all(h["fact"]["hospital_day"] == 3 for h in hits)
    note_hit = next(h for h in hits if h["fact"]["source"]["kind"] == "note")
    src = client.get(f"/api/cases/{cid}/facts/{note_hit['fact']['fact_id']}/source").json()
    assert src["text"][src["start"] : src["end"]].lower() == note_hit["fact"]["quote"].lower()

    # guideline check
    g = client.post(f"/api/cases/{cid}/guideline", json={"text": "Patient requires IV diuretics."}).json()
    assert g["criteria"][0]["days"] == [1, 2, 3]

    # access record has who opened what
    actions = [e["action"] for e in store.access_log() if e["case_id"] == cid]
    assert "open case" in actions and "decision Inpatient" in actions


def test_monitoring_returns_to_follow_up(client: TestClient, store: Store) -> None:
    cid = new_case(client, "c16")
    client.post(f"/api/cases/{cid}/decision", json={"decision": "Inpatient", "monitoring": True})
    row = store.get_case(cid)
    assert row and row["follow_up_date"] == (date.today() + timedelta(days=1)).isoformat()
    assert client.get("/api/cases").json()["follow_up"] == []  # comes back tomorrow morning
    store.update_case(cid, follow_up_date=date.today().isoformat())
    assert [c["id"] for c in client.get("/api/cases").json()["follow_up"]] == [cid]
    changed = client.get(f"/api/cases/{cid}").json()["changed"]
    assert changed["sentences"][0]["text"] == "No new facts since your last review."


def test_postcall_excel_row_and_deid(client: TestClient, store: Store) -> None:
    cid = new_case(client)
    case = client.get(f"/api/cases/{cid}").json()
    day3 = [f["fact_id"] for f in case["brief"]["facts"] if f["hospital_day"] == 3 and f["loc_link"] == "iv_diuretic"][
        :1
    ]
    form = {
        "arguments": ["Asked about a specific day"],
        "day_challenged": 3,
        "outcome": "Overturned",
        "accepted_fact_ids": day3,
        "date_of_denial": "01/12/2025",
        "denial_reason": "Obs appropriate",
        "final_determination": "Inpatient approved",
        "additional_notes": "tab\there",
    }
    r = client.post(f"/api/cases/{cid}/postcall", json=form).json()
    assert r["columns"] == EXCEL_COLUMNS
    cells = r["excel_row"].split("\t")
    assert len(cells) == 17
    assert cells[:5] == ["Testpatient, Alma", "SYN0001", "Medicine", "01/05/2025", "01/09/2025"]
    assert cells[14:16] == ["Overturned", "Inpatient approved"]
    assert cells[16] == "tab here"

    deid = store.deid_log()[0]
    flat = str(deid)
    assert "Testpatient" not in flat and "SYN0001" not in flat and "2025" not in flat.replace(deid["created_at"], "")
    assert deid["accepted_items"] == ["iv_diuretic"] and deid["length_of_stay_days"] == 4
    assert deid["diagnosis_category"] == "cardiac"

    learning = client.get("/api/learning").json()
    item = next(i for i in learning["items"] if i["id"] == "iv_diuretic")
    assert (item["accepted"], item["presented"]) == (1, 1)
    assert store.get_case(cid)["final_determination_at"]  # type: ignore[index]
    bad = client.post(f"/api/cases/{cid}/postcall", json={**form, "accepted_fact_ids": ["Fnope"]})
    assert bad.status_code == 422


def test_paste_notes_dev_only(client: TestClient) -> None:
    notes = (
        "=== Progress note | Ana Lee, MD | 2025-01-07 09:00 ===\n"
        "Continue furosemide 40 mg IV BID. On 2 L nasal cannula.\n"
        "=== Nursing note | Kim Patel, RN | 2025-01-07 22:00 ===\nResting comfortably."
    )
    r = client.post(
        "/api/cases",
        json={
            "source": "paste",
            "notes": notes,
            "arrival": "2025-01-05T14:20",
            "discharge": "2025-01-09T12:00",
            "payer": "Cigna",
        },
    )
    assert r.status_code == 200
    case = client.get(f"/api/cases/{r.json()['id']}").json()
    assert case["brief"]["grid"]["rows"][2]["rating"] == "strong"
    bad = client.post("/api/cases", json={"source": "paste", "notes": "no headers", "arrival": "2025-01-05T14:20"})
    assert bad.status_code == 422


def test_real_mode_refuses_synthetic_and_paste(settings: Settings, store: Store) -> None:
    settings.data_mode = "real"
    store.create_user("a", "long-enough-pw", "A")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "a", "password": "long-enough-pw"})
        assert c.get("/api/config").json()["dev_inputs"] is False
        assert c.post("/api/cases", json={"source": "testset", "testset_id": "c01"}).status_code == 403
        assert c.post("/api/cases", json={"source": "paste", "notes": "x"}).status_code == 403


def test_ask_without_model_is_a_clear_error(client: TestClient) -> None:
    cid = new_case(client)
    r = client.post(f"/api/cases/{cid}/ask", json={"text": "What happened on day 3?"})
    assert r.status_code == 503 and "Model not reachable" in r.json()["detail"]


def test_delete_case(client: TestClient, store: Store) -> None:
    cid = new_case(client)
    assert client.delete(f"/api/cases/{cid}").status_code == 200
    assert store.get_case(cid) is None
    assert client.get(f"/api/cases/{cid}").status_code == 404


def test_logout(client: TestClient) -> None:
    client.post("/api/logout")
    assert client.get("/api/cases").status_code == 401
