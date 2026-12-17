"""
test_ac_unverifiable_routing.py - backlog 27: an UNVERIFIABLE acceptance
criterion means "no evidence", not "wrong code", so it must never be sent to
coding (unless unverifiable_handling: loopback).

  NOT_MET                      -> coding (unchanged)
  UNVERIFIABLE, Resolve by TEST   -> unit_testing to add a test (once by default)
  UNVERIFIABLE, Resolve by MANUAL -> run continues; PR reviewer checklist
  unit_testing skipped            -> TEST ones go to the checklist too

Run:  python -m pytest harness/test_ac_unverifiable_routing.py -v
"""
import re
import tempfile
from pathlib import Path

import ac_validation as AV
import pr_evidence as PE
from config import HarnessConfig, _unverifiable_handling
from contracts import ExitCode
from state import RunState
from state_machine import StateMachine

CONTEXT = ("## Acceptance Criteria\n"
           "- AC-1: THE page SHALL disable Save until a member is chosen.\n"
           "- AC-2: THE first matching plan SHALL be shown.\n"
           "- AC-3: THE message SHALL display correctly at mobile widths.\n")

VALIDATION = """# Validation - PC-1

**VERDICT: INCONCLUSIVE**

### AC-1 — MET
THE page SHALL disable Save until a member is chosen.
**Evidence:** claim.component.html: Save has [disabled]="!form.member".
**Evidence type:** CODE-READ

### AC-2 — UNVERIFIABLE
THE first matching plan SHALL be shown.
**Why:** the stub returns one plan for every input.
**Would resolve it:** a component test with a stub returning two plans,
asserting the first is shown.
**Resolve by:** TEST

### AC-3 — UNVERIFIABLE
THE message SHALL display correctly at mobile widths.
**Why:** visual layout.
**Would resolve it:** open the page at 375 px and check the message is visible.
**Resolve by:** MANUAL
"""


def _vr(tmp, text):
    hd = Path(tmp) / ".harness"
    hd.mkdir(parents=True, exist_ok=True)
    (hd / "validation.md").write_text(text, encoding="utf-8")
    cd = Path(tmp) / ".github" / "story-context-files"
    cd.mkdir(parents=True, exist_ok=True)
    (cd / "ctx.md").write_text(CONTEXT, encoding="utf-8")
    return AV.scan_validation(Path(tmp), hd)


# ---------------------------------------------------------------- parsing
def test_resolve_by_and_evidence_type_are_parsed(tmp_path):
    v = _vr(tmp_path, VALIDATION)
    assert v.verdict == "INCONCLUSIVE"
    assert v.met == ["AC-1"] and v.code_read == ["AC-1"]
    assert v.unverifiable_test == ["AC-2"] and v.unverifiable_manual == ["AC-3"]
    assert v.details["AC-2"]["criterion"] == "THE first matching plan SHALL be shown."
    assert "stub returning two plans" in v.details["AC-2"]["would_resolve"]
    assert v.details["AC-3"]["resolve_by"] == "MANUAL"


def test_missing_resolve_by_reads_as_manual(tmp_path):
    v = _vr(tmp_path, VALIDATION.replace("**Resolve by:** TEST\n", ""))
    assert v.unverifiable_test == [] and v.unverifiable_manual == ["AC-2", "AC-3"]
    assert v.details["AC-2"]["resolve_by"].startswith("MANUAL (no Resolve by")


# ---------------------------------------------------------------- config
def test_handling_explicit_value_wins():
    assert _unverifiable_handling({"unverifiable_handling": "checklist",
                                   "halt_on_inconclusive": True}) == "checklist"


def test_handling_unknown_value_falls_back_to_default():
    assert _unverifiable_handling({"unverifiable_handling": "bogus"}) == "test_then_checklist"


def test_handling_legacy_key_keeps_old_meaning():
    assert _unverifiable_handling({"halt_on_inconclusive": True}) == "loopback"
    assert _unverifiable_handling({"halt_on_inconclusive": False}) == "checklist"
    assert _unverifiable_handling({}) == "test_then_checklist"


# ---------------------------------------------------------------- PR checklist
def test_checklist_lists_every_remaining_unverifiable(tmp_path):
    lines = PE.checklist_lines(_vr(tmp_path, VALIDATION))
    body = "\n".join(lines)
    assert lines[0] == PE.CHECKLIST_START and PE.CHECKLIST_END in lines
    assert "- [ ] **AC-2**: THE first matching plan SHALL be shown." in body
    assert "How to check: open the page at 375 px" in body
    assert "**AC-1**" not in body                     # MET is not on the checklist


