from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, sync_playwright

from advisor_prep.config import Settings
from advisor_prep.storage import Store
from advisor_prep.web.app import create_app

SHOTS = Path(__file__).resolve().parents[2] / "test-results" / "screens"
USER, PASSWORD = "advisor", "e2e-password-123"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    settings = Settings(db_path=str(tmp_path / "e2e.sqlite3"), extractor="heuristic")
    store = Store(settings.resolved_db_path())
    store.create_user(USER, PASSWORD, "Dr. E2E")
    # The real background worker, as in production: the brief builds after the case is created.
    # The brief worker runs, as in production. The daily GitHub update check stays off
    # so browser tests do not call out to the network.
    app = create_app(settings, store, sync_build=False, start_background=True, check_updates=False)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        if time.monotonic() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=5)
    store.close()


@pytest.fixture
def page(browser: Browser, server: str, request: pytest.FixtureRequest) -> Iterator[Page]:
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    # The AI backup box returns 503 on purpose when no model is running; every other console error fails.
    expected = ["status of 503"]
    if request.node.get_closest_marker("breaks_network"):
        expected.append("Failed to load resource: net::ERR_")
    pg.on(
        "console",
        lambda m: errors.append(m.text) if m.type == "error" and not any(x in m.text for x in expected) else None,
    )
    pg.goto(f"{server}/#/login")
    pg.fill("#u", USER)
    pg.fill("#p", PASSWORD)
    pg.click("button[type=submit]")
    pg.wait_for_url("**/#/queue")
    yield pg
    ctx.close()
    assert errors == [], errors


def shot(page: Page, name: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)


def create_testset_case(page: Page, case_id: str) -> str:
    page.click("text=New case")
    page.select_option("#tid", case_id)
    page.click("text=Create case and build brief")
    page.wait_for_selector("[data-testid=day-grid]")
    return page.url.rsplit("/", 1)[-1]
