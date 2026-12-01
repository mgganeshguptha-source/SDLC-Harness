"""Validator file list must not be filled by the harness's own run-time copies
(OP014-22228, 2026-12-01: 60+ untracked .github toolkit files sorted first and
pushed every production file past the cap; all 19 criteria ruled NOT_MET)."""
import subprocess
from pathlib import Path

from sdk_runner import _run_changes_block


def _git(repo, *a):
    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)


def _touch(repo: Path, rel: str):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x", encoding="utf-8")


def _repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    _touch(tmp_path, "README.md")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_toolkit_copies_are_left_out_and_production_is_listed(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    repo = _repo(tmp_path)
    for i in range(70):
        _touch(repo, f".github/instructions/rule{i:02}.instructions.md")
    _touch(repo, ".github/skills/build-validation/SKILL.md")
    _touch(repo, ".github/story-context-files/OP-1-context.md")
    _touch(repo, "mpa-app/svc/src/main/java/x/PersonServiceImpl.java")
    _touch(repo, "mpa-app/svc/src/test/java/x/PersonServiceImplTest.java")
    out = _run_changes_block(repo, run=None)
    assert "production / other: mpa-app/svc/src/main/java/x/PersonServiceImpl.java" in out
    assert "test: mpa-app/svc/src/test/java/x/PersonServiceImplTest.java" in out
    assert ".github/instructions/" not in out
    assert ".github/skills/" not in out
    assert ".github/story-context-files/" not in out


def test_cut_is_stated(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    repo = _repo(tmp_path)
    for i in range(85):
        _touch(repo, f"mpa-app/cfg/src/main/resources/env{i:02}/services.properties")
    out = _run_changes_block(repo, run=None)
    assert "... and 5 more production / other file(s) not listed" in out
