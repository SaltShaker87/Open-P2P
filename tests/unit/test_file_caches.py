"""The cached readers must return what an uncached read would, including right after a change on disk."""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

from advisor_prep import reference
from advisor_prep.config import CONFIG_DIR, ROOT
from advisor_prep.gather import synthetic
from advisor_prep.updates import SubprocessRunner, UpdateService


def _case(path: Path, case_id: str, title: str) -> None:
    path.write_text(f"id: {case_id}\ntitle: {title}\n")


def test_c_loader_matches_the_python_loader_on_every_shipped_file() -> None:
    files = [*CONFIG_DIR.rglob("*.yaml"), *(ROOT / "testset").rglob("*.yaml")]
    texts = [p.read_text() for p in files]
    for p in (ROOT / "reference").rglob("*.md"):
        text = p.read_text()
        if text.startswith("---"):
            texts.append(text.split("---", 2)[1])
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    for text in texts:
        assert repr(yaml.load(text, Loader=loader)) == repr(yaml.load(text, Loader=yaml.SafeLoader))


def test_cached_results_match_an_uncached_read_and_are_copies() -> None:
    expected = [synthetic.load_case_file(p) for p in synthetic.case_files()]
    listed = synthetic.list_testset()
    assert [c["id"] for c in listed] == [d["id"] for d in expected]
    listed[0]["id"] = "changed by a caller"
    assert synthetic.list_testset()[0]["id"] == expected[0]["id"]

    paths = [p for p in sorted(reference.REF_DIR.rglob("*.md")) if p.name != "README.md"]
    fresh = [reference._parse(p) for p in paths]
    got = reference.all_entries()
    assert got == fresh
    got[0]["id"] = "changed by a caller"
    assert reference.all_entries() == fresh
    reference.entry(fresh[0]["id"])["title"] = "changed by a caller"
    assert reference.entry(fresh[0]["id"]) == fresh[0]
    reference.payer_entries(fresh[0]["folder"])[0]["title"] = "changed by a caller"
    assert reference.all_entries() == fresh


def test_testset_changes_are_picked_up(tmp_path: Path) -> None:
    _case(tmp_path / "a.yaml", "a", "first")
    assert [c["title"] for c in synthetic.list_testset(tmp_path)] == ["first"]
    _case(tmp_path / "a.yaml", "a", "edited title")
    assert [c["title"] for c in synthetic.list_testset(tmp_path)] == ["edited title"]
    _case(tmp_path / "b.yaml", "b", "second")
    assert [c["id"] for c in synthetic.list_testset(tmp_path)] == ["a", "b"]
    (tmp_path / "a.yaml").unlink()
    assert [c["id"] for c in synthetic.list_testset(tmp_path)] == ["b"]


def test_reference_changes_are_picked_up(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(reference, "REF_DIR", tmp_path)
    (tmp_path / "a.md").write_text("---\ntitle: First\n---\nbody")
    assert reference.entry("a")["title"] == "First"
    (tmp_path / "a.md").write_text("---\ntitle: Edited title\n---\nbody")
    assert reference.entry("a")["title"] == "Edited title"
    (tmp_path / "b.md").write_text("second")
    assert [e["id"] for e in reference.all_entries()] == ["a", "b"]
    (tmp_path / "a.md").unlink()
    assert reference.entry("a") is None
    assert [e["id"] for e in reference.all_entries()] == ["b"]


def _git(root: Path, *args: str) -> str:
    cmd = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


class CountingRunner(SubprocessRunner):
    calls = 0

    def run(self, args, cwd):
        self.calls += 1
        return super().run(args, cwd)


def _check_refreshes(root: Path) -> None:
    runner = CountingRunner()
    service = UpdateService(root, runner=runner)

    def shown() -> str:
        sha = service.local_summary()["sha"]
        assert sha == _git(root, "rev-parse", "HEAD")
        return sha

    first = shown()
    before = runner.calls
    assert shown() == first
    assert runner.calls == before  # served from the cache

    _git(root, "commit", "-q", "--allow-empty", "-m", "second")  # moves the branch, as git pull does
    second = shown()
    assert second != first
    _git(root, "pack-refs", "--all")
    assert shown() == second
    _git(root, "commit", "-q", "--allow-empty", "-m", "third")
    third = shown()
    _git(root, "reset", "-q", "--hard", first)
    assert shown() == first
    _git(root, "checkout", "-q", "--detach", third)  # what Update now does
    assert shown() == third
    _git(root, "checkout", "-q", "--detach", second)  # and a roll back
    assert shown() == second


def test_local_summary_refreshes_after_head_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    _check_refreshes(repo)


def test_local_summary_refreshes_in_a_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    tree = tmp_path / "tree"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    _check_refreshes(tree)
