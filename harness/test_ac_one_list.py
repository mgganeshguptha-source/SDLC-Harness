"""
test_ac_one_list.py - one list of acceptance criteria after context, and what a
MISSING verdict does. Replays OP014-39827 (2026-12-17): the story had 6 criteria,
the context file split them into 11 and reused the numbers; validation ruled on
the story's six, the gate counted eleven, and "no verdict" went to coding twice.

  MET                          -> continue
  NOT_MET                      -> coding with the evidence, then a person
  no verdict, first time       -> validation only, the missing ids only
  no verdict after that        -> PR, as unticked reviewer checks
  no verdict on anything       -> stop for a person

Run:  python -m pytest harness/test_ac_one_list.py -v
"""
import subprocess
from pathlib import Path

import pytest

import ac_validation as AV
import halt_gates as HG
import pr_evidence as PE
import run as RUN
import sdk_runner
import tests_written as TW
from config import HarnessConfig
from contracts import ExitCode
from phases import phase_by_id
from state import RunState
from state_machine import StateMachine

STORY = """# Bug - Rx manager
**Requires a new or changed contract from:** None

## 12. Suggested fix
Map the two names.

## 13. Acceptance criteria

- AC-1: For a drug plan managed by `Acme` (any case) the request contains `mgr_best/`.
- AC-2: For a drug plan managed by `BestRx` the value is `best`.
- AC-3: For a carved-out group, by table or by name, the value is the lower-cased raw
  name and is not `best`.
- AC-4: For manager `Cara` the value is `cara`. For a null manager it is an empty string.
- AC-5: For a plan that is not a drug plan the value is null. `visionmgr` is unchanged.
- AC-6: No log line contains a manager value.

## 14. Lead approval
Approved.
"""
KEPT = """# Context
## 4. Acceptance Criteria
- AC-1: WHEN the manager is `Acme`, THE builder SHALL include `mgr_best/`.
- AC-2: WHEN the manager is `BestRx`, THE resolver SHALL return `best`.
- AC-3.1: IF the group is in the table, THEN THE resolver SHALL return the lower-cased
  raw name.
- AC-3.2: IF the group name is set, THEN THE resolver SHALL return the raw name.
- AC-4.1: WHEN the manager is `Cara`, THE resolver SHALL return `cara`.
- AC-4.2: IF the manager is null, THEN THE resolver SHALL return an empty string.
- AC-5: THE resolver SHALL return null for other plans and keep `visionmgr`.
- AC-6: THE change SHALL NOT log a manager value.
- AC-7: THE resolver SHALL NOT map any other manager to `best`.

## 5. Edge Cases
- none
"""
# What the context phase really did: new numbers, same content.
RENUMBERED = "# Context\n## 4. Acceptance Criteria\n" + "".join(
    f"- AC-{i}: criterion number {i}.\n" for i in range(1, 12))


def _val(verdicts: dict, head="PASS") -> str:
    out = [f"# Validation\n\n**VERDICT: {head}**\n"]
    for ac, v in verdicts.items():
        out.append(f"### {ac} — {v}\ntext of {ac}\n")
        if v == "MET":
            out.append("**Evidence:** x\n**Evidence type:** TEST\n")
        if v == "NOT_MET":
            out.append("**Gap:** the null check is missing.\n**Where:** Resolver.resolve, line 48.\n")
    return "\n".join(out)


def _met(*ids):
    return {i: "MET" for i in ids}


class _VR:
    passed, summary, exit_code, output_tail, failure_kind = True, "FAKE", 0, "", None


