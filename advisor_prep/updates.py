"""Look up a newer published copy of this app, and install it when an admin asks.

The pages call this app Open P2P. The Python package and the ``advisor-prep``
command stay as they are. This module only changes the git checkout it is
given, and only after an admin presses Update now.

What "newer" means
------------------
The daily check (on by default) never installs anything. It asks GitHub, with
no token:

1. The latest Release on the configured repository (default
   ``SaltShaker87/Open-P2P``).
2. If that repository has no releases, the highest version tag (``v1.2.3``
   or ``1.2.3``).
3. If it has no version tag either, the latest commit on the branch ``main``.

A release or a tag is newer when its version number is higher than the
installed package version. The same version number still counts as newer when
the published commit is a different one. The ``main`` fallback counts as newer
only when that commit is different from the one running now.

Installing
----------
Update now refuses, and does not change the checkout, when the folder is not a
git checkout or when ``git status`` shows uncommitted changes. Otherwise it
downloads the published commit, checks it out, and runs ``uv sync --frozen``
so the libraries match the lockfile. If that install fails, it checks the
previous commit back out, runs ``uv sync --frozen`` again, and does not
restart.

After a successful install the server replaces itself with the same command
that started it (``os.execv`` of the current argv). Inside tmux that keeps the
same window and serves the new code.

No user-supplied text is placed in a command. The repository, tag, and commit
id are checked against a strict pattern, and commands are argument lists, never
a shell.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

DEFAULT_REPO = "SaltShaker87/Open-P2P"
GITHUB_API = "https://api.github.com"

# GitHub owner: 1–39 letters, digits, or hyphens, not starting or ending with a hyphen.
# Repository: 1–100 letters, digits, dots, underscores, or hyphens.
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SEMVER_RE = re.compile(r"^v?(?P<maj>\d+)\.(?P<min>\d+)\.(?P<pat>\d+)(?:[-+][A-Za-z0-9.]+)?$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UNSAFE_ARG_RE = re.compile(r"[\x00-\x1f]")

Log = Callable[[str], None]


class UpdateError(Exception):
    """The check or the install could not finish. The message is safe to show."""


class UpdateRefused(UpdateError):
    """Nothing was changed. The running version is the one still on disk."""


@dataclass(frozen=True)
class CommandResult:
    code: int
    out: str
    err: str


class CommandRunner(Protocol):
    def run(self, args: list[str], cwd: Path) -> CommandResult: ...


class SubprocessRunner:
    """Run a fixed argument list. Never uses a shell."""

    def __init__(self, timeout: float = 300.0) -> None:
        self.timeout = timeout

    def run(self, args: list[str], cwd: Path) -> CommandResult:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                shell=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(124, "", "The command took too long and was stopped.")
        except OSError as exc:
            return CommandResult(127, "", exc.strerror or "Could not start the command.")
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)


@dataclass(frozen=True)
class Target:
    """A commit GitHub said we could install. Built only from API data we checked."""

    source: str  # "release", "tag", or "main"
    tag: str | None
    sha: str
    html_url: str | None

    def fetch_ref(self) -> str:
        if self.source == "main":
            return "refs/heads/main"
        if self.tag and _SAFE_REF_RE.fullmatch(self.tag):
            return f"refs/tags/{self.tag}"
        if _SHA_RE.fullmatch(self.sha):
            return self.sha
        raise UpdateError("The published update is not a safe tag or commit. Nothing was changed.")

    def summary(self) -> str:
        short = self.sha[:7]
        if self.source == "main":
            return f"latest commit on main · {short}"
        if self.source == "tag":
            return f"tag {self.tag} · {short}"
        return f"{self.tag} · {short}"

    def as_dict(self) -> dict[str, str | None]:
        return {
            "source": self.source,
            "label": self.tag or self.sha[:7],
            "summary": self.summary(),
            "sha": self.sha,
            "sha_short": self.sha[:7],
            "html_url": self.html_url,
        }


@dataclass(frozen=True)
class CheckResult:
    current_version: str
    current_sha: str | None
    target: Target | None
    update_available: bool
    message: str
    checked_at: str
    error: str | None = None

    def current_dict(self) -> dict[str, Any]:
        short = self.current_sha[:7] if self.current_sha else None
        summary = f"{self.current_version} · {short}" if short else f"{self.current_version} · not a git checkout"
        return {
            "version": self.current_version,
            "sha": self.current_sha,
            "sha_short": short,
            "git": self.current_sha is not None,
            "summary": summary,
        }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def validate_repo(repo: str) -> str:
    """Return owner/name, or raise if it is not a plain GitHub repository name."""
    text = repo.strip()
    if text.endswith(".git"):
        text = text[: -len(".git")]
    if not _REPO_RE.fullmatch(text):
        raise UpdateError(
            "The GitHub repository must look like owner/name "
            "(letters, numbers, and simple punctuation). Nothing was checked."
        )
    return text


def github_git_url(repo: str) -> str:
    owner, name = validate_repo(repo).split("/", 1)
    return f"https://github.com/{owner}/{name}.git"


def parse_semver(value: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.fullmatch(value.strip())
    if not match:
        return None
    return int(match.group("maj")), int(match.group("min")), int(match.group("pat"))


def version_order(current: str, candidate: str) -> int | None:
    """1 if candidate is newer, 0 if the numbers match, -1 if candidate is older.

    A suffix such as ``-rc1`` is ignored, so ``1.2.3-rc1`` compares as ``1.2.3``.
    Returns None when either side is not a version number.
    """
    left, right = parse_semver(current), parse_semver(candidate)
    if left is None or right is None:
        return None
    if right > left:
        return 1
    if right < left:
        return -1
    return 0


def availability(current_version: str, current_sha: str | None, target: Target) -> tuple[bool, str]:
    """Decide whether ``target`` is newer than this copy, and a sentence explaining it."""
    if target.source == "main":
        if current_sha is None:
            return (
                False,
                "No releases published yet. This folder is not a git checkout, so it was not compared with main.",
            )
        if current_sha == target.sha:
            return False, "No releases published yet. This copy matches the latest commit on main."
        return True, "No releases published yet. The latest commit on main is different from this copy."

    version_text = target.tag or target.sha[:7]
    prefix = "No releases published yet. " if target.source == "tag" else ""
    order = version_order(current_version, version_text)
    same_commit = bool(current_sha and current_sha == target.sha)
    if order == 1:
        return True, f"{prefix}{version_text} is newer than this copy ({current_version})."
    if order == 0 and same_commit:
        return False, f"{prefix}This copy already matches {version_text}."
    if order == 0 and current_sha:
        return True, f"{prefix}{version_text} is the same version number but a different commit from this copy."
    if order == -1:
        return False, f"{prefix}This copy ({current_version}) is newer than {version_text}."
    if order is None and same_commit:
        return False, f"{prefix}This copy already matches {version_text}."
    if order is None and current_sha:
        return True, f"{prefix}{version_text} is not a version number. It points at a different commit from this copy."
    return False, (
        f"{prefix}Found {version_text}, but this folder is not a git checkout, so the commit was not compared."
    )


def package_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as dist_version
    except ImportError:  # pragma: no cover - Python 3.12 always has this
        return "0.1.0"
    try:
        return dist_version("advisor-prep")
    except PackageNotFoundError:
        return "0.1.0"


def _assert_argv(args: list[str]) -> None:
    if not args:
        raise UpdateError("Refused to run an empty command.")
    for arg in args:
        if not isinstance(arg, str) or _UNSAFE_ARG_RE.search(arg):
            raise UpdateError("Refused to run a command with an unsafe argument.")


def _tail(result: CommandResult) -> str:
    lines = (result.err or result.out).strip().splitlines()
    if not lines:
        return ""
    line = "".join(ch for ch in lines[-1] if ch.isprintable()).strip()
    return line[:180]


class GitHubLookup:
    """Read the public GitHub API. The host is always api.github.com."""

    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def lookup(self, repo: str) -> Target:
        repo = validate_repo(repo)
        owner, name = repo.split("/", 1)
        try:
            with httpx.Client(
                base_url=GITHUB_API,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "open-p2p",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=httpx.Timeout(10.0, connect=5.0),
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                return self._lookup(client, owner, name)
        except httpx.HTTPError as exc:
            raise UpdateError("Could not reach GitHub to look for an update. Nothing was installed.") from exc

    def _lookup(self, client: httpx.Client, owner: str, name: str) -> Target:
        release = self._get(client, f"/repos/{owner}/{name}/releases/latest")
        if release.status_code == 200:
            body = self._json_object(release)
            tag = body.get("tag_name")
            if isinstance(tag, str) and _SAFE_REF_RE.fullmatch(tag):
                sha, html = self._commit(client, owner, name, tag)
                page = body.get("html_url")
                return Target("release", tag, sha, page if isinstance(page, str) else html)
        elif release.status_code != 404:
            raise UpdateError(self._http_message(release))

        tags = self._get(client, f"/repos/{owner}/{name}/tags", params={"per_page": "100"})
        if tags.status_code == 200:
            chosen = pick_tag(self._json_list(tags))
            if chosen:
                sha, html = self._commit(client, owner, name, chosen)
                return Target("tag", chosen, sha, html)
        elif tags.status_code != 404:
            raise UpdateError(self._http_message(tags))

        main = self._get(client, f"/repos/{owner}/{name}/commits/main")
        if main.status_code == 200:
            body = self._json_object(main)
            sha = body.get("sha")
            if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
                raise UpdateError("GitHub did not return a commit id for main. Nothing was installed.")
            page = body.get("html_url")
            return Target("main", None, sha, page if isinstance(page, str) else None)
        if main.status_code == 404:
            raise UpdateError(
                "No releases published yet, and GitHub has no tags or main branch for that repository. "
                "Nothing was installed."
            )
        raise UpdateError(self._http_message(main))

    def _commit(self, client: httpx.Client, owner: str, name: str, ref: str) -> tuple[str, str | None]:
        if not _SAFE_REF_RE.fullmatch(ref):
            raise UpdateError("GitHub returned a tag name this app will not use. Nothing was installed.")
        res = self._get(client, f"/repos/{owner}/{name}/commits/{quote(ref, safe='')}")
        if res.status_code != 200:
            raise UpdateError(self._http_message(res))
        body = self._json_object(res)
        sha = body.get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise UpdateError("GitHub did not return a commit id. Nothing was installed.")
        page = body.get("html_url")
        return sha, page if isinstance(page, str) else None

    def _get(self, client: httpx.Client, path: str, params: dict[str, str] | None = None) -> httpx.Response:
        res = client.get(path, params=params)
        if res.status_code in {301, 302, 303, 307, 308}:
            raise UpdateError("GitHub sent a redirect. Nothing was installed.")
        return res

    @staticmethod
    def _json_object(res: httpx.Response) -> dict[str, Any]:
        try:
            data = res.json()
        except ValueError as exc:
            raise UpdateError("GitHub returned something that was not JSON. Nothing was installed.") from exc
        if not isinstance(data, dict):
            raise UpdateError("GitHub returned an unexpected response. Nothing was installed.")
        return data

    @staticmethod
    def _json_list(res: httpx.Response) -> list[Any]:
        try:
            data = res.json()
        except ValueError as exc:
            raise UpdateError("GitHub returned something that was not JSON. Nothing was installed.") from exc
        if not isinstance(data, list):
            raise UpdateError("GitHub returned an unexpected list of tags. Nothing was installed.")
        return data

    @staticmethod
    def _http_message(res: httpx.Response) -> str:
        if res.status_code in {403, 429}:
            return "GitHub refused the update check (too many requests, or access was denied). Nothing was installed."
        return f"Could not check GitHub (HTTP {res.status_code}). Nothing was installed."


def pick_tag(tags: list[Any]) -> str | None:
    """Highest version tag, or the first safe tag name if none of them are versions."""
    versions: list[tuple[tuple[int, int, int], str]] = []
    fallback: str | None = None
    for item in tags:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not _SAFE_REF_RE.fullmatch(name):
            continue
        if fallback is None:
            fallback = name
        parsed = parse_semver(name)
        if parsed is not None:
            versions.append((parsed, name))
    if versions:
        versions.sort(key=lambda row: row[0])
        return versions[-1][1]
    return fallback


def _head_state(root: Path) -> tuple[object, ...] | None:
    """What decides ``git rev-parse HEAD`` for ``root``, read from the git files without running git.

    Returns None for any layout this does not understand, so the caller asks git instead.
    """
    if "GIT_DIR" in os.environ or "GIT_COMMON_DIR" in os.environ:
        return None
    try:
        git_dir = root / ".git"
        if git_dir.is_file():  # a linked worktree or submodule: "gitdir: <path>"
            git_dir = root / git_dir.read_text().strip().removeprefix("gitdir: ")
        common = git_dir
        if (git_dir / "commondir").is_file():
            common = git_dir / (git_dir / "commondir").read_text().strip()
        if (common / "reftable").exists():
            return None
        head = (git_dir / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return (head,)  # detached, as after Update now
        try:
            ref = (common / head.removeprefix("ref: ")).read_text().strip()
        except FileNotFoundError:
            ref = None  # the branch is only in packed-refs
        if ref and ref.startswith("ref:"):
            return None
        packed = None
        if ref is None:
            st = (common / "packed-refs").stat()
            packed = (st.st_ino, st.st_mtime_ns, st.st_size)
        return (head, ref, packed)
    except (OSError, UnicodeError):
        return None


class UpdateService:
    """Read this checkout and, when asked, replace it with a published commit."""

    def __init__(
        self,
        root: Path,
        runner: CommandRunner | None = None,
        github: GitHubLookup | None = None,
        uv_bin: str | None = None,
    ) -> None:
        self.root = root
        self.runner = runner or SubprocessRunner()
        self.github = github or GitHubLookup()
        self.uv_bin = uv_bin if uv_bin is not None else (shutil.which("uv") or "uv")
        self._sha_seen: tuple[tuple[object, ...], str] | None = None

    def _run(self, args: list[str]) -> CommandResult:
        _assert_argv(args)
        return self.runner.run(args, self.root)

    def _git(self, *args: str) -> CommandResult:
        return self._run(["git", "-C", str(self.root), *args])

    def read_sha(self) -> str | None:
        probe = self._git("rev-parse", "--is-inside-work-tree")
        if probe.code != 0 or probe.out.strip() != "true":
            return None
        head = self._git("rev-parse", "HEAD")
        sha = head.out.strip()
        if head.code != 0 or not _SHA_RE.fullmatch(sha):
            return None
        return sha

    def _shown_sha(self) -> str | None:
        """``read_sha`` for the pages, which poll: run git again only after HEAD has moved.

        ``check`` and ``install`` always ask git.
        """
        state = _head_state(self.root)
        if state is not None and self._sha_seen is not None and self._sha_seen[0] == state:
            return self._sha_seen[1]
        sha = self.read_sha()
        # Remember it only if HEAD did not move while git was running.
        if state is not None and sha is not None and _head_state(self.root) == state:
            self._sha_seen = (state, sha)
        return sha

    def local_summary(self) -> dict[str, Any]:
        version = package_version()
        sha = self._shown_sha()
        short = sha[:7] if sha else None
        summary = f"{version} · {short}" if short else f"{version} · not a git checkout"
        return {"version": version, "sha": sha, "sha_short": short, "git": sha is not None, "summary": summary}

    def check(self, repo: str) -> CheckResult:
        version = package_version()
        sha = self.read_sha()
        try:
            target = self.github.lookup(repo)
        except UpdateError as exc:
            return CheckResult(version, sha, None, False, str(exc), _now(), error=str(exc))
        available, message = availability(version, sha, target)
        return CheckResult(version, sha, target, available, message, _now())

    def install(self, target: Target, repo: str, log: Log) -> None:
        """Check out ``target`` and install its lockfile. Roll back if that fails.

        Raises UpdateRefused when the checkout was not touched, or UpdateError
        when a failed install was rolled back (or the rollback itself failed).
        """
        log("Checking that this folder is a git checkout with no uncommitted changes…")
        previous = self._require_clean()
        ref = target.fetch_ref()
        url = github_git_url(repo)
        log(f"Downloading {target.summary()}…")
        fetched = self._fetch(url, ref)
        if target.sha != fetched:
            raise UpdateError("The download does not match the commit GitHub announced. This copy was not changed.")
        log("Switching this copy to the downloaded version…")
        if not self._checkout(fetched, force=False):
            raise UpdateError("Could not switch to the new version. This copy was not changed.")
        log("Installing the libraries this version was tested with…")
        try:
            self._uv_sync()
        except UpdateError as exc:
            self._roll_back(previous, exc, log)

    def _require_clean(self) -> str:
        probe = self._git("rev-parse", "--is-inside-work-tree")
        if probe.code != 0 or probe.out.strip() != "true":
            raise UpdateRefused("This folder is not a git checkout, so it cannot update itself. Nothing was changed.")
        status = self._git("status", "--porcelain")
        if status.code != 0:
            raise UpdateRefused("Could not check for local changes. Nothing was changed.")
        if status.out.strip():
            raise UpdateRefused(
                "This copy has local changes that are not committed. "
                "The update was not started, and nothing was changed."
            )
        head = self._git("rev-parse", "HEAD")
        sha = head.out.strip()
        if head.code != 0 or not _SHA_RE.fullmatch(sha):
            raise UpdateRefused("Could not read the current commit. Nothing was changed.")
        return sha

    def _fetch(self, url: str, ref: str) -> str:
        result = self._git("fetch", "--quiet", url, ref)
        if result.code != 0:
            detail = _tail(result)
            extra = f" {detail}" if detail else ""
            raise UpdateError(f"Could not download the update. Nothing was changed.{extra}")
        peeled = self._git("rev-parse", "--verify", "FETCH_HEAD^{commit}")
        sha = peeled.out.strip()
        if peeled.code != 0 or not _SHA_RE.fullmatch(sha):
            raise UpdateError("The download did not produce a commit id. This copy was not changed.")
        return sha

    def _checkout(self, sha: str, *, force: bool) -> bool:
        if not _SHA_RE.fullmatch(sha):
            return False
        args = ["checkout", "--detach"]
        if force:
            args.append("--force")
        args.extend(["--quiet", sha])
        return self._git(*args).code == 0

    def _uv_sync(self) -> None:
        result = self._run([self.uv_bin, "sync", "--frozen"])
        if result.code != 0:
            detail = _tail(result)
            extra = f" {detail}" if detail else ""
            raise UpdateError(f"Installing dependencies failed.{extra}")

    def _roll_back(self, previous: str, cause: UpdateError, log: Log) -> None:
        log("Install failed. Switching back to the previous version…")
        if not self._checkout(previous, force=True):
            raise UpdateError(
                "Install failed, and switching back to the previous version also failed. "
                f"The previous commit was {previous}. The server was not restarted. {cause}"
            ) from cause
        log("Reinstalling the previous version's libraries…")
        try:
            self._uv_sync()
        except UpdateError as restore_exc:
            raise UpdateError(
                "The new version failed to install. The code was switched back to the previous version, "
                "but reinstalling its libraries failed. From the app folder run: uv sync --frozen. "
                "The server was not restarted."
            ) from restore_exc
        raise UpdateError(
            "The new version failed to install. The previous version was restored and the server was not restarted. "
            f"{cause}"
        ) from cause


def reexec_current_process() -> None:
    """Replace this process with the same command that started it.

    When the app was started in tmux as ``uv run advisor-prep serve ...``,
    this keeps that tmux window and the new process is that same command.
    """
    argv = [os.fsdecode(arg) if isinstance(arg, bytes) else str(arg) for arg in sys_argv()]
    if not argv or not argv[0]:
        raise UpdateError(
            "The new version is installed, but this server was started without a command to restart. "
            "Stop it and run the same serve command again."
        )
    program = argv[0]
    if not os.path.isabs(program):
        found = shutil.which(program)
        if not found:
            raise UpdateError(
                "The new version is installed, but the server could not restart itself. "
                "Stop it and run the same serve command again."
            )
        program = found
        argv[0] = program
    _assert_argv(argv)
    try:
        os.execv(program, argv)
    except OSError as exc:
        raise UpdateError(
            "The new version is installed, but the server could not restart itself. "
            "Stop it and run the same serve command again. "
            f"({exc.strerror or exc})"
        ) from exc


def sys_argv() -> list[str]:
    import sys

    return list(sys.argv)


class UpdateCoordinator:
    """Settings-page state: preferences, the last check, the log, and one install at a time."""

    def __init__(
        self,
        store: Any,
        settings: Any,
        service: UpdateService,
        restart: Callable[[], None] | None = None,
        before_restart: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.service = service
        self.restart = restart or reexec_current_process
        self.before_restart = before_restart or _pause_for_the_page
        self._lock = threading.Lock()
        self._busy = False
        self.state = "idle"
        self.worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._daily: threading.Thread | None = None
        saved = store.get_setting("updates_status") or {}
        self.checked_at = saved.get("checked_at") if isinstance(saved.get("checked_at"), str) else None
        self.update_available = bool(saved.get("update_available"))
        message = saved.get("message")
        self.message = message if isinstance(message, str) and message else "Not checked yet."
        latest = saved.get("latest")
        self.latest = latest if isinstance(latest, dict) else None
        error = saved.get("error")
        self.error = error if isinstance(error, str) else None
        raw_log = saved.get("log")
        self.log: list[dict[str, str]] = []
        if isinstance(raw_log, list):
            for item in raw_log:
                if isinstance(item, dict) and isinstance(item.get("message"), str):
                    ts = item.get("ts") if isinstance(item.get("ts"), str) else ""
                    self.log.append({"ts": ts, "message": item["message"]})

    def start_daily(self) -> None:
        if self._daily and self._daily.is_alive():
            return
        self._stop.clear()
        self._daily = threading.Thread(target=self._loop, name="update-check", daemon=True)
        self._daily.start()

    def stop_daily(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        if self._stop.wait(3):
            return
        while not self._stop.is_set():
            try:
                if self.auto_check_enabled() and not self._busy and self.state not in {"updating", "restarting"}:
                    self.check(None)
            except Exception:
                self._log("The daily update check failed. Nothing was installed.")
            if self._stop.wait(24 * 60 * 60):
                return

    def auto_check_enabled(self) -> bool:
        saved = self.store.get_setting("updates") or {}
        flag = saved.get("auto_check")
        if isinstance(flag, bool):
            return flag
        return bool(getattr(self.settings, "updates_auto_check", True))

    def configured_repo(self) -> str:
        saved = self.store.get_setting("updates") or {}
        raw = saved.get("repo")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        fallback = getattr(self.settings, "updates_repo", "") or DEFAULT_REPO
        return str(fallback).strip()

    def resolved_repo(self) -> str:
        return validate_repo(self.configured_repo())

    def save_prefs(self, auto_check: bool, repo: str, username: str) -> dict[str, Any]:
        clean = validate_repo(repo)
        self.store.set_setting("updates", {"auto_check": bool(auto_check), "repo": clean}, username)
        self.store.log_access(username, None, "update settings")
        return self.view()

    def check(self, username: str | None) -> dict[str, Any]:
        with self._lock:
            if self._busy or self.state in {"updating", "restarting"}:
                raise UpdateRefused("An update is already running. Nothing else was started.")
            self._busy = True
            self.state = "checking"
        try:
            try:
                result = self.service.check(self.resolved_repo())
            except UpdateError as exc:
                result = CheckResult(package_version(), None, None, False, str(exc), _now(), error=str(exc))
            self._remember(result)
            if username:
                self.store.log_access(username, None, "update check")
        finally:
            with self._lock:
                self._busy = False
                if self.state == "checking":
                    self.state = "idle"
        return self.view()

    def start_apply(self, username: str) -> bool:
        with self._lock:
            if self._busy or self.state in {"updating", "restarting", "checking"}:
                return False
            self._busy = True
            self.state = "updating"
            self.log = []
        self._log(f"Update requested by {username}.")
        self.worker = threading.Thread(target=self._apply, args=(username,), name="update-apply", daemon=True)
        self.worker.start()
        return True

    def _apply(self, username: str) -> None:
        del username
        try:
            self._log("Looking up the latest published version…")
            try:
                repo = self.resolved_repo()
                result = self.service.check(repo)
            except UpdateError as exc:
                result = CheckResult(package_version(), None, None, False, str(exc), _now(), error=str(exc))
                repo = ""
            self._remember(result)
            if result.error or not result.update_available or result.target is None or not repo:
                self._log(result.message)
                self._finish("refused")
                return
            self.service.install(result.target, repo, self._log)
            self._log("Update installed. Restarting the server with the same command…")
            with self._lock:
                self.state = "restarting"
                self.update_available = False
                self.message = "This copy was updated and is restarting."
                self.error = None
            self._persist()
            self.before_restart()
            self.restart()
        except UpdateRefused as exc:
            self._log(str(exc))
            self._finish("refused")
        except UpdateError as exc:
            self._log(str(exc))
            self._finish("failed")
        except Exception as exc:
            self._log(f"The update failed. Nothing further was changed. {exc}")
            self._finish("failed")
        finally:
            with self._lock:
                self._busy = False
                if self.state == "updating":
                    self.state = "failed"

    def view(self) -> dict[str, Any]:
        current = self.service.local_summary()
        with self._lock:
            repo_text = self.configured_repo()
            repo_error = None
            try:
                validate_repo(repo_text)
            except UpdateError as exc:
                repo_error = str(exc)
            return {
                "auto_check": self.auto_check_enabled(),
                "repo": repo_text,
                "default_repo": DEFAULT_REPO,
                "repo_error": repo_error,
                "state": self.state,
                "current": current,
                "latest": self.latest,
                "update_available": self.update_available,
                "message": self.message,
                "checked_at": self.checked_at,
                "error": self.error,
                "log": list(self.log),
            }

    def _remember(self, result: CheckResult) -> None:
        with self._lock:
            self.checked_at = result.checked_at
            self.update_available = result.update_available and not result.error
            self.message = result.message
            self.latest = result.target.as_dict() if result.target else None
            self.error = result.error
        self._persist()

    def _finish(self, state: str) -> None:
        with self._lock:
            self.state = state
        self._persist()

    def _log(self, message: str) -> None:
        entry = {"ts": _now(), "message": message}
        with self._lock:
            self.log.append(entry)
            if len(self.log) > 200:
                self.log = self.log[-200:]
        self._persist()
        self._append_file(entry)

    def _persist(self) -> None:
        with self._lock:
            payload = {
                "checked_at": self.checked_at,
                "update_available": self.update_available,
                "message": self.message,
                "latest": self.latest,
                "error": self.error,
                "log": list(self.log[-50:]),
            }
        self.store.set_setting("updates_status", payload, None)

    def _append_file(self, entry: dict[str, str]) -> None:
        try:
            path = self.service.root / "data" / "update.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{entry['ts']} {entry['message']}\n")
        except OSError:
            return


def _pause_for_the_page() -> None:
    """Give the open Settings page a moment to read 'Restarting' before the process is replaced."""
    import time

    time.sleep(0.8)
