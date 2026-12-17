from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.gather.base import GatherRequest
from advisor_prep.gather.synthetic import TestsetGatherer
from advisor_prep.models import ChartBundle, RequestType
from advisor_prep.pipeline import Brief, build_brief
from advisor_prep.request_type import guess_request_type
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(db_path=str(tmp_path / "test.sqlite3"), extractor="heuristic", model_name="test-model")


def bundle_for(case_id: str) -> ChartBundle:
    return TestsetGatherer().gather(GatherRequest(patient_id=case_id))


def brief_for(case_id: str, settings: Settings | None = None, rtype: RequestType | None = None) -> Brief:
    b = bundle_for(case_id)
    return build_brief(b, HeuristicExtractor(), rtype or guess_request_type(b.nurse_message), settings or Settings())


@pytest.fixture(scope="session")
def c01() -> Brief:
    return brief_for("c01")


@pytest.fixture
def store(settings: Settings) -> Iterator[Store]:
    s = Store(settings.resolved_db_path())
    yield s
    s.close()


@pytest.fixture
def client(settings: Settings, store: Store) -> Iterator[TestClient]:
    store.create_user("advisor", "correct-horse-battery", "Test Advisor")
    app = create_app(settings, store, sync_build=True, start_background=False)
    with TestClient(app) as c:
        r = c.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        assert r.status_code == 200
        yield c
