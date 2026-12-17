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
OTHER_FILES = {("other-org/mobile-app", 7): ["src/app/owner.service.ts"]}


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


def _pub(text: str) -> str:
    """The document as the harness publishes it: with its analysed-source stamp,
    which is how a build run recognises an approved analysis."""
    return AN.stamped(text, {"commit": "abc", "branch": "b", "analysed_at": "t",
                             "story_path": "s", "story_sha256": "h", "run_id": "1",
                             "actor": "a"})


FILES_TABLE = (
    "### Files the recommended option changes\n\n"
    "| Repository | File | Change | Why this file must change |\n"
    "|---|---|---|---|\n"
    "| this repo | `src/main/java/owner/Owner.java:42` | edit getFullName | holds the defect |\n"
    "| this repo | `src/main/java/util/NameFormatter.java` | edit join() | the shared formatter drops nulls |\n"
    "| this repo | `src/test/java/owner/OwnerTest.java` | add test | regression test for the bug |\n"
)
# The fix in other repos: one file inside that repo's release PR, one not,
# and a repo with no release PRs at all.
MULTI_TABLE = (
    "### Files the recommended option changes\n\n"
    "| Repository | File | Change | Why this file must change |\n"
    "|---|---|---|---|\n"
    "| other-org/mobile-app | `src/app/owner.service.ts` | edit | maps the name |\n"
    "| mobile-app | `src/app/name.pipe.ts` | edit | the pipe drops the last name |\n"
    "| other-org/shared-lib | `src/Names.java` | edit | null handling |\n"
    "\n### Contract dependencies\n\n"
    "| Repository | Requires a new or changed contract from |\n|---|---|\n"
    "| other-org/shared-lib | None |\n"
    "| mobile-app | other-org/shared-lib |\n"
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
    if (repo, number) in OTHER_FILES:
        return list(OTHER_FILES[(repo, number)])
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


def test_resolve_strips_this_folder_and_fetches_other_repos():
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
    # Another repo's PR is fetched too, its paths kept from the git root.
    assert s["files_by_repo"]["acme/other"] == ["other/B.java", "svc/pom.xml",
                                                "svc/src/main/A.java"]
    assert sorted(s["prs"], key=lambda p: p["number"]) == [
        {"repo": "acme/member-portal", "number": 1, "files": 2},
        {"repo": "acme/other", "number": 2, "files": 3}]


def test_fix_files_parsing():
    rows = RS.fix_files(_doc(FILES_TABLE), "acme/member-portal")
    assert {r["repo"] for r in rows} == {"acme/member-portal"}
    assert [r["file"] for r in rows] == ["src/main/java/owner/Owner.java",
                                         "src/main/java/util/NameFormatter.java",
                                         "src/test/java/owner/OwnerTest.java"]
    assert RS.fix_files(_doc("### Files the recommended option changes\n\nNone.\n")) == []
    assert RS.fix_files(_doc("")) is None
    # The template's placeholder row is not a file.
    tpl = ("### Files the recommended option changes\n\n| Repository | File | Change | Why |\n"
           "|---|---|---|---|\n| <owner/name> | `<path>` | <change> | <why> |\n")
    assert RS.fix_files(_doc(tpl)) is None
    # An old-style table (no Repository column) is all in this repo.
    old = ("### Files the recommended option changes\n\n| File | Change | Why |\n|---|---|---|\n"
           "| `a/B.java` | edit | x |\n")
    assert RS.fix_files(_doc(old), "o/r") == [{"repo": "o/r", "file": "a/B.java",
                                               "change": "edit", "why": "x"}]


# ------------------------------------------------------------ end to end
def test_out_of_scope_file_is_flagged_in_document_and_pr():
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    assert run.status == "done", (run.status, run.halt_detail)
    assert run.release_scope["status"] == RS.RESOLVED
    assert run.release_scope["flagged"] == ["acme/member-portal:src/main/java/util/NameFormatter.java"]
    assert run.release_scope["fix_repos"] == ["acme/member-portal"]
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert pub.count(RS.BLOCK_BEGIN) == 1
    # Directly under the stamp, so the reviewer sees it first.
    assert pub.index(AN.STAMP_END) < pub.index(RS.BLOCK_BEGIN) < pub.index("## 4. Root cause")
    blk = pub[pub.index(RS.BLOCK_BEGIN):pub.index(RS.BLOCK_END)]
    assert "1 file(s) the fix would change are outside" in blk
    assert ("| acme/member-portal | `src/main/java/util/NameFormatter.java` | existing "
            "| the shared formatter drops nulls | Approve / Reject |") in blk
    assert "Inside the release: `src/main/java/owner/Owner.java` (acme/member-portal)" in blk
    assert "Test files" in blk and "OwnerTest.java" in blk
    assert "other-org/mobile-app#7 (1 files)" in blk
    assert RS.fix_repos(pub) == ["acme/member-portal"]
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert "Release scope: 1 file(s) outside the release" in body
    assert "a file marked Reject must not be changed" in body


def test_all_inside_scope_flags_nothing():
    table = FILES_TABLE.replace(
        "| this repo | `src/main/java/util/NameFormatter.java` | edit join() | the shared formatter drops nulls |\n", "")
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
        run, repo, hd, ex = _drive(_doc(FILES_TABLE), story)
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
                       release_scope={"status": RS.RESOLVED, "repo": "acme/member-portal",
                                      "prs": [{"repo": "acme/member-portal", "number": 412, "files": 2},
                                              {"repo": "other-org/mobile-app", "number": 7, "files": 1}],
                                      "files_by_repo": {"acme/member-portal": RELEASE_FILES[412],
                                                        "other-org/mobile-app": ["src/app/owner.service.ts"]}})
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "RELEASE SCOPE" in p and "src/main/java/owner/OwnerController.java" in p
        assert "other-org/mobile-app#7" in p and "src/app/owner.service.ts" in p
        assert RS.FILES_HEADING in p and "| Repository | File |" in p
        assert "WHERE THE FIX BELONGS" in p


