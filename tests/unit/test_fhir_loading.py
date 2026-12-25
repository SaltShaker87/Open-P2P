"""How the FHIR gatherer loads a chart: side by side, with retries, and never losing a note silently."""

from __future__ import annotations

import gzip
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from advisor_prep.config import Settings, load_settings
from advisor_prep.gather import fhir
from advisor_prep.gather.base import GatherRequest
from advisor_prep.gather.fhir import EpicFhirGatherer, FhirError
from advisor_prep.models import ChartBundle
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app

BASE = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
TOKEN = "https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token"
NOTES = 23
PAGE = 5  # the fake server's own limit, so every search has several pages

Fault = Callable[[str, int], httpx.Response | None]


@pytest.fixture(scope="module")
def key(tmp_path_factory: pytest.TempPathFactory) -> Path:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path_factory.mktemp("key") / "key.pem"
    path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return path


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fhir, "BACKOFF_BASE_S", 0.001)


def rows(kind: str) -> list[dict]:  # type: ignore[type-arg]
    when = [f"2025-01-06T{i % 24:02d}:00:00" for i in range(NOTES)]
    if kind == "DocumentReference":
        return [
            {
                "resourceType": kind,
                "id": f"doc{i}",
                "date": when[i],
                "author": [{"display": "Ana Lee, MD"}],
                "content": [{"attachment": {"url": f"Binary/b{i}", "contentType": "text/plain"}}],
            }
            for i in range(NOTES)
        ]
    if kind == "Observation":
        return [
            {
                "resourceType": kind,
                "id": f"o{i}",
                "effectiveDateTime": when[i],
                "code": {"coding": [{"code": "8867-4"}]},
                "valueQuantity": {"value": 60 + i},
            }
            for i in range(NOTES)
        ]
    return []


class Server:
    """A fake Epic that pages its searches, counts requests in flight and can misbehave on one path."""

    def __init__(self, fault: Fault | None = None, delay: float = 0.0):
        self.fault = fault
        self.delay = delay
        self.seen: Counter[str] = Counter()
        self.queries: list[dict[str, list[str]]] = []
        self.inflight = self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if str(req.url).startswith(TOKEN):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        path = req.url.path.split("/R4/", 1)[1]
        query = parse_qs(req.url.query.decode())
        with self.lock:
            self.seen[path] += 1
            attempt = self.seen[path]
            self.queries.append(query)
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
        try:
            # Later notes answer sooner, so bodies finish out of order.
            time.sleep(self.delay * (1 + (NOTES - int(path[8:])) % 3 if path.startswith("Binary/") else 1))
            if self.fault and (out := self.fault(path, attempt)) is not None:
                return out
            return self._answer(req, path, query)
        finally:
            with self.lock:
                self.inflight -= 1

    def _answer(self, req: httpx.Request, path: str, query: dict[str, list[str]]) -> httpx.Response:
        if path == "Patient/p1":
            return httpx.Response(200, json={"resourceType": "Patient", "id": "p1"})
        if path == "Encounter/e1":
            return httpx.Response(200, json={"id": "e1", "period": {"start": "2025-01-05T14:00:00"}})
        if path.startswith("Binary/"):
            return httpx.Response(200, text=f"Note body {path}")
        found = rows(path)
        start = int(query.get("offset", ["0"])[0])
        link = []
        if start + PAGE < len(found):
            link = [{"relation": "next", "url": f"{BASE}/{path}?offset={start + PAGE}"}]
        page = [{"resource": r} for r in found[start : start + PAGE]]
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": page, "link": link})


def gather(key: Path, server: Server, **settings: object) -> tuple[ChartBundle, EpicFhirGatherer]:
    s = Settings(fhir_base_url=BASE, fhir_token_url=TOKEN, fhir_client_id="client-123", fhir_private_key_path=str(key))
    for name, value in settings.items():
        setattr(s, name, value)
    g = EpicFhirGatherer(s, transport=httpx.MockTransport(server))
    return g.gather(GatherRequest(patient_id="p1", encounter_id="e1")), g


def test_same_bundle_at_any_concurrency(key: Path) -> None:
    one, _ = gather(key, Server(), fhir_concurrency=1)
    many, _ = gather(key, Server(delay=0.002), fhir_concurrency=8)
    assert [d.doc_id for d in one.documents] == [f"doc{i}" for i in range(NOTES)]
    assert [d.text for d in one.documents] == [f"Note body Binary/b{i}" for i in range(NOTES)]
    assert [o.value for o in one.observations] == [str(60 + i) for i in range(NOTES)] * 2  # two categories
    assert one.model_dump(exclude={"as_of"}) == many.model_dump(exclude={"as_of"})
    assert one.gather_warnings == []


@pytest.mark.parametrize("limit", [1, 4])
def test_concurrency_limit_is_respected(key: Path, limit: int) -> None:
    server = Server(delay=0.005)
    gather(key, server, fhir_concurrency=limit)
    assert server.peak == limit


