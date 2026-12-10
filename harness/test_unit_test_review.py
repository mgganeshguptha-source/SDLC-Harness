"""
test_unit_test_review.py — the build-mode unit_test_review phase (unit_test_review.py).

No SDK, no Maven, no network. Covers: where the phase sits in each mode, the
gate (pass, loop back to unit_testing, retries exhausted, stale verdict,
all-advisory), when it is skipped, the review material, config (model, skills,
file scope, skip_phases), the PR evidence, and that a FRESH run and a RESUMED
run walk the same sequence through it.

Run:  python -m pytest test_unit_test_review.py -v
"""
import json
import subprocess
from pathlib import Path

import pytest

import resume as RS
import unit_test_review as UTR
from config import HarnessConfig, SKIPPABLE_PHASES
from contracts import ExitCode
from phases import PHASES, UNIT_TEST_PHASES, ANALYSIS_PHASES, next_phase
from state import RunState
from test_state_machine import ScriptedExecutor, _drive, _new_run, _sm

TEST_REL = "src/test/java/com/x/OwnerTest.java"
MAIN_REL = "src/main/java/com/x/Owner.java"
PASS = "VERDICT: PASS\n"
CHANGES = "VERDICT: CHANGES_REQUESTED\n[ISSUE]: (ASSERTION) testName asserts nothing\n"
ADVISORY = "VERDICT: CHANGES_REQUESTED\n[ISSUE]: (STYLE) rename the test\n"
AFTER_UT = ["unit_testing", "unit_test_review", "validation", "documentation", "raise_pr"]


def _git(root, *args):
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True)


class _Exec(ScriptedExecutor):
    """ScriptedExecutor that also writes production code in coding, a test in
    unit_testing, and the test reviewer's verdict from a script."""

    def __init__(self, verdicts=None, write_tests=True, **k):
        super().__init__(**k)
        self.verdicts = list(verdicts or [])
        self.write_tests = write_tests

    def run_phase(self, phase, run):
        code = super().run_phase(phase, run)
        root = self.repo_root
        if phase.id == "coding":
            p = root / MAIN_REL
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("class Owner { String name() { return \"a\"; } }\n")
        if phase.id == "unit_testing" and self.write_tests:
            p = root / TEST_REL
            p.parent.mkdir(parents=True, exist_ok=True)
            n = self.calls.count("unit_testing")
            p.write_text(f"class OwnerTest {{ void t{n}() {{ assertEquals(1, 1); }} }}\n")
        if phase.id == "unit_test_review":
            v = self.verdicts.pop(0) if self.verdicts else PASS
            f = root / UTR.VERDICT_FILE
            if v is not None:
                f.write_text(v, encoding="utf-8")
            elif f.exists():
                # None = the reviewer wrote nothing; age the leftover so it is
                # older than this attempt even on a fast test machine.
                import os
                import time
                os.utime(f, (time.time() - 100, time.time() - 100))
        return code


def _repo(tmp_path, config=""):
    root = tmp_path / "svc"
    hd = root / ".harness"
    hd.mkdir(parents=True)
    (hd / "config.yaml").write_text(config, encoding="utf-8")
    (root / ".gitignore").write_text(".harness/*\n!.harness/config.yaml\n")
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "add", "-A")
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "base")
    return root, hd


def _fresh(tmp_path, verdicts=None, config="", write_tests=True):
    root, hd = _repo(tmp_path, config)
    ex = _Exec(verdicts, write_tests=write_tests)
    sm = _sm(ex, hd)
    run = _drive(sm, _new_run())
    return ex, run, root, hd, sm


def _after(calls, pid="unit_testing"):
    return calls[calls.index(pid):]


# ------------------------------------------------------------------ the spine
def test_phase_sits_between_unit_testing_and_validation_in_build_mode():
    ids = [p.id for p in PHASES]
    assert ids[ids.index("unit_testing") + 1] == "unit_test_review"
    assert next_phase("unit_test_review").id == "validation"
    assert "unit_test_review" not in [p.id for p in ANALYSIS_PHASES]


def test_unit_test_mode_uses_the_same_phase_not_code_review():
    assert [p.id for p in UNIT_TEST_PHASES] == ["unit_testing", "unit_test_review", "raise_pr"]
    assert next_phase("unit_test_review", "unit-test").id == "raise_pr"