def test_build_run_is_bound_by_the_approved_analysis():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="context",
                       story_path="stories/PC-9.md")
        assert "APPROVED ANALYSIS" not in build_task_prompt(phase_by_id("context"), run, repo)
        run = RunState(feature_id="PC-9", story=_pub(_doc(FILES_TABLE)), current_phase="context",
                       story_path=AN.doc_rel(HarnessConfig(), "PC-9"))
        for pid in ("context", "prompt_steps", "coding"):
            p = build_task_prompt(phase_by_id(pid), run, repo)
            assert "APPROVED ANALYSIS" in p and "Reject" in p, pid


# ------------------------------------------------- the build run afterwards
def _approved(repo, decision_cell):
    """Put a published analysis with one flagged row in the story folder."""
    src = {"commit": "abc", "branch": "b", "analysed_at": "t", "story_path": "s",
           "story_sha256": "h", "run_id": "1", "actor": "a"}
    scope = {"status": RS.RESOLVED, "prs": [{"number": 412, "files": 2}],
             "files": RELEASE_FILES[412], "other_repos": []}
    scope["repo"] = "acme/member-portal"
    scope["files_by_repo"] = {"acme/member-portal": RELEASE_FILES[412]}
    res = RS.check(_doc(FILES_TABLE), scope, repo, this_repo="acme/member-portal",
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
            assert RS.decisions_for(text, "acme/member-portal") == {
                "src/main/java/util/NameFormatter.java": want}, cell
            assert RS.decisions_for(text, "other-org/mobile-app") == {}


def _sm_build(repo, hd):
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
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
        run.story = _pub(_doc(FILES_TABLE)).replace(
            "- AC-1: GET /owners/1 returns fullName 'George Franklin'.",
            "- AC-1: <given the reproduction from section 1, the expected behaviour now happens>")
        assert sm._prepare_release_scope(run, phase_by_id("context")) is True
        assert run.halt_gate == HG.CLARIFICATION and "template text" in run.halt_detail
        sm, run = _sm_build(repo, hd)
        run.story_path = "stories/PC-9/PC-9-analysis.md"
        run.story = _pub(_doc(FILES_TABLE))
        assert sm._prepare_release_scope(run, phase_by_id("context")) is False


# ------------------------------------------------------- the fix in other repos
def test_fix_in_other_repos_is_located_and_checked_per_repo():
    run, repo, hd, ex = _drive(_doc(MULTI_TABLE), STORY_PRS)
    assert run.status == "done", (run.status, run.halt_detail)
    assert run.release_scope["fix_repos"] == ["other-org/mobile-app", "other-org/shared-lib"]
    assert run.release_scope["flagged"] == ["other-org/mobile-app:src/app/name.pipe.ts",
                                            "other-org/shared-lib:src/Names.java"]
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert RS.fix_repos(pub) == ["other-org/mobile-app", "other-org/shared-lib"]
    blk = pub[pub.index(RS.BLOCK_BEGIN):pub.index(RS.BLOCK_END)]
    assert "Inside the release: `src/app/owner.service.ts` (other-org/mobile-app)" in blk
    assert "| other-org/shared-lib (no release PRs in this repo) | `src/Names.java` | not checked" in blk
    assert "Each repo is built by its own build run" in blk
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert "Fix location: the fix changes `other-org/mobile-app`, `other-org/shared-lib`" in body


def test_build_in_a_repo_the_fix_does_not_change_halts():
    from phases import phase_by_id
    run, repo, hd, ex = _drive(_doc(MULTI_TABLE), STORY_PRS)
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as d:
        repo2, hd2 = _setup(d)
        sm, brun = _sm_build(repo2, hd2)           # runs in acme/member-portal
        brun.story_path = "stories/PC-9/PC-9-analysis.md"
        brun.story = pub
        assert sm._prepare_release_scope(brun, phase_by_id("context")) is True
        assert brun.halt_gate == HG.RELEASE_SCOPE and "other-org/mobile-app" in brun.halt_detail
        # The same document in the repo it names: no location halt. (Its own
        # flagged row is still undecided, so that check stops it instead.)
        os.environ["GITHUB_REPOSITORY"] = "other-org/mobile-app"
        rel = AN.doc_rel(HarnessConfig(), "PC-9")
        (repo2 / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo2 / rel).write_text(pub, encoding="utf-8")
        sm = StateMachine(ScriptedExecutor(""), hd2, repo_root=repo2, log=lambda *a: None)
        brun = RunState(feature_id="PC-9", story=pub, current_phase="context",
                        story_path=rel)
        assert sm._prepare_release_scope(brun, phase_by_id("context")) is True
        assert "undecided" in brun.halt_detail
        (repo2 / rel).write_text(pub.replace("| Approve / Reject |", "| Approve |"), encoding="utf-8")
        brun = RunState(feature_id="PC-9", story=pub, current_phase="context", story_path=rel)
        assert sm._prepare_release_scope(brun, phase_by_id("context")) is False
    os.environ.pop("GITHUB_REPOSITORY", None)


# ------------------------------------------------- reference repos in analysis
REPO_LIST = ("default_branch: master\nrepos:\n" + "".join(
    f"  - name: other-org/svc{i}\n" for i in range(1, 7)))


def test_reference_repo_limit_by_mode():
    cfg = HarnessConfig()
    assert cfg.reference_repo_limit("build") == 3
    assert cfg.reference_repo_limit(None) == 3
    assert cfg.reference_repo_limit("analysis") == 5
    with tempfile.TemporaryDirectory() as d:
        hd = Path(d) / ".harness"
        hd.mkdir()
        (hd / "config.yaml").write_text("reference_repos_max: 2\n"
                                        "reference_repos_max_analysis: 8\n", encoding="utf-8")
        c = HarnessConfig.load(hd)
        assert c.reference_repo_limit("build") == 2 and c.reference_repo_limit("analysis") == 8


def _ref_doc(n):
    lines = "".join(f"REFERENCE REPO NEEDED: other-org/svc{i} — follow the call\n"
                    for i in range(1, n + 1))
    return _doc(FILES_TABLE).replace("## 7. Impact", lines + "\n## 7. Impact")


def _ref_sm(d, doc, mode):
    import reference_repos as RR
    repo, hd = _setup(d)
    (repo / ".harness/repo_list.yaml").write_text(REPO_LIST, encoding="utf-8")
    (repo / ANALYSIS_DOC).parent.mkdir(parents=True, exist_ok=True)
    (repo / ANALYSIS_DOC).write_text(doc, encoding="utf-8")
    sm = StateMachine(ScriptedExecutor(doc), hd, repo_root=repo, log=lambda *a: None)
    run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="bug_analysis", mode=mode)
    return sm, run, RR