class _Exec:
    """validation writes the next scripted file (None = writes nothing, like a real
    phase whose required file is absent); context writes the next context file."""

    def __init__(self, root, validations=(), contexts=()):
        self.root, self.validations, self.contexts = root, list(validations), list(contexts)
        self.calls, self.prompts, self.feedback = [], [], []

    def run_phase(self, phase, run):
        self.calls.append(phase.id)
        self.feedback.append(run.last_feedback if run.approvals.get(phase.id) == "rejected" else "")
        self.prompts.append(sdk_runner._phase_instruction(phase, run, self.root))
        if phase.id == "validation":
            f = self.root / ".harness/validation.md"
            if f.exists():
                f.unlink()                                   # clear_before_run
            text = self.validations.pop(0) if self.validations else None
            if text is None:
                return ExitCode.ARTIFACT_MISSING
            f.write_text(text, encoding="utf-8")
        if phase.id == "context":
            import os
            import time
            n = len(self.calls)
            f = self.root / f".github/story-context-files/c{n}.md"
            f.write_text(self.contexts.pop(0), encoding="utf-8")
            os.utime(f, (time.time() + n, time.time() + n))
        return ExitCode.OK


def _files(tmp_path, context, cfg="ac_gate: blocking\n"):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text(cfg)
    cd = tmp_path / ".github/story-context-files"
    cd.mkdir(parents=True)
    if context:
        (cd / "ctx.md").write_text(context)
    return hd


def _run(tmp_path, validations=(), contexts=(), context=RENUMBERED, start="validation",
         cfg="ac_gate: blocking\nmax_phase_runs: 5\n", story=STORY):
    hd = _files(tmp_path, context, cfg)
    ex, logs = _Exec(tmp_path, validations, contexts), []
    sm = StateMachine(ex, hd, repo_root=tmp_path, log=logs.append, validator=lambda *a: _VR())
    run = RunState(feature_id="PC-1", current_phase=start, story=story,
                   story_path="stories/PC-1/PC-1.md")
    run = sm.run_until_pause(run)
    return run, ex, "\n".join(map(str, logs))


# ------------------------------------------------------------ the approved table
ALL = [f"AC-{i}" for i in range(1, 12)]


def test_all_met_continues(tmp_path):
    run, ex, _ = _run(tmp_path, [_val(_met(*ALL))])
    assert ex.calls[:2] == ["validation", "documentation"]


def test_replay_missing_verdicts_repeat_validation_only_and_never_coding(tmp_path):
    run, ex, log = _run(tmp_path, [_val(_met(*ALL[:6])), _val(_met(*ALL[6:]))])
    assert ex.calls[:3] == ["validation", "validation", "documentation"]
    assert "coding" not in ex.calls and run.ac_attempts == 0
    again = ex.prompts[1]
    assert "REQUIRED VERDICTS (5): AC-7, AC-8, AC-9, AC-10, AC-11" in again
    assert "criterion number 8" in again and "criterion number 3" not in again
    v = AV.scan_validation(tmp_path)
    assert v.verdict == "PASS" and v.met == ALL and v.unvalidated == []
    assert not (tmp_path / ".harness" / AV.FIRST_PASS).exists()
    assert "verdict for 5 of 5" in log


def test_still_missing_after_the_repeat_goes_to_the_pr_unticked(tmp_path):
    run, ex, log = _run(tmp_path, [_val(_met(*ALL[:7])), _val(_met("AC-9", "AC-10", "AC-11"))])
    assert ex.calls[:3] == ["validation", "validation", "documentation"]
    assert "coding" not in ex.calls
    body = "\n".join(PE.evidence_lines(tmp_path, run))
    assert "| AC-8 | NOT CHECKED by the harness |" in body
    assert "- [ ] **AC-8** (not checked by the harness): criterion number 8." in body
    assert PE.CHECKLIST_START in body and "- [x]" not in body
    text = (tmp_path / ".harness/validation.md").read_text()
    assert "VERDICT: INCONCLUSIVE" in text                   # no longer claims PASS
    assert "AC-8: not checked by the harness" in log


def test_repeat_that_writes_no_file_keeps_the_first_pass(tmp_path):
    run, ex, _ = _run(tmp_path, [_val(_met(*ALL[:7])), None])
    assert ex.calls[:3] == ["validation", "validation", "documentation"]
    v = AV.scan_validation(tmp_path)
    assert v.met == ALL[:7] and v.unvalidated == ALL[7:]


