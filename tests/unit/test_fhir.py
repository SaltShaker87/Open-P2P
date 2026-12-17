"""Epic FHIR R4 gatherer against a fake server with synthetic resources."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.gather.base import GatherRequest
from advisor_prep.gather.fhir import (
    EpicFhirGatherer,
    FhirError,
    html_to_text,
    map_coverage,
    map_encounter,
    map_observation,
    role_for,
)
from advisor_prep.models import RequestType
from advisor_prep.pipeline import build_brief

BASE = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
TOKEN = "https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token"


def bundle(*resources: dict) -> dict:  # type: ignore[type-arg]
    return {"resourceType": "Bundle", "entry": [{"resource": r} for r in resources]}


RESOURCES = {
    "Patient/p1": {
        "resourceType": "Patient",
        "id": "p1",
        "gender": "female",
        "birthDate": "1952-04-11",
        "name": [{"family": "Testpatient", "given": ["Fhir"]}],
        "identifier": [{"type": {"text": "MRN"}, "value": "FAKE123"}],
    },
    "Encounter/e1": {
        "resourceType": "Encounter",
        "id": "e1",
        "class": {"code": "IMP"},
        "period": {"start": "2025-01-05T14:20:00", "end": "2025-01-09T12:00:00"},
        "hospitalization": {"admitTime": "2025-01-05T19:02:00"},
    },
}
SEARCH = {
    "DocumentReference": bundle(
        {
            "resourceType": "DocumentReference",
            "id": "doc1",
            "date": "2025-01-07T09:40:00",
            "type": {"text": "Progress Notes"},
            "author": [{"display": "Ana Lee, MD"}],
            "content": [{"attachment": {"url": "Binary/b1", "contentType": "text/html"}}],
        },
        {
            "resourceType": "DocumentReference",
            "id": "doc2",
            "date": "2025-01-08T14:00:00",
            "type": {"text": "PT Evaluation"},
            "author": [{"display": "Dana Brooks"}],
            "content": [{"attachment": {"url": "Binary/b2", "contentType": "text/plain"}}],
        },
    ),
    "MedicationRequest": bundle(
        {"resourceType": "MedicationRequest", "id": "mr1", "dosageInstruction": [{"text": "BID"}]}
    ),
    "MedicationAdministration": bundle(
        {
            "resourceType": "MedicationAdministration",
            "id": "ma1",
            "status": "completed",
            "effectiveDateTime": "2025-01-07T08:00:00",
            "medicationCodeableConcept": {"text": "furosemide"},
            "request": {"reference": "MedicationRequest/mr1"},
            "dosage": {"route": {"text": "Intravenous"}, "dose": {"value": 40, "unit": "mg"}},
        }
    ),
    "Observation": bundle(
        {
            "resourceType": "Observation",
            "id": "o1",
            "effectiveDateTime": "2025-01-07T08:00:00",
            "category": [{"text": "Vital Signs"}],
            "code": {"coding": [{"code": "3151-8", "display": "O2 flow"}]},
            "valueQuantity": {"value": 2, "unit": "L/min"},
        },
        {
            "resourceType": "Observation",
            "id": "o2",
            "effectiveDateTime": "2025-01-07T06:00:00",
            "category": [{"text": "Laboratory"}],
            "code": {"text": "Potassium"},
            "valueQuantity": {"value": 3.2, "unit": "mmol/L"},
            "interpretation": [{"coding": [{"code": "L"}]}],
        },
    ),
    "Coverage": bundle({"resourceType": "Coverage", "status": "active", "payor": [{"display": "Harvard Pilgrim"}]}),
    "Encounter": bundle(RESOURCES["Encounter/e1"]),
}
BINARY = {
    "Binary/b1": "<p>Unable to wean oxygen to room air, remains on 2 L nasal cannula.</p>"
    "<p>Continue furosemide 40 mg IV BID today.</p><p>Acute on chronic systolic heart failure.</p>",
    "Binary/b2": "Sit to stand requires two-person assist.\nRecommend subacute rehab.",
}


@pytest.fixture
def key_path(tmp_path: Path) -> tuple[Path, rsa.RSAPublicKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = tmp_path / "key.pem"
    p.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return p, key.public_key()


def fake_epic(pub: rsa.RSAPublicKey, log: list[str]) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        log.append(f"{req.method} {req.url.path}")
        if url.startswith(TOKEN):
            form = parse_qs(req.content.decode())
            tok = form["client_assertion"][0]
            assert jwt.get_unverified_header(tok).get("kid") == "advisor-prep-sandbox-1"
            claims = jwt.decode(tok, pub, algorithms=["RS384"], audience=TOKEN)
            assert claims["iss"] == claims["sub"] == "client-123"
            assert form["grant_type"] == ["client_credentials"]
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer tok"
        assert req.method == "GET"  # read-only
        path = url.split("/R4/", 1)[1].split("?")[0]
        if path in RESOURCES:
            return httpx.Response(200, json=RESOURCES[path])
        if path in BINARY:
            return httpx.Response(200, text=BINARY[path])
        if path in SEARCH:
            return httpx.Response(200, json=SEARCH[path])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def epic_settings(key: Path) -> Settings:
    return Settings(
        fhir_base_url=BASE, fhir_token_url=TOKEN, fhir_client_id="client-123", fhir_private_key_path=str(key)
    )


def test_gather_maps_epic_resources(key_path: tuple[Path, rsa.RSAPublicKey]) -> None:
    path, pub = key_path
    log: list[str] = []
    g = EpicFhirGatherer(epic_settings(path), transport=fake_epic(pub, log))
    b = g.gather(GatherRequest(patient_id="p1", encounter_id="e1", nurse_message="Denial received"))
    assert b.patient.mrn == "FAKE123" and b.patient.name == "Testpatient, Fhir"
    assert b.encounter.admit_status == "inpatient" and b.encounter.discharge is not None
    assert b.coverage.payer_name == "Harvard Pilgrim"
    assert [d.author_role for d in b.documents] == ["physician", "pt"]
    assert "Unable to wean oxygen" in b.documents[0].text and "<p>" not in b.documents[0].text
    assert b.med_admins[0].route == "IV" and b.med_admins[0].frequency == "BID"
    assert {o.kind for o in b.observations} == {"o2", "lab"}
    assert all(line.startswith("GET") or "token" in line for line in log)

    brief = build_brief(b, HeuristicExtractor(), RequestType.DENIAL, Settings())
    day3 = brief.grid.row(3)
    assert day3 is not None and day3.rating == "strong"
    assert {"iv_diuretic", "oxygen"} <= {i.loc_link for i in day3.inpatient}
    assert any(f.category.value == "lab" and f.exact_value.get("flag") == "L" for f in brief.facts)


def test_synthetic_mode_only_allows_epic_test_environment(key_path: tuple[Path, rsa.RSAPublicKey]) -> None:
    s = epic_settings(key_path[0])
    s.fhir_base_url = "https://epicproxy.hospital.org/api/FHIR/R4"
    with pytest.raises(FhirError):
        EpicFhirGatherer(s)
    s2 = epic_settings(key_path[0])
    s2.fhir_token_url = "https://epicproxy.hospital.org/oauth2/token"
    with pytest.raises(FhirError):
        EpicFhirGatherer(s2)


def test_connection_and_missing_credentials(key_path: tuple[Path, rsa.RSAPublicKey]) -> None:
    path, pub = key_path
    g = EpicFhirGatherer(epic_settings(path), transport=fake_epic(pub, []))
    res = g.test_connection(sample_patient_id="p1")
    assert res["ok"] is True
    assert res["patient_name"] == "Testpatient, Fhir"
    assert "Connected to Epic FHIR" in res["message"]

    missing_id = EpicFhirGatherer(
        Settings(fhir_base_url=BASE, fhir_token_url=TOKEN, fhir_client_id="", fhir_private_key_path=str(path)),
        transport=fake_epic(pub, []),
    ).test_connection(sample_patient_id="p1")
    assert missing_id["ok"] is False
    assert "Client ID" in missing_id["message"]

    missing_key = EpicFhirGatherer(
        Settings(fhir_base_url=BASE, fhir_token_url=TOKEN, fhir_client_id="abc", fhir_private_key_path="/no/such/key"),
        transport=fake_epic(pub, []),
    ).test_connection(sample_patient_id="p1")
    assert missing_key["ok"] is False
    assert "not found" in missing_key["message"]

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(TOKEN):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 300})
        raise httpx.ReadTimeout("timed out", request=req)

    timed_out = EpicFhirGatherer(epic_settings(path), transport=httpx.MockTransport(timeout_handler)).test_connection(
        sample_patient_id="p1"
    )
    assert timed_out["ok"] is False
    assert "Timed out" in timed_out["message"]


def test_missing_categories_are_recorded(key_path: tuple[Path, rsa.RSAPublicKey]) -> None:
    path, pub = key_path
    inner = fake_epic(pub, [])

    def handler(req: httpx.Request) -> httpx.Response:
        if "MedicationAdministration" in str(req.url):
            return httpx.Response(403)
        return inner.handle_request(req)

    g = EpicFhirGatherer(epic_settings(path), transport=httpx.MockTransport(handler))
    b = g.gather(GatherRequest(patient_id="p1"))
    assert b.med_admins == []
    assert any(m.startswith("MedicationAdministration") for m in g.missing)


def test_mappers() -> None:
    assert html_to_text("<div>a&amp;b<br>c</div>") == "a&b\nc"
    bp = map_observation(
        {
            "id": "bp",
            "effectiveDateTime": "2025-01-05T10:00:00",
            "code": {"text": "BP"},
            "component": [{"code": {"coding": [{"code": "8480-6"}]}, "valueQuantity": {"value": 84}}],
        },
        0,
    )
    assert [(o.kind, o.value) for o in bp] == [("sbp", "84")]
    assert map_coverage([]).payer_name == "Unknown"
    cov = map_coverage(
        [
            {"status": "active", "order": 2, "payor": [{"display": "Second"}]},
            {"status": "active", "order": 1, "payor": [{"display": "First"}]},
        ]
    )
    assert (cov.payer_name, cov.secondary_payer) == ("First", "Second")
    assert json.dumps(RESOURCES)  # fixtures are plain JSON


def test_mappers_for_score_inputs() -> None:
    def obs(code: str, **value: object) -> dict[str, object]:
        return {"id": code, "effectiveDateTime": "2025-01-05T10:00:00", "code": {"coding": [{"code": code}]}, **value}

    bp = map_observation(
        {
            **obs("85354-9"),
            "component": [
                {"code": {"coding": [{"code": "8480-6"}]}, "valueQuantity": {"value": 84}},
                {"code": {"coding": [{"code": "8462-4"}]}, "valueQuantity": {"value": 46}},
            ],
        },
        0,
    )
    assert [(o.kind, o.value) for o in bp] == [("sbp", "84"), ("dbp", "46")]
    assert [(o.kind, o.value) for o in map_observation(obs("9269-2", valueQuantity={"value": 13}), 0)] == [
        ("gcs", "13")
    ]
    avpu = map_observation(obs("67775-7", valueCodeableConcept={"text": "Voice"}), 0)
    assert [(o.kind, o.value) for o in avpu] == [("avpu", "Voice")]
    # Ventilator FiO2 is a fraction, not an oxygen flow in L/min.
    fio2 = map_observation(obs("19994-3", valueQuantity={"value": 40, "unit": "%"}), 0)
    assert [(o.kind, o.value, o.unit) for o in fio2] == [("fio2", "40", "%")]


def test_epic_encounter_class_and_missing_order_time() -> None:
    # Real Epic sandbox Inpatient encounter: numeric class code "3" + type "Inpatient" + ip-admit-datetime extension.
    warren = map_encounter(
        {
            "id": "e-warren",
            "class": {"code": "3", "display": "Admission"},
            "type": [{"coding": [{"code": "101", "display": "Inpatient"}], "text": "Inpatient"}],
            "period": {"start": "2019-05-28T10:00:00"},
            "hospitalization": {
                "extension": [
                    {
                        "url": "http://open.epic.com/FHIR/StructureDefinition/extension/ip-admit-datetime",
                        "valueDateTime": "2019-05-28T15:22:00",
                    }
                ]
            },
        }
    )
    assert warren.admit_status == "inpatient"
    assert warren.admit_order_time is not None and warren.admit_order_time.hour == 15

    # Observation encounter with numeric class code and no admission order time -> admit_order_time stays None.
    obs_enc = map_encounter(
        {
            "id": "e-obs",
            "class": {"code": "3", "display": "Admission"},
            "type": [{"text": "Observation"}],
            "period": {"start": "2025-02-01T08:00:00"},
            "hospitalization": None,
        }
    )
    assert obs_enc.admit_status == "observation"
    assert obs_enc.admit_order_time is None

    # Sandbox outpatient and preadmission numeric codes without hospitalization.
    op = map_encounter(
        {
            "id": "e-op",
            "class": {"code": "13", "display": "Support OP Encounter"},
            "type": [{"text": "Office Visit"}],
            "period": {"start": "2019-05-24T05:00:00"},
        }
    )
    assert op.admit_status == "outpatient" and op.admit_order_time is None

    preadm = map_encounter(
        {
            "id": "e-pre",
            "class": {"code": "2", "display": "Preadmission"},
            "period": {"start": "2023-06-06T16:20:00"},
        }
    )
    assert preadm.admit_status == "preadmission" and preadm.admit_order_time is None


def test_role_for_requires_credentials_for_practitioners() -> None:
    # Uncredentialed sandbox authors writing "Progress Notes" or "H&P" must NOT count as physicians.
    assert role_for("User Interconnect", "Progress Notes") == "other"
    assert role_for("User Fhir", "H&P") == "other"
    assert role_for("User Epic", "Consults") == "other"

    # Explicit practitioner credentials still resolve properly.
    assert role_for("Physician One Cardiology, MD", "H&P") == "physician"
    assert role_for("Sam Patel, DO", "Progress Notes") == "physician"
    assert role_for("Taylor Reed, NP", "Progress Notes") == "np"
    assert role_for("Jordan Kim, PA-C", "Progress Notes") == "pa"
    assert role_for("Casey Lee, Physician Assistant", "Progress Notes") == "pa"

    # Non-practitioner note types still resolve without credentials.
    assert role_for("User Interconnect", "Nursing Note") == "nurse"
    assert role_for("Dana Brooks", "PT Evaluation") == "pt"


def test_missing_order_time_and_uncredentialed_note_flow_into_medicare_map(
    key_path: tuple[Path, rsa.RSAPublicKey],
) -> None:
    path, _pub = key_path

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(TOKEN):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        p = url.split("/R4/", 1)[1].split("?")[0]
        if p == "Patient/p-mcr":
            return httpx.Response(200, json=RESOURCES["Patient/p1"])
        if p == "Encounter/e-mcr":
            return httpx.Response(
                200,
                json={
                    "resourceType": "Encounter",
                    "id": "e-mcr",
                    "class": {"code": "3", "display": "Admission"},
                    "type": [{"text": "Inpatient"}],
                    "period": {"start": "2025-01-05T14:20:00", "end": "2025-01-08T11:00:00"},
                },
            )
        if p == "DocumentReference":
            return httpx.Response(
                200,
                json=bundle(
                    {
                        "resourceType": "DocumentReference",
                        "id": "doc-anon",
                        "date": "2025-01-05T16:00:00",
                        "type": {"text": "Progress Notes"},
                        "author": [{"display": "User Interconnect"}],
                        "content": [{"attachment": {"url": "Binary/b-anon", "contentType": "text/plain"}}],
                    },
                    {
                        "resourceType": "DocumentReference",
                        "id": "doc-md",
                        "date": "2025-01-05T17:00:00",
                        "type": {"text": "Progress Notes"},
                        "author": [{"display": "Ana Lee, MD"}],
                        "content": [{"attachment": {"url": "Binary/b-md", "contentType": "text/plain"}}],
                    },
                ),
            )
        if p == "Binary/b-anon":
            return httpx.Response(
                200, text="Acute on chronic systolic heart failure. Expect stay beyond two midnights."
            )
        if p == "Binary/b-md":
            return httpx.Response(200, text="Expect stay beyond two midnights for IV diuresis.")
        if p == "Coverage":
            return httpx.Response(
                200, json=bundle({"resourceType": "Coverage", "status": "active", "payor": [{"display": "Medicare"}]})
            )
        return httpx.Response(200, json=bundle())

    g = EpicFhirGatherer(epic_settings(path), transport=httpx.MockTransport(handler))
    b = g.gather(GatherRequest(patient_id="p-mcr", encounter_id="e-mcr"))
    assert b.encounter.admit_status == "inpatient"
    assert b.encounter.admit_order_time is None
    assert [d.author_role for d in b.documents] == ["other", "physician"]

    brief = build_brief(b, HeuristicExtractor(), RequestType.ADMISSION_STATUS, Settings())
    assert brief.medicare_map is not None
    assert brief.medicare_map.timeline.order_time is None
    order_item = brief.medicare_map.item("inpatient_order")
    exp_item = brief.medicare_map.item("expectation_at_admission")
    assert order_item is not None and order_item.status == "NOT_DOCUMENTED"
    assert exp_item is not None and exp_item.status == "UNCLEAR"
    assert len(exp_item.evidence) == 1
    assert exp_item.evidence[0].doc_id == "doc-md"
    assert exp_item.evidence[0].timing == "unknown"
    assert exp_item.evidence[0].practitioner is True
    # Uncredentialed note must not contribute a physician diagnosis either.
    assert not any(f.category.value == "diagnosis (physician-documented)" for f in brief.facts)


def test_gather_resolves_patient_by_sandbox_mrn(key_path: tuple[Path, rsa.RSAPublicKey]) -> None:
    from advisor_prep.gather.fhir import SANDBOX_MRN_OID

    path, _pub = key_path
    seen_identifiers: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(TOKEN):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        p = url.split("/R4/", 1)[1].split("?")[0]
        if p.startswith("Patient/"):
            return httpx.Response(404)
        if p == "Patient":
            ident = req.url.params.get("identifier", "")
            seen_identifiers.append(ident)
            if ident == f"{SANDBOX_MRN_OID}|203710":
                return httpx.Response(200, json=bundle(RESOURCES["Patient/p1"]))
            return httpx.Response(200, json=bundle())
        if p == "Encounter":
            assert req.url.params.get("patient") == "p1"
            return httpx.Response(200, json=bundle(RESOURCES["Encounter/e1"]))
        return httpx.Response(200, json=bundle())

    g = EpicFhirGatherer(epic_settings(path), transport=httpx.MockTransport(handler))
    b = g.gather(GatherRequest(patient_id="203710"))
    assert b.patient.name == "Testpatient, Fhir"
    assert b.encounter.encounter_id == "e1"
    assert seen_identifiers == ["203710", f"{SANDBOX_MRN_OID}|203710"]

    # Unknown ID/MRN gives a clear error message.
    with pytest.raises(FhirError, match="No Epic patient found for '999999'"):
        g.gather(GatherRequest(patient_id="999999"))
