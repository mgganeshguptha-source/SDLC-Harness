"""
test_release_scope.py — analysis mode's release-scope check, with NO SDK and NO network.

Proves:
  - the bug report's Release PRs line is parsed in its accepted forms;
  - PR files are fetched for this repository only, made folder-relative, and an
    unreadable PR halts the run before the model is called;
  - the fix's file list is read from the document, and every application file
    outside the release is flagged in the published document and the PR body;
  - test files are listed, not flagged; a missing file list halts;
  - no Release PRs line: the check is not run, and the document says so;
  - the model's prompt carries the release files; a build run after an approved
    analysis is told the reviewer's decisions are binding.

Run:  python test_release_scope.py
 or:  python -m pytest test_release_scope.py -v
"""
import os
import tempfile
from pathlib import Path

import analysis as AN
import halt_gates as HG
import release_scope as RS
from config import HarnessConfig
from contracts import ExitCode
from phases import ANALYSIS_DOC, first_phase
from state import RunState
from state_machine import StateMachine

STORY_PRS = ("Title: Owner full name drops the last name\n"
             "**Requires a new or changed contract from:** None\n"
             "**Release PRs:** #412, #418, other-org/mobile-app#7\n"
             "Steps to reproduce: GET /owners/1 -> fullName is 'George'.\n")
STORY_NONE = STORY_PRS.replace("#412, #418, other-org/mobile-app#7", "None")
STORY_NO_LINE = "\n".join(l for l in STORY_PRS.splitlines() if "Release PRs" not in l)

RELEASE_FILES = {
    412: ["src/main/java/owner/Owner.java", "src/main/java/owner/OwnerController.java"],
    418: ["src/main/resources/application.yml"],
}


def _doc(files_section: str) -> str:
    return ("# Bug analysis — PC-9\n\n"
            "## 4. Root cause\nOwner.getFullName() returns firstName only — "
            "src/main/java/owner/Owner.java:42\n\n"
            "## 6. Fix options\n\n### Option A — join names (recommended)\n\n"
            "- **Change:** join first and last name\n\n"
            "**Recommendation:** A\n\n"
            f"{files_section}\n"
            "## 7. Impact analysis (recommended option)\n\nNone found (searched \"getFullName\").\n\n"
            "## 11. Open questions and assumptions\n\n### Blocking questions\n\nNone.\n\n"
            "## 12. Suggested code fix\n\n### `src/main/java/owner/Owner.java`\n\n"
            "- **Change:** join first and last name\n\n"
            "## 13. Acceptance criteria\n\n"
            "- AC-1: GET /owners/1 returns fullName 'George Franklin'.\n"
            "- AC-2: a missing last name returns the first name alone.\n\n"
            "## 14. Lead approval\n\n| Item | Decision | Notes |\n|---|---|---|\n")


FILES_TABLE = (
    "### Files the recommended option changes\n\n"
    "| File | Change | Why this file must change |\n"
    "|---|---|---|\n"
    "| `src/main/java/owner/Owner.java:42` | edit getFullName | holds the defect |\n"
    "| `src/main/java/util/NameFormatter.java` | edit join() | the shared formatter drops nulls |\n"
    "| `src/test/java/owner/OwnerTest.java` | add test | regression test for the bug |\n"
)


class ScriptedExecutor:
    def __init__(self, doc):
        self.doc = doc
        self.calls = []
        self.repo_root = None

    def run_phase(self, phase, run):
        self.calls.append(phase.id)
        p = self.repo_root / ANALYSIS_DOC
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.doc, encoding="utf-8")
        return ExitCode.OK


def _fake_fetch(repo, number):
    assert repo == "acme/member-portal", repo
    if number not in RELEASE_FILES:
        raise RuntimeError(f"{repo}#{number}: not found, or the token cannot read it")
    return list(RELEASE_FILES[number])


def _setup(d):
    repo = Path(d)
    hd = repo / ".harness"
    hd.mkdir(parents=True, exist_ok=True)
    f = repo / "src/main/java/owner/Owner.java"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("class Owner {}\n", encoding="utf-8")
    g = repo / "src/main/java/util/NameFormatter.java"
    g.parent.mkdir(parents=True, exist_ok=True)
    g.write_text("class NameFormatter {}\n", encoding="utf-8")
    return repo, hd