def test_no_checklist_when_everything_verified(tmp_path):
    ok = re.sub(r"— UNVERIFIABLE", "— MET", VALIDATION).replace("INCONCLUSIVE", "PASS")
    assert PE.checklist_lines(_vr(tmp_path, ok)) == []


# ---------------------------------------------------------------- routing
class _Exec:
    """Writes the given validation.md when the validation phase runs."""

    def __init__(self, validation):
        self.validation = validation
        self.calls = []
        self.feedback = {}
        self.repo_root = None

    def run_phase(self, phase, run):
        self.calls.append(phase.id)
        self.feedback.setdefault(phase.id, run.last_feedback or "")
        if phase.id == "validation":
            (self.repo_root / ".harness" / "validation.md").write_text(
                self.validation, encoding="utf-8")
        return ExitCode.OK


def _gate(validation, config_yaml, **run_kw):
    """Run from the validation phase onward. Returns (run, phases called).
    The first call is always 'validation'; calls[1] shows where the AC gate sent
    the work. The build validator always passes, so nothing shells out."""
    d = tempfile.mkdtemp()
    root = Path(d)
    hd = root / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("ac_gate: blocking\nmax_phase_runs: 5\n" + config_yaml,
                                    encoding="utf-8")
    cd = root / ".github" / "story-context-files"
    cd.mkdir(parents=True)
    (cd / "ctx.md").write_text(CONTEXT, encoding="utf-8")
    ex = _Exec(validation)
    ex.repo_root = root
    sm = StateMachine(ex, hd, repo_root=root, log=lambda *a: None,
                      validator=lambda *a: _PassVR())
    run = RunState(feature_id="PC-1", current_phase="validation",
                   story="s\n**Requires a new or changed contract from:** None", **run_kw)
    run = sm.run_until_pause(run)
    _gate.last_feedback = ex.feedback
    return run, ex.calls


class _PassVR:
    passed, summary, exit_code, output_tail, failure_kind = True, "FAKE", 0, "", None


def _after_gate(calls):
    assert calls[0] == "validation"
    return calls[1] if len(calls) > 1 else None


def test_not_met_still_goes_to_coding():
    nm = VALIDATION.replace("### AC-1 — MET", "### AC-1 — NOT_MET")
    run, calls = _gate(nm, "")
    assert _after_gate(calls) == "coding"
    assert run.ac_attempts >= 1 and run.ac_test_attempts == 0


def test_unverifiable_test_goes_to_unit_testing_not_coding():
    run, calls = _gate(VALIDATION, "")
    assert _after_gate(calls) == "unit_testing"
    assert "coding" not in calls
    assert run.ac_test_attempts == 1 and run.ac_attempts == 0


def test_unit_testing_feedback_names_only_test_criteria():
    _gate(VALIDATION, "")
    fb = _gate.last_feedback["unit_testing"]
    assert "AC EVIDENCE MISSING" in fb and "Do NOT change production code" in fb
    assert "AC-2" in fb and "stub returning two plans" in fb
    assert "AC-3" not in fb                          # MANUAL goes to the checklist


def test_coding_feedback_omits_unverifiable():
    nm = VALIDATION.replace("### AC-1 — MET", "### AC-1 — NOT_MET")
    _gate(nm, "")
    fb = _gate.last_feedback["coding"]
    assert "AC-1: acceptance criterion NOT MET" in fb
    assert "AC-2" not in fb and "AC-3" not in fb


def test_unverifiable_after_test_attempt_goes_to_checklist():
    run, calls = _gate(VALIDATION, "", ac_test_attempts=1)
    assert _after_gate(calls) not in ("coding", "unit_testing")
    assert run.status != "needs_input"


def test_unverifiable_when_unit_testing_skipped_goes_to_checklist():
    run, calls = _gate(VALIDATION, "skip_phases: [unit_testing]\n")
    assert _after_gate(calls) not in ("coding", "unit_testing")
    assert run.status != "needs_input" and run.ac_test_attempts == 0


def test_checklist_mode_never_loops():
    run, calls = _gate(VALIDATION, "unverifiable_handling: checklist\n")
    assert _after_gate(calls) not in ("coding", "unit_testing")
    assert run.status != "needs_input"


def test_manual_only_continues():
    manual = VALIDATION.replace("**Resolve by:** TEST", "**Resolve by:** MANUAL")
    run, calls = _gate(manual, "")
    assert _after_gate(calls) not in ("coding", "unit_testing")
    assert run.status != "needs_input"


def test_legacy_loopback_sends_unverifiable_to_coding():
    run, calls = _gate(VALIDATION, "halt_on_inconclusive: true\n")
    assert _after_gate(calls) == "coding"
    assert run.ac_attempts >= 1