# ------------------------------------------------------------------ fresh run
def test_fresh_run_reviews_tests_before_validation(tmp_path):
    ex, run, *_ = _fresh(tmp_path)
    assert run.status == "done", (run.status, run.halt_gate, run.last_feedback)
    assert _after(ex.calls) == AFTER_UT
    assert run.unit_test_review_attempts == 0
    assert "unit_test_review" in run.completed_phases


def test_findings_loop_back_to_unit_testing_not_coding(tmp_path):
    ex, run, *_ = _fresh(tmp_path, verdicts=[CHANGES, PASS])
    assert run.status == "done", (run.status, run.last_feedback)
    assert _after(ex.calls) == ["unit_testing", "unit_test_review",
                                "unit_testing", "unit_test_review",
                                "validation", "documentation", "raise_pr"]
    assert ex.calls.count("coding") == 1
    assert run.unit_test_review_attempts == 1
    assert run.review_attempts == 0              # production review budget untouched


def test_retries_exhausted_halts_with_its_own_gate(tmp_path):
    ex, run, *_ = _fresh(tmp_path, verdicts=[CHANGES] * 5)
    assert run.status == "halted" and run.halt_gate == "unit_test_review"
    assert ex.calls.count("unit_testing") == 3          # first pass + 2 retries
    assert ex.calls.count("unit_test_review") == 3
    assert "validation" not in ex.calls
    assert "UNIT TEST REVIEW GATE: HALTED" in run.last_feedback


def test_retry_budget_is_configurable(tmp_path):
    ex, run, *_ = _fresh(tmp_path, verdicts=[CHANGES] * 5,
                         config="max_unit_test_review_retries: 1\n")
    assert run.status == "halted" and ex.calls.count("unit_test_review") == 2


def test_stale_verdict_halts_at_once_without_using_a_retry(tmp_path):
    # Attempt 2 writes nothing, so the file on disk is attempt 1's (the real
    # executor deletes it first; then the required-artifact check stops the run).
    ex, run, *_ = _fresh(tmp_path, verdicts=[CHANGES, None])
    assert run.status == "halted" and run.halt_gate == "unit_test_review"
    assert run.unit_test_review_attempts == 1            # the stale attempt used none
    assert "STALE VERDICT" in run.last_feedback


def test_all_advisory_findings_pass(tmp_path):
    ex, run, *_ = _fresh(tmp_path, verdicts=[ADVISORY])
    assert run.status == "done"
    assert run.unit_test_review_attempts == 0


def test_feedback_to_unit_testing_names_the_issues(tmp_path):
    class _Rec(_Exec):
        seen = []

        def run_phase(self, phase, run):
            if phase.id == "unit_testing":
                self.seen.append(run.last_feedback or "")
            return super().run_phase(phase, run)

    root, hd = _repo(tmp_path)
    ex = _Rec([CHANGES, PASS])
    run = _drive(_sm(ex, hd), _new_run())
    assert run.status == "done"
    fb = ex.seen[-1]
    assert "UNIT TESTS you wrote" in fb and "testName asserts nothing" in fb
    assert "Do NOT change production code" in fb


# ------------------------------------------------------------------ skipping
@pytest.mark.parametrize("config, write_tests, why", [
    ("", False, "no test file"),
    ("skip_phases: [unit_testing]\n", True, "unit_testing is skipped"),
    ("unit_tests: none\n", True, "unit_testing is skipped"),
    ("skip_phases: [unit_test_review]\n", True, "in skip_phases"),
])
def test_skipped_by_exception(tmp_path, config, write_tests, why):
    root, hd = _repo(tmp_path, config)
    logs = []
    ex = _Exec(write_tests=write_tests)
    from state_machine import StateMachine
    from test_state_machine import _pass_validator
    ex.repo_root = root
    sm = StateMachine(ex, hd, repo_root=root, log=logs.append, validator=_pass_validator)
    run = _drive(sm, _new_run())
    assert "unit_test_review" not in ex.calls
    assert "unit_test_review" in run.completed_phases
    assert any("[unit_test_review] skipped" in l and why in l for l in logs), logs


