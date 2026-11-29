"""
test_resume_basis.py — resume reads developer files from base and discards bad code.

Proves, with real git repos in temp folders and no SDK:
  - a config.yaml that does not parse is reported with its line, not run on defaults;
  - config changes since the last attempt are listed, with a warning for changes
    that only affect phases the resume does not redo;
  - discard_code rebuilds the tree from the CURRENT base tip (picking up a fix the
    developer pushed there), carries .harness/ and the story context across, puts
    copilot-instructions.md back to the repo_instructions snapshot, and clears the
    run state that described the old code;
  - resume.main: halted after coding -> re-enters at coding and discards; an
    explicit later start_phase is refused; discard off keeps the code; a run that
    never reached coding discards nothing; init stamps the base and config.

Run:  python -m pytest test_resume_basis.py -v
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import resume
import resume_basis as RB
from state import RunState

CONFIG = 'test_command: "npm test"\nmodel: "m1"\nphase_models:\n  context: "a"\n  coding: "b"\n'


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo, rel, text):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    """base: src/a.ts, src/c.ts, config, story. wip: a.ts changed, b.ts added,
    harness files; base then moves on with a developer fix to c.ts."""
    r = tmp_path / "svc"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    _write(r, "src/a.ts", "a-base\n")
    _write(r, "src/c.ts", "c-base\n")
    _write(r, ".harness/config.yaml", CONFIG)
    _write(r, "stories/F-1-story.md", "story v1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    _git(r, "checkout", "-q", "-b", "wip")
    _write(r, "src/a.ts", "a-by-harness\n")
    _write(r, "src/b.ts", "b-by-harness\n")
    _write(r, ".github/copilot-instructions.md", "repo rules\n+ doc phase additions\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "wip")
    # harness-owned files present on the runner (force-added on the real WIP)
    _write(r, ".harness/prompt-steps.md",
           "# plan\n| file |\n\n## --- EXECUTION RECORD (appended by harness) ---\nold\n")
    _write(r, ".harness/repo-instructions-snapshot.md", "repo rules\n")
    _write(r, ".github/story-context-files/F-1-context.md", "context\n")
    # developer pushes a fix to the base branch after the run started
    _git(r, "checkout", "-q", "base")
    _write(r, "src/c.ts", "c-dev-fix\n")
    _write(r, "stories/F-1-story.md", "story v2\n")
    _git(r, "commit", "-q", "-am", "dev fix on base")
    _git(r, "checkout", "-q", "wip")
    # the checkout above removes untracked? no — but re-create to be safe
    _write(r, ".harness/prompt-steps.md",
           "# plan\n| file |\n\n## --- EXECUTION RECORD (appended by harness) ---\nold\n")
    _write(r, ".harness/repo-instructions-snapshot.md", "repo rules\n")
    _write(r, ".github/story-context-files/F-1-context.md", "context\n")
    return r


def _run(phase="code_review", completed=None, **kw):
    run = RunState(feature_id="F-1", story="story v1", current_phase=phase)
    run.status = "halted"
    run.completed_phases = completed if completed is not None else [
        "repo_instructions", "context", "design", "prompt_steps", "coding"]
    run.story_path = "stories/F-1-story.md"
    run.changed_main_files = ["src/a.ts", "src/b.ts"]
    run.base_branch = "base"
    for k, v in kw.items():
        setattr(run, k, v)
    return run


# ------------------------------------------------------------ config file
def test_stray_quote_in_config_is_reported_with_its_line(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text(
        'runs_build: true\ncompile_command: "npx tsc -p tsconfig.app.json""\n',
        encoding="utf-8")
    problem = RB.config_yaml_problem(hd)
    assert problem and "not valid YAML" in problem and "line 2" in problem


def test_missing_and_non_mapping_config_are_problems(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    assert "missing" in RB.config_yaml_problem(hd)
    (hd / "config.yaml").write_text("- a\n- b\n", encoding="utf-8")
    assert "key: value" in RB.config_yaml_problem(hd)
    (hd / "config.yaml").write_text(CONFIG, encoding="utf-8")
    assert RB.config_yaml_problem(hd) is None


# ---------------------------------------------------------- config changes
def test_config_changes_list_phase_keys_one_by_one():
    old = {"model": "m1", "phase_models": {"context": "a", "coding": "b"}}
    new = {"model": "m1", "phase_models": {"context": "z", "coding": "b"}, "x": 1}
    assert RB.config_changes(old, new) == [("phase_models.context", "a", "z"),
                                            ("x", None, 1)]


def test_changes_to_phases_not_rerun_are_warned(tmp_path, capsys):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text(
        CONFIG.replace('context: "a"', 'context: "z"').replace("npm test", "npm ci"),
        encoding="utf-8")
    run = _run(config_snapshot=RB.read_config_dict(_tmp_cfg(tmp_path)))
    lines = []
    RB.report_config_changes(run, hd, "origin/base", ["context"], log=lines.append)
    text = "\n".join(lines)
    assert "phase_models.context: 'a' -> 'z'" in text
    assert "NO effect" in text and "test_command" in text
    assert run.config_snapshot["phase_models"]["context"] == "z"
    assert "Config change not used" in capsys.readouterr().out


def _tmp_cfg(tmp_path):
    p = tmp_path / "old.yaml"
    p.write_text(CONFIG, encoding="utf-8")
    return p


# ----------------------------------------------------------------- discard
def test_discard_rebuilds_from_base_tip_and_keeps_harness_files(repo):
    run = _run()
    out = RB.discard_code(run, repo, "base", cfg=type("C", (), {"manage_gitignore": False})(),
                          log=lambda *_: None)
    assert (repo / "src/a.ts").read_text() == "a-base\n"          # harness edit gone
    assert not (repo / "src/b.ts").exists()                       # harness file gone
    assert (repo / "src/c.ts").read_text() == "c-dev-fix\n"       # developer fix in
    assert (repo / "stories/F-1-story.md").read_text() == "story v2\n"
    assert (repo / ".github/story-context-files/F-1-context.md").exists()
    assert (repo / ".github/copilot-instructions.md").read_text() == "repo rules\n"
    plan = (repo / ".harness/prompt-steps.md").read_text()
    assert "EXECUTION RECORD" not in plan and "# plan" in plan
    assert run.changed_main_files == [] and len(run.code_discards) == 1
    assert "src/b.ts" in out["deleted"] and "src/a.ts" in out["restored"]
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "base")


def test_discard_refuses_an_unknown_base(repo):
    with pytest.raises(RuntimeError):
        RB.discard_code(_run(), repo, "no-such-branch",
                        cfg=type("C", (), {"manage_gitignore": False})(),
                        log=lambda *_: None)


# -------------------------------------------------------------- resume.main
def _save(repo, run):
    run.config_snapshot = RB.read_config_dict(repo / ".harness/config.yaml")
    run.save(repo / ".harness")


def test_halt_after_coding_reenters_at_coding_with_code_discarded(repo):
    _save(repo, _run("code_review"))
    assert resume.main(["--repo", str(repo), "--base-ref", "base"]) == 0
    run = RunState.load(repo / ".harness")
    assert run.current_phase == "coding"
    assert "coding" not in run.completed_phases and "prompt_steps" in run.completed_phases
    assert (repo / "src/a.ts").read_text() == "a-base\n"
    assert len(run.code_discards) == 1


def test_explicit_phase_after_coding_is_refused_while_discard_is_on(repo):
    _save(repo, _run("validation"))
    assert resume.main(["--repo", str(repo), "--base-ref", "base",
                        "--phase", "unit_testing"]) == 2
    assert (repo / "src/a.ts").read_text() == "a-by-harness\n"    # untouched


def test_discard_off_keeps_the_code_and_the_halted_phase(repo):
    (repo / ".harness/config.yaml").write_text(CONFIG + "discard_code_on_resume: false\n",
                                               encoding="utf-8")
    _save(repo, _run("unit_testing"))
    assert resume.main(["--repo", str(repo), "--base-ref", "base"]) == 0
    run = RunState.load(repo / ".harness")
    assert run.current_phase == "unit_testing"
    assert (repo / "src/a.ts").read_text() == "a-by-harness\n"
    assert not run.code_discards


def test_run_that_never_reached_coding_discards_nothing(repo):
    _save(repo, _run("context", completed=["repo_instructions"]))
    assert resume.main(["--repo", str(repo), "--base-ref", "base"]) == 0
    run = RunState.load(repo / ".harness")
    assert run.current_phase == "context"
    assert (repo / "src/a.ts").read_text() == "a-by-harness\n"
    assert not run.code_discards


def test_broken_config_on_base_stops_the_resume(repo):
    _save(repo, _run("coding"))
    (repo / ".harness/config.yaml").write_text('compile_command: "x""\n', encoding="utf-8")
    assert resume.main(["--repo", str(repo), "--base-ref", "base"]) == 2


def test_discard_needs_a_base_ref(repo):
    _save(repo, _run("coding"))
    assert resume.main(["--repo", str(repo)]) == 2


# ------------------------------------------------------------------- stamp
def test_stamp_records_base_and_config(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text(CONFIG, encoding="utf-8")
    run = RunState(feature_id="F", story="s", current_phase="context")
    RB.stamp(run, hd, " PM_Sep ")
    assert run.base_branch == "PM_Sep" and run.config_snapshot["model"] == "m1"


def test_old_run_state_without_new_fields_still_loads(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    data = RunState(feature_id="F", story="s", current_phase="coding").__dict__.copy()
    for k in ("base_branch", "config_snapshot", "code_discards"):
        data.pop(k)
    (hd / "run-state.json").write_text(json.dumps(data), encoding="utf-8")
    run = RunState.load(hd)
    assert run.base_branch == "" and run.code_discards == []
