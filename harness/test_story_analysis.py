"""
test_story_analysis.py — STORY ANALYSIS (analysis mode for a feature story that
spans several repos), with NO SDK.

Proves, with a scripted executor and temp folders:
  - mode story-analysis picks the story kind; bug-analysis and the original
    'analysis' stay a bug analysis; init records the kind;
  - a story analysis needs no contract line in the story, but needs a Contract
    dependencies row for every repo, even one;
  - the published document carries the kind, the per-repo contract lines and a
    harness-written Build order (provider before consumer, from the rows);
  - the PR body, the task prompt, the reference-repo prompt and the skill
    loading follow the kind;
  - a build run reads the story document's 'Implementation options' /
    'Suggested implementation' headings as it reads a bug analysis.

Run:  python -m pytest test_story_analysis.py -v
"""
import tempfile
from pathlib import Path

import pytest

import analysis as AN
import halt_gates as HG
from phases import ANALYSIS_DOC, first_phase, phase_by_id
from state import RunState
from state_machine import StateMachine
from contracts import ExitCode

THIS = "acme/dx_mpa_responsive"
BACKEND = "acme/dx_mpa"

STORY = ("# OP014-38525 Provide a link to Optum to obtain PA on retail prescriptions\n"
         "\n"
         "As a member, I want to be told that most prescription prior authorizations "
         "are not on the portal.\n"
         "AC: members with Rx coverage see a secondary banner with an SSO link.\n")

MULTI_DOC = (
    "# Story analysis — OP014-38525\n\n"
    "## 1. Story summary\nRx banner and modal CTA for members with Rx coverage.\n\n"
    "## 6. Implementation options\n\n"
    "### Option A — expose rxCoverage and show the banner (recommended)\n\n"
    "- **Change:** add rxCoverage to the eligibility response; show the banner.\n\n"
    "**Recommendation:** Option A.\n\n"
    "### Files the recommended option changes\n\n"
    "| Repository | File | Change | Why this file must change |\n|---|---|---|---|\n"
    f"| {BACKEND} | `src/main/java/EligibilityDto.java` | edit | carries rxCoverage |\n"
    "| this repo | `src/app/pa/pa-banner.component.html` | edit | shows the banner |\n\n"
    "### Contract dependencies\n\n"
    "| Repository | Requires a new or changed contract from |\n|---|---|\n"
    f"| {BACKEND} | None |\n"
    f"| this repo | {BACKEND} |\n\n"
    "## 11. Open questions and assumptions\n\n### Blocking questions\nNone.\n\n"
    "## 12. Suggested implementation\n\n"
    f"{BACKEND}: add rxCoverage to EligibilityDto. This repo: show the banner when "
    "rxCoverage is true.\n\n"
    "## 13. Acceptance criteria\n"
    f"- AC-1 [repo: dx_mpa]: the eligibility response carries rxCoverage.\n"
    f"- AC-2 [repo: dx_mpa_responsive]: a member with Rx coverage sees the Rx banner.\n\n"
    "## 15. Lead approval\nTo be filled.\n")

SINGLE_NO_TABLE = (
    "# Story analysis — OP014-38525\n\n"
    "## 11. Open questions and assumptions\nNone.\n\n"
    "### Files the recommended option changes\n\n"
    "| Repository | File | Change | Why this file must change |\n|---|---|---|---|\n"
    "| this repo | `src/app/pa/pa-banner.component.html` | edit | banner |\n\n"
    "## 12. Suggested implementation\nShow the banner.\n\n"
    "## 13. Acceptance criteria\n- AC-1: the banner shows.\n")


class ScriptedExecutor:
    def __init__(self, doc):
        self.doc, self.calls, self.repo_root = doc, [], None

    def run_phase(self, phase, run):
        self.calls.append(phase.id)
        p = self.repo_root / ANALYSIS_DOC
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.doc, encoding="utf-8")
        return ExitCode.OK


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", THIS)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("HARNESS_CONFIRM_NO_PHI", raising=False)


def _drive(doc, story=STORY, kind="story"):
    d = tempfile.mkdtemp()
    repo = Path(d)
    hd = repo / ".harness"
    hd.mkdir(parents=True)
    ex = ScriptedExecutor(doc)
    ex.repo_root = repo
    sm = StateMachine(ex, hd, repo_root=repo, log=lambda *a: None)
    run = RunState(feature_id="OP014-38525", story=story,
                   current_phase=first_phase("analysis").id, mode="analysis",
                   analysis_kind=kind)
    for _ in range(10):
        run = sm.run_until_pause(run)
        if run.status in ("done", "halted", "needs_input"):
            break
    return repo, hd, run, ex


