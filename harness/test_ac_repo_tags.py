"""
test_ac_repo_tags.py - acceptance criteria tagged for another repository.

A multi-repo bug analysis tags each AC "[repo: <name>]" and the same document is
the story for each repository's build run. Each run checks only its own
criteria (OP014-41576: AC-1 and AC-4 described dx_mbp-membership-service code
and could only ever be UNVERIFIABLE in dx_mpa-harness).

Run:  python -m pytest harness/test_ac_repo_tags.py -v
"""
from pathlib import Path

import ac_validation as AV
import pr_evidence as PE
import sdk_runner as SR

CONTEXT = """## Acceptance Criteria
- AC-1 [repo: dx_mbp-membership-service]: Laya and Layan get their own person ids.
- AC-2 [repo: dx_mpa-harness]: the legacy overlay path assigns distinct ids.
- AC-3: a single contains-only candidate is still assigned.
- AC-4: [repo: mbp-membership-service] OverlayUtilTest passes unchanged.
- **AC-5** [repo: BCBSM/dx_mpa-harness]: isDemographicDataMatch is unchanged.
- AC-6 [WITHDRAWN]: not needed.
"""

VALIDATION = """# Validation
**VERDICT: PASS**

### AC-1 — UNVERIFIABLE
Laya and Layan get their own person ids.
**Why:** other repo.
**Resolve by:** MANUAL

### AC-2 — MET
**Evidence:** OverlayUtil.getPersonsByDemographicData.
### AC-3 — MET
**Evidence:** x.
### AC-5 — MET
**Evidence:** y.
"""


def _repo(tmp_path, context=CONTEXT, validation=VALIDATION):
    cd = tmp_path / ".github" / "story-context-files"
    cd.mkdir(parents=True)
    (cd / "ctx.md").write_text(context, encoding="utf-8")
    hd = tmp_path / ".harness"
    hd.mkdir()
    if validation is not None:
        (hd / "validation.md").write_text(validation, encoding="utf-8")
    return hd


def test_repo_key_normalises():
    k = AV._repo_key
    assert k("BCBSM/dx_mbp-membership-service") == k("mbp-membership-service")
    assert k("dx_mpa-harness") == k("DX-MPA_HARNESS") == k("https://github.com/BCBSM/dx_mpa-harness.git")
    assert k("dx_mpa-harness") != k("dx_mbp-membership-service")


def test_context_tags_are_read_before_or_after_the_colon(tmp_path):
    _repo(tmp_path)
    acs = dict(AV._context_acs(tmp_path, ".github/story-context-files"))
    assert acs == {"AC-1": "dx_mbp-membership-service", "AC-2": "dx_mpa-harness",
                   "AC-3": "", "AC-4": "mbp-membership-service",
                   "AC-5": "BCBSM/dx_mpa-harness"}


def test_split_by_repo(tmp_path):
    _repo(tmp_path)
    acs = AV._context_acs(tmp_path, ".github/story-context-files")
    here, other = AV.split_by_repo(acs, "BCBSM/dx_mpa-harness")
    assert here == ["AC-2", "AC-3", "AC-5"]
    assert other == {"AC-1": "dx_mbp-membership-service", "AC-4": "mbp-membership-service"}


def test_unknown_current_repo_keeps_every_ac(tmp_path):
    _repo(tmp_path)
    here, other = AV.split_by_repo(AV._context_acs(tmp_path, ".github/story-context-files"), "")
    assert other == {} and len(here) == 5


