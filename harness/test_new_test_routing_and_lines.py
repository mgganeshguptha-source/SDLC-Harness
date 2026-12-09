"""
test_new_test_routing_and_lines.py - OP014-41576 follow-ups (2026-12-09).

1. Gradle failing-test lines are parsed ("Class > method() FAILED").
2. When every failing test METHOD was added by this run, the red build goes to
   the test side on every retry and never to coding; when the budget runs out
   the run halts for a person. A pre-existing test going red is not covered.
3. unit_testing may read source files in the repository (not secrets).
4. SCOPE is a blocking review class.
5. coverage_scope: changed_lines measures only the lines this run changed.

Run:  python -m pytest harness/test_new_test_routing_and_lines.py -v
"""
import subprocess
import tempfile
from pathlib import Path

import handoff as HO
import review as RV
import sdk_runner as SR
import state_machine as SM
import validation as V
from test_state_machine import ScriptedExecutor, _hd, _new_run, _sm

GRADLE_OUT = """
OverlayUtilTest > detectOverlay_twinsLayan_assignsIds() FAILED
OverlayUtilTest > detectOverlay_threeDemographics(long) > com.bcbsm.mpa.util.OverlayUtilTest.detectOverlay_threeDemographics(long)[1] FAILED
> Task :mpa-data:test FAILED
46 tests completed, 2 failed
"""


# ------------------------------------------------------------------ 1. Gradle
def test_gradle_failing_lines_are_parsed():
    assert SM._failing_test_classes(GRADLE_OUT) == ["OverlayUtilTest"]
    assert SM._failing_test_methods(GRADLE_OUT) == [
        "OverlayUtilTest.detectOverlay_threeDemographics",
        "OverlayUtilTest.detectOverlay_twinsLayan_assignsIds"]


def test_maven_summary_still_parsed():
    out = "[ERROR]   OwnerTest.fullName:42 expected:<a> but was:<b>\n"
    assert SM._failing_test_methods(out) == ["OwnerTest.fullName"]


# --------------------------------------------- 2a. which failing tests are new
def _git(repo, *a):
    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)


def _repo(tmp_path):
    r = tmp_path / "r"
    t = r / "mod/src/test/java/x/OverlayUtilTest.java"
    t.parent.mkdir(parents=True)
    t.write_text("class OverlayUtilTest {\n  void oldTest() {}\n}\n")
    o = r / "mod/src/test/java/x/OtherTest.java"
    o.write_text("class OtherTest {\n  void otherOld() {}\n}\n")
    _git(r, "init", "-q", "-b", "base")
    _git(r, "-c", "user.email=a@b", "-c", "user.name=a", "add", "-A")
    _git(r, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "base")
    _git(r, "checkout", "-qb", "feature")
    t.write_text("class OverlayUtilTest {\n  void oldTest() {}\n  void newTest() {}\n}\n")
    return r


