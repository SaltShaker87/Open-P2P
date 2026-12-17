"""Epic standard data interface (FHIR R4) chart gatherer, as a backend app (spec 4, build stage 5).

Read-only. Authenticates with the SMART backend-services flow (signed JWT client assertion), then pulls
Patient, Encounter, DocumentReference + Binary (notes), MedicationAdministration + MedicationRequest,
Observation (vital signs, oxygen, labs) and Coverage, and maps them into one ChartBundle.

Before IT approval only Epic's public test environment (fhir.epic.com) with fake patients is allowed.
"""

from __future__ import annotations

import html
import logging
import re
import time
import uuid
from datetime import datetime
from typing import Any

import httpx

from advisor_prep.config import Settings
from advisor_prep.gather.base import GatherRequest
from advisor_prep.gather.synthetic import guess_role
from advisor_prep.models import (
    ChartBundle,
    Coverage,
    Document,
    Encounter,
    MedAdmin,
    Observation,
    Patient,
)

log = logging.getLogger(__name__)

SANDBOX_PREFIX = "https://fhir.epic.com/"
SANDBOX_MRN_OID = "urn:oid:1.2.840.114350.1.13.0.1.7.5.737384.14"

# LOINC -> observation kind
LOINC_KIND = {
    "59408-5": "spo2",
    "2708-6": "spo2",
    "8867-4": "hr",
    "8480-6": "sbp",
    "8310-5": "temp",
    "9279-1": "rr",
    "3151-8": "o2",  # inhaled oxygen flow rate
    "8462-4": "dbp",
    "8478-0": "map",
    "9269-2": "gcs",  # Glasgow coma score total
    "67775-7": "avpu",  # level of responsiveness (ACVPU)
    "3150-0": "fio2",  # inhaled oxygen concentration
    "19994-3": "fio2",  # oxygen/inspired gas setting, ventilator (a fraction, not a flow)
}
# Non-practitioner roles that can safely be inferred from the note type when author credentials are absent.
# Practitioner roles (physician, np, pa) must come from author credentials so uncredentialed Progress Notes
# never count as practitioner documentation on the Medicare evidence map.
DOC_TYPE_ROLE = [
    (r"\b(nurs|rn)\b", "nurse"),
    (r"physical therap|\bpt\b", "pt"),
    (r"occupational therap|\bot\b", "ot"),
    (r"case manag|social work|care coord", "case_manager"),
    (r"radiolog|imaging", "radiology"),
]

# Fallback for bare Epic encounter class numeric codes when neither standard FHIR codes nor display/type text exist.
EPIC_CLASS_CODE = {
    "2": "preadmission",
    "3": "admission",
    "4": "outpatient",
    "13": "outpatient",
}


class FhirError(RuntimeError):
    pass


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def _text(cc: dict[str, Any] | None) -> str:
    if not cc:
        return ""
    if cc.get("text"):
        return str(cc["text"])
    for c in cc.get("coding", []):
        if c.get("display"):
            return str(c["display"])
    return ""


def _codes(cc: dict[str, Any] | None) -> list[str]:
    return [str(c.get("code")) for c in (cc or {}).get("coding", []) if c.get("code")]


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return "\n".join(" ".join(line.split()) for line in s.splitlines() if line.strip())


def role_for(author: str, doc_type: str) -> str:
    r = guess_role(author, doc_type)
    if r != "other":
        return r
    low = doc_type.lower()
    for pat, role in DOC_TYPE_ROLE:
        if re.search(pat, low):
            return role
    return "other"


# ---------------------------------------------------------------- pure mappers (unit tested with fixtures)


def map_patient(res: dict[str, Any]) -> Patient:
    name = (res.get("name") or [{}])[0]
    display = name.get("text") or ", ".join(filter(None, [name.get("family"), " ".join(name.get("given", []))]))
    mrn = next((i.get("value") for i in res.get("identifier", []) if "MRN" in _text(i.get("type")).upper()), None)
    bd = res.get("birthDate")
    return Patient(
        name=display or "Unknown",
        mrn=str(mrn or res.get("id")),
        birth_date=datetime.fromisoformat(bd).date() if bd else None,
        sex=res.get("gender"),
    )


