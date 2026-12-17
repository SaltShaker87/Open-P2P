"""Read a local FHIR R4 Bundle file into a ChartBundle.

Uses the same mappers as the Epic connection (`map_patient`, `map_encounter`,
`map_coverage`, `map_med_admin`, `map_observation`). Notes are taken from each
DocumentReference attachment, either inline Base64 data or a Binary resource
in the same Bundle. Nothing is fetched over the network.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from advisor_prep.gather.fhir import (
    FhirError,
    _dt,
    _text,
    html_to_text,
    map_coverage,
    map_encounter,
    map_med_admin,
    map_observation,
    map_patient,
    role_for,
)
from advisor_prep.models import ChartBundle, Document

_NURSE_TAG = "nurse-message"
_FREE_TAG = "free-text"


def load_fhir_bundle(path: Path | str) -> ChartBundle:
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, dict):
        raise FhirError(f"{path} is not a FHIR Bundle object")
    return bundle_to_chart(raw)


def bundle_to_chart(bundle: dict[str, Any]) -> ChartBundle:
    if bundle.get("resourceType") != "Bundle":
        raise FhirError("Expected a FHIR resourceType of Bundle")
    resources = _resources(bundle)
    patients = resources.get("Patient") or []
    if len(patients) != 1:
        raise FhirError("Bundle must contain exactly one Patient")
    encounters = resources.get("Encounter") or []
    if not encounters:
        raise FhirError("Bundle must contain an Encounter")
    by_id = {(r["resourceType"], str(r["id"])): r for r in _flat(resources) if r.get("id")}
    patient = map_patient(patients[0])
    encounter = map_encounter(_pick_encounter(encounters))
    requests = {str(r.get("id", "")): r for r in resources.get("MedicationRequest") or []}
    admins = []
    for i, res in enumerate(resources.get("MedicationAdministration") or []):
        med = map_med_admin(res, requests, i)
        if med is not None:
            admins.append(med)
    observations = []
    for i, res in enumerate(resources.get("Observation") or []):
        observations.extend(map_observation(res, i))
    documents = []
    for i, res in enumerate(resources.get("DocumentReference") or []):
        doc = _map_document(res, by_id, i)
        if doc is not None:
            documents.append(doc)
    if not documents:
        raise FhirError("Bundle has no DocumentReference note that could be read")
    nurse, free = _meta_text(bundle)
    as_of = encounter.discharge or max(d.datetime for d in documents)
    return ChartBundle(
        source="fhir-bundle",
        patient=patient,
        encounter=encounter,
        coverage=map_coverage(resources.get("Coverage") or []),
        documents=documents,
        med_admins=admins,
        observations=observations,
        nurse_message=nurse,
        free_text=free,
        as_of=as_of,
    )


def _resources(bundle: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for res in _entry_resources(bundle):
        grouped.setdefault(str(res.get("resourceType")), []).append(res)
    return grouped


def _entry_resources(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for entry in bundle.get("entry") or []:
        res = entry.get("resource") if isinstance(entry, dict) else None
        if isinstance(res, dict) and res.get("resourceType"):
            out.append(res)
    return out


def _flat(grouped: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [res for group in grouped.values() for res in group]


def _pick_encounter(encounters: list[dict[str, Any]]) -> dict[str, Any]:
    def rank(res: dict[str, Any]) -> tuple[int, str]:
        code = str((res.get("class") or {}).get("code") or "").lower()
        start = str((res.get("period") or {}).get("start") or "")
        preference = 0 if code in ("imp", "inpatient") else 1 if code in ("obsenc", "observation") else 2
        return (preference, start)

    return sorted(encounters, key=rank)[0]


def _map_document(ref: dict[str, Any], by_id: dict[tuple[str, str], dict[str, Any]], idx: int) -> Document | None:
    when = _dt(ref.get("date")) or _dt(((ref.get("context") or {}).get("period") or {}).get("start"))
    if when is None:
        return None
    parts = []
    for content in ref.get("content") or []:
        text = _attachment_text((content or {}).get("attachment") or {}, by_id)
        if text.strip():
            parts.append(text.strip())
    if not parts:
        return None
    doc_type = _text(ref.get("type")) or "Note"
    author = ", ".join(a.get("display", "") for a in ref.get("author") or [] if a.get("display")) or "Unknown"
    return Document(
        doc_id=str(ref.get("id") or f"doc{idx}"),
        doc_type=doc_type,
        author=author,
        author_role=role_for(author, doc_type),
        datetime=when,
        text="\n".join(parts),
    )


def _attachment_text(att: dict[str, Any], by_id: dict[tuple[str, str], dict[str, Any]]) -> str:
    content_type = str(att.get("contentType") or "")
    if att.get("data"):
        return _decode_text(str(att["data"]), content_type)
    url = str(att.get("url") or "")
    binary_id = url.split("/")[-1] if url else ""
    binary = by_id.get(("Binary", binary_id))
    if binary and binary.get("data"):
        return _decode_text(str(binary["data"]), str(binary.get("contentType") or content_type))
    return ""


def _decode_text(data_b64: str, content_type: str) -> str:
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except Exception as e:
        raise FhirError("A note attachment is not valid Base64") from e
    text = raw.decode("utf-8")
    if "html" in content_type.lower():
        return html_to_text(text)
    return text


def _meta_text(bundle: dict[str, Any]) -> tuple[str, str]:
    nurse = ""
    free = ""
    for tag in (bundle.get("meta") or {}).get("tag") or []:
        code = str(tag.get("code") or "")
        display = str(tag.get("display") or "").strip()
        if code == _NURSE_TAG:
            nurse = display
        elif code == _FREE_TAG:
            free = display
    return nurse, free