def test_skip_phases_accepts_the_new_phase():
    assert "unit_test_review" in SKIPPABLE_PHASES


# ------------------------------------------------------------------ resume
def _halted_at_review(tmp_path, config=""):
    ex, run, root, hd, sm = _fresh(tmp_path, verdicts=[CHANGES] * 3, config=config)
    assert run.status == "halted" and run.current_phase == "unit_test_review"
    return ex, run, root, hd


def test_resume_with_discard_off_reenters_at_the_review_with_a_fresh_budget(tmp_path):
    ex, run, root, hd = _halted_at_review(tmp_path, "discard_code_on_resume: false\n")
    assert RS.main(["--repo", str(root)]) == 0
    run = RunState.load(hd)
    assert run.current_phase == "unit_test_review" and run.unit_test_review_attempts == 0
    ex2 = _Exec([PASS])
    run = _drive(_sm(ex2, hd), run)
    assert run.status == "done", (run.status, run.last_feedback)
    assert ex2.calls == ["unit_test_review", "validation", "documentation", "raise_pr"]


def test_resume_at_review_is_refused_when_code_is_discarded(tmp_path):
    ex, run, root, hd = _halted_at_review(tmp_path)          # discard default: true
    assert RS.main(["--repo", str(root), "--phase", "unit_test_review"]) == 2


def test_resume_discarding_code_walks_the_same_sequence_as_a_fresh_run(tmp_path):
    # A discard re-enters at coding (resume.main does the git part; here the
    # rewind it performs), and from there the run must walk exactly the phases a
    # fresh run walks, review included.
    ex, run, root, hd = _halted_at_review(tmp_path)
    run = RS.rewind(run, "coding", log=lambda *a: None)
    assert run.unit_test_review_attempts == 0
    assert "unit_test_review" not in run.completed_phases
    ex2 = _Exec([PASS])
    run = _drive(_sm(ex2, hd), run)
    assert run.status == "done", (run.status, run.last_feedback)
    fresh_ex, fresh_run, *_ = _fresh(tmp_path / "fresh")
    assert ex2.calls == fresh_ex.calls[fresh_ex.calls.index("coding"):]


def test_resume_at_unit_testing_reviews_the_new_tests_again(tmp_path):
    ex, run, root, hd = _halted_at_review(tmp_path, "discard_code_on_resume: false\n")
    assert RS.main(["--repo", str(root), "--phase", "unit_testing"]) == 0
    ex2 = _Exec([PASS])
    run = _drive(_sm(ex2, hd), RunState.load(hd))
    assert run.status == "done"
    assert ex2.calls == AFTER_UT


def test_run_state_from_before_the_phase_existed_still_resumes(tmp_path):
    # An in-flight run saved by an older engine: no unit_test_review_attempts,
    # halted at validation with unit_testing done. It must load and carry on at
    # validation; the review is not inserted behind it.
    root, hd = _repo(tmp_path, "discard_code_on_resume: false\n")
    old = RunState(feature_id="PC-1", story=_new_run().story, current_phase="validation")
    data = old.__dict__.copy()
    data.pop("unit_test_review_attempts")
    data.update(status="halted", completed_phases=[
        "repo_instructions", "context", "design", "prompt_steps", "coding",
        "code_review", "unit_testing"])
    (hd / "run-state.json").write_text(json.dumps(data), encoding="utf-8")
    assert RS.main(["--repo", str(root)]) == 0
    run = RunState.load(hd)
    assert run.current_phase == "validation" and run.unit_test_review_attempts == 0
    ex = _Exec()
    run = _drive(_sm(ex, hd), run)
    assert run.status == "done"
    assert ex.calls == ["validation", "documentation", "raise_pr"]