def _encounter_status(res: dict[str, Any]) -> str | None:
    cls_obj = res.get("class") or {}
    cls_code = str(cls_obj.get("code") or "").strip()
    cls_low = cls_code.lower()
    if cls_low in ("imp", "inpatient"):
        return "inpatient"
    if cls_low in ("obsenc", "observation"):
        return "observation"
    if cls_low in ("emer", "emergency"):
        return "emergency"
    if cls_low in ("amb", "outpatient"):
        return "outpatient"

    labels: list[str] = []
    for t in res.get("type") or []:
        if txt := _text(t):
            labels.append(txt)
        for c in (t or {}).get("coding", []):
            if c.get("display"):
                labels.append(str(c["display"]))
    cls_display = str(cls_obj.get("display") or "").strip()
    if cls_display:
        labels.append(cls_display)

    joined = " | ".join(labels).lower()
    if re.search(r"\bobservation\b", joined):
        return "observation"
    if re.search(r"\binpatient\b", joined):
        return "inpatient"
    if re.search(r"\bemergency\b", joined):
        return "emergency"
    if re.search(r"\b(outpatient|office visit|support op|hov|ambulatory)\b", joined):
        return "outpatient"
    if re.search(r"\bpreadmission\b", joined):
        return "preadmission"

    if cls_display:
        return cls_display.lower()
    if cls_code in EPIC_CLASS_CODE:
        return EPIC_CLASS_CODE[cls_code]
    return cls_code or None


def _admit_order_time(hosp: dict[str, Any]) -> datetime | None:
    if hosp.get("admitTime"):
        return _dt(hosp.get("admitTime"))
    for ext in hosp.get("extension") or []:
        if str(ext.get("url", "")).endswith("/ip-admit-datetime") and ext.get("valueDateTime"):
            return _dt(ext.get("valueDateTime"))
    return None


def map_encounter(res: dict[str, Any]) -> Encounter:
    period = res.get("period") or {}
    hosp = res.get("hospitalization") or {}
    arrival = _dt(period.get("start"))
    if arrival is None:
        raise FhirError("Encounter has no start time")
    return Encounter(
        encounter_id=str(res.get("id")),
        arrival=arrival,
        # Never fabricate an admission order time from arrival; leave None so timing shows as Unclear.
        admit_order_time=_admit_order_time(hosp),
        admit_status=_encounter_status(res),
        discharge=_dt(period.get("end")),
        service_department=_text(res.get("serviceType") or None) or None,
    )


def map_coverage(entries: list[dict[str, Any]]) -> Coverage:
    active = [e for e in entries if e.get("status", "active") == "active"]
    active.sort(key=lambda e: e.get("order", 99))
    if not active:
        return Coverage()
    first = active[0]
    payer = (first.get("payor") or [{}])[0].get("display") or _text(first.get("type")) or "Unknown"
    plan = next(
        (c.get("name") or c.get("value") for c in first.get("class", []) if c.get("name") or c.get("value")),
        None,
    )
    second = None
    if len(active) > 1:
        second = (active[1].get("payor") or [{}])[0].get("display")
    return Coverage(payer_name=str(payer), plan_name=plan, secondary_payer=second)


def map_med_admin(res: dict[str, Any], requests: dict[str, dict[str, Any]], idx: int) -> MedAdmin | None:
    when = _dt(res.get("effectiveDateTime") or (res.get("effectivePeriod") or {}).get("start"))
    if when is None:
        return None
    dosage = res.get("dosage", {})
    route = _text(dosage.get("route")) or "unknown"
    route_u = (
        "IV"
        if re.search(r"intravenous|\bIV\b", route, re.I)
        else ("PO" if re.search(r"\boral\b|\bPO\b|by mouth", route, re.I) else route.upper())
    )
    dose_q = dosage.get("dose") or {}
    dose = f"{dose_q.get('value')} {dose_q.get('unit', '')}".strip() if dose_q.get("value") is not None else None
    rate_q = dosage.get("rateQuantity") or {}
    rate = f"{rate_q.get('value')} {rate_q.get('unit', '')}".strip() if rate_q.get("value") is not None else None
    med = _text(res.get("medicationCodeableConcept")) or (res.get("medicationReference") or {}).get("display", "")
    req_ref = (res.get("request") or {}).get("reference", "")
    req = requests.get(req_ref.split("/")[-1], {})
    freq = None
    for di in req.get("dosageInstruction", []):
        freq = di.get("text") or _text((di.get("timing") or {}).get("code")) or freq
    return MedAdmin(
        admin_id=str(res.get("id") or f"ma{idx}"),
        medication=str(med),
        dose=dose,
        route=route_u,
        frequency=freq,
        rate=rate,
        continuous=rate is not None,
        datetime=when,
        status="given" if res.get("status") in ("completed", "in-progress") else str(res.get("status")),
    )


