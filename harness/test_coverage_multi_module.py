"""
test_coverage_multi_module.py - changed-class coverage across per-module JaCoCo
reports, and the AI-credit estimate in the run log.

OP014-41576 (dx_mpa-harness, Gradle, 2026-12-09): the change was in mpa-data,
the coverage command wrote one jacocoTestReport.csv per module, and the harness
read only the shallowest one (mpa-common). OverlayUtil was not in it, so the
gate reported COVERAGE UNREADABLE and looped to unit_testing until
PHASE_RUN_CAP.

Run:  python -m pytest harness/test_coverage_multi_module.py -v
"""
from pathlib import Path

import run as RUN
from config import HarnessConfig
from validation import _parse_changed_coverage_multi, environment_hint

HDR = ("GROUP,PACKAGE,CLASS,INSTRUCTION_MISSED,INSTRUCTION_COVERED,BRANCH_MISSED,"
       "BRANCH_COVERED,LINE_MISSED,LINE_COVERED,COMPLEXITY_MISSED,COMPLEXITY_COVERED,"
       "METHOD_MISSED,METHOD_COVERED\n")
REPORT = "build/reports/jacoco/test/jacocoTestReport.csv"
CHANGED = ["mpa-app/mpa-data/src/main/java/com/bcbsm/mpa/util/OverlayUtil.java"]


def _row(pkg, cls, line_missed, line_covered):
    return f"g,{pkg},{cls},0,0,0,0,{line_missed},{line_covered},0,0,0,0\n"


def _gradle_repo(tmp_path, with_data=True):
    common = tmp_path / "mpa-app" / "mpa-common" / REPORT
    common.parent.mkdir(parents=True)
    common.write_text(HDR + _row("com.bcbsm.mpa.common", "Helper", 1, 9))
    if with_data:
        data = tmp_path / "mpa-app" / "mpa-data" / REPORT
        data.parent.mkdir(parents=True)
        data.write_text(HDR + _row("com.bcbsm.mpa.util", "OverlayUtil", 2, 8)
                        + _row("com.bcbsm.mpa.util", "OverlayUtil.Inner", 0, 10))
    return HarnessConfig(coverage_csv=REPORT)


def test_candidates_include_every_module_report(tmp_path):
    cfg = _gradle_repo(tmp_path)
    names = [str(p.relative_to(tmp_path)) for p in cfg.coverage_csv_candidates(tmp_path)]
    assert any("mpa-common" in n for n in names) and any("mpa-data" in n for n in names)


def test_changed_class_found_in_its_own_module_report(tmp_path):
    cfg = _gradle_repo(tmp_path)
    pct, cov, miss, measured, missing, used = _parse_changed_coverage_multi(
        cfg.coverage_csv_candidates(tmp_path), "LINE", CHANGED)
    assert (cov, miss) == (18, 2) and round(pct, 1) == 90.0
    assert missing == [] and len(used) == 1 and "mpa-data" in str(used[0])
    assert "com.bcbsm.mpa.util.OverlayUtil.Inner" in measured


def test_class_in_no_report_is_reported_missing(tmp_path):
    cfg = _gradle_repo(tmp_path, with_data=False)
    pct, _c, _m, measured, missing, used = _parse_changed_coverage_multi(
        cfg.coverage_csv_candidates(tmp_path), "LINE", CHANGED)
    assert pct is None and measured == [] and used == []
    assert missing == ["com.bcbsm.mpa.util.OverlayUtil"]


def test_explicit_full_path_still_read_first(tmp_path):
    _gradle_repo(tmp_path)
    cfg = HarnessConfig(coverage_csv="mpa-app/mpa-data/" + REPORT)
    first = cfg.coverage_csv_candidates(tmp_path)[0]
    assert "mpa-data" in str(first)


def test_missing_class_has_its_own_hint():
    h = environment_hint("coverage_class_missing")
    assert "New tests cannot fix this" in h and "coverage_csv" in h


# ---------------------------------------------------------------- AI credits
def test_credit_estimate_default_rate():
    lines = RUN._credit_estimate_lines(758_423_570_000, 758_423_570_000, 1e9)
    text = "\n".join(lines)
    assert "ESTIMATED AI CREDITS THIS RUN:  758.42  AI credits  (~$7.58 USD)" in text
    assert "1 AI credit = $0.01" in text
    assert "ESTIMATE ONLY" in text and "billing report" in text
    assert "ALL RUNS" not in text                     # same as this run: not repeated


def test_credit_estimate_shows_all_runs_after_resume():
    text = "\n".join(RUN._credit_estimate_lines(2e9, 5e9, 1e9))
    assert "THIS RUN:  2.00  AI credits  (~$0.02 USD)" in text
    assert "incl. resumes):  5.00  AI credits  (~$0.05 USD)" in text


def test_usd_rate_zero_shows_credits_only():
    text = "\n".join(RUN._credit_estimate_lines(2e9, 2e9, 1e9, 0))
    assert "THIS RUN:  2.00  AI credits" in text and "USD" not in text.split("\n")[2]


def test_no_estimate_without_nano_aiu_or_with_rate_zero():
    assert RUN._credit_estimate_lines(None, None, 1e9) == []
    assert RUN._credit_estimate_lines(5e9, 5e9, 0) == []


def test_rate_is_configurable(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("nano_aiu_per_credit: 500000000\n")
    assert HarnessConfig.load(hd).nano_aiu_per_credit == 5e8
    assert HarnessConfig.load(tmp_path / "none").nano_aiu_per_credit == 1e9
    assert HarnessConfig.load(tmp_path / "none").usd_per_ai_credit == 0.01