def test_analysis_asks_for_and_gets_up_to_five_repos():
    from phases import phase_by_id
    import reference_repos as RR
    old = RR.clone
    RR.clone = lambda entry, root: "abc1234"
    try:
        with tempfile.TemporaryDirectory() as d:
            sm, run, _ = _ref_sm(d, _ref_doc(5), "analysis")
            assert sm._reference_request(run, phase_by_id("bug_analysis"), 0) is True
            assert run.status == "running" and run.current_phase == "bug_analysis"
            assert [r["repo"] for r in run.reference_repos] == [
                f"other-org/svc{i}" for i in range(1, 6)]
            assert "bug-analysis.md" in run.last_feedback
        with tempfile.TemporaryDirectory() as d:
            sm, run, _ = _ref_sm(d, _ref_doc(6), "analysis")
            assert sm._reference_request(run, phase_by_id("bug_analysis"), 0) is True
            assert run.halt_gate == HG.REFERENCE_REPO
            assert "reference_repos_max_analysis" in run.halt_detail
    finally:
        RR.clone = old


def test_build_context_keeps_the_limit_of_three():
    from phases import phase_by_id
    import reference_repos as RR
    old = RR.clone
    RR.clone = lambda entry, root: "abc1234"
    try:
        with tempfile.TemporaryDirectory() as d:
            repo, hd = _setup(d)
            (repo / ".harness/repo_list.yaml").write_text(REPO_LIST, encoding="utf-8")
            ctx = repo / "docs/context"
            ctx.mkdir(parents=True)
            (ctx / "PC-9-context.md").write_text("".join(
                f"REFERENCE REPO NEEDED: other-org/svc{i} — x\n" for i in range(1, 5)),
                encoding="utf-8")
            cfg = HarnessConfig.load(hd)
            if cfg.context_output_dir != "docs/context":
                (repo / cfg.context_output_dir).mkdir(parents=True, exist_ok=True)
                (ctx / "PC-9-context.md").rename(repo / cfg.context_output_dir / "PC-9-context.md")
            sm = StateMachine(ScriptedExecutor(""), hd, repo_root=repo, log=lambda *a: None)
            run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="context")
            assert sm._reference_request(run, phase_by_id("context"), 0) is True
            assert run.halt_gate == HG.REFERENCE_REPO and "limit of 3" in run.halt_detail
    finally:
        RR.clone = old