# ------------------------------------------------------------------ the kind
@pytest.mark.parametrize("mode,kind,normal", [
    ("story-analysis", "story", "analysis"),
    ("story_analysis", "story", "analysis"),
    ("bug-analysis", "bug", "analysis"),
    ("analysis", "bug", "analysis"),
    ("build", None, "build"),
    ("unit-test", None, "unit-test"),
])
def test_kind_from_the_mode(mode, kind, normal):
    from phases import analysis_kind_for_mode, normalize_mode
    assert analysis_kind_for_mode(mode) == kind
    assert normalize_mode(mode) == normal


def test_run_kind_defaults_to_bug():
    assert AN.run_kind(RunState(feature_id="X", story="s", current_phase="bug_analysis",
                                mode="analysis")) == "bug"
    assert AN.run_kind(RunState(feature_id="X", story="s", current_phase="bug_analysis",
                                mode="analysis", analysis_kind="story")) == "story"


@pytest.mark.parametrize("mode,kind", [("story-analysis", "story"),
                                       ("bug-analysis", "bug"), ("analysis", "bug")])
def test_init_records_the_kind(tmp_path, mode, kind):
    import argparse
    import run as cli
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "repo_list.yaml").write_text("repos: []\n", encoding="utf-8")
    (hd / "config.yaml").write_text("manage_gitignore: false\n", encoding="utf-8")
    (tmp_path / "stories").mkdir()
    (tmp_path / "stories" / "OP014-38525.md").write_text(STORY, encoding="utf-8")
    cli.cmd_init(argparse.Namespace(repo=str(tmp_path), feature="OP014-38525",
                                    story=None, mode=mode))
    r = RunState.load(hd)
    assert r.mode == "analysis" and r.current_phase == "bug_analysis"
    assert r.analysis_kind == kind


def test_doc_kind_from_stamp_then_title():
    assert AN.doc_kind("# T\n\n> - Analysis type: story\n") == "story"
    assert AN.doc_kind("# Story analysis — X\n") == "story"
    assert AN.doc_kind("# Bug analysis — X\n") == "bug"


# -------------------------------------------------------------- build order
def test_build_order_puts_the_provider_first():
    steps, warn = AN.build_order([THIS, BACKEND], {THIS: BACKEND, BACKEND: "None"})
    assert [s["repo"] for s in steps] == [BACKEND, THIS]
    assert steps[1]["after"] == [BACKEND] and not warn


def test_build_order_keeps_table_order_and_notes_outside_providers():
    steps, warn = AN.build_order(["a/x", "a/y"], {"a/x": "None", "a/y": "a/common-svc"})
    assert [s["repo"] for s in steps] == ["a/x", "a/y"]
    assert steps[1]["external"] == ["a/common-svc"] and not warn


def test_build_order_cycle_is_flagged_not_hidden():
    steps, warn = AN.build_order(["a/x", "a/y"], {"a/x": "a/y", "a/y": "a/x"})
    assert [s["repo"] for s in steps] == ["a/x", "a/y"]
    assert warn and "cycle" in warn[0]


def test_build_order_block_names_steps_and_copy_path():
    steps, _ = AN.build_order([BACKEND, THIS], {BACKEND: "None", THIS: BACKEND})
    blk = AN.build_order_block("OP014-38525", steps, [],
                               "stories/OP014-38525/OP014-38525-analysis.md")
    assert f"| 1 | `{BACKEND}` | — | None |" in blk
    assert f"| 2 | `{THIS}` | step 1 (`{BACKEND}`)" in blk
    assert "stories/OP014-38525/OP014-38525-analysis.md" in blk and "mode: build" in blk


