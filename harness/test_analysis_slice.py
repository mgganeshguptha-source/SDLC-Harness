"""
test_analysis_slice.py — a build run from an approved multi-repo analysis gives
the model only THIS repo's part (analysis_slice.py); the harness's checks keep
the full document.

Run:  python -m pytest test_analysis_slice.py -v
"""
import re
from pathlib import Path

import pytest

import analysis_slice as SL
import release_scope as RS
from state import RunState

FE = "acme/dx_mpa_responsive"
BE = "acme/dx_mpa"

DOC = (
    "# Story analysis — OP014-38525\n\n"
    "<!-- harness:analysed-source:begin -->\n> - Repository: acme/dx_mpa_responsive\n"
    "<!-- harness:analysed-source:end -->\n"
    "<!-- harness:release-scope:begin -->\n## Release scope check\n\n"
    f"<!-- harness:fix-repos: {BE}, {FE} -->\n"
    f"<!-- harness:analysed-repo: {FE} -->\n"
    "| Repository | File | Decision |\n|---|---|---|\n"
    f"| {BE} | `src/X.java` | Approve |\n"
    "<!-- harness:release-scope:end -->\n\n"
    "<!-- harness:build-order:begin -->\n## Build order (written by the harness)\n"
    f"| 1 | `{BE}` |\n<!-- harness:build-order:end -->\n\n"
    "## 4. Repositories that change\n\n"
    "| Repository | What it delivers | Evidence |\n|---|---|---|\n"
    f"| {BE} | rxCoverage flag | `a:1` |\n| this repo | banner | `b:2` |\n\n"
    "## 6. Implementation options\n\n### Option A\n\n- **Change:** both.\n\n"
    "### Files the recommended option changes\n\n"
    "| Repository | File | Change | Why this file must change |\n|---|---|---|---|\n"
    f"| {BE} | `src/main/java/EligibilityDto.java` | edit | flag |\n"
    "| this repo | `src/app/pa/pa-banner.component.html` | edit | banner |\n\n"
    "### Contract dependencies\n\n"
    "| Repository | Requires a new or changed contract from |\n|---|---|\n"
    f"| {BE} | None |\n| this repo | {BE} |\n\n"
    "## 8. Regression scope\n\n"
    "| # | What to verify | Repository | Covers | Method | Detail |\n|---|---|---|---|---|---|\n"
    f"| 1 | flag set | {BE} | AC-1 | Manual | x |\n"
    f"| 2 | banner shows | {FE} | AC-2 | Manual | y |\n\n"
    "## 12. Suggested implementation\n\nShared note for both.\n\n"
    f"### {BE}\n\n#### `src/main/java/EligibilityDto.java`\n\n- **Change:** add rxCoverage.\n\n"
    "### this repo\n\n#### `src/app/pa/pa-banner.component.html`\n\n- **Change:** banner.\n\n"
    "## 13. Acceptance criteria\n"
    "- AC-1 [repo: dx_mpa]: the eligibility response carries rxCoverage.\n"
    "- AC-2 [repo: dx_mpa_responsive]: a member with Rx coverage sees the banner.\n"
    "- AC-3: no member data is logged.\n\n"
    "## 14. Lead approval\nDone.\n")


def test_frontend_gets_only_its_part():
    text, st = SL.for_repo(DOC, FE)
    assert st["sliced"], st
    assert "EligibilityDto.java` | edit" not in text          # backend file row
    assert "pa-banner.component.html` | edit" in text
    assert "add rxCoverage" not in text                         # backend subsection
    assert "- **Change:** banner." in text and "Shared note for both." in text
    assert "AC-1 [repo: dx_mpa]" not in text
    assert "AC-2 [repo: dx_mpa_responsive]" in text and "AC-3: no member data" in text
    assert "| 1 | flag set |" not in text and "| 2 | banner shows |" in text
    # shared context kept whole
    assert f"| {BE} | None |" in text and f"| {FE} | {BE} |" in text
    assert f"| {BE} | rxCoverage flag |" in text
    # harness blocks kept, build order dropped
    assert "harness:fix-repos" in text and "| `src/X.java` | Approve |" in text
    assert "build-order" not in text
    assert text.splitlines()[0] == "# Story analysis — OP014-38525"
    assert f"{FE}'s part of the approved analysis" in text
    assert st["acs_kept"] == 1 and st["acs_removed"] == 1