def _drive(doc, story, fetch=_fake_fetch):
    """Run analysis mode end to end in a temp repo. Returns (run, repo, hd, ex)."""
    d = tempfile.mkdtemp()
    repo, hd = _setup(d)
    ex = ScriptedExecutor(doc)
    ex.repo_root = repo
    sm = StateMachine(ex, hd, repo_root=repo, log=lambda *a: None)
    run = RunState(feature_id="PC-9", story=story,
                   current_phase=first_phase("analysis").id, mode="analysis")
    old_fetch, old_env = RS.fetch_pr_files, os.environ.get("GITHUB_REPOSITORY")
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
    RS.fetch_pr_files = fetch
    try:
        for _ in range(10):
            run = sm.run_until_pause(run)
            if run.status in ("done", "halted", "needs_input"):
                break
    finally:
        RS.fetch_pr_files = old_fetch
        if old_env is None:
            os.environ.pop("GITHUB_REPOSITORY", None)
        else:
            os.environ["GITHUB_REPOSITORY"] = old_env
    return run, repo, hd, ex


# ------------------------------------------------------------------ parsing
def test_parse_line_forms():
    refs = RS.parse_line("**Release PRs:** #412, 418, https://github.com/acme/x/pull/9, o/r#3")
    assert {(r["repo"], r["number"]) for r in refs} == {
        (None, 412), (None, 418), ("acme/x", 9), ("o/r", 3)}
    assert RS.parse_line("Release PRs: None") == []
    assert RS.parse_line("- Release PRs: n/a") == []
    assert RS.parse_line("Title: no line here") is None
    # Duplicates are kept once.
    assert len(RS.parse_line("Release PRs: #5, #5, 5")) == 1


def test_resolve_keeps_only_this_folder_and_this_repo():
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
    try:
        def fetch(repo, n):
            return ["svc/src/main/A.java", "other/B.java", "svc/pom.xml"]
        import release_scope as M
        old = M._git
        M._git = lambda root, *a: "svc/" if a[:2] == ("rev-parse", "--show-prefix") else ""
        try:
            s = RS.resolve(Path("."), "Release PRs: #1, acme/other#2", fetch=fetch)
        finally:
            M._git = old
    finally:
        os.environ.pop("GITHUB_REPOSITORY", None)
    assert s["status"] == RS.RESOLVED
    assert s["files"] == ["pom.xml", "src/main/A.java"]
    assert s["other_repos"] == ["acme/other#2"]
    assert s["prs"] == [{"number": 1, "files": 2}]


def test_fix_files_parsing():
    rows = RS.fix_files(_doc(FILES_TABLE))
    assert [r["file"] for r in rows] == ["src/main/java/owner/Owner.java",
                                         "src/main/java/util/NameFormatter.java",
                                         "src/test/java/owner/OwnerTest.java"]
    assert RS.fix_files(_doc("### Files the recommended option changes\n\nNone.\n")) == []
    assert RS.fix_files(_doc("")) is None
    # The template's placeholder row is not a file.
    tpl = ("### Files the recommended option changes\n\n| File | Change | Why |\n|---|---|---|\n"
           "| `<path>` | <change> | <why> |\n")
    assert RS.fix_files(_doc(tpl)) is None


# ------------------------------------------------------------ end to end
def test_out_of_scope_file_is_flagged_in_document_and_pr():
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    assert run.status == "done", (run.status, run.halt_detail)
    assert run.release_scope["status"] == RS.RESOLVED
    assert run.release_scope["flagged"] == ["src/main/java/util/NameFormatter.java"]
    assert run.release_scope["other_repos"] == ["other-org/mobile-app#7"]
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert pub.count(RS.BLOCK_BEGIN) == 1
    # Directly under the stamp, so the reviewer sees it first.
    assert pub.index(AN.STAMP_END) < pub.index(RS.BLOCK_BEGIN) < pub.index("## 4. Root cause")
    blk = pub[pub.index(RS.BLOCK_BEGIN):pub.index(RS.BLOCK_END)]
    assert "1 file(s) the fix would change are outside" in blk
    assert "`src/main/java/util/NameFormatter.java` | existing | the shared formatter drops nulls | Approve / Reject" in blk
    assert "Inside the release: `src/main/java/owner/Owner.java`" in blk
    assert "Test files" in blk and "OwnerTest.java" in blk
    assert "other-org/mobile-app#7" in blk
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert "Release scope: 1 file(s) outside the release" in body
    assert "a file marked Reject must not be changed" in body


def test_all_inside_scope_flags_nothing():
    table = FILES_TABLE.replace(
        "| `src/main/java/util/NameFormatter.java` | edit join() | the shared formatter drops nulls |\n", "")
    run, repo, hd, ex = _drive(_doc(table), STORY_PRS)
    assert run.status == "done"
    assert run.release_scope["flagged"] == []
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert "every application file the fix changes is inside" in body