def map_observation(res: dict[str, Any], idx: int) -> list[Observation]:
    when = _dt(res.get("effectiveDateTime") or (res.get("effectivePeriod") or {}).get("start"))
    if when is None:
        return []
    out: list[Observation] = []
    oid = str(res.get("id") or f"o{idx}")
    cats = " ".join(_text(c) for c in res.get("category", [])).lower()
    code = res.get("code")
    kind = next((LOINC_KIND[c] for c in _codes(code) if c in LOINC_KIND), None)
    name = _text(code)
    if kind is None and re.search(r"o2 device|oxygen device", name, re.I):
        dev = _text(res.get("valueCodeableConcept")) or str(res.get("valueString", ""))
        if "room air" not in dev.lower():
            return []  # device rows without a flow add nothing; flow rows carry the oxygen fact
        return [
            Observation(
                obs_id=oid,
                kind="o2",
                name="O2 device",
                value="0",
                unit="L/min",
                device="room air",
                datetime=when,
            )
        ]
    for comp in res.get("component", []):
        ck = next((LOINC_KIND[c] for c in _codes(comp.get("code")) if c in LOINC_KIND), None)
        vq = comp.get("valueQuantity") or {}
        if ck and vq.get("value") is not None:
            out.append(
                Observation(
                    obs_id=f"{oid}-{ck}",
                    kind=ck,
                    name=_text(comp.get("code")) or ck,
                    value=str(vq["value"]),
                    unit=vq.get("unit"),
                    datetime=when,
                )
            )
    if kind == "avpu":
        coded = _text(res.get("valueCodeableConcept")) or str(res.get("valueString") or "")
        if coded:
            out.append(Observation(obs_id=oid, kind="avpu", name=name or "Consciousness", value=coded, datetime=when))
        return out
    vq = res.get("valueQuantity") or {}
    if vq.get("value") is None:
        return out
    if kind == "o2":
        out.append(
            Observation(
                obs_id=oid,
                kind="o2",
                name=name or "O2 flow",
                value=str(vq["value"]),
                unit="L/min",
                device="supplemental oxygen",
                datetime=when,
            )
        )
    elif kind:
        out.append(
            Observation(
                obs_id=oid,
                kind=kind,
                name=name or kind,
                value=str(vq["value"]),
                unit=vq.get("unit"),
                datetime=when,
            )
        )
    elif "laboratory" in cats:
        interp = {c for i in res.get("interpretation", []) for c in _codes(i)}
        flag = next((f for f in ("HH", "LL", "H", "L") if f in interp), None)
        out.append(
            Observation(
                obs_id=oid,
                kind="lab",
                name=name or "Lab",
                value=str(vq["value"]),
                unit=vq.get("unit"),
                flag=flag,
                datetime=when,
            )
        )
    return out


# ---------------------------------------------------------------- client