def test_analysis_prompt_offers_other_repos_with_its_limit():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        (repo / ".harness/repo_list.yaml").write_text(REPO_LIST, encoding="utf-8")
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="bug_analysis",
                       mode="analysis")
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "OTHER REPOS YOU CAN ASK FOR" in p and "at most 5" in p
        assert "other-org/svc6" in p
        run.reference_repos = [{"repo": "other-org/svc1", "branch": "master",
                                "commit": "abc", "source": "default", "reason": "x"}]
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "REFERENCE REPOS" in p and "<repo>:<path>:<line>" in p


# ------------------------- the build run: own repo only, extra files flagged
def test_release_prs_are_recorded_for_the_build_run():
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    prs = RS.release_prs(pub)
    assert {(p["repo"], p["number"]) for p in prs} == {
        ("acme/member-portal", 412), ("acme/member-portal", 418), ("other-org/mobile-app", 7)}
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_NONE)
    assert RS.release_prs((repo / run.analysis_doc).read_text(encoding="utf-8")) == []
    assert RS.release_prs(_doc(FILES_TABLE)) is None            # older document


def _published(story=STORY_PRS):
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), story)
    return (repo / run.analysis_doc).read_text(encoding="utf-8")


def test_build_scope_and_extra_files():
    pub = _published()
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
    try:
        with tempfile.TemporaryDirectory() as d:
            bs = RS.build_scope(Path(d), pub, fetch=_fake_fetch)
    finally:
        os.environ.pop("GITHUB_REPOSITORY", None)
    assert bs["status"] == RS.RESOLVED and bs["mode"] == "build"
    assert bs["prs"] == ["#412", "#418"]                       # this repo's PRs only
    assert "src/main/java/owner/OwnerController.java" in bs["files"]
    assert "src/app/owner.service.ts" not in bs["files"]
    assert bs["analysis_files"] == ["src/main/java/owner/Owner.java",
                                    "src/main/java/util/NameFormatter.java",
                                    "src/test/java/owner/OwnerTest.java"]
    changed = ["src/main/java/owner/Owner.java",              # in the analysis
               "src/main/java/owner/OwnerController.java",    # inside the release
               "src/main/java/owner/OwnerMapper.java",        # neither: flagged
               "src/test/java/owner/OwnerMapperTest.java"]    # test: not flagged
    ist = lambda f: "/test/" in f                              # noqa: E731
    assert RS.extra_files(changed, bs, ist) == ["src/main/java/owner/OwnerMapper.java"]
    lines = "\n".join(RS.evidence_lines(changed, bs, ist))
    assert "Outside the release, not in the approved analysis (1)" in lines
    assert "`src/main/java/owner/OwnerMapper.java`" in lines and "#412, #418" in lines
    ok = "\n".join(RS.evidence_lines(changed[:2], bs, ist))
    assert "every application file this run changed is in the approved analysis" in ok