def test_repeat_cannot_change_a_verdict_it_was_not_asked_for(tmp_path):
    first = dict(_met(*ALL[:10]), **{"AC-3": "NOT_MET"})
    _run(tmp_path, [_val(first, "CHANGES_REQUESTED"), _val(_met("AC-3", "AC-11"))],
         cfg="ac_gate: blocking\nmax_phase_runs: 5\nmax_ac_retries: 0\n")
    assert AV.scan_validation(tmp_path).not_met == ["AC-3"]


def test_missing_is_rechecked_before_not_met_goes_to_coding(tmp_path):
    first = dict(_met(*ALL[:6]), **{"AC-2": "NOT_MET"})
    second = dict(_met(*ALL[6:]), **{"AC-9": "NOT_MET"})
    run, ex, _ = _run(tmp_path, [_val(first, "CHANGES_REQUESTED"),
                                 _val(second, "CHANGES_REQUESTED")])
    assert ex.calls[:3] == ["validation", "validation", "coding"]
    fb = ex.feedback[2]
    assert "AC-2: acceptance criterion NOT MET" in fb and "AC-9: acceptance criterion NOT MET" in fb
    assert "Gap: the null check is missing." in fb and "Where: Resolver.resolve, line 48." in fb
    assert "AC-7" not in fb and "no verdict" not in fb


def test_not_met_stops_for_a_person_after_its_retries(tmp_path):
    run, ex, _ = _run(tmp_path, [_val(dict(_met(*ALL), **{"AC-4": "NOT_MET"}))],
                      cfg="ac_gate: blocking\nmax_ac_retries: 0\n")
    assert run.status == "needs_input" and run.halt_gate == HG.AC_CONFORMANCE
    assert "coding" not in ex.calls and run.halt_detail.startswith("AC-4 not met")


@pytest.mark.parametrize("text", ["**VERDICT: PASS**\n\nAll fine.\n",
                                  "# Validation\nnothing here\n"])
def test_no_verdict_at_all_stops_for_a_person(tmp_path, text):
    run, ex, _ = _run(tmp_path, [text])
    assert ex.calls == ["validation"]
    assert run.status == "needs_input" and "any of the 11" in run.halt_detail


def test_advisory_never_repeats_or_stops(tmp_path):
    run, ex, log = _run(tmp_path, [_val(_met(*ALL[:6]))], cfg="ac_gate: advisory\n")
    assert ex.calls[:2] == ["validation", "documentation"]
    assert "AC-7, AC-8, AC-9, AC-10, AC-11: not checked by the harness" in log


def test_repeat_does_not_use_up_the_phase_cap(tmp_path):
    run, ex, _ = _run(tmp_path, [_val(_met(*ALL[:6])), _val(_met(*ALL[6:]))],
                      cfg="ac_gate: blocking\nmax_phase_runs: 1\n")
    assert run.halt_gate != HG.PHASE_RUN_CAP and "documentation" in ex.calls


def test_resume_starts_validation_from_scratch():
    import resume
    run = RunState(feature_id="P", current_phase="validation", story="s",
                   ac_recheck=["AC-8"], ac_recheck_attempts=1)
    resume.rewind(run, "validation", log=lambda *a: None)
    assert run.ac_recheck == [] and run.ac_recheck_attempts == 0


# ------------------------------------------------------------ one list in the prompts
@pytest.mark.parametrize("pid", ["prompt_steps", "coding", "code_review", "unit_testing",
                                 "unit_test_review", "validation", "raise_pr"])
def test_after_context_only_the_context_list_is_in_the_prompt(tmp_path, pid):
    _files(tmp_path, KEPT)
    run = RunState(feature_id="PC-1", current_phase=pid, story=STORY)
    p = sdk_runner._phase_instruction(phase_by_id(pid), run, tmp_path)
    assert p.count("- AC-4.1: ") == 1 and "For manager `Cara`" not in p
    assert "Listed once, under ACCEPTANCE CRITERIA below" in p
    assert "Map the two names." in p and "Approved." in p     # the rest of the story stays
    assert run.story == STORY