def test_backend_gets_only_its_part():
    text, st = SL.for_repo(DOC, BE)
    assert st["sliced"]
    assert "EligibilityDto.java` | edit" in text and "pa-banner.component.html` | edit" not in text
    assert "add rxCoverage" in text and "- **Change:** banner." not in text
    assert "AC-1 [repo: dx_mpa]" in text and "AC-2 [repo:" not in text


def test_harness_checks_still_read_the_full_document():
    """The slice is only for the prompt: fix_repos / fix_files see both repos."""
    assert RS.fix_repos(DOC) == [BE, FE]
    rows = RS.fix_files(DOC, FE)
    assert {RS.short(r["repo"]) for r in rows} == {"dx_mpa", "dx_mpa_responsive"}


@pytest.mark.parametrize("doc,repo,reason", [
    (DOC, None, "not known"),
    (DOC.replace(f"{BE}, {FE}", FE), FE, "no other repository"),
    (DOC.replace("- AC-2 [repo: dx_mpa_responsive]", "- AC-2 [repo: dx_mpa]"), FE,
     "no acceptance criterion"),
])
def test_full_document_when_slicing_is_not_safe(doc, repo, reason):
    text, st = SL.for_repo(doc, repo)
    assert text in (doc, RS.name_this_repo(doc, FE))
    assert not st["sliced"] and reason in st["reason"]


def test_summary_line():
    _, st = SL.for_repo(DOC, FE)
    line = SL.summary_line(st)
    assert "removed 2 table row(s), 1 AC(s), 1 implementation subsection(s)" in line
    assert "full document" in SL.summary_line({"sliced": False, "reason": "x"})


def test_build_prompt_carries_the_slice(tmp_path, monkeypatch):
    import sdk_runner
    from phases import phase_by_id
    monkeypatch.setattr(RS, "this_repository", lambda root: FE)
    (tmp_path / ".harness").mkdir()
    run = RunState(feature_id="OP014-38525", story=DOC, current_phase="context",
                   mode="build")
    run.story_path = "stories/OP014-38525/OP014-38525-analysis.md"
    text = sdk_runner._phase_instruction(phase_by_id("context"), run, tmp_path)
    assert "AC-2 [repo: dx_mpa_responsive]" in text
    assert "AC-1 [repo: dx_mpa]" not in text and "add rxCoverage" not in text
    assert "part of the approved analysis" in text
    assert run.story == DOC                                     # state untouched


def test_analysis_is_recognised_by_its_stamp_not_its_name(tmp_path, monkeypatch):
    """OP014-39827: <id>-analysis.md renamed to <id>.md lost every analysis check."""
    import sdk_runner
    from phases import phase_by_id
    monkeypatch.setattr(RS, "this_repository", lambda root: FE)
    (tmp_path / ".harness").mkdir()
    run = RunState(feature_id="OP014-38525", story=DOC, current_phase="context", mode="build")
    run.story_path = "stories/OP014-38525/OP014-38525.md"
    text = sdk_runner._phase_instruction(phase_by_id("context"), run, tmp_path)
    assert "AC-1 [repo: dx_mpa]" not in text and "APPROVED ANALYSIS" in text


def test_plain_build_story_is_not_sliced(tmp_path, monkeypatch):
    plain = re.sub(r"<!-- harness:analysed-source:begin -->.*?end -->\n", "", DOC, flags=re.S)
    import sdk_runner
    from phases import phase_by_id
    monkeypatch.setattr(RS, "this_repository", lambda root: FE)
    (tmp_path / ".harness").mkdir()
    run = RunState(feature_id="OP014-38525", story=plain, current_phase="context",
                   mode="build")
    run.story_path = "stories/OP014-38525/OP014-38525-analysis.md"
    text = sdk_runner._phase_instruction(phase_by_id("context"), run, tmp_path)
    assert "AC-1 [repo: dx_mpa]" in text