def test_build_scope_without_release_or_unreadable():
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
    try:
        with tempfile.TemporaryDirectory() as d:
            none = RS.build_scope(Path(d), _published(STORY_NONE), fetch=_fake_fetch)
            assert none["status"] == RS.NONE
            # No release: every file outside the analysis is flagged.
            assert RS.extra_files(["src/main/java/owner/OwnerController.java"], none) == [
                "src/main/java/owner/OwnerController.java"]

            def boom(repo, n):
                raise RuntimeError(f"{repo}#{n}: the token was rejected")
            bad = RS.build_scope(Path(d), _published(), fetch=boom)
            assert bad["status"] == "unreadable" and "rejected" in bad["error"]
            txt = "\n".join(RS.evidence_lines(["src/main/java/X.java"], bad))
            assert "could not be read" in txt
            old = RS.build_scope(Path(d), _doc(FILES_TABLE), fetch=_fake_fetch)
            assert old["status"] == "unknown"
    finally:
        os.environ.pop("GITHUB_REPOSITORY", None)


def test_build_run_records_scope_before_context_and_pr_body_flags_extras():
    from phases import phase_by_id
    import pr_evidence as PE
    pub = _published().replace("| Approve / Reject |", "| Approve |")
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        rel = AN.doc_rel(HarnessConfig(), "PC-9")
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(pub, encoding="utf-8")
        sm, run = _sm_build(repo, hd)
        run.story, run.story_path = pub, rel
        old_fetch, old_changed = RS.fetch_pr_files, PE._changed
        RS.fetch_pr_files = _fake_fetch
        PE._changed = lambda root: ["src/main/java/owner/Owner.java",
                                    "src/main/java/owner/OwnerMapper.java"]
        try:
            assert sm._prepare_release_scope(run, phase_by_id("context")) is False
            assert run.release_scope["mode"] == "build"
            assert run.release_scope["status"] == RS.RESOLVED
            body = "\n".join(PE.evidence_lines(repo, run))
        finally:
            RS.fetch_pr_files, PE._changed = old_fetch, old_changed
            os.environ.pop("GITHUB_REPOSITORY", None)
    assert "Outside the release, not in the approved analysis (1)" in body
    assert "`src/main/java/owner/OwnerMapper.java`" in body