# ------------------------------------------------------------------ material
def test_dossier_new_and_changed_tests_with_diff(tmp_path, monkeypatch):
    root, hd = _repo(tmp_path)
    old_test = "src/test/java/com/x/PetTest.java"
    (root / old_test).parent.mkdir(parents=True, exist_ok=True)
    (root / old_test).write_text("class PetTest { void a() { assertEquals(2, f()); } }\n")
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "add", "-A")
    _git(root, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "pet test")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setenv("HARNESS_BASE_BRANCH", "main")
    (root / old_test).write_text("class PetTest { void a() { f(); } }\n")      # loosened
    (root / TEST_REL).write_text("class OwnerTest {}\n")
    (root / MAIN_REL).parent.mkdir(parents=True, exist_ok=True)
    (root / MAIN_REL).write_text("class Owner {}\n")
    cfg = HarnessConfig.load(hd, repo_root=root)
    assert UTR.test_files(root, cfg) == sorted([old_test, TEST_REL])
    run = _new_run()
    run.changed_main_files = [MAIN_REL]
    d = UTR.dossier(root, run, cfg, log=lambda *a: None)
    assert f"NEW TEST FILE WRITTEN BY THIS RUN: {TEST_REL}" in d
    assert f"EXISTING TEST FILE CHANGED BY THIS RUN (full current content): {old_test}" in d
    assert "-class PetTest { void a() { assertEquals(2, f()); } }" in d
    assert f"PRODUCTION CODE CHANGED BY THIS RUN (reference only, already reviewed): {MAIN_REL}" in d


def test_dossier_none_without_test_files(tmp_path):
    root, hd = _repo(tmp_path)
    assert UTR.dossier(root, _new_run(), HarnessConfig.load(hd, repo_root=root),
                       log=lambda *a: None) is None


def test_prompt_uses_test_rules_and_its_own_verdict_file():
    t = UTR.task(_new_run(), "/r", "MATERIAL", "/r/src/main/", "/r/src/test/")
    assert "/r/.harness/unit-test-review.md" in t and "/r/.harness/review.md" not in t
    assert "(ASSERTION)" in t and "SUSPECTED DEFECT:" in t
    assert "reads are disabled" in t and "MATERIAL" in t


def test_every_phase_still_has_a_prompt_and_unit_test_mode_rules_unchanged():
    import unit_test_mode as UT
    r = UT.review_rules("/r")
    assert r.startswith("You are an INDEPENDENT reviewer of UNIT TESTS that were written "
                        "for existing production code.")
    assert r.endswith("Write ONLY /r/.harness/review.md.")


# ------------------------------------------------------------------ config
def _cfg(tmp_path, text):
    root, hd = _repo(tmp_path, text)
    return HarnessConfig.load(hd, repo_root=root)


def test_model_review_model_then_phase_override(tmp_path):
    c = _cfg(tmp_path / "a", "model: m-default\nreview_model: m-review\n")
    assert c.model_for_phase("unit_test_review") == "m-review"
    c = _cfg(tmp_path / "b", "model: m-default\nreview_model: m-review\n"
                             "phase_models:\n  unit_test_review: m-own\n")
    assert c.model_for_phase("unit_test_review") == "m-own"
    c = _cfg(tmp_path / "c", "model: m-default\n")
    assert c.model_for_phase("unit_test_review") == "m-default"
    assert c.review_model_conflict("unit_test_review")          # same as unit_testing


def test_older_overrides_fall_back_for_skills_and_file_scope(tmp_path):
    c = _cfg(tmp_path, "phase_skills:\n  coding: [x]\n"
                       "phase_file_scope:\n  unit_testing: ['app/src/test/**']\n")
    assert c.skills_for_phase("unit_test_review") == []
    assert c.file_scope_for_phase("unit_test_review") == ["app/src/test/**"]


# ------------------------------------------------------------------ PR evidence
def test_pr_evidence_lists_suspected_defects_and_notes(tmp_path):
    import pr_evidence as PE
    root, hd = _repo(tmp_path)
    (root / UTR.VERDICT_FILE).write_text(
        "VERDICT: PASS\n[NOTE]: SUSPECTED DEFECT: name() ignores blanks\n"
        "[NOTE]: test names could be clearer\n", encoding="utf-8")
    run = _new_run()
    run.completed_phases = ["unit_test_review"]
    run.unit_test_review_attempts = 1
    text = "\n".join(PE.evidence_lines(root, run))
    assert "**Unit test review (AI reviewer):** `PASS` after 1 loop-back" in text
    assert "Possible production defects" in text and "name() ignores blanks" in text
    assert "test names could be clearer" in text
    assert "unit test review (1)" in text