def test_gate_ignores_other_repo_acs(tmp_path, monkeypatch):
    hd = _repo(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mpa-harness")
    v = AV.scan_validation(tmp_path, hd)
    assert v.verdict == "PASS" and v.passed
    assert v.unverifiable == [] and v.unvalidated == []       # AC-1/AC-4 not counted
    assert set(v.other_repo) == {"AC-1", "AC-4"}


def test_same_story_in_the_other_repo_checks_the_other_acs(tmp_path, monkeypatch):
    hd = _repo(tmp_path, validation="**VERDICT: PASS**\n### AC-1 — MET\n**Evidence:** z.\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mbp-membership-service")
    v = AV.scan_validation(tmp_path, hd)
    assert v.met == ["AC-1"]
    assert v.unvalidated == ["AC-3", "AC-4"]                  # untagged = this repo's
    assert set(v.other_repo) == {"AC-2", "AC-5"}


def test_untagged_story_behaves_as_before(tmp_path, monkeypatch):
    ctx = "- AC-1: one.\n- AC-2: two.\n"
    hd = _repo(tmp_path, context=ctx, validation="### AC-1 — MET\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mpa-harness")
    v = AV.scan_validation(tmp_path, hd)
    assert v.unvalidated == ["AC-2"] and v.other_repo == {}


def test_missing_validation_lists_only_this_repos_acs(tmp_path, monkeypatch):
    hd = _repo(tmp_path, validation=None)
    monkeypatch.setenv("GITHUB_REPOSITORY", "dx_mpa-harness")
    v = AV.scan_validation(tmp_path, hd)
    assert v.verdict == "MISSING" and v.unvalidated == ["AC-2", "AC-3", "AC-5"]


def test_verdict_heading_with_tag_is_read(tmp_path, monkeypatch):
    hd = _repo(tmp_path, validation="### AC-2 [repo: dx_mpa-harness] — NOT_MET\n")
    monkeypatch.setenv("GITHUB_REPOSITORY", "dx_mpa-harness")
    assert AV.scan_validation(tmp_path, hd).not_met == ["AC-2"]


def test_validation_prompt_names_other_repo_acs(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mpa-harness")
    block = SR._other_repo_acs_block(tmp_path, f"{tmp_path}/.github/story-context-files")
    assert "AC-1 (dx_mbp-membership-service)" in block and "AC-4" in block
    assert "AC-2" not in block


def test_pr_body_lists_other_repo_acs(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mpa-harness")

    class _Run:
        feature_id = "OP-1"
    text = "\n".join(PE.evidence_lines(tmp_path, _Run()))
    assert "Criteria for other repositories" in text
    assert "AC-1 → `dx_mbp-membership-service`" in text


# ----------------------------------------------------- the context-phase halt
def _drive(monkeypatch, ac_line, story_extra=""):
    import tempfile
    import test_state_machine as TSM
    monkeypatch.setenv("GITHUB_REPOSITORY", "BCBSM/dx_mpa-harness")
    monkeypatch.setattr(TSM, "_context_body",
                        lambda *a, **k: ("## Acceptance Criteria\n" + ac_line + "\n\n"
                                         "## Clarifications Needed\nNone.\n\n"
                                         "## Design trigger\n**DESIGN REQUIRED: NO**\n\n"
                                         "## Feasibility\n**VERDICT: GO**\n"))
    hd = TSM._hd(tempfile.mkdtemp())
    sm = TSM._sm(TSM.ScriptedExecutor(), hd)
    run = TSM._new_run()
    run.story += story_extra
    for _ in range(60):
        run = sm.run_until_pause(run)
        if run.status == "awaiting_approval":
            run = sm.resolve_gate(run, approved=True)
        elif run.status in ("done", "halted", "needs_input"):
            break
    return run


def test_halts_when_every_ac_is_for_another_repo(monkeypatch):
    run = _drive(monkeypatch, "- AC-1 [repo: dx_mbp-membership-service]: x.")
    assert run.status == "needs_input"
    assert run.halt_detail == "every acceptance criterion is for another repository"
    assert run.current_phase == "context"


def test_continues_when_some_ac_is_for_this_repo(monkeypatch):
    run = _drive(monkeypatch, "- AC-1 [repo: dx_mbp-membership-service]: x.\n"
                              "- AC-2 [repo: dx_mpa-harness]: y.")
    assert run.halt_detail != "every acceptance criterion is for another repository"
    assert run.current_phase != "context" or run.status == "done"