def test_build_scope_in_another_repo_takes_only_its_rows():
    run, repo, hd, ex = _drive(_doc(MULTI_TABLE), STORY_PRS)       # analysed in member-portal
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    os.environ["GITHUB_REPOSITORY"] = "other-org/mobile-app"       # built in mobile-app
    try:
        with tempfile.TemporaryDirectory() as d:
            bs = RS.build_scope(Path(d), pub, fetch=_fake_fetch)
    finally:
        os.environ.pop("GITHUB_REPOSITORY", None)
    assert bs["analysis_files"] == ["src/app/name.pipe.ts", "src/app/owner.service.ts"]
    assert bs["prs"] == ["#7"] and bs["files"] == ["src/app/owner.service.ts"]


def test_build_prompt_limits_the_run_to_its_own_repo():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
    try:
        with tempfile.TemporaryDirectory() as d:
            repo, hd = _setup(d)
            run = RunState(feature_id="PC-9", story=_pub(_doc(MULTI_TABLE)), current_phase="context",
                           story_path=AN.doc_rel(HarnessConfig(), "PC-9"))
            for pid in ("context", "prompt_steps", "coding"):
                p = build_task_prompt(phase_by_id(pid), run, repo)
                assert "THIS RUN IS IN acme/member-portal" in p, pid
                assert "Rows for other repositories" in p, pid
    finally:
        os.environ.pop("GITHUB_REPOSITORY", None)


def test_suggested_fix_is_an_approach_not_code_to_copy():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="bug_analysis",
                       mode="analysis")
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "the APPROACH for the recommended option, in words" in p
        assert "at most about 15 lines" in p and "more than 8 files" in p
        run = RunState(feature_id="PC-9", story=_pub(_doc(FILES_TABLE)), current_phase="coding",
                       story_path=AN.doc_rel(HarnessConfig(), "PC-9"))
        p = build_task_prompt(phase_by_id("coding"), run, repo)
        assert "reviewed APPROACH to follow" in p and "do not copy" in p
        assert "is the change to make" not in p

def test_stamp_records_this_repo_and_the_other_repos_read():
    src = {"repository": "BCBSM/dx_mpa_responsive-harness", "commit": "e525f5b",
           "branch": "MPR_DEV", "analysed_at": "t", "story_path": "s", "story_sha256": "h",
           "run_id": "1", "actor": "a",
           "other_repos": [{"repo": "BCBSM/dx_mpa", "branch": "release/MPR_AWS_202612",
                            "commit": "4100891"}]}
    blk = AN.stamp_block(src)
    assert "> - Repository: `BCBSM/dx_mpa_responsive-harness`" in blk
    assert "> - Also read: `BCBSM/dx_mpa` on `release/MPR_AWS_202612` @ `4100891`" in blk
    assert blk.index("Repository:") < blk.index("Commit:") < blk.index("Also read:")
    # An older src without the new keys still renders.
    old = {k: v for k, v in src.items() if k not in ("repository", "other_repos")}
    assert "> - Repository: `unknown`" in AN.stamp_block(old)
    # End to end: the published document names the repo it ran in.
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert "> - Repository: `acme/member-portal`" in pub