def test_missing_file_list_halts_and_publishes_nothing():
    run, repo, hd, ex = _drive(_doc(""), STORY_PRS)
    assert run.status == "halted" and run.halt_gate == HG.RELEASE_SCOPE
    assert "bug_analysis" not in run.completed_phases
    assert not (repo / "stories/PC-9/PC-9-analysis.md").exists()


def test_unreadable_pr_halts_before_the_model():
    def fetch(repo, n):
        raise RuntimeError(f"{repo}#{n}: not found, or the token cannot read it")
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS, fetch=fetch)
    assert run.status == "halted" and run.halt_gate == HG.RELEASE_SCOPE
    assert ex.calls == []                     # no model call was made
    assert "unreadable" in run.halt_detail


def test_no_line_means_not_checked_and_said_so():
    for story in (STORY_NO_LINE, STORY_NONE):
        run, repo, hd, ex = _drive(_doc(""), story)   # no file list needed
        assert run.status == "done", (run.status, run.halt_detail)
        pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
        assert "not checked against a release" in pub
        body = (hd / "pr-body.md").read_text(encoding="utf-8")
        assert "named no release pull requests" in body


def test_republish_replaces_the_block():
    src = {"commit": "abc", "branch": "b", "analysed_at": "t", "story_path": "s",
           "story_sha256": "h", "run_id": "1", "actor": "a"}
    text = AN.stamped(_doc(FILES_TABLE), src)
    once = RS.insert_block(text, RS.block({"status": RS.NONE}, None), AN.STAMP_END)
    twice = RS.insert_block(once, RS.block({"status": RS.NOT_GIVEN}, None), AN.STAMP_END)
    assert twice.count(RS.BLOCK_BEGIN) == 1 and "no **Release PRs:** line" in twice


def test_halt_gate_is_registered():
    assert HG.is_valid(HG.RELEASE_SCOPE) and HG.RELEASE_SCOPE in HG.LABELS


# ------------------------------------------------------------------ prompts
def test_prompt_carries_release_files():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="bug_analysis",
                       mode="analysis",
                       release_scope={"status": RS.RESOLVED, "prs": [{"number": 412, "files": 2}],
                                      "files": RELEASE_FILES[412], "other_repos": []})
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "RELEASE SCOPE" in p and "src/main/java/owner/OwnerController.java" in p
        assert RS.FILES_HEADING in p


def test_build_run_is_bound_by_the_approved_analysis():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="context",
                       story_path="stories/PC-9.md")
        assert "APPROVED BUG ANALYSIS" not in build_task_prompt(phase_by_id("context"), run, repo)
        run = RunState(feature_id="PC-9", story=_doc(FILES_TABLE), current_phase="context",
                       story_path=AN.doc_rel(HarnessConfig(), "PC-9"))
        for pid in ("context", "prompt_steps", "coding"):
            p = build_task_prompt(phase_by_id(pid), run, repo)
            assert "APPROVED BUG ANALYSIS" in p and "Reject" in p, pid


# ------------------------------------------------- the build run afterwards
def _approved(repo, decision_cell):
    """Put a published analysis with one flagged row in the story folder."""
    src = {"commit": "abc", "branch": "b", "analysed_at": "t", "story_path": "s",
           "story_sha256": "h", "run_id": "1", "actor": "a"}
    scope = {"status": RS.RESOLVED, "prs": [{"number": 412, "files": 2}],
             "files": RELEASE_FILES[412], "other_repos": []}
    res = RS.check(_doc(FILES_TABLE), scope, repo,
                   is_test=HarnessConfig.load(repo / ".harness", repo_root=repo).is_test_file)
    text = RS.insert_block(AN.stamped(_doc(FILES_TABLE), src), RS.block(scope, res), AN.STAMP_END)
    text = text.replace("| Approve / Reject |", f"| {decision_cell} |")
    rel = AN.doc_rel(HarnessConfig(), "PC-9")
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    return text


def test_decisions_are_read():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        for cell, want in (("Approve / Reject", "undecided"), ("Approve", "approve"),
                           ("**Reject** - keep it out", "reject"), ("", "undecided")):
            text = _approved(repo, cell)
            assert RS.decisions(text) == {"src/main/java/util/NameFormatter.java": want}, cell


def _sm_build(repo, hd):
    sm = StateMachine(ScriptedExecutor(""), hd, repo_root=repo, log=lambda *a: None)
    run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="context")
    return sm, run


def test_build_halts_before_context_when_a_row_is_undecided():
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        sm, run = _sm_build(repo, hd)
        assert sm._prepare_release_scope(run, phase_by_id("context")) is False  # no analysis
        _approved(repo, "Approve / Reject")
        assert sm._prepare_release_scope(run, phase_by_id("context")) is True
        assert run.halt_gate == HG.RELEASE_SCOPE and "undecided" in run.halt_detail
        _approved(repo, "Reject")
        sm, run = _sm_build(repo, hd)
        assert sm._prepare_release_scope(run, phase_by_id("context")) is False