def test_only_new_methods_failing(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    assert SM._failing_tests_all_new(r, ["OverlayUtilTest.newTest"]) is True


def test_pre_existing_method_failing_is_not_new(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    assert SM._failing_tests_all_new(
        r, ["OverlayUtilTest.newTest", "OverlayUtilTest.oldTest"]) is False


def test_failing_test_in_untouched_class_is_not_new(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    assert SM._failing_tests_all_new(r, ["OtherTest.otherOld"]) is False


def test_new_test_file_counts_as_new(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    n = r / "mod/src/test/java/x/BrandNewTest.java"
    n.write_text("class BrandNewTest { void a() {} }\n")
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    assert SM._failing_tests_all_new(r, ["BrandNewTest.a"]) is True


def test_unknown_base_is_not_new(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "")
    assert SM._failing_tests_all_new(r, ["OverlayUtilTest.newTest"]) is False


# ------------------------------------------------ 2b. routing in the machine
class _RedVR:
    passed, summary, exit_code, failure_kind = False, "FAKE", 1, "test"
    output_tail = GRADLE_OUT


def _drive_red(monkeypatch, all_new: bool, retries=3):
    import re
    from state_machine import StateMachine
    monkeypatch.setattr(SM, "_failing_tests_all_new", lambda *a, **k: all_new)
    d = tempfile.mkdtemp()
    hd = _hd(d)
    (hd / "config.yaml").write_text(
        f"validation_loopback_phase: coding\ntest_failure_loopback_phase: unit_testing\n"
        f"max_build_test_fix_retries: {retries}\nmax_phase_runs: 20\n", encoding="utf-8")
    ex = ScriptedExecutor()
    ex.repo_root = hd.parent
    logs = []
    sm = StateMachine(ex, hd, repo_root=hd.parent, log=lambda *a: logs.append(" ".join(map(str, a))),
                      validator=lambda *a: _RedVR())
    run = _new_run()
    for _ in range(120):
        run = sm.run_until_pause(run)
        if run.status == "awaiting_approval":
            run = sm.resolve_gate(run, approved=True)
        elif run.status in ("done", "halted", "needs_input"):
            break
    loopbacks = [m.group(1) for ln in logs
                 for m in [re.search(r"VALIDATION_FAILED \(.*?\) .*looping back to '(\w+)'", ln)] if m]
    return run, loopbacks


def test_new_tests_red_never_go_to_coding(monkeypatch):
    run, loopbacks = _drive_red(monkeypatch, all_new=True)
    assert loopbacks and all(p == "unit_testing" for p in loopbacks), loopbacks
    assert run.status == "halted"
    assert "tests written by this run still failing" in (run.halt_detail or "")


def test_existing_test_red_still_alternates(monkeypatch):
    run, loopbacks = _drive_red(monkeypatch, all_new=False)
    assert "coding" in loopbacks, loopbacks


# ------------------------------------------------- 3. unit_testing may read
def test_unit_testing_may_read_source_but_not_secrets(tmp_path):
    ok = SR._source_readable_for_tests
    assert ok("mod/src/main/java/x/OverlayUtil.java", tmp_path)
    assert ok(str(tmp_path / "mod/build/generated/x/Member.java"), tmp_path)
    assert not ok(".env", tmp_path)
    assert not ok("config/server.pem", tmp_path)
    assert not ok(".git/config", tmp_path)
    assert not ok("node_modules/a/index.js", tmp_path)
    assert not ok("/etc/passwd", tmp_path)
    assert not ok("../outside.java", tmp_path)


# ------------------------------------------------------- 4. SCOPE blocks
def test_scope_is_a_blocking_class():
    assert "SCOPE" in RV._BLOCKING_CLASSES
    assert RV._CLASS_ALIASES["UNPLANNED"] == "SCOPE"


# --------------------------------------------------- 5. changed-lines coverage
XML = """<?xml version="1.0"?>
<report name="r"><package name="com/x/util"><sourcefile name="OverlayUtil.java">
<line nr="1" mi="0" ci="0" mb="0" cb="0"/>
<line nr="3" mi="0" ci="4" mb="0" cb="0"/>
<line nr="4" mi="5" ci="0" mb="2" cb="0"/>
<line nr="10" mi="5" ci="0" mb="0" cb="0"/>
<line nr="11" mi="0" ci="2" mb="1" cb="1"/>
</sourcefile></package></report>
"""
REL = "mod/src/main/java/com/x/util/OverlayUtil.java"


def _lines_repo(tmp_path, changed):
    r = tmp_path / "r"
    f = r / REL
    f.parent.mkdir(parents=True)
    f.write_text("".join(f"line{i}\n" for i in range(1, 13)))
    _git(r, "init", "-q", "-b", "base")
    _git(r, "-c", "user.email=a@b", "-c", "user.name=a", "add", "-A")
    _git(r, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "base")
    _git(r, "checkout", "-qb", "feature")
    lines = f.read_text().splitlines()
    for n in changed:
        lines[n - 1] = f"CHANGED{n}"
    f.write_text("\n".join(lines) + "\n")
    rep = r / "mod/build/reports/jacoco/test"
    rep.mkdir(parents=True)
    (rep / "jacocoTestReport.csv").write_text("x")
    (rep / "jacocoTestReport.xml").write_text(XML)
    return r, rep / "jacocoTestReport.csv"


def test_changed_lines_coverage_counts_only_changed_instrumented_lines(tmp_path, monkeypatch):
    r, csv = _lines_repo(tmp_path, changed=[1, 3, 4])   # line 1 not instrumented
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    pct, cov, miss, measured, note = V._parse_changed_lines_coverage(
        V._jacoco_xml_candidates([csv]), "LINE", r, [REL])
    assert note == "" and (cov, miss) == (1, 1) and pct == 50.0
    assert measured == ["OverlayUtil.java: 2 changed line(s) measured"]


def test_untouched_lines_do_not_count(tmp_path, monkeypatch):
    r, csv = _lines_repo(tmp_path, changed=[3])          # 10 and 4 are uncovered
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    pct, *_ = V._parse_changed_lines_coverage(
        V._jacoco_xml_candidates([csv]), "LINE", r, [REL])
    assert pct == 100.0


def test_branch_metric_on_changed_lines(tmp_path, monkeypatch):
    r, csv = _lines_repo(tmp_path, changed=[4, 11])
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    pct, cov, miss, *_ = V._parse_changed_lines_coverage(
        V._jacoco_xml_candidates([csv]), "BRANCH", r, [REL])
    assert (cov, miss) == (1, 3)


def test_no_xml_is_reported_so_caller_falls_back(tmp_path, monkeypatch):
    r, csv = _lines_repo(tmp_path, changed=[3])
    (csv.parent / "jacocoTestReport.xml").unlink()
    monkeypatch.setattr(HO, "base_ref_from_env", lambda: "base")
    pct, *_, note = V._parse_changed_lines_coverage(
        V._jacoco_xml_candidates([csv]), "LINE", r, [REL])
    assert pct is None and "no JaCoCo XML" in note


def test_maven_layout_xml_is_found(tmp_path):
    d = tmp_path / "target/site/jacoco"
    d.mkdir(parents=True)
    (d / "jacoco.csv").write_text("x")
    (d / "jacoco.xml").write_text(XML)
    assert V._jacoco_xml_candidates([d / "jacoco.csv"]) == [d / "jacoco.xml"]