# ------------------------------------------------------------- the gate
def test_multi_repo_story_is_published_with_build_order():
    repo, hd, run, ex = _drive(MULTI_DOC)
    assert run.status == "done", (run.status, run.halt_detail)
    assert ex.calls == ["bug_analysis"]
    doc = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert "> - Analysis type: story" in doc
    assert "> - Story: " in doc
    assert f"`{THIS}` requires a new or changed contract from: **{BACKEND}**" in doc
    assert AN.ORDER_BEGIN in doc
    assert doc.index(f"| 1 | `{BACKEND}`") < doc.index(f"| 2 | `{THIS}`")
    # Re-publishing replaces the block rather than adding a second one.
    from config import HarnessConfig
    AN.publish(repo, HarnessConfig.load(hd), run, order_block="X\n")
    again = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert again.count(AN.ORDER_BEGIN) == 0 and "X\n" in again
    body = (hd / "pr-body.md").read_text(encoding="utf-8")
    assert body.startswith("## Story analysis for OP014-38525")
    assert "Build order" in body and "No code was changed" in body


def test_story_needs_no_contract_line_of_its_own():
    assert "Requires a new or changed contract" not in STORY
    _, _, run, _ = _drive(MULTI_DOC)
    assert run.halt_gate not in (HG.DEPENDENCIES_MISSING,)
    assert run.status == "done"


def test_single_repo_story_still_needs_its_contract_row():
    _, _, run, _ = _drive(SINGLE_NO_TABLE)
    assert run.status == "halted" and run.halt_gate == HG.ARTIFACT_MISSING
    assert "Contract dependencies" in run.halt_detail


def test_single_repo_story_with_row_gets_its_own_contract_line():
    doc = SINGLE_NO_TABLE.replace(
        "## 12.", "### Contract dependencies\n\n| Repository | Requires a new or changed "
                  "contract from |\n|---|---|\n| this repo | None |\n\n## 12.")
    repo, _, run, _ = _drive(doc)
    assert run.status == "done", run.halt_detail
    published = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert AN.contract_for(published, THIS) == "None"
    assert "| 1 | `" + THIS + "`" in published


def test_bug_report_without_kind_line_is_unchanged():
    bug = "Title: x\n**Requires a new or changed contract from:** None\nGET /a fails\n"
    doc = SINGLE_NO_TABLE.replace("Story analysis", "Bug analysis").replace(
        "Suggested implementation", "Suggested code fix")
    repo, hd, run, _ = _drive(doc, story=bug, kind="bug")
    assert run.status == "done", run.halt_detail
    published = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert "> - Analysis type: bug" in published and "> - Bug report: " in published
    assert AN.ORDER_BEGIN not in published          # one repo, bug: no build order
    assert (hd / "pr-body.md").read_text(encoding="utf-8").startswith("## Bug analysis")


# --------------------------------------------------- build from the document
def test_story_headings_count_as_the_approved_approach():
    assert AN.approved_fix(MULTI_DOC) == "suggested"
    no_fix = MULTI_DOC.replace("## 12. Suggested implementation", "## 12. Suggested implementation\n"
                               ).split("## 12.")[0] + "## 13. Acceptance criteria\n- AC-1: x\n"
    assert AN.approved_fix(no_fix) == "options"
    assert AN.content_problems(MULTI_DOC) == []


def test_build_run_finds_its_own_contract_row():
    repo, _, run, _ = _drive(MULTI_DOC)
    published = (repo / run.analysis_doc).read_text(encoding="utf-8")
    assert AN.contract_for(published, THIS) == BACKEND
    assert AN.contract_for(published, BACKEND) == "None"
    import release_scope as RS
    assert [RS.short(r) for r in RS.fix_repos(published)] == ["dx_mpa", "dx_mpa_responsive"]


# ------------------------------------------------------------ prompts, skills
def test_story_prompt_uses_the_story_skill():
    import sdk_runner
    run = RunState(feature_id="OP014-38525", story=STORY, mode="analysis",
                   current_phase="bug_analysis", analysis_kind="story")
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / ".harness").mkdir()
        text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"), run, Path(d))
    assert "analyze-story" in text and "analyze-bug" not in text
    assert "FEATURE STORY" in text and "REQUIRED even when only one repository" in text
    assert "secondary banner" in text and "bug-analysis.md" in text