class EpicFhirGatherer:
    name = "fhir"

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        if settings.synthetic_only and (
            not settings.fhir_base_url.startswith(SANDBOX_PREFIX)
            or (settings.fhir_token_url and not settings.fhir_token_url.startswith(SANDBOX_PREFIX))
        ):
            raise FhirError("Before IT approval only Epic's test environment (fhir.epic.com) is allowed")
        self.s = settings
        self.http = httpx.Client(timeout=60, transport=transport)
        self._token: str | None = None
        self._token_exp = 0.0
        self.missing: list[str] = []  # data categories that could not be read (spec open question 7)

    # -- auth (SMART backend services)
    def _assertion(self) -> str:
        import jwt  # pyjwt

        client_id = self.s.fhir_client_id.strip()
        if not client_id:
            raise FhirError("Epic Client ID is not configured yet. Add your Non-Production Client ID in Settings.")
        key_path = self.s.resolved_fhir_key_path()
        if key_path is None:
            raise FhirError("Epic private key file is not configured in Settings.")
        if not key_path.exists():
            raise FhirError(f"Epic private key file was not found at {key_path}.")
        key = key_path.read_text()
        now = int(time.time())
        claims = {
            "iss": client_id,
            "sub": client_id,
            "aud": self.s.fhir_token_url,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "nbf": now,
            "exp": now + 240,
        }
        headers = {"kid": self.s.fhir_key_id.strip()} if self.s.fhir_key_id.strip() else None
        return jwt.encode(claims, key, algorithm="RS384", headers=headers)

    def token(self) -> str:
        if self._token and time.time() < self._token_exp - 30:
            return self._token
        try:
            r = self.http.post(
                self.s.fhir_token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                    "client_assertion": self._assertion(),
                },
            )
        except httpx.HTTPError as e:
            raise FhirError(f"Could not reach Epic token server ({type(e).__name__}).") from e
        if r.status_code != 200:
            hint = ""
            if r.status_code in (400, 401):
                hint = (
                    " Check that your Non-Production Client ID and uploaded public key match. "
                    "If you just created the app on fhir.epic.com, wait 30–60 minutes for Epic to activate it."
                )
            raise FhirError(f"Epic login failed (HTTP {r.status_code}).{hint}")
        data = r.json()
        self._token = str(data["access_token"])
        self._token_exp = time.time() + float(data.get("expires_in", 300))
        return self._token

    def test_connection(self, sample_patient_id: str | None = "e0w0LEDCYtfckT6N.CkJKCw3") -> dict[str, Any]:
        """Verify JWT sign-in with Epic and optionally read one fake sandbox patient."""
        t0 = time.monotonic()
        try:
            self.token()
            patient_name = ""
            if sample_patient_id:
                p = map_patient(self._get(f"Patient/{sample_patient_id}").json())
                patient_name = p.name
        except FhirError as e:
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "base_url": self.s.fhir_base_url,
                "patient_name": "",
                "message": str(e),
            }
        except (httpx.HTTPError, ValueError) as e:
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "base_url": self.s.fhir_base_url,
                "patient_name": "",
                "message": f"Epic request failed ({type(e).__name__}): {e}",
            }
        elapsed = round((time.monotonic() - t0) * 1000)
        extra = f" Loaded sandbox patient {patient_name}." if patient_name else ""
        return {
            "ok": True,
            "latency_ms": elapsed,
            "base_url": self.s.fhir_base_url,
            "patient_name": patient_name,
            "message": f"Connected to Epic FHIR in {elapsed} ms.{extra}",
        }

    def _get(
        self, path: str, params: dict[str, str] | None = None, accept: str = "application/fhir+json"
    ) -> httpx.Response:
        url = path if path.startswith("http") else f"{self.s.fhir_base_url.rstrip('/')}/{path}"
        try:
            r = self.http.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {self.token()}", "Accept": accept},
            )
        except httpx.TimeoutException as e:
            raise FhirError(
                "Timed out while loading data from Epic FHIR. Epic's server may be slow — please try again."
            ) from e
        except httpx.HTTPError as e:
            raise FhirError(f"Could not reach Epic FHIR ({type(e).__name__}). Please try again.") from e
        if r.status_code >= 400:
            raise FhirError(f"GET {path} -> {r.status_code}")
        return r

    def _search(self, resource: str, params: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            bundle = self._get(resource, params).json()
            while True:
                out.extend(
                    e["resource"]
                    for e in bundle.get("entry", [])
                    if e.get("resource", {}).get("resourceType") == resource
                )
                nxt = next((ln["url"] for ln in bundle.get("link", []) if ln.get("relation") == "next"), None)
                if not nxt:
                    break
                bundle = self._get(nxt).json()
        except FhirError as e:
            self.missing.append(f"{resource}: {e}")
            log.warning("FHIR %s unavailable: %s", resource, e)
        return out

    def _notes(self, patient_id: str, enc: Encounter) -> list[Document]:
        docs = []
        refs = self._search(
            "DocumentReference",
            {"patient": patient_id, "encounter": enc.encounter_id, "category": "clinical-note"},
        )
        for i, ref in enumerate(refs):
            when = _dt(ref.get("date")) or _dt((ref.get("context", {}).get("period") or {}).get("start"))
            if when is None:
                continue
            doc_type = _text(ref.get("type")) or "Note"
            author = ", ".join(a.get("display", "") for a in ref.get("author", []) if a.get("display")) or "Unknown"
            text = ""
            for c in ref.get("content", []):
                att = c.get("attachment", {})
                if att.get("url"):
                    try:
                        r = self._get(att["url"], accept=att.get("contentType") or "text/plain")
                        text = html_to_text(r.text) if "html" in (att.get("contentType") or "") else r.text
                        break
                    except FhirError as e:
                        self.missing.append(f"Binary {att['url']}: {e}")
            if text.strip():
                docs.append(
                    Document(
                        doc_id=str(ref.get("id") or f"doc{i}"),
                        doc_type=doc_type,
                        author=author,
                        author_role=role_for(author, doc_type),
                        datetime=when,
                        text=text.strip(),
                    )
                )
        return docs

    def _search_patient_by_identifier(self, identifier: str) -> dict[str, Any] | None:
        try:
            bundle = self._get("Patient", {"identifier": identifier}).json()
        except FhirError:
            return None
        for entry in bundle.get("entry", []):
            res = entry.get("resource") or {}
            if res.get("resourceType") == "Patient" and res.get("id"):
                return res
        return None

    def _resolve_patient(self, raw_id: str) -> tuple[str, Patient]:
        raw = raw_id.strip()
        try:
            res = self._get(f"Patient/{raw}").json()
            return str(res.get("id") or raw), map_patient(res)
        except FhirError as e:
            if not any(code in str(e) for code in ("-> 400", "-> 404")):
                raise
        # Fall back to FHIR identifier search so an MRN (or system|value) works as well as a FHIR logical ID.
        candidates = [raw]
        if self.s.fhir_base_url.startswith(SANDBOX_PREFIX) and "|" not in raw:
            candidates.append(f"{SANDBOX_MRN_OID}|{raw}")
        for cand in candidates:
            found = self._search_patient_by_identifier(cand)
            if found is not None:
                return str(found["id"]), map_patient(found)
        raise FhirError(
            f"No Epic patient found for '{raw}'. Enter a FHIR ID (for example e0w0LEDCYtfckT6N.CkJKCw3) "
            "or an MRN recognized by Epic."
        )

    def gather(self, request: GatherRequest) -> ChartBundle:
        if not request.patient_id or not request.patient_id.strip():
            raise ValueError("FHIR gathering needs a patient id")
        pid, patient = self._resolve_patient(request.patient_id)
        if request.encounter_id:
            enc = map_encounter(self._get(f"Encounter/{request.encounter_id}").json())
        else:
            encs = self._search("Encounter", {"patient": pid, "class": "IMP"}) or self._search(
                "Encounter", {"patient": pid}
            )
            if not encs:
                raise FhirError("No encounter found for this patient")
            encs.sort(key=lambda e: (e.get("period") or {}).get("start", ""), reverse=True)
            enc = map_encounter(encs[0])
        docs = self._notes(pid, enc)
        reqs = {
            r.get("id", ""): r
            for r in self._search("MedicationRequest", {"patient": pid, "encounter": enc.encounter_id})
        }
        admins = [
            m
            for i, r in enumerate(
                self._search("MedicationAdministration", {"patient": pid, "context": enc.encounter_id})
            )
            if (m := map_med_admin(r, reqs, i))
        ]
        obs: list[Observation] = []
        for cat in ("vital-signs", "laboratory"):
            for i, r in enumerate(
                self._search("Observation", {"patient": pid, "category": cat, "date": f"ge{enc.arrival:%Y-%m-%d}"})
            ):
                obs.extend(map_observation(r, i))
        coverage = map_coverage(self._search("Coverage", {"patient": pid}))
        return ChartBundle(
            source="fhir",
            patient=patient,
            encounter=enc,
            coverage=coverage,
            documents=docs,
            med_admins=admins,
            observations=obs,
            nurse_message=request.nurse_message,
            free_text=request.free_text,
            as_of=datetime.now(),
        )
