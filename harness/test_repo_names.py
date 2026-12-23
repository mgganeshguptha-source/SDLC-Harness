"""An analysis names repositories; it never says 'this repo' (OP014 claims
analysis, 2026-12-23: AC-5 to AC-7 were tagged [repo: this repo]). The document
is copied to other repos, and the AC check read the tag as another repository."""
import re

import ac_validation as AV
import analysis_slice as SL
import release_scope as RS

HERE, OTHER = "BCBSM/dx_mpa_responsive", "BCBSM/dx_mbp-claims-service"
ACS = (f"## 13. Acceptance criteria\n"
       f"- AC-1 [repo: {OTHER}]: /v1/claims returns a BCN claim.\n"
       f"- AC-5 [repo: this repo]: a tester sees each denied claim.\n"
       f"- **AC-6** [repo: `This Repository`]: a rejected claim is not shown.\n\n")
DOC = (f"# Bug analysis\n<!-- harness:analysed-repo: {HERE} -->\n"
       f"<!-- harness:fix-repos: {OTHER}, {HERE} -->\n\n"
       "### Files the recommended option changes\n\n"
       "| Repository | File | Change | Why |\n|---|---|---|---|\n"
       f"| {OTHER} | `src/A.java` | edit | x |\n| `this repo` | `src/B.java` | edit | y |\n\n"
       "### Contract dependencies\n\n| Repository | Requires |\n|---|---|\n"
       f"| this repo | {OTHER} |\n\n## 12. Suggested code fix\n\n"
       "### `src/B.java` (this repo)\n\n- change it in this repo.\n\n"
       "```\n| this repo | sample |\n```\n\n" + ACS)


def test_names_replace_this_repo_where_a_repository_is_named():
    t = RS.name_this_repo(DOC, HERE)
    assert f"- AC-5 [repo: {HERE}]: a tester" in t and f"- **AC-6** [repo: {HERE}]:" in t
    assert f"| `{HERE}` | `src/B.java`" in t and f"| {HERE} | {OTHER} |" in t
    assert f"### `src/B.java` ({HERE})" in t
    assert "- change it in this repo." in t and "| this repo | sample |" in t   # prose, code
    assert RS.name_this_repo(t, HERE) == t
    assert RS.name_this_repo(DOC, None) == DOC
    assert RS.fix_files(t, None)[1]["repo"] == HERE


def test_adjacent_cells_and_plain_heading():
    assert RS.name_this_repo("| this repo | this repo |", "a/b") == "| a/b | a/b |"
    assert RS.name_this_repo("### this repo", "a/b") == "### a/b"
    assert RS.name_this_repo("## Impact on this repo", "a/b") == "## Impact on this repo"
    assert RS.name_this_repo("| used in this repo only | x |", "a/b").startswith("| used in this")


def test_own_criteria_tagged_this_repo_are_checked_not_skipped():
    here, other = AV.split_by_repo([("AC-1", OTHER), ("AC-5", "this repo")], HERE)
    assert here == ["AC-5"] and other == {"AC-1": OTHER}


def test_an_older_document_is_read_correctly_in_both_repos():
    assert [a for a, _ in AV.story_criteria(DOC, HERE)] == ["AC-5", "AC-6"]
    assert [a for a, _ in AV.story_criteria(DOC, OTHER)] == ["AC-1"]
    mine, _ = SL.for_repo(DOC, HERE)
    theirs, _ = SL.for_repo(DOC, OTHER)
    assert f"AC-5 [repo: {HERE}]" in mine and "AC-1 [" not in mine
    assert "AC-1 [" in theirs and "AC-5 [" not in theirs


def test_published_bug_analysis_and_prompt_name_the_repo(tmp_path, monkeypatch):
    import sdk_runner
    from phases import phase_by_id
    from test_analysis_mode import CLEAN_DOC, ScriptedExecutor, _drive, _repo, _run, _sm
    monkeypatch.setenv("GITHUB_REPOSITORY", HERE)
    repo, hd = _repo(str(tmp_path))
    text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"), _run(), repo)
    assert f"This repository is `{HERE}`" in text and "or 'this repo'" not in text
    run = _drive(_sm(ScriptedExecutor(doc=CLEAN_DOC), hd), _run())
    assert run.status == "done", run.halt_detail
    published = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert f"| {HERE} | `src/main/java/Owner.java`" in published
    assert not re.search(r"\|\s*this repo\s*\|", published)


def test_story_analysis_prompt_names_the_repo(tmp_path, monkeypatch):
    import analysis as AN
    import sdk_runner
    from phases import phase_by_id
    from test_analysis_mode import _repo, _run
    monkeypatch.setenv("GITHUB_REPOSITORY", HERE)
    repo, _ = _repo(str(tmp_path))
    run = _run()
    run.analysis_kind = AN.KIND_STORY
    text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"), run, repo)
    assert f"This repository is `{HERE}`" in text and "[repo: <owner/name>]" in text