def test_build_halts_when_coding_changes_a_rejected_file():
    import pr_evidence as PE
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        old = PE._changed
        PE._changed = lambda root: ["src/main/java/owner/Owner.java",
                                    "src/main/java/util/NameFormatter.java"]
        try:
            _approved(repo, "Reject")
            sm, run = _sm_build(repo, hd)
            assert sm._release_scope_build_gate(run) is True
            assert run.halt_gate == HG.RELEASE_SCOPE and "NameFormatter" in run.halt_detail
            _approved(repo, "Approve")
            sm, run = _sm_build(repo, hd)
            assert sm._release_scope_build_gate(run) is False
        finally:
            PE._changed = old


# ------------------------------------- the analysis is the build run's story
def test_build_mode_reads_the_analysis_as_the_story():
    from story_source import resolve_story_file, story_file_names
    with tempfile.TemporaryDirectory() as d:
        repo = Path(d)
        (repo / "stories/OP014-3456").mkdir(parents=True)
        (repo / "stories/OP014-3456.md").write_text("bug report", encoding="utf-8")
        p, _ = resolve_story_file(repo, "OP014-3456", "stories/current-story.md", "build")
        assert p.name == "OP014-3456.md"                       # no analysis yet
        (repo / "stories/OP014-3456/OP014-3456-analysis.md").write_text("analysis",
                                                                        encoding="utf-8")
        p, per = resolve_story_file(repo, "OP014-3456", "stories/current-story.md", "build")
        assert p.name == "OP014-3456-analysis.md" and per
        for mode in ("analysis", "unit-test"):
            p, _ = resolve_story_file(repo, "OP014-3456", "stories/current-story.md", mode)
            assert p.name == "OP014-3456.md", mode
    assert story_file_names("X-1")[0] == "x-1-analysis.md"
    assert "x-1-analysis.md" not in story_file_names("X-1", "analysis")


def test_analysis_is_never_an_attachment():
    import attachments as ATT
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "OP014-3456"
        f.mkdir()
        for n in ("OP014-3456-analysis.md", "trace.log"):
            (f / n).write_text("x", encoding="utf-8")
        assert [p.name for p in ATT.discover(f)] == ["trace.log"]


def test_published_analysis_carries_the_contract_line():
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    assert run.analysis_doc == "stories/PC-9/PC-9-analysis.md"
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    import handoff as HO
    assert HO.parse_requirement(pub).status == "none"
    assert pub.index(AN.LINES_END) < pub.index(RS.BLOCK_BEGIN)
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert "as its story" in body and "Acceptance criteria" in body


def test_document_without_fix_or_criteria_is_not_published():
    no_ac = _doc(FILES_TABLE).split("## 13. Acceptance criteria")[0] + "## 14. Lead approval\n"
    run, repo, hd, ex = _drive(no_ac, STORY_PRS)
    assert run.status == "halted" and run.halt_gate == HG.ARTIFACT_MISSING
    assert "Acceptance criteria" in run.halt_detail
    assert not (repo / "stories/PC-9/PC-9-analysis.md").exists()


def test_content_problems():
    ok = _doc(FILES_TABLE)
    assert AN.content_problems(ok) == []
    tpl = ok.replace("- AC-2: a missing last name returns the first name alone.",
                     "- AC-2: <a behaviour from section 8 that must still hold>")
    assert "template text" in AN.content_problems(tpl)[0]
    # Code in a criterion is not a placeholder.
    code = ok.replace("returns the first name alone", "returns Mono<Owner> with the first name")
    assert AN.content_problems(code) == []


def test_build_halts_when_the_analysis_story_still_holds_template_text():
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        sm, run = _sm_build(repo, hd)
        run.story_path = "stories/PC-9/PC-9-analysis.md"
        run.story = _doc(FILES_TABLE).replace(
            "- AC-1: GET /owners/1 returns fullName 'George Franklin'.",
            "- AC-1: <given the reproduction from section 1, the expected behaviour now happens>")
        assert sm._prepare_release_scope(run, phase_by_id("context")) is True
        assert run.halt_gate == HG.CLARIFICATION and "template text" in run.halt_detail
        sm, run = _sm_build(repo, hd)
        run.story_path = "stories/PC-9/PC-9-analysis.md"
        run.story = _doc(FILES_TABLE)
        assert sm._prepare_release_scope(run, phase_by_id("context")) is False


if __name__ == "__main__":
    import sys
    fns = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in fns:
        try:
            f()
            print(f"  ok   {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {n}  {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