@pytest.mark.parametrize("page_size", [100, 0])
def test_page_size_is_sent_as_count(key: Path, page_size: int) -> None:
    server = Server()
    gather(key, server, fhir_page_size=page_size)
    assert [q["_count"] for q in server.queries if "_count" in q] == ([["100"]] * 6 if page_size else [])


@pytest.mark.parametrize("failure", [503, 429, 502, 504, "drop", "timeout", "connect"])
def test_passing_failures_are_retried(key: Path, failure: int | str) -> None:
    errors = {"drop": httpx.RemoteProtocolError, "timeout": httpx.ReadTimeout, "connect": httpx.ConnectError}

    def fault(path: str, attempt: int) -> httpx.Response | None:
        if path not in ("Binary/b3", "Observation") or attempt != 1:
            return None
        if isinstance(failure, str):
            raise errors[failure](failure)
        return httpx.Response(failure, headers={"Retry-After": "0"})

    server = Server(fault)
    b, _ = gather(key, server)
    assert server.seen["Binary/b3"] == 2
    assert len(b.documents) == NOTES and len(b.observations) == 2 * NOTES
    assert b.gather_warnings == []


def test_retry_after_is_honoured_and_capped() -> None:
    assert fhir._retry_delay(1, "7") == 7.0
    assert fhir._retry_delay(1, "9999") == fhir.RETRY_AFTER_CAP_S
    assert fhir._retry_delay(1, "Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
    assert fhir._retry_delay(30, "nonsense") <= fhir.BACKOFF_CAP_S * 1.5


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_other_errors_are_not_retried(key: Path, status: int) -> None:
    server = Server(lambda path, _: httpx.Response(status) if path == "Binary/b3" else None)
    b, _ = gather(key, server)
    assert server.seen["Binary/b3"] == 1
    assert len(b.documents) == NOTES - 1 and len(b.gather_warnings) == 1


def test_note_that_stays_missing_reaches_the_brief(key: Path) -> None:
    server = Server(lambda path, _: httpx.Response(503) if path == "Binary/b3" else None)
    b, g = gather(key, server)
    assert server.seen["Binary/b3"] == fhir.MAX_ATTEMPTS
    assert "doc3" not in [d.doc_id for d in b.documents]
    warning = "Note, Ana Lee, MD, 2025-01-06 03:00 - Binary Binary/b3: GET Binary/b3 -> 503"
    assert b.gather_warnings == g.missing == [warning]


def test_case_opened_in_the_app_says_what_is_missing(key: Path, settings: Settings, store: Store) -> None:
    settings.fhir_client_id = "client-123"
    settings.fhir_private_key_path = str(key)
    server = Server(lambda path, _: httpx.Response(503) if path == "Binary/b3" else None)
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(
        settings, store, sync_build=True, start_background=False, fhir_transport=httpx.MockTransport(server)
    )
    with TestClient(app) as c:
        c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        made = c.post("/api/cases", json={"source": "fhir", "patient_id": "p1", "encounter_id": "e1"})
        case_url = f"/api/cases/{made.json()['id']}"
        assert "Binary/b3" in c.get(case_url).json()["brief"]["gather_warnings"][0]
        c.post(f"{case_url}/rebuild")  # rebuilding from the stored chart must not drop the warning
        assert "Binary/b3" in c.get(case_url).json()["brief"]["gather_warnings"][0]


def test_deadline_fails_the_gather_instead_of_returning_part_of_a_chart(key: Path) -> None:
    def hang(path: str, _: int) -> httpx.Response | None:
        if path.startswith("Binary/"):
            time.sleep(0.05)
            raise httpx.ReadTimeout("hang")
        return None

    server = Server(hang)
    t0 = time.monotonic()
    with pytest.raises(FhirError, match="took longer than"):
        gather(key, server, fhir_deadline_seconds=0.3)
    assert time.monotonic() - t0 < 2
    assert sum(n for p, n in server.seen.items() if p.startswith("Binary/")) < NOTES * fhir.MAX_ATTEMPTS


def test_deadline_stops_an_answer_that_trickles_in(key: Path) -> None:
    def trickle() -> Iterator[bytes]:
        for _ in range(200):
            time.sleep(0.02)
            yield b"x"

    server = Server(lambda path, _: httpx.Response(200, content=trickle()) if path == "Binary/b3" else None)
    t0 = time.monotonic()
    with pytest.raises(FhirError, match="took longer than"):
        gather(key, server, fhir_deadline_seconds=0.3)
    assert time.monotonic() - t0 < 2


def test_compressed_answers_are_read(key: Path) -> None:
    def zipped(path: str, _: int) -> httpx.Response | None:
        if path != "Binary/b3":
            return None
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(b"Zipped note"))

    b, _ = gather(key, Server(zipped))
    assert b.documents[3].text == "Zipped note"


def test_loading_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADVISOR_PREP_FHIR_CONCURRENCY", "8")
    monkeypatch.setenv("ADVISOR_PREP_FHIR_PAGE_SIZE", "500")
    s = load_settings(tmp_path / "none.toml")
    assert (s.fhir_concurrency, s.fhir_page_size, s.fhir_deadline_seconds) == (8, 500, 900.0)