# ---------------------------- build: suggested fix optional, criteria required
def _trim(doc, drop_suggested=True, drop_b=False, drop_rec=False, add_b=True):
    """The test document as a reviewer might trim it."""
    if add_b:
        doc = doc.replace("**Recommendation:** A",
                          "### Option B — map names in the UI\n\n- **Change:** map names in "
                          "the frontend\n\n**Recommendation:** A")
    if drop_b:
        doc = doc.replace("### Option B — map names in the UI\n\n- **Change:** map names in "
                          "the frontend\n\n", "")
    if drop_rec:
        doc = doc.replace("**Recommendation:** A\n", "")
    if drop_suggested:
        i, j = doc.index("## 12. Suggested code fix"), doc.index("## 13. Acceptance criteria")
        doc = doc[:i] + "## 12. Suggested code fix\n\n" + doc[j:]
    return doc


def test_build_accepts_an_empty_suggested_fix_when_the_option_is_clear():
    full = _doc(FILES_TABLE)
    assert AN.approved_fix(_trim(full, drop_suggested=False)) == "suggested"
    # Two options and a Recommendation line.
    assert AN.content_problems(_trim(full), for_build=True) == []
    assert AN.approved_fix(_trim(full)) == "options"
    # Option B removed, Recommendation removed too: one option left is enough.
    assert AN.content_problems(_trim(full, drop_b=True, drop_rec=True), for_build=True) == []


def test_build_still_stops_without_a_clear_option_or_criteria():
    full = _doc(FILES_TABLE)
    p = AN.content_problems(_trim(full, drop_rec=True), for_build=True)
    assert p and "no approved fix" in p[0]                     # A and B, none chosen
    no_opts = _trim(full).replace("## 6. Fix options", "## 6. Something else")
    assert "no approved fix" in AN.content_problems(no_opts, for_build=True)[0]
    tpl = _trim(full).replace("- **Change:** join first and last name",
                              "- **Change:** <what changes, in words>").replace(
        "- **Change:** map names in the frontend", "- **Change:** <what changes>")
    assert "no approved fix" in AN.content_problems(tpl, for_build=True)[0]
    no_ac = _trim(full).split("## 13. Acceptance criteria")[0] + "## 14. Lead approval\n"
    assert any("Acceptance criteria" in x for x in AN.content_problems(no_ac, for_build=True))


def test_publish_time_still_requires_the_suggested_fix():
    assert "Suggested code fix" in AN.content_problems(_trim(_doc(FILES_TABLE)))[0]
    template_only = _trim(_doc(FILES_TABLE)).replace(
        "## 12. Suggested code fix\n\n",
        "## 12. Suggested code fix\n\n### `<path>` (<repository>)\n\n"
        "- **Change:** <what changes, where (method or line), and why, in words>\n"
        "- **Code:** <a short snippet only where the exact logic matters>\n\n")
    assert AN.content_problems(template_only)                   # placeholders only


def test_build_precheck_runs_with_an_empty_suggested_fix():
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        sm, run = _sm_build(repo, hd)
        run.story_path = "stories/PC-9/PC-9-analysis.md"
        run.story = _pub(_trim(_doc(FILES_TABLE), drop_b=True))
        assert sm._prepare_release_scope(run, phase_by_id("context")) is False
        sm, run = _sm_build(repo, hd)
        run.story_path = "stories/PC-9/PC-9-analysis.md"
        run.story = _pub(_trim(_doc(FILES_TABLE), drop_rec=True))
        assert sm._prepare_release_scope(run, phase_by_id("context")) is True
        assert "no approved fix" in run.halt_detail
    os.environ.pop("GITHUB_REPOSITORY", None)


def test_build_prompt_falls_back_to_the_recommended_option():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=_pub(_trim(_doc(FILES_TABLE))), current_phase="context",
                       story_path=AN.doc_rel(HarnessConfig(), "PC-9"))
        p = build_task_prompt(phase_by_id("context"), run, repo)
        assert "the recommended option in its 'Fix options' / 'Implementation options' section" in p
        assert "build only that option" in p