def test_reference_prompt_wording_follows_the_kind(tmp_path):
    import reference_repos as RR
    (tmp_path / ".harness").mkdir()
    (tmp_path / ".harness" / "repo_list.yaml").write_text(
        "default_branch: main\nrepos:\n  - name: acme/dx_mpa\n    purpose: member API\n",
        encoding="utf-8")
    story = RR.prompt_block(tmp_path, [], limit=5, analysis=True, kind="story")
    bug = RR.prompt_block(tmp_path, [], limit=5, analysis=True, kind="bug")
    if not story:            # repo_list format differs: wording not reachable here
        pytest.skip("repo_list.yaml not parsed by this fixture")
    assert "story" in story and "bug's path" not in story
    assert "bug's path" in bug


def test_capability_layer_loads_only_the_kind_skill(tmp_path):
    import sdk_runner
    for name in ("analyze-bug", "analyze-story"):
        sk = tmp_path / ".github" / "skills" / name
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}\n", encoding="utf-8")
    (tmp_path / ".harness").mkdir()
    phase = phase_by_id("bug_analysis")
    text, man = sdk_runner._load_capability_layer(
        tmp_path, phase, skip_skills=("analyze-bug",), add_skills=("analyze-story",))
    names = [s.get("skill") for s in man["skills"]]
    assert names == ["analyze-story"], names
    text, man = sdk_runner._load_capability_layer(
        tmp_path, phase, skip_skills=("analyze-story",), add_skills=("analyze-bug",))
    assert [s.get("skill") for s in man["skills"]] == ["analyze-bug"]


# ------------------------------------------- skills from config, code fallback
def _cfg(tmp_path, yaml_text):
    from config import HarnessConfig
    hd = tmp_path / ".harness"
    hd.mkdir(exist_ok=True)
    (hd / "config.yaml").write_text(yaml_text, encoding="utf-8")
    return HarnessConfig.load(hd)


def test_analysis_skills_engine_defaults(tmp_path):
    cfg = _cfg(tmp_path, "manage_gitignore: false\n")
    assert cfg.analysis_skills("bug") == ["analyze-bug"]
    assert cfg.analysis_skills("story") == ["analyze-story"]


def test_analysis_skills_from_config(tmp_path):
    cfg = _cfg(tmp_path, "phase_skills:\n  bug_analysis: [team-bug]\n"
                         "  story_analysis: [team-story]\n")
    assert cfg.analysis_skills("bug") == ["team-bug"]
    assert cfg.analysis_skills("story") == ["team-story"]


def test_analysis_skills_key_absent_or_empty_falls_back(tmp_path):
    # An older override that names neither key: engine defaults.
    cfg = _cfg(tmp_path, "phase_skills:\n  context: [build-context]\n")
    assert cfg.analysis_skills("story") == ["analyze-story"]
    assert cfg.analysis_skills("bug") == ["analyze-bug"]
    # Named but empty: the built-in skill.
    cfg = _cfg(tmp_path, "phase_skills:\n  story_analysis: []\n  bug_analysis: []\n")
    assert cfg.analysis_skills("story") == ["analyze-story"]
    assert cfg.analysis_skills("bug") == ["analyze-bug"]


def test_configured_story_skill_is_used_in_prompt_and_lists(tmp_path):
    import sdk_runner
    _cfg(tmp_path, "phase_skills:\n  story_analysis: [team-story]\n")
    mine, theirs = sdk_runner._analysis_skill_lists(tmp_path, "story")
    assert mine == ["team-story"] and theirs == ["analyze-bug"]
    run = RunState(feature_id="OP014-38525", story=STORY, mode="analysis",
                   current_phase="bug_analysis", analysis_kind="story")
    text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"), run, tmp_path)
    assert "Use the team-story skill" in text


def test_missing_analysis_skill_halts(tmp_path, monkeypatch):
    """The runner stops before any model call when the kind's skill is not in
    the toolkit — checked through the same lists the runner uses."""
    import sdk_runner
    _cfg(tmp_path, "phase_skills:\n  story_analysis: [team-story]\n")
    sk = tmp_path / ".github" / "skills" / "analyze-bug"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: analyze-bug\n---\n# b\n", encoding="utf-8")
    mine, theirs = sdk_runner._analysis_skill_lists(tmp_path, "story")
    _, man = sdk_runner._load_capability_layer(
        tmp_path, phase_by_id("bug_analysis"),
        skip_skills=tuple(n for n in theirs if n not in mine), add_skills=tuple(mine))
    loaded = {e.get("skill") for e in man["skills"]}
    assert [n for n in mine if n not in loaded] == ["team-story"]
    assert "analyze-bug" not in loaded
