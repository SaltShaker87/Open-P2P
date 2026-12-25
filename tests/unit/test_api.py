"""HTTP API: sign-in, case flow, decisions, search, source, post-call, privacy guards."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.postcall import EXCEL_COLUMNS
from advisor_prep.storage import Store
from advisor_prep.web.app import STATIC, create_app


def new_case(client: TestClient, case_id: str = "c01", **extra: str) -> str:
    r = client.post("/api/cases", json={"source": "testset", "testset_id": case_id, **extra})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_synthetic_dropdown_includes_standard_and_hard_cases(client: TestClient) -> None:
    """New case → Synthetic test case is filled from /api/config, which lists both sets."""
    ids = [row["id"] for row in client.get("/api/config").json()["testset"]]
    assert [f"c{n:02d}" for n in range(1, 22)] == [i for i in ids if i.startswith("c")]
    assert [f"h{n:02d}" for n in range(1, 13)] == [i for i in ids if i.startswith("h")]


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


def test_api_json_is_gzipped_and_never_cached(client: TestClient) -> None:
    cid = new_case(client)
    plain = client.get(f"/api/cases/{cid}", headers={"Accept-Encoding": "identity"})
    zipped = client.get(f"/api/cases/{cid}", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in plain.headers
    assert zipped.headers["content-encoding"] == "gzip"
    assert zipped.headers["vary"] == "Accept-Encoding"
    assert int(zipped.headers["content-length"]) < len(plain.content) / 2
    assert zipped.json() == plain.json()  # the client decodes it identically
    for r in (plain, zipped):
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"


def test_small_responses_are_not_compressed(client: TestClient) -> None:
    r = client.get("/api/health", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in r.headers
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/static/app.js", "/static/styles.css", "/static/icon.svg"])
def test_static_files_are_revalidated(client: TestClient, path: str) -> None:
    first = client.get(path, headers={"Accept-Encoding": "gzip"})
    assert first.status_code == 200 and first.headers["cache-control"] == "no-cache"
    assert first.content == (STATIC / path.rsplit("/", 1)[-1]).read_bytes()
    assert (first.headers.get("content-encoding") == "gzip") == (len(first.content) >= 1024)
    for validator, header in (("etag", "If-None-Match"), ("last-modified", "If-Modified-Since")):
        again = client.get(path, headers={header: first.headers[validator]})
        assert again.status_code == 304 and not again.content
        assert again.headers["cache-control"] == "no-cache"


def test_index_page_is_never_cached(client: TestClient) -> None:
    assert client.get("/").headers["cache-control"] == "no-store"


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


def test_model_settings_save_probe_and_live_rebuild(settings: Settings, store: Store) -> None:
    import json

    import httpx

    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "spark-nemotron"}]})
        body = json.loads(request.content)
        note = body["messages"][-1]["content"]
        if note == "Reply with OK.":
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        facts = []
        if "Unable to wean oxygen" in note:
            facts = [
                {
                    "category": "IV medication",
                    "statement": "Furosemide 40 mg IV (BID)",
                    "quote": (
                        "Continue furosemide 40 mg IV BID today, potassium 3.2, "
                        "repleted with potassium chloride 20 mEq IV."
                    ),
                    "exact_value": {"medication": "furosemide", "dose": "40 mg", "route": "IV", "continuous": False},
                }
            ]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"facts": facts})}}]})

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        llm_transport=httpx.MockTransport(handler),
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        initial = c.get("/api/settings/model").json()
        assert initial["extractor"] == "heuristic"
        assert initial["has_api_key"] is False
        assert "api_key" not in initial

        # Probe models before saving (also verifies /v1 auto-added)
        m = c.post("/api/settings/model/models", json={"base_url": "http://127.0.0.1:11435"}).json()
        assert m["ok"] is True and m["models"] == ["spark-nemotron"] and m["base_url"] == "http://127.0.0.1:11435/v1"

        # Test connection
        t = c.post(
            "/api/settings/model/test",
            json={"base_url": "http://127.0.0.1:11435", "model": "spark-nemotron", "api_key": "secret-123"},
        ).json()
        assert t["ok"] is True and t["model"] == "spark-nemotron"
        assert seen_auth[-1] == "Bearer secret-123"

        # Save custom endpoint with API key; key must never come back in plaintext
        saved = c.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "custom",
                "base_url": "http://127.0.0.1:11435",
                "model": "spark-nemotron",
                "api_key": "secret-123",
                "timeout_seconds": 300,
                "temperature": 0.0,
            },
        ).json()
        assert saved["extractor"] == "llm"
        assert saved["base_url"] == "http://127.0.0.1:11435/v1"
        assert saved["has_api_key"] is True
        assert "api_key" not in saved
        assert c.get("/api/config").json()["model_label"] == "AI: spark-nemotron"

        # Building a case immediately uses the newly saved live AI extractor
        cid = new_case(c, "c01")
        case = c.get(f"/api/cases/{cid}").json()
        assert case["brief"]["extractor"] == "llm:spark-nemotron"
        assert any(f["extractor"] == "llm:spark-nemotron" for f in case["brief"]["facts"])

        # Re-saving without api_key preserves the existing key; clear_api_key removes it
        c.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "custom",
                "base_url": "http://127.0.0.1:11435/v1",
                "model": "spark-nemotron",
            },
        )
        assert c.get("/api/settings/model").json()["has_api_key"] is True
        c.put(
            "/api/settings/model",
            json={
                "extractor": "llm",
                "provider": "custom",
                "base_url": "http://127.0.0.1:11435/v1",
                "model": "spark-nemotron",
                "clear_api_key": True,
            },
        )
        assert c.get("/api/settings/model").json()["has_api_key"] is False


def test_real_mode_blocks_non_local_model_settings(settings: Settings, store: Store) -> None:
    settings.data_mode = "real"
    store.create_user("a", "long-enough-pw", "A")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "a", "password": "long-enough-pw"})
        r = c.put(
            "/api/settings/model",
            json={"extractor": "llm", "provider": "custom", "base_url": "https://api.example.com/v1", "model": "gpt"},
        )
        assert r.status_code == 403
        r2 = c.post("/api/settings/model/test", json={"base_url": "https://api.example.com/v1", "model": "gpt"})
        assert r2.status_code == 403
        r3 = c.post("/api/settings/model/models", json={"base_url": "https://api.example.com/v1"})
        assert r3.status_code == 403


def test_fhir_settings_test_and_case_gather(settings: Settings, store: Store, tmp_path: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from tests.unit.test_fhir import BASE, RESOURCES, TOKEN, fake_epic

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "sandbox_key.pem"
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    pub = key.public_key()

    # Add Warren McGinnis resource so default sandbox test_connection succeeds
    RESOURCES["Patient/e0w0LEDCYtfckT6N.CkJKCw3"] = {
        "resourceType": "Patient",
        "id": "e0w0LEDCYtfckT6N.CkJKCw3",
        "name": [{"family": "McGinnis", "given": ["Warren"]}],
    }

    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings,
        store,
        sync_build=True,
        start_background=False,
        fhir_transport=fake_epic(pub, []),
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})

        # Synthetic mode refuses non-Epic sandbox URLs
        bad = c.put(
            "/api/settings/fhir",
            json={
                "client_id": "client-123",
                "private_key_path": str(key_file),
                "base_url": "https://epicproxy.hospital.org/api/FHIR/R4",
            },
        )
        assert bad.status_code == 403

        # Unconfigured FHIR returns a clear 422 rather than 500
        unconf = c.post("/api/cases", json={"source": "fhir", "patient_id": "p1"})
        assert unconf.status_code == 422 and "Client ID" in unconf.json()["detail"]

        # Save sandbox FHIR settings and test connection
        saved = c.put(
            "/api/settings/fhir",
            json={
                "client_id": "client-123",
                "private_key_path": str(key_file),
                "base_url": BASE,
                "token_url": TOKEN,
            },
        ).json()
        assert saved["configured"] is True and saved["key_exists"] is True
        assert c.get("/api/config").json()["fhir_configured"] is True

        tested = c.post(
            "/api/settings/fhir/test",
            json={"client_id": "client-123", "private_key_path": str(key_file), "base_url": BASE, "token_url": TOKEN},
        ).json()
        assert tested["ok"] is True and "McGinnis" in tested["patient_name"]

        # Pulling a case from FHIR now succeeds using the saved settings
        created = c.post("/api/cases", json={"source": "fhir", "patient_id": "p1", "encounter_id": "e1"})
        assert created.status_code == 200
        case = c.get(f"/api/cases/{created.json()['id']}").json()
        assert case["patient_name"] == "Testpatient, Fhir"
        assert case["brief"]["grid"]["rows"][2]["rating"] == "strong"

        # Dev-mode FHIR case accepts a manual payer override (useful for Epic sandbox patients without Coverage)
        mcr = c.post(
            "/api/cases",
            json={"source": "fhir", "patient_id": "p1", "encounter_id": "e1", "payer": "Medicare"},
        )
        assert mcr.status_code == 200
        mcr_case = c.get(f"/api/cases/{mcr.json()['id']}").json()
        assert mcr_case["payer_type"] == "medicare"
        assert "Medicare" in mcr_case["payer"]
        assert mcr_case["brief"]["medicare_map"] is not None


def test_real_mode_refuses_fhir_payer_override(settings: Settings, store: Store) -> None:
    settings.data_mode = "real"
    store.create_user("a", "long-enough-pw", "A")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "a", "password": "long-enough-pw"})
        r = c.post("/api/cases", json={"source": "fhir", "patient_id": "p1", "payer": "Medicare"})
        assert r.status_code == 403


def queue_rows(store: Store, count: int) -> list[str]:
    """Bare queue rows, two per second so the cursor has to break created_at ties. Newest first."""
    ids = [
        store.create_case(
            created_by="advisor",
            source="testset",
            patient_name=f"Queue, Patient{i}",
            mrn=f"SYN-{i}",
            encounter_id=None,
            payer="Harvard Pilgrim",
            nurse_message="",
            request_type="denial",
            bundle_json="{}",
        )
        for i in range(count)
    ]
    stamps = {cid: (datetime(2025, 1, 1) + timedelta(seconds=i // 2)).isoformat() for i, cid in enumerate(ids)}
    for cid, stamp in stamps.items():
        store.update_case(cid, created_at=stamp)
    return sorted(ids, key=lambda cid: (stamps[cid], cid), reverse=True)


def test_queue_is_paged_newest_first(client: TestClient, store: Store) -> None:
    newest_first = queue_rows(store, 105)
    first = client.get("/api/cases").json()
    assert [c["id"] for c in first["cases"]] == newest_first[:100]
    assert first["total"] == 105 and first["next_cursor"]

    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 7} | ({"before": cursor} if cursor else {})
        page = client.get("/api/cases", params=params).json()
        assert page["total"] == 105 and len(page["cases"]) <= 7
        seen += [c["id"] for c in page["cases"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == newest_first  # nothing skipped or repeated at page edges

    last = client.get("/api/cases", params={"limit": 105}).json()
    assert len(last["cases"]) == 105 and last["next_cursor"] is None


def test_queue_rejects_bad_page_requests(client: TestClient) -> None:
    for params in ({"limit": 0}, {"limit": 501}, {"before": "nonsense"}, {"before": ""}):
        assert client.get("/api/cases", params=params).status_code == 422, params


def test_follow_up_is_complete_whatever_the_page(client: TestClient, store: Store) -> None:
    newest_first = queue_rows(store, 12)
    due = newest_first[-2:]  # the two oldest, far off the first page
    for cid in due:
        store.update_case(cid, monitoring=1, follow_up_date=date.today().isoformat())
    store.update_case(newest_first[0], monitoring=1, follow_up_date=(date.today() + timedelta(days=1)).isoformat())
    first = client.get("/api/cases", params={"limit": 3}).json()
    assert [c["id"] for c in first["follow_up"]] == due
    assert all(c["request_type_label"] for c in first["follow_up"])
    second = client.get("/api/cases", params={"limit": 3, "before": first["next_cursor"]}).json()
    assert [c["id"] for c in second["follow_up"]] == due


def test_queue_queries_use_indexes(store: Store) -> None:
    def plan(sql: str, *args: object) -> str:
        return " ".join(r["detail"] for r in store.db.execute(f"EXPLAIN QUERY PLAN {sql}", args))

    names = {r["name"] for r in store.db.execute("PRAGMA index_list(cases)")}
    assert {"cases_created", "cases_monitoring"} <= names
    statements: list[str] = []
    store.db.set_trace_callback(statements.append)
    store.list_cases(10, ("2025-01-01T00:00:00", "x"))
    store.follow_up_cases("2025-01-01")
    store.db.set_trace_callback(None)
    page_plan, follow_plan = (plan(s) for s in statements)
    assert "cases_created" in page_plan and "TEMP B-TREE" not in page_plan
    assert "cases_monitoring" in follow_plan and "TEMP B-TREE" not in follow_plan
