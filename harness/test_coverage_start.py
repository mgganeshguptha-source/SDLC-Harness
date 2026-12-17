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


# ------------------------------------- changed_lines + multi-module (OP014-39827)
# The story's class is in the SECOND module; the first module's report (found
# first) does not have it. 3 of 20 instrumented lines changed.
SVC = "app/b-service/src/main/java/com/x/api/ApiEndpointImpl.java"
_REP = "build/reports/jacoco/test/jacocoTestReport"


def _xml(pkg, name, lines):
    body = "".join(f"<line nr='{n}' mi='{0 if hit else 3}' ci='{3 if hit else 0}' mb='0' cb='0'/>"
                   for n, hit in lines)
    return (f"<?xml version='1.0' encoding='UTF-8'?><!DOCTYPE report PUBLIC "
            f"'-//JACOCO//DTD Report 1.1//EN' 'report.dtd'><report name='r'>"
            f"<package name='{pkg}'><sourcefile name='{name}'>{body}</sourcefile>"
            f"</package></report>")


def _multi(monkeypatch, scope="changed_lines", covered=(5,), xml=True) -> Path:
    root = Path(tempfile.mkdtemp())
    src = root / SVC
    src.parent.mkdir(parents=True)
    text = [f"line{i};" for i in range(1, 31)]
    src.write_text("\n".join(text) + "\n", encoding="utf-8")
    (root / ".gitignore").write_text("build/\n.harness/\nout/\n")

    def git(*a):
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *a],
                       cwd=root, check=True, capture_output=True)
    git("init", "-q", "-b", "base")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("update-ref", "refs/remotes/origin/base", "HEAD")
    for n in (10, 11, 20):
        text[n - 1] = "CHANGED;"
    src.write_text("\n".join(text) + "\n", encoding="utf-8")
    monkeypatch.setenv("HARNESS_BASE_BRANCH", "base")
    # What the coverage command "produces": copied from out/ into each module.
    out = root / "out"
    out.mkdir()
    svc = [(n, n in covered) for n in range(5, 25)]
    (out / "a.csv").write_text(f"{_HEADER}\ng,com.x.common,Common,0,0,0,0,0,9,0,0,0,0\n")
    (out / "b.csv").write_text(
        f"{_HEADER}\ng,com.x.api,ApiEndpointImpl,0,0,0,0,"
        f"{sum(not h for _, h in svc)},{sum(h for _, h in svc)},0,0,0,0\n")
    (out / "a.xml").write_text(_xml("com/x/common", "Common.java", [(1, True)]))
    (out / "b.xml").write_text(_xml("com/x/api", "ApiEndpointImpl.java", svc))
    cmd = " && ".join(
        f"mkdir -p app/{m}/build/reports/jacoco/test && cp out/{k}.csv app/{m}/{_REP}.csv"
        + (f" && cp out/{k}.xml app/{m}/{_REP}.xml" if xml else "")
        for k, m in (("a", "a-common"), ("b", "b-service")))
    (root / ".harness").mkdir()
    (root / ".harness/config.yaml").write_text(
        f"min_coverage: 0.90\ncoverage_metric: LINE\ncoverage_scope: {scope}\n"
        f"coverage_csv: {_REP}.csv\ntest_command: 'true'\ntest_filter: ''\n"
        f"pre_validation_command: ''\ncoverage_command: \"{cmd}\"\n", encoding="utf-8")
    return root


def _gate(root):
    from validation import run_validation
    return run_validation(root, root / ".harness", log=lambda *_: None, changed_files=[SVC])


def test_changed_lines_measured_from_the_module_that_has_the_class(monkeypatch):
    root = _multi(monkeypatch, covered=(5, 10))
    run = _run_state(changed_main_files=[SVC])
    _, log = _prepare(run, root)
    cs = run.coverage_start
    assert cs["measured"] and cs["basis"] == "changed_lines"
    assert (cs["covered"], cs["missed"]) == (1, 2)         # lines 10 / 11, 20 - not all 20
    assert "changed-lines LINE coverage now 33.3%" in log
    vr = _gate(root)                                       # the gate says the same
    assert (vr.coverage_covered, vr.coverage_missed) == (1, 2)


def test_changed_lines_prompt_names_the_lines_and_not_the_module(monkeypatch):
    root = _multi(monkeypatch)
    run = _run_state(changed_main_files=[SVC])
    _prepare(run, root)
    text = CS.prompt_block(run)
    assert "ONLY the production lines this story added or changed" in text
    assert f"{SVC}: 10-11, 20" in text
    assert "Do NOT write tests for methods or classes the story did not change" in text
    for wrong in ("whole module", "WHOLE of each", "every public method", "rest of each class"):
        assert wrong not in text
    run.coverage_attempts = 1                              # a loopback says the same
    text = CS.prompt_block(run)
    assert "ONLY the production lines" in text and "every public method" not in text


def test_changed_lines_without_xml_says_whole_class_like_the_gate(monkeypatch):
    root = _multi(monkeypatch, xml=False)
    run = _run_state(changed_main_files=[SVC])
    _, log = _prepare(run, root)
    assert run.coverage_start["basis"] == "changed" and "not measurable" in log
    assert run.coverage_start["pct"] == _gate(root).coverage_pct == 5.0
    assert "WHOLE of each production class" in CS.prompt_block(run)


def test_changed_scope_reads_every_module(monkeypatch):
    root = _multi(monkeypatch, scope="changed")
    run = _run_state(changed_main_files=[SVC])
    _prepare(run, root)
    assert run.coverage_start["pct"] == _gate(root).coverage_pct == 5.0
    assert run.coverage_start["per_file"][SVC] == 5.0


def test_failed_command_with_changed_lines_still_names_only_the_changed_lines(monkeypatch):
    root = _multi(monkeypatch)
    cfg = root / ".harness/config.yaml"
    good = cfg.read_text()
    cfg.write_text(good.split("coverage_command:")[0] + 'coverage_command: "exit 127"\n')
    for m in ("a-common", "b-service"):                    # reports of an earlier build
        d = root / f"app/{m}/build/reports/jacoco/test"
        d.mkdir(parents=True)
        (d / "jacocoTestReport.csv").write_text((root / "out/b.csv").read_text())
        (d / "jacocoTestReport.xml").write_text((root / "out/b.xml").read_text())
    run = _run_state(changed_main_files=[SVC])
    _prepare(run, root)
    assert run.coverage_start["measured"] is False         # no module's old report is read
    text = CS.prompt_block(run)
    assert "could not be measured" in text and "ONLY the production lines" in text
    # the command is fixed on the base branch, nothing else changed: measure again
    cfg.write_text(good)
    changed, _ = _prepare(run, root)
    assert changed and run.coverage_start["measured"] is True


def test_global_scope_text_unchanged():
    root = _repo()
    p = root / ".harness/config.yaml"
    p.write_text(p.read_text().replace("coverage_scope: changed", "coverage_scope: global"))
    run = _run_state()
    _prepare(run, root)
    assert run.coverage_start["basis"] == "global"
    assert "the whole module" in CS.prompt_block(run)


def test_prompt_from_an_older_run_state_without_basis():
    run = _run_state(coverage_start={"target": 90.0, "scope": "changed_lines",
                                     "measured": False, "note": "x", "files": [CHANGED]})
    assert "ONLY the production lines" in CS.prompt_block(run)


def test_line_ranges():
    assert CS._line_ranges({50, 51, 52, 60}) == "50-52, 60"
    assert CS._line_ranges(set()) == "" and CS._line_ranges(None) == ""