# ------------------------------------------ contract dependencies, per repo
def test_multi_repo_analysis_records_a_contract_line_per_repo():
    run, repo, hd, ex = _drive(_doc(MULTI_TABLE), STORY_PRS)
    assert run.status == "done", (run.status, run.halt_detail)
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert AN.contract_for(pub, "other-org/mobile-app") == "other-org/shared-lib"
    assert AN.contract_for(pub, "shared-lib") == "None"
    assert AN.contract_for(pub, "acme/member-portal") == ""         # not a fix repo
    assert "- `other-org/mobile-app` requires a new or changed contract from: **other-org/shared-lib**" in pub
    import handoff as HO
    # The bug report's single line is not carried into a multi-repo document.
    blk = pub[pub.index(AN.LINES_BEGIN):pub.index(AN.LINES_END)]
    assert HO._LINE_RX.search(blk) is None


def test_multi_repo_analysis_without_a_row_per_repo_is_not_published():
    table = MULTI_TABLE.replace("| other-org/shared-lib | None |\n", "")
    run, repo, hd, ex = _drive(_doc(table), STORY_PRS)
    assert run.status == "halted" and run.halt_gate == HG.ARTIFACT_MISSING
    assert "other-org/shared-lib" in run.halt_detail
    placeholder = MULTI_TABLE.replace("| other-org/shared-lib | None |",
                                      "| other-org/shared-lib | <None or owner/name> |")
    run, repo, hd, ex = _drive(_doc(placeholder), STORY_PRS)
    assert run.status == "halted" and "shared-lib" in run.halt_detail


def test_single_repo_analysis_keeps_the_bug_report_line():
    run, repo, hd, ex = _drive(_doc(FILES_TABLE), STORY_PRS)
    pub = (repo / run.analysis_doc).read_text(encoding="utf-8")
    import handoff as HO
    assert HO.parse_requirement(pub).status == "none"
    assert AN.contract_for(pub, "acme/member-portal") is None


def test_build_dependency_gate_uses_its_own_row():
    from phases import phase_by_id
    run0, repo0, hd0, ex0 = _drive(_doc(MULTI_TABLE), STORY_PRS)
    pub = (repo0 / run0.analysis_doc).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        logs = []
        sm = StateMachine(ScriptedExecutor(""), hd, repo_root=repo, log=logs.append)
        rel = AN.doc_rel(HarnessConfig(), "PC-9")
        # Provider: None -> passes.
        os.environ["GITHUB_REPOSITORY"] = "other-org/shared-lib"
        run = RunState(feature_id="PC-9", story=pub, current_phase="context", story_path=rel)
        assert sm._dependency_gate(run, phase_by_id("context")) is False
        assert any("from: None" in str(x) for x in logs)
        # Consumer: needs the provider's contract attached -> stops without it.
        os.environ["GITHUB_REPOSITORY"] = "other-org/mobile-app"
        run = RunState(feature_id="PC-9", story=pub, current_phase="context", story_path=rel)
        assert sm._dependency_gate(run, phase_by_id("context")) is True
        assert "shared-lib" in (run.last_feedback or "")
        # A repo with no row: left to the fix-location check.
        os.environ["GITHUB_REPOSITORY"] = "acme/member-portal"
        run = RunState(feature_id="PC-9", story=pub, current_phase="context", story_path=rel)
        assert sm._dependency_gate(run, phase_by_id("context")) is False
    os.environ.pop("GITHUB_REPOSITORY", None)


def test_analysis_prompt_asks_for_the_contract_table():
    from sdk_runner import _phase_instruction as build_task_prompt
    from phases import phase_by_id
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _setup(d)
        run = RunState(feature_id="PC-9", story=STORY_PRS, current_phase="bug_analysis",
                       mode="analysis")
        p = build_task_prompt(phase_by_id("bug_analysis"), run, repo)
        assert "'### Contract dependencies'" in p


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
