"""
test_coverage_start.py — starting coverage and the target for the first
unit_testing pass in build mode (coverage_start.py).

No SDK, no Maven, no network: coverage_command is a shell line that writes a
JaCoCo CSV, and appends to a counter file so the tests can see whether the
harness ran it.

Run:  python -m pytest test_coverage_start.py -v
"""
import subprocess
import tempfile
from pathlib import Path

import coverage_start as CS
from phases import phase_by_id
from state import RunState

_HEADER = ("GROUP,PACKAGE,CLASS,INSTRUCTION_MISSED,INSTRUCTION_COVERED,BRANCH_MISSED,"
           "BRANCH_COVERED,LINE_MISSED,LINE_COVERED,COMPLEXITY_MISSED,COMPLEXITY_COVERED,"
           "METHOD_MISSED,METHOD_COVERED")
# OverlayUtil: 74 of 100 lines missed => 26.0%. Other: not changed by the story.
_ROWS = ("g,com.x.util,OverlayUtil,0,0,0,0,74,26,0,0,0,0\\n"
         "g,com.x.util,OverlayUtil.Inner,0,0,0,0,0,0,0,0,0,0\\n"
         "g,com.x.other,Other,0,0,0,0,0,50,0,0,0,0\\n")
CHANGED = "src/main/java/com/x/util/OverlayUtil.java"


def _cmd(root: Path) -> str:
    return (f"mkdir -p target/site/jacoco && echo run >> {root}/.ran && "
            f"printf '{_HEADER}\\n{_ROWS}' > target/site/jacoco/jacoco.csv")


def _repo(min_coverage="0.90", cmd=None, extra="") -> Path:
    root = Path(tempfile.mkdtemp())
    files = {
        CHANGED: "class OverlayUtil {}",
        "src/main/java/com/x/other/Other.java": "class Other {}",
        "src/test/java/com/x/util/OverlayUtilTest.java": "class OverlayUtilTest {}",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (root / ".harness").mkdir()
    command = _cmd(root) if cmd is None else cmd
    (root / ".harness" / "config.yaml").write_text(
        f"min_coverage: {min_coverage}\n"
        f"coverage_metric: LINE\n"
        f"coverage_scope: changed\n"
        f"coverage_command: \"{command}\"\n" + extra, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def _run_state(**kw) -> RunState:
    r = RunState(feature_id="OP-1", story="twins", current_phase="unit_testing")
    r.changed_main_files = [CHANGED]
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def _ran(root: Path) -> int:
    f = root / ".ran"
    return len(f.read_text().splitlines()) if f.exists() else 0


def _prepare(run, root):
    logs = []
    changed = CS.prepare(run, root, root / ".harness", log=logs.append)
    return changed, "\n".join(logs)


# ------------------------------------------------------------------ measure
def test_measures_changed_class_before_first_pass():
    root = _repo()
    run = _run_state()
    changed, log = _prepare(run, root)
    assert changed and _ran(root) == 1
    cs = run.coverage_start
    assert cs["measured"] is True
    assert cs["pct"] == 26.0                       # same rows the gate reads
    assert (cs["covered"], cs["missed"]) == (26, 74)
    assert cs["target"] == 90.0                    # 0.90 normalised as the gate does
    assert cs["per_file"][CHANGED] == 26.0
    assert "now 26.0%" in log and "target 90.0%" in log


def test_prompt_gives_target_start_and_whole_class_scope():
    root = _repo()
    run = _run_state()
    _prepare(run, root)
    text = CS.prompt_block(run)
    assert "COVERAGE GOAL" in text
    assert "90%" in text and "26.0%" in text
    assert "WHOLE of each production class" in text
    assert f"{CHANGED}: 26.0%" in text
    assert "about 64 percentage points" in text


def test_unit_testing_prompt_carries_the_block():
    import sdk_runner
    root = _repo()
    run = _run_state()
    _prepare(run, root)
    text = sdk_runner._phase_instruction(phase_by_id("unit_testing"), run, root)
    assert "COVERAGE GOAL" in text and "26.0%" in text


# ------------------------------------------------------------------ cost
def test_not_measured_again_when_code_and_tests_unchanged():
    root = _repo()
    run = _run_state()
    _prepare(run, root)
    changed, log = _prepare(run, root)
    assert not changed and _ran(root) == 1
    assert "reusing it" in log


def test_measured_again_after_tests_changed():
    root = _repo()
    run = _run_state()
    _prepare(run, root)
    (root / "src/test/java/com/x/util/OverlayUtilTest.java").write_text(
        "class OverlayUtilTest { void more() {} }", encoding="utf-8")
    changed, _ = _prepare(run, root)
    assert changed and _ran(root) == 2


def test_coverage_loopback_does_not_measure_and_prompt_points_to_feedback():
    root = _repo()
    run = _run_state()
    _prepare(run, root)
    run.coverage_attempts = 1
    (root / "src/test/java/com/x/util/OverlayUtilTest.java").write_text("changed")
    changed, log = _prepare(run, root)
    assert not changed and _ran(root) == 1
    assert "coverage loopback" in log
    text = CS.prompt_block(run)
    assert "COVERAGE GOAL" in text and "feedback above" in text
    assert "Measured NOW" not in text


# ------------------------------------------------------------------ skips
def test_gate_off_means_no_measurement_and_no_prompt():
    root = _repo(min_coverage="0")
    run = _run_state()
    changed, _ = _prepare(run, root)
    assert not changed and _ran(root) == 0
    assert CS.prompt_block(run) == ""


def test_runs_build_false_skips():
    root = _repo(extra="runs_build: false\n")
    run = _run_state()
    changed, log = _prepare(run, root)
    assert not changed and _ran(root) == 0 and "runs_build is false" in log


def test_no_changed_production_file_skips():
    root = _repo()
    run = _run_state(changed_main_files=[])
    changed, _ = _prepare(run, root)
    assert not changed and _ran(root) == 0


def test_unit_test_mode_is_left_to_its_own_measurement():
    root = _repo()
    run = _run_state(mode="unit-test")
    changed, _ = _prepare(run, root)
    assert not changed and _ran(root) == 0


# ------------------------------------------------------------------ failures
def test_no_report_is_stated_never_halts():
    root = _repo(cmd="echo no report; exit 1")
    run = _run_state()
    changed, log = _prepare(run, root)
    assert changed
    assert run.coverage_start["measured"] is False
    assert "no coverage report" in log
    text = CS.prompt_block(run)
    assert "could not be measured" in text and "90%" in text


def test_stale_report_is_not_read_as_today():
    root = _repo(cmd="echo build failed; exit 1")
    stale = root / "target/site/jacoco/jacoco.csv"
    stale.parent.mkdir(parents=True)
    stale.write_text(f"{_HEADER}\ng,com.x.util,OverlayUtil,0,0,0,0,0,100,0,0,0,0\n")
    run = _run_state()
    _prepare(run, root)
    assert run.coverage_start["measured"] is False
    assert not stale.exists()