def test_context_prompt_keeps_the_story_list_and_the_numbering_rule(tmp_path):
    _files(tmp_path, KEPT)
    run = RunState(feature_id="PC-1", current_phase="context", story=STORY)
    p = sdk_runner._phase_instruction(phase_by_id("context"), run, tmp_path)
    assert "For manager `Cara`" in p and "write AC-3.1, AC-3.2" in p
    assert "the only list for this run" not in p


def test_without_criteria_in_the_context_the_story_is_left_alone(tmp_path):
    _files(tmp_path, "# Context\nno list\n")
    run = RunState(feature_id="PC-1", current_phase="coding", story=STORY)
    assert "For manager `Cara`" in sdk_runner._phase_instruction(
        phase_by_id("coding"), run, tmp_path)


def test_strip_touches_only_the_criteria_section():
    s = ("## Clarifications\n- AC-3: yes, use 400.\n\n## Acceptance criteria\nIntro.\n\n"
         "- AC-1: a\n  wrapped\n- AC-2: b\n\nNote: keep me.\n\n## Out of scope\n- x\n")
    out = AV.strip_story_criteria(s)
    assert "AC-3: yes, use 400" in out and "Intro." in out and "Note: keep me." in out
    assert "wrapped" not in out and "AC-2: b" not in out and "## Out of scope\n- x" in out
    assert AV.strip_story_criteria("no section") == "no section"


def test_wrapped_text_and_deep_ids_are_read(tmp_path):
    acs = dict(AV.criteria_in(KEPT))
    assert acs["AC-3.1"].endswith("raw name.") and "AC-3.2" not in acs["AC-3.1"]
    assert "Edge Cases" not in acs["AC-7"]
    assert [a for a, _ in AV.criteria_in("- AC-2.1.3: x\n- AC-4: [WITHDRAWN]\n")] == ["AC-2.1.3"]


# ------------------------------------------------------------ nothing lost in context
def test_split_criteria_count_as_carried(tmp_path):
    run, ex, log = _run(tmp_path, contexts=[KEPT], context=None, start="context")
    assert "the story's 6 are all in the context file (9 there)" in log
    assert ex.calls[:2] != ["context", "context"]


def test_dropped_criterion_repeats_context_once_then_stops(tmp_path):
    bad = KEPT.replace("- AC-6: THE change SHALL NOT log a manager value.\n", "")
    run, ex, _ = _run(tmp_path, contexts=[bad, bad], context=None, start="context")
    assert ex.calls == ["context", "context"]
    assert "AC-6: No log line contains a manager value." in ex.feedback[1]
    assert run.status == "needs_input" and "missing from the context file: AC-6" in run.halt_detail


def test_dropped_criterion_restored_by_the_repeat_continues(tmp_path):
    bad = KEPT.replace("- AC-6: THE change SHALL NOT log a manager value.\n", "")
    run, ex, _ = _run(tmp_path, contexts=[bad, KEPT], context=None, start="context")
    assert ex.calls[:2] == ["context", "context"]
    assert run.status != "needs_input" and run.halt_gate is None


def test_withdrawn_by_the_context_is_a_dropped_criterion(tmp_path):
    (tmp_path / "c").mkdir()
    (tmp_path / "c/x.md").write_text(KEPT.replace("- AC-6: THE change", "- AC-6: [WITHDRAWN] THE change"))
    assert [a for a, _ in AV.missing_story_acs(STORY, tmp_path, "c")] == ["AC-6"]


def test_story_without_numbered_criteria_is_not_checked(tmp_path):
    run, ex, _ = _run(tmp_path, contexts=[KEPT], context=None, start="context",
                      story="Do X.\n**Requires a new or changed contract from:** None")
    assert ex.calls[:2] != ["context", "context"]


def test_value_no_criterion_mentions_is_noted_not_halted(tmp_path):
    ctx = KEPT.replace(" and keep `visionmgr`", "")
    run, ex, log = _run(tmp_path, contexts=[ctx], context=None, start="context")
    assert "story AC-5 names visionmgr" in log and ex.calls[:2] != ["context", "context"]


