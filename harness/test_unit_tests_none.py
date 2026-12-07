"""
test_unit_tests_none.py — `unit_tests: none` for a repo with no unit-test set-up.

Proves:
  - the setting is read (default "required"); "none" skips unit_testing and
    turns the coverage gate off;
  - test-framework classes are recognised and dropped from the External
    Classes halt, other unknown classes still halt;
  - a plan that lists only Mockito as UNKNOWN reaches coding with the setting,
    and stops without it (OP014-41576);
  - the planning, coding and review prompts carry the override; other phases
    and repos without the setting do not;
  - PR Evidence says no unit tests were written; unit-test mode is refused.

Run:  python -m pytest test_unit_tests_none.py -v
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

import unit_tests_none as UTN
from config import HarnessConfig
from test_state_machine import _ARTIFACTS, ScriptedExecutor, _drive, _new_run, _sm

MOCKITO_PLAN = """# Plan

## External Classes
| Class or import | Source | Evidence |
|-----------------|--------|----------|
| `org.mockito.*` | UNKNOWN | Required by the story's test constraint; no Mockito declaration found |
| `org.junit.jupiter.api.Test` | UNKNOWN | no JUnit in the Gradle build |
| `com.bcbsm.mpa.util.OverlayUtil` | REPO | mpa-data |

## Impacted Files
| ID | Path | Role |
"""


def _cfg(tmp_path: Path, text: str) -> HarnessConfig:
    hd = tmp_path / ".harness"
    hd.mkdir(exist_ok=True)
    (hd / "config.yaml").write_text(text, encoding="utf-8")
    return HarnessConfig.load(hd, repo_root=tmp_path)


# ---------------------------------------------------------------- config
def test_default_is_required_and_changes_nothing(tmp_path: Path):
    c = _cfg(tmp_path, "min_coverage: 80\n")
    assert c.unit_tests == "required" and not UTN.is_none(c)
    assert "unit_testing" not in c.skip_phases and c.min_coverage == 80


def test_none_skips_unit_testing_and_coverage(tmp_path: Path):
    c = _cfg(tmp_path, "unit_tests: None\nmin_coverage: 80\n")
    assert c.unit_tests == "none" and UTN.is_none(c)
    assert c.skip_phases == ["unit_testing"] and c.min_coverage == 0.0
    # Already listed: not duplicated. Unknown value: treated as required.
    c = _cfg(tmp_path, "unit_tests: none\nskip_phases: [unit_testing]\n")
    assert c.skip_phases == ["unit_testing"]
    assert _cfg(tmp_path, "unit_tests: sometimes\n").unit_tests == "required"


# ---------------------------------------------------------------- classes
@pytest.mark.parametrize("name", [
    "org.mockito.*", "`org.mockito.Mockito`", "Mockito (org.mockito)",
    "org.junit.jupiter.api.Test", "junit.framework.TestCase", "reactor.test.StepVerifier",
    "org.springframework.boot.test.context.SpringBootTest", "org.assertj.core.api.Assertions",
    "@angular/core/testing", "Mockito"])
def test_test_framework_names(name):
    assert UTN.is_test_framework(name)


@pytest.mark.parametrize("name", [
    "org.apache.cxf.jaxws.JaxWsProxyFactoryBean", "com.bcbsm.mpa.data.Person",
    "org.springframework.web.reactive.function.client.WebClient", "com.x.TestimonialService",
    "org.junitx.Other"])
def test_other_names_are_not_test_frameworks(name):
    assert not UTN.is_test_framework(name)


def test_split_external():
    rows = [SimpleNamespace(name="org.mockito.*"), SimpleNamespace(name="com.x.Client")]
    kept, dropped = UTN.split_external(rows)
    assert [c.name for c in kept] == ["com.x.Client"]
    assert [c.name for c in dropped] == ["org.mockito.*"]


# ---------------------------------------------------------------- end to end
def _run_with_plan(tmp_path: Path, monkeypatch, config_text: str, plan: str):
    hd = tmp_path / ".harness"
    hd.mkdir(exist_ok=True)
    (hd / "config.yaml").write_text(config_text, encoding="utf-8")
    monkeypatch.setitem(_ARTIFACTS, ".harness/prompt-steps.md", plan)
    ex = ScriptedExecutor()
    run = _drive(_sm(ex, hd), _new_run())
    return ex, run


def test_mockito_row_halts_without_the_setting(tmp_path: Path, monkeypatch):
    ex, run = _run_with_plan(tmp_path, monkeypatch, "{}\n", MOCKITO_PLAN)
    assert run.status == "halted" and run.halt_gate == "manual_change_required"
    assert "coding" not in ex.calls


def test_mockito_row_is_ignored_with_unit_tests_none(tmp_path: Path, monkeypatch):
    ex, run = _run_with_plan(tmp_path, monkeypatch, "unit_tests: none\n", MOCKITO_PLAN)
    assert "coding" in ex.calls
    assert "unit_testing" not in ex.calls                       # skipped by config


def test_other_unknown_classes_still_halt(tmp_path: Path, monkeypatch):
    plan = MOCKITO_PLAN.replace("| `com.bcbsm.mpa.util.OverlayUtil` | REPO |",
                                "| `com.x.GetAccumRequest` | UNKNOWN |")
    ex, run = _run_with_plan(tmp_path, monkeypatch, "unit_tests: none\n", plan)
    assert run.status == "halted" and run.halt_gate == "manual_change_required"
    assert "com.x.GetAccumRequest" in run.last_feedback
    assert "org.mockito" not in run.halt_detail


# ---------------------------------------------------------------- prompts
def test_prompts_carry_the_override(tmp_path: Path):
    from phases import phase_by_id
    from sdk_runner import _phase_instruction
    from state import RunState
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("unit_tests: none\n", encoding="utf-8")
    run = RunState(feature_id="PC-1", story="Fix it\n**Requires a new or changed contract from:** None",
                   current_phase="context")
    for pid in ("context", "prompt_steps", "coding", "code_review"):
        assert "REPO TEST SET-UP: NONE" in _phase_instruction(phase_by_id(pid), run, tmp_path), pid
    assert "REPO TEST SET-UP: NONE" not in _phase_instruction(phase_by_id("raise_pr"), run, tmp_path)
    (hd / "config.yaml").write_text("{}\n", encoding="utf-8")
    assert "REPO TEST SET-UP" not in _phase_instruction(phase_by_id("prompt_steps"), run, tmp_path)


# ---------------------------------------------------------------- PR, unit-test mode
def test_pr_evidence_says_no_tests(tmp_path: Path):
    import pr_evidence as PE
    from state import RunState
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("unit_tests: none\nruns_build: false\n", encoding="utf-8")
    body = "\n".join(PE.evidence_lines(tmp_path, RunState(feature_id="PC-1", story="x",
                                                          current_phase="raise_pr")))
    assert "**Unit tests:** none written" in body


def test_unit_test_mode_is_refused(tmp_path: Path):
    import run as R
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("unit_tests: none\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        R._init_unit_test(SimpleNamespace(test_targets="", feature="PC-1"), tmp_path, hd)
    assert e.value.code == 1
