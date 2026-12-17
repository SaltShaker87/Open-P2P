"""Update checks and the install/rollback path. Git, GitHub, and uv are faked."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from advisor_prep.config import Settings
from advisor_prep.storage import Store
from advisor_prep.updates import (
    CommandResult,
    GitHubLookup,
    UpdateCoordinator,
    UpdateError,
    UpdateRefused,
    UpdateService,
    availability,
    validate_repo,
    version_order,
)
from advisor_prep.web.app import create_app

OLD = "a" * 40
NEW = "b" * 40
MAIN = "c" * 40
TAG_SHA = "d" * 40
HDR = {"X-Open-P2P": "1"}


class ScriptedRunner:
    def __init__(
        self,
        head: str = OLD,
        dirty: str = "",
        work_tree: bool = True,
        fetch_sha: str = NEW,
        uv_code: int = 0,
    ) -> None:
        self.head = head
        self.dirty = dirty
        self.work_tree = work_tree
        self.fetch_sha = fetch_sha
        self.uv_code = uv_code
        self.uv_calls = 0
        self.calls: list[list[str]] = []
        self.checked_out: list[str] = []

    def run(self, args: list[str], cwd: Path) -> CommandResult:
        del cwd
        self.calls.append(list(args))
        if args[0] == "uv" or args[0].endswith("/uv"):
            self.uv_calls += 1
            if self.uv_code != 0 and self.uv_calls == 1:
                return CommandResult(self.uv_code, "", "frozen lock failed")
            return CommandResult(0, "", "")
        if "status" in args:
            return CommandResult(0, self.dirty, "")
        if "--is-inside-work-tree" in args:
            if not self.work_tree:
                return CommandResult(128, "", "not a git repository")
            return CommandResult(0, "true\n", "")
        if any(arg.startswith("FETCH_HEAD") for arg in args):
            return CommandResult(0, self.fetch_sha + "\n", "")
        if "rev-parse" in args and "HEAD" in args:
            return CommandResult(0, self.head + "\n", "")
        if "fetch" in args:
            return CommandResult(0, "", "")
        if "checkout" in args:
            self.checked_out.append(args[-1])
            self.head = args[-1]
            return CommandResult(0, "", "")
        return CommandResult(1, "", "unexpected command")


def _service(tmp_path: Path, runner: ScriptedRunner, handler, monkeypatch: pytest.MonkeyPatch) -> UpdateService:
    monkeypatch.setattr("advisor_prep.updates.package_version", lambda: "0.1.0")
    github = GitHubLookup(transport=httpx.MockTransport(handler))
    return UpdateService(tmp_path, runner=runner, github=github, uv_bin="uv")


def _release(tag: str, sha: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"tag_name": tag, "html_url": f"https://github.com/SaltShaker87/Open-P2P/releases/tag/{tag}"},
    )


def release_app(tag: str = "v0.2.0", sha: str = NEW):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/releases/latest"):
            return _release(tag, sha)
        if "/commits/" in path:
            return httpx.Response(
                200, json={"sha": sha, "html_url": f"https://github.com/SaltShaker87/Open-P2P/commit/{sha}"}
            )
        return httpx.Response(404, json={"message": "no"})

    return handler


def no_release_app(tags: list[dict[str, object]], commits: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/releases/latest"):
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/tags"):
            return httpx.Response(200, json=tags)
        if "/commits/" in path:
            ref = path.rsplit("/", 1)[-1]
            if ref not in commits:
                return httpx.Response(404, json={"message": "missing"})
            sha = commits[ref]
            return httpx.Response(200, json={"sha": sha, "html_url": f"https://example.invalid/{sha}"})
        return httpx.Response(404, json={"message": "no"})

    return handler


def _target(service: UpdateService, repo: str = "SaltShaker87/Open-P2P"):
    result = service.check(repo)
    assert result.target is not None
    return result.target


def test_version_order_compares_numbers_and_ignores_a_suffix() -> None:
    assert version_order("0.1.0", "v0.2.0") == 1
    assert version_order("0.2.0", "0.2.0") == 0
    assert version_order("v0.2.0", "0.2.0") == 0
    assert version_order("0.10.0", "v0.9.0") == -1
    assert version_order("1.2.3", "1.2.3-rc1") == 0
    assert version_order("1.2.3+build.7", "1.2.3") == 0
    assert version_order("0.1.0", "latest") is None
    assert version_order("nope", "1.0.0") is None


def test_repo_name_rejects_anything_that_is_not_owner_slash_name() -> None:
    assert validate_repo(" SaltShaker87/Open-P2P.git ") == "SaltShaker87/Open-P2P"
    for bad in ("SaltShaker87/Open-P2P;rm -rf /", "https://github.com/a/b", "../etc", "a/b c", "a", "-bad/name"):
        with pytest.raises(UpdateError):
            validate_repo(bad)


def test_no_releases_falls_through_to_a_newer_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = ScriptedRunner()
    handler = no_release_app(
        [
            {"name": "not-a-version", "commit": {"sha": "e" * 40}},
            {"name": "v0.0.9", "commit": {"sha": OLD}},
            {"name": "v0.9.0", "commit": {"sha": TAG_SHA}},
        ],
        {"v0.9.0": TAG_SHA, "v0.0.9": OLD, "not-a-version": "e" * 40},
    )
    result = _service(tmp_path, runner, handler, monkeypatch).check("SaltShaker87/Open-P2P")
    assert result.error is None
    assert result.update_available is True
    assert result.target is not None and result.target.source == "tag" and result.target.tag == "v0.9.0"
    assert "No releases published yet" in result.message
    assert "v0.9.0 is newer" in result.message


def test_no_releases_and_no_tags_compares_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    same = _service(tmp_path, ScriptedRunner(head=MAIN), no_release_app([], {"main": MAIN}), monkeypatch)
    same_result = same.check("SaltShaker87/Open-P2P")
    assert same_result.update_available is False
    assert same_result.message == "No releases published yet. This copy matches the latest commit on main."

    newer = _service(tmp_path, ScriptedRunner(head=OLD), no_release_app([], {"main": MAIN}), monkeypatch)
    newer_result = newer.check("SaltShaker87/Open-P2P")
    assert newer_result.update_available is True
    assert newer_result.target is not None and newer_result.target.sha == MAIN
    assert "No releases published yet" in newer_result.message
    assert "different from this copy" in newer_result.message


def test_same_version_different_commit_is_an_update() -> None:
    from advisor_prep.updates import Target

    same = Target("release", "v0.1.0", NEW, None)
    available, message = availability("0.1.0", OLD, same)
    assert available is True
    assert "same version number" in message
    available, message = availability("0.1.0", NEW, same)
    assert available is False
    assert "already matches" in message


def test_dirty_tree_refuses_before_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = ScriptedRunner(dirty=" M advisor_prep/cli.py\n")
    service = _service(tmp_path, runner, release_app(), monkeypatch)
    target = _target(service)
    with pytest.raises(UpdateRefused, match="local changes"):
        service.install(target, "SaltShaker87/Open-P2P", lambda _msg: None)
    assert runner.checked_out == []
    assert runner.uv_calls == 0
    assert not any("fetch" in call for call in runner.calls)


def test_not_a_git_checkout_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = ScriptedRunner(work_tree=False)
    service = _service(tmp_path, runner, release_app(), monkeypatch)
    target = _target(service)
    with pytest.raises(UpdateRefused, match="not a git checkout"):
        service.install(target, "SaltShaker87/Open-P2P", lambda _msg: None)
    assert not any("fetch" in call or "checkout" in call for call in runner.calls)


def test_failed_uv_sync_rolls_back_and_does_not_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = ScriptedRunner(uv_code=1)
    service = _service(tmp_path, runner, release_app(), monkeypatch)
    target = _target(service)
    with pytest.raises(UpdateError, match="not restarted") as caught:
        service.install(target, "SaltShaker87/Open-P2P", lambda _msg: None)
    assert "previous version was restored" in str(caught.value)
    assert runner.checked_out == [NEW, OLD]
    assert runner.head == OLD
    assert runner.uv_calls == 2
    force = [call for call in runner.calls if "checkout" in call and "--force" in call]
    plain = [call for call in runner.calls if "checkout" in call and "--force" not in call]
    assert plain and plain[0][-1] == NEW
    assert force and force[0][-1] == OLD
    fetch = next(call for call in runner.calls if "fetch" in call)
    assert fetch[0] == "git"
    assert "https://github.com/SaltShaker87/Open-P2P.git" in fetch
    assert "refs/tags/v0.2.0" in fetch
    assert all(";" not in arg and "evil" not in arg for call in runner.calls for arg in call)


def test_coordinator_restarts_only_after_a_clean_install(
    tmp_path: Path, settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = ScriptedRunner()
    service = _service(tmp_path, runner, release_app(), monkeypatch)
    restarted: list[bool] = []
    coord = UpdateCoordinator(
        store, settings, service, restart=lambda: restarted.append(True), before_restart=lambda: None
    )
    assert coord.start_apply("boss")
    assert coord.worker is not None
    coord.worker.join(5)
    assert restarted == [True]
    assert coord.state == "restarting"
    assert runner.checked_out == [NEW]
    assert any(line["message"].startswith("Update installed") for line in coord.view()["log"])
    uv = [call for call in runner.calls if call[0] == "uv"]
    assert uv == [["uv", "sync", "--frozen"]]


def test_pages_say_open_p2p(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert "<title>Open P2P</title>" in page.text
    assert "Advisor Prep" not in page.text
    script = client.get("/static/app.js").text
    assert "Open P2P" in script
    assert "Advisor Prep" not in script
    assert client.get("/api/config").json()["update_available"] is False


def test_update_is_admin_only_and_ignores_a_posted_ref(
    tmp_path: Path, settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = ScriptedRunner(dirty=" M notes.txt\n")
    service = _service(tmp_path, runner, release_app(), monkeypatch)
    store.create_user("advisor", "correct-horse-battery", "Advisor")
    store.create_user("boss", "correct-horse-battery", "Boss", admin=True)
    app = create_app(
        settings, store, sync_build=True, start_background=False, update_service=service, check_updates=False
    )
    with TestClient(app) as client:
        client.post("/api/login", json={"username": "advisor", "password": "correct-horse-battery"})
        denied = client.post("/api/settings/updates/apply", headers=HDR, json={"ref": "evil;rm -rf /"})
        assert denied.status_code == 403
        assert (
            client.put(
                "/api/settings/updates", headers=HDR, json={"auto_check": False, "repo": "SaltShaker87/Open-P2P"}
            ).status_code
            == 403
        )

        client.post("/api/login", json={"username": "boss", "password": "correct-horse-battery"})
        missing = client.post("/api/settings/updates/apply", json={"ref": "evil;rm -rf /"})
        assert missing.status_code == 403
        evil_origin = client.post(
            "/api/settings/updates/apply",
            headers={**HDR, "Origin": "http://evil.example"},
            json={"ref": "evil;rm -rf /"},
        )
        assert evil_origin.status_code == 403
        bad_repo = client.put(
            "/api/settings/updates",
            headers=HDR,
            json={"auto_check": True, "repo": "SaltShaker87/Open-P2P;rm -rf /"},
        )
        assert bad_repo.status_code == 422
        assert not any("fetch" in call for call in runner.calls)

        started = client.post("/api/settings/updates/apply", headers=HDR, json={"ref": "evil;rm -rf /"})
        assert started.status_code == 200
        assert app.state.updates.worker is not None
        app.state.updates.worker.join(5)
        body = client.get("/api/settings/updates").json()
        assert body["admin"] is True
        assert body["state"] == "refused"
        assert "local changes" in body["message"] or any("local changes" in line["message"] for line in body["log"])
        assert not any("fetch" in call or "checkout" in call for call in runner.calls)
        assert all("evil" not in arg and ";" not in arg for call in runner.calls for arg in call)


def test_dev_user_from_dev_flag_is_an_admin(store: Store) -> None:
    assert store.ensure_dev_user() == "created"
    token = store.login("dev", "dev")
    assert token is not None
    assert store.session_user(token)["admin"] is True
    assert store.ensure_dev_user() == "marked"


def test_existing_database_gains_an_admin_column(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
        "display_name TEXT NOT NULL, pw_hash TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    db.commit()
    db.close()
    store = Store(path)
    try:
        store.create_user("u", "pw-pw-pw-pw", "U", admin=True)
        token = store.login("u", "pw-pw-pw-pw")
        assert token is not None
        assert store.session_user(token) == {"username": "u", "display_name": "U", "admin": True}
    finally:
        store.close()
