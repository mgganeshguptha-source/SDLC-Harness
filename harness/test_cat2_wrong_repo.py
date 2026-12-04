"""Backlog #20 (SCOPE_MISMATCH halts in every blocker_gate mode) and #22 (the
manual-change halt says to run the story in the other repo)."""
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import scope_gate as SCG
from blocked import BlockedDeclaration, halt_message
from clarification import scan_context
from test_state_machine import ScriptedExecutor, _hd, _new_run, _sm

SCOPE = "(SCOPE_MISMATCH) the reimbursement form is in dx_mpa_responsive."
OTHER = "(MISSING_DEPENDENCY) needs a library this repo lacks."


def _ctx(repo: Path, blocker: str):
    d = repo / ".github" / "story-context-files"
    d.mkdir(parents=True, exist_ok=True)
    (d / "context.md").write_text("# Context\n**VERDICT: NO_GO**\n"
                                  f"[BLOCKER]: {blocker}\n**Design required:** NO\n")


# ------------------------------------------------------------- scan
def test_scope_blocker_collected_even_when_feasibility_off(tmp_path):
    _ctx(tmp_path, SCOPE)
    r = scan_context(tmp_path, check_feasibility=False)
    assert r.verdict == "SKIPPED" and r.scope_blockers and not r.clear


def test_other_blocker_ignored_when_feasibility_off(tmp_path):
    _ctx(tmp_path, OTHER)
    r = scan_context(tmp_path, check_feasibility=False)
    assert r.clear and not r.scope_blockers


# ------------------------------------------------------------- state machine
@pytest.mark.parametrize("mode", ["blocking", "advisory", "off"])
def test_scope_mismatch_halts_in_every_mode(mode):
    with tempfile.TemporaryDirectory() as d:
        hd = _hd(d)
        (hd / "config.yaml").write_text(f"blocker_gate: {mode}\n", encoding="utf-8")
        sm = _sm(ScriptedExecutor(feasibility="NO_GO", blocker=SCOPE), hd)
        run = sm.run_until_pause(_new_run())
        assert run.status == "needs_input", run.status
        assert run.halt_gate == "feasibility"
        assert run.halt_detail == "story belongs to another repository"
        assert "prompt_steps" not in run.completed_phases
        assert "ANOTHER REPOSITORY" in run.last_feedback


def test_story_override_lets_the_run_continue():
    with tempfile.TemporaryDirectory() as d:
        hd = _hd(d)
        (hd / "config.yaml").write_text("blocker_gate: blocking\n", encoding="utf-8")
        sm = _sm(ScriptedExecutor(feasibility="NO_GO", blocker=SCOPE), hd)
        run = _new_run()
        run.story += "\n**Scope confirmed:** this repository\n"
        run = sm.run_until_pause(run)
        assert run.halt_detail != "story belongs to another repository"
        assert run.scope_override.startswith("(SCOPE_MISMATCH)")


def test_override_parsing():
    assert SCG.override(SimpleNamespace(story="**Scope confirmed:** this repository")) \
        == "this repository"
    assert SCG.override(SimpleNamespace(story="- Scope confirmed: yes, here")) == "yes, here"
    assert SCG.override(SimpleNamespace(story="scope is not confirmed")) == ""


def test_override_goes_into_pr_body(tmp_path):
    (tmp_path / ".harness").mkdir()
    (tmp_path / ".harness" / "pr-body.md").write_text("# PR\n")
    run = SimpleNamespace(scope_override=SCOPE)
    assert SCG.add_to_pr_body(tmp_path, run)
    assert not SCG.add_to_pr_body(tmp_path, run)          # once only
    assert "Scope override" in (tmp_path / ".harness" / "pr-body.md").read_text()


# ------------------------------------------------------------- #22
def test_manual_change_in_another_repo_says_run_it_there(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    decl = BlockedDeclaration(declared=True, needs="edit the reimbursement form",
                              file="mpa-web/src/app/reimb/form.component.ts")
    m = halt_message("OP014-39782", "coding", decl, repo_root=tmp_path)
    assert "ANOTHER REPOSITORY" in m and "run this story on the repository" in m
    assert "make the change above on the story (base) branch" not in m


def test_manual_change_in_this_repo_unchanged(tmp_path):
    decl = BlockedDeclaration(declared=True, needs="add a dependency", file="pom.xml")
    m = halt_message("OP-1", "coding", decl, repo_root=tmp_path)
    assert "MANUAL CHANGE REQUIRED" in m and "ANOTHER REPOSITORY" not in m
    assert "MANUAL CHANGE REQUIRED" in halt_message("OP-1", "coding", decl)
