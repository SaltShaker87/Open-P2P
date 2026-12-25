"""Development-only chart sources: the synthetic test set and pasted fake notes.

Spec section 4: copy-paste of synthetic notes is allowed during development only. Both sources are
refused when the app runs in real-data mode.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from advisor_prep.config import ROOT, files_key, parse_yaml
from advisor_prep.gather.base import GatherRequest
from advisor_prep.models import (
    ChartBundle,
    Coverage,
    Document,
    Encounter,
    MedAdmin,
    Observation,
    Patient,
)

TESTSET_DIR = ROOT / "testset" / "cases"
# Harder cases written independently of the heuristic extractor (messier notes, more traps).
HARD_DIR = ROOT / "testset" / "hard"
CASE_SETS: dict[str, list[Path]] = {
    "standard": [TESTSET_DIR],
    "hard": [HARD_DIR],
    "all": [TESTSET_DIR, HARD_DIR],
}


def case_files(directories: Path | list[Path] | None = None) -> list[Path]:
    """All case files in the given folders (default: every case set)."""
    if directories is None:
        directories = CASE_SETS["all"]
    elif isinstance(directories, Path):
        directories = [directories]
    return [p for d in directories for p in sorted(d.glob("*.yaml"))]


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return datetime.fromisoformat(str(v).strip())


def _opt_dt(v: Any) -> datetime | None:
    return _dt(v) if v not in (None, "") else None


def _mar(rows: list[Any]) -> list[MedAdmin]:
    out = []
    for i, r in enumerate(rows):
        if isinstance(r, list):
            at, med, dose, route, *rest = r
            r = {"at": at, "med": med, "dose": dose, "route": route, "freq": rest[0] if rest else None}
        cont = bool(r.get("continuous", False))
        out.append(
            MedAdmin(
                admin_id=f"mar{i + 1}",
                medication=str(r["med"]),
                dose=str(r["dose"]) if r.get("dose") not in (None, "") else None,
                route=str(r.get("route", "IV")),
                frequency=r.get("freq"),
                rate=r.get("rate"),
                continuous=cont,
                fluid_kind=r.get("fluid_kind"),
                datetime=_dt(r["at"]),
                status=str(r.get("status", "given")),
            )
        )
    return out


_NAMES = {
    "spo2": ("SpO2", "%"),
    "hr": ("Heart rate", "bpm"),
    "sbp": ("Systolic BP", "mmHg"),
    "temp": ("Temperature", "C"),
    "rr": ("Respiratory rate", "/min"),
    "dbp": ("Diastolic BP", "mmHg"),
    "map": ("Mean arterial pressure", "mmHg"),
    "gcs": ("Glasgow coma score", None),
    "avpu": ("Consciousness (ACVPU)", None),
    "fio2": ("FiO2", "%"),
}


def _flowsheet(rows: list[Any]) -> list[Observation]:
    out = []
    for i, r in enumerate(rows):
        oid = f"obs{i + 1}"
        if isinstance(r, dict):
            out.append(
                Observation(
                    obs_id=oid,
                    kind=r["kind"],
                    name=r.get("name", r["kind"]),
                    value=str(r["value"]),
                    unit=r.get("unit"),
                    device=r.get("device"),
                    flag=r.get("flag"),
                    datetime=_dt(r["at"]),
                )
            )
            continue
        at, kind, *rest = r
        if kind == "o2":
            flow, device = rest[0], rest[1] if len(rest) > 1 else "nasal cannula"
            if str(device).lower() in ("room air", "ra"):
                out.append(
                    Observation(
                        obs_id=oid,
                        kind="o2",
                        name="O2 device",
                        value="0",
                        unit="L/min",
                        device="room air",
                        datetime=_dt(at),
                    )
                )
            else:
                out.append(
                    Observation(
                        obs_id=oid,
                        kind="o2",
                        name="O2 flow",
                        value=str(flow),
                        unit="L/min",
                        device=str(device),
                        datetime=_dt(at),
                    )
                )
        elif kind == "lab":
            name, value, *more = rest
            unit = more[0] if more else None
            flag = more[1] if len(more) > 1 else None
            out.append(
                Observation(
                    obs_id=oid,
                    kind="lab",
                    name=str(name),
                    value=str(value),
                    unit=unit,
                    flag=flag,
                    datetime=_dt(at),
                )
            )
        else:
            name, unit = _NAMES.get(kind, (kind, None))
            out.append(Observation(obs_id=oid, kind=kind, name=name, value=str(rest[0]), unit=unit, datetime=_dt(at)))
    return out


def bundle_from_case(data: dict[str, Any], source: str = "synthetic") -> ChartBundle:
    p, e, c = data["patient"], data["encounter"], data.get("coverage", {})
    docs = [
        Document(
            doc_id=str(d["id"]),
            doc_type=str(d["type"]),
            author=str(d["author"]),
            author_role=str(d["role"]),
            datetime=_dt(d["at"]),
            text=str(d["text"]).strip(),
        )
        for d in data.get("documents", [])
    ]
    return ChartBundle(
        source=source,
        patient=Patient(
            name=str(p["name"]),
            mrn=str(p["mrn"]),
            birth_date=p.get("birth_date")
            if isinstance(p.get("birth_date"), date)
            else (date.fromisoformat(str(p["birth_date"])) if p.get("birth_date") else None),
            sex=p.get("sex"),
        ),
        encounter=Encounter(
            encounter_id=str(e.get("id", data.get("id", "enc"))),
            arrival=_dt(e["arrival"]),
            admit_order_time=_opt_dt(e.get("admit_order_time")),
            admit_status=e.get("admit_status"),
            discharge=_opt_dt(e.get("discharge")),
            service_department=e.get("service"),
        ),
        coverage=Coverage(
            payer_name=str(c.get("payer", "Unknown")),
            plan_name=c.get("plan"),
            secondary_payer=c.get("secondary"),
        ),
        documents=docs,
        med_admins=_mar(data.get("mar", [])),
        observations=_flowsheet(data.get("flowsheet", [])),
        nurse_message=str(data.get("nurse_message", "")).strip(),
        free_text=str(data.get("free_text", "")).strip(),
        as_of=_opt_dt(data.get("as_of")) or _opt_dt(e.get("discharge")),
    )


def load_case_file(path: Path) -> dict[str, Any]:
    return parse_yaml(path.read_text())


@lru_cache(maxsize=8)
def _list_testset(key: tuple[tuple[str, int, int], ...]) -> tuple[dict[str, Any], ...]:
    out = []
    for path, _, _ in key:
        d = load_case_file(Path(path))
        out.append({"id": d["id"], "title": d.get("title", d["id"]), "path": path})
    return tuple(out)


def list_testset(directory: Path | list[Path] | None = None) -> list[dict[str, Any]]:
    return [dict(c) for c in _list_testset(files_key(case_files(directory)))]


class TestsetGatherer:
    """Loads one synthetic case from testset/cases or testset/hard by id (patient_id = case id)."""

    name = "synthetic"

    def __init__(self, directory: Path | list[Path] | None = None):
        self.dirs = directory

    def gather(self, request: GatherRequest) -> ChartBundle:
        for p in case_files(self.dirs):
            d = load_case_file(p)
            if d["id"] == request.patient_id:
                b = bundle_from_case(d)
                if request.nurse_message:
                    b.nurse_message = request.nurse_message
                if request.free_text:
                    b.free_text = request.free_text
                return b
        raise KeyError(f"No synthetic case {request.patient_id}")


_HEADER = re.compile(r"^===\s*(.+?)\s*===\s*$", re.M)
ROLE_WORDS = {
    "np": ["np", "aprn", "arnp", "crnp", "fnp", "agacnp", "dnp", "nurse practitioner"],
    "pa": ["pa-c", "pa", "physician assistant"],
    "physician": ["md", "do", "mbbs", "physician", "hospitalist", "attending", "resident"],
    "nurse": ["rn", "nurse", "lpn"],
    "pt": ["pt", "dpt", "physical therapist"],
    "ot": ["ot", "otr", "occupational therapist"],
    "case_manager": ["case manager", "cm", "social work", "lcsw"],
}


def guess_role(author: str, doc_type: str) -> str:
    low = f" {author.lower()} "
    for role, words in ROLE_WORDS.items():
        if any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low) for w in words):
            return role
    dt = doc_type.lower()
    if "pt" in dt.split() or "physical therapy" in dt:
        return "pt"
    if "nurs" in dt:
        return "nurse"
    return "other"


def parse_pasted_notes(text: str) -> list[Document]:
    """Parse fake notes pasted as blocks:

        === Progress note | Ana Lee, MD | 2025-01-07 09:00 ===
        note text...

    An optional role may be given as a fourth field (physician / nurse / pt / ot / np / pa / case_manager).
    """
    docs = []
    heads = list(_HEADER.finditer(text))
    if not heads:
        raise ValueError("No note headers found. Use: === Note type | Author | YYYY-MM-DD HH:MM ===")
    for i, m in enumerate(heads):
        fields = [f.strip() for f in m.group(1).split("|")]
        if len(fields) < 3:
            raise ValueError(f"Header needs type | author | date time: {m.group(0)}")
        doc_type, author, when = fields[0], fields[1], fields[2]
        role = fields[3].lower() if len(fields) > 3 else guess_role(author, doc_type)
        body_end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        body = text[m.end() : body_end].strip()
        docs.append(
            Document(
                doc_id=f"p{i + 1}",
                doc_type=doc_type,
                author=author,
                author_role=role,
                datetime=_dt(when),
                text=body,
            )
        )
    return docs


class PasteGatherer:
    """Development only: fake notes pasted into a box, plus encounter fields typed by the developer."""

    name = "paste"

    def __init__(self, notes_text: str, patient: Patient, encounter: Encounter, coverage: Coverage):
        self.notes_text = notes_text
        self.patient = patient
        self.encounter = encounter
        self.coverage = coverage

    def gather(self, request: GatherRequest) -> ChartBundle:
        docs = parse_pasted_notes(self.notes_text)
        as_of = self.encounter.discharge or max((d.datetime for d in docs), default=self.encounter.arrival)
        return ChartBundle(
            source="paste",
            patient=self.patient,
            encounter=self.encounter,
            coverage=self.coverage,
            documents=docs,
            nurse_message=request.nurse_message,
            free_text=request.free_text,
            as_of=as_of,
        )