# ------------------------------------------------------------ the approved analysis, renamed
def test_release_decisions_are_read_from_a_renamed_analysis(tmp_path):
    import analysis as AN
    import release_scope as RS
    f = tmp_path / "stories/PC-1/PC-1.md"
    f.parent.mkdir(parents=True)
    doc = f"# A\n{AN.STAMP_BEGIN}\nx\n{AN.STAMP_END}\n"
    f.write_text(doc)
    run = RunState(feature_id="PC-1", story=doc, current_phase="context",
                   story_path="stories/PC-1/PC-1.md")
    assert RS.approved_doc_decisions(tmp_path, HarnessConfig(), "PC-1", run)[0] == run.story_path
    assert RS.approved_doc_decisions(tmp_path, HarnessConfig(), "PC-1")[0] is None
    assert AN.is_analysis_build(run) and not AN.is_published("# A\n")
    run.mode = "analysis"
    assert not AN.is_analysis_build(run)


# ------------------------------------------------------------ tests the story already has
def _git_repo(tmp_path, with_test: bool, monkeypatch):
    g = lambda *a: subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *a],
                                  cwd=tmp_path, check=True, capture_output=True)
    src = tmp_path / "src/main/java/A.java"
    src.parent.mkdir(parents=True)
    src.write_text("class A {}")
    (tmp_path / ".gitignore").write_text(".harness/\n")
    g("init", "-q", "-b", "base"); g("add", "-A"); g("commit", "-qm", "b")
    g("update-ref", "refs/remotes/origin/base", "HEAD"); g("checkout", "-qb", "wip")
    if with_test:
        t = tmp_path / "src/test/java/ATest.java"
        t.parent.mkdir(parents=True)
        t.write_text("class ATest {}")
    src.write_text("class A { int x; }")
    g("add", "-A"); g("commit", "-qm", "story work of the earlier run")
    monkeypatch.setenv("HARNESS_BASE_BRANCH", "base")
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("min_coverage: 0.9\n")
    logs = []
    sm = StateMachine(None, hd, repo_root=tmp_path, log=logs.append)
    run = RunState(feature_id="P", current_phase="unit_testing", story="s")
    run.changed_main_files = ["src/main/java/A.java"]
    return sm, run, logs


def _after(sm, run):
    before = TW.snapshot(sm.repo_root, HarnessConfig.load(sm.harness_dir, repo_root=sm.repo_root))
    return TW.after_phase(sm, run, phase_by_id("unit_testing"), before)


def test_tests_from_the_earlier_run_count_on_a_resume(tmp_path, monkeypatch):
    sm, run, logs = _git_repo(tmp_path, True, monkeypatch)
    assert _after(sm, run) is False
    assert "already has 1 test file(s)" in logs[-1]


def test_no_test_anywhere_is_still_sent_back(tmp_path, monkeypatch):
    sm, run, logs = _git_repo(tmp_path, False, monkeypatch)
    assert _after(sm, run) is True and "NO TESTS WRITTEN" in logs[-1]


def test_a_gate_that_asked_for_a_change_still_gets_one(tmp_path, monkeypatch):
    sm, run, logs = _git_repo(tmp_path, True, monkeypatch)
    run.approvals["unit_testing"] = "rejected"
    assert _after(sm, run) is True


# ------------------------------------------------------------ the closing message
def test_stop_message_names_the_real_reason():
    run = RunState(feature_id="P", current_phase="validation", story="s", status="needs_input")
    run.halt_gate, run.halt_detail = HG.AC_CONFORMANCE, "AC-4 not met after 2 attempt(s)"
    text = "\n".join(RUN.stop_reason(run))
    assert "at 'validation'" in text and "AC-4 not met after 2" in text
    assert "CLARIFICATION" not in text and not RUN._is_open_question(run)


def test_open_questions_keep_their_own_message():
    run = RunState(feature_id="P", current_phase="context", story="s", status="needs_input")
    run.halt_gate = HG.CLARIFICATION
    assert RUN._is_open_question(run)
    run.status = "halted"
    assert not RUN._is_open_question(run)
