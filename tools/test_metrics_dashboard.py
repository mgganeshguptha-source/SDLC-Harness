"""Tests for tools/metrics_dashboard.py: tag file, work types, page build.

Run from the repo root:  python -m pytest tools/test_metrics_dashboard.py -q
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metrics_dashboard as md  # noqa: E402


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


# ---- work type ----------------------------------------------------------------

def test_work_type_from_mode_and_kind():
    assert md.work_type({"mode": "build"}) == "build"
    assert md.work_type({}) == "build"
    assert md.work_type({"mode": "unit-test"}) == "unit_test"
    assert md.work_type({"mode": "analysis", "analysis_kind": "bug"}) == "bug_analysis"
    assert md.work_type({"mode": "analysis", "analysis_kind": "story"}) == "story_analysis"


def test_old_analysis_records_count_as_bug_analysis():
    assert md.work_type({"mode": "analysis"}) == "bug_analysis"


# ---- tag file -----------------------------------------------------------------

HEADER = ("story,type,sprint,release_month,manual_effort_hours,dev_hours_with_harness,"
          "issues_found_in_pr_review,defects_found_later\n")


def test_tags_read_with_types_hours_and_blanks(tmp_path):
    path = _write(tmp_path, "tags.csv", HEADER +
                  "OP-1,bug_analysis,Sprint 24,Dec 2026,24 hrs,3,,\n"
                  "OP-1,Build,Sprint 25,Dec 2026,16,4,1,0\n")
    rows, problems = md.load_tags(path)
    assert problems == []
    assert [(r["story"], r["type"]) for r in rows] == [("OP-1", "bug_analysis"), ("OP-1", "build")]
    first = rows[0]
    assert first["sprint"] == "Sprint 24" and first["release"] == "Dec 2026"
    assert first["manual_effort_hours"] == 24.0 and first["dev_hours_with_harness"] == 3.0
    assert first["issues_found_in_pr_review"] is None  # blank stays blank, never 0
    assert rows[1]["defects_found_later"] == 0.0


def test_release_column_alias_and_header_case(tmp_path):
    path = _write(tmp_path, "tags.csv",
                  "Story,Type,Sprint,Release\nOP-2,unit testing,S1,Jan 2027\n")
    rows, problems = md.load_tags(path)
    assert problems == []
    assert rows[0]["type"] == "unit_test" and rows[0]["release"] == "Jan 2027"


def test_bad_rows_are_reported_not_fatal(tmp_path):
    path = _write(tmp_path, "tags.csv", HEADER +
                  "OP-3,refactor,S1,Dec 2026,5,,,\n"
                  "OP-4,build,S1,Dec 2026,lots,,,\n"
                  "OP-4,build,S2,Dec 2026,8,,,\n")
    rows, problems = md.load_tags(path)
    assert len(rows) == 1 and rows[0]["story"] == "OP-4"
    assert rows[0]["manual_effort_hours"] is None
    assert any("unknown type" in p for p in problems)
    assert any("not a number" in p for p in problems)
    assert any("appears twice" in p for p in problems)


def test_tag_file_without_required_columns(tmp_path):
    path = _write(tmp_path, "tags.csv", "id,sprint\nOP-5,S1\n")
    rows, problems = md.load_tags(path)
    assert rows == [] and problems


# ---- page build ---------------------------------------------------------------

def _metrics(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    rec = {
        "schema_version": 17, "repo": "BCBSM/svc", "feature_id": "OP-1", "run_id": "1",
        "started_at": "2026-12-15T14:19:00Z", "status": "done", "mode": "analysis",
        "analysis_kind": "bug", "duration_sec": 400, "nano_aiu_total": 3e11,
        "tokens_bug_analysis": 10, "nano_aiu_bug_analysis": 3e11,
        "est_ai_credits_total": 300.0, "est_usd_total": 3.0,
        "est_nano_aiu_per_credit": 1e9, "est_usd_per_ai_credit": 0.01,
    }
    (folder / "r1.json").write_text(json.dumps(rec), encoding="utf-8")
    return str(folder)


def test_page_embeds_tags_rate_and_work_type(tmp_path):
    folder = _metrics(tmp_path)
    tags = _write(tmp_path, "tags.csv", HEADER + "OP-1,bug_analysis,Sprint 24,Dec 2026,24,3,,\n")
    out = str(tmp_path / "out.html")
    assert md.main([folder, "-o", out, "--tags", tags, "--blended-rate", "50"]) == 0
    html = open(out, encoding="utf-8").read()
    assert '"wt": "bug_analysis"' in html
    assert '"sprint": "Sprint 24"' in html
    assert '"rate": 50.0' in html
    assert 'id="tabValue"' in html and 'id="fSprint"' in html


def test_page_builds_without_a_tag_file(tmp_path):
    folder = _metrics(tmp_path)
    out = str(tmp_path / "out.html")
    assert md.main([folder, "-o", out, "--tags", str(tmp_path / "missing.csv")]) == 0
    html = open(out, encoding="utf-8").read()
    assert "tag file not found" in html


def test_page_has_the_trend_tab(tmp_path):
    folder = _metrics(tmp_path)
    out = str(tmp_path / "out.html")
    assert md.main([folder, "-o", out]) == 0
    html = open(out, encoding="utf-8").read()
    assert 'id="tabTrend"' in html and 'id="tabBtnTrend"' in html
    assert "Not enough data to show a trend" in html
