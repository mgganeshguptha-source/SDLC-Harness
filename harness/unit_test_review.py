"""
unit_test_review.py — build mode: an independent review of the unit TESTS a run wrote.

WHY
In build mode code_review runs before unit_testing and is told never to look at
tests: it judges the production change. After unit_testing the only checks were
the build gate (the tests compile and pass) and the coverage gate (they run
enough lines). Neither notices a test that runs the code and checks nothing, a
test that asserts a bug as correct, a flaky test, or test data that looks like
real member data. And the validation phase that follows cites tests as evidence
that an acceptance criterion is met. Unit-test mode already had a review of
tests (unit_test_mode.review_rules); build mode had none.

WHERE IT RUNS
    ... coding -> code_review -> unit_testing [build gate] -> unit_test_review
        -> validation -> documentation -> raise_pr
After the build gate on unit_testing is green, so the reviewer only sees tests
that compile, pass and meet coverage; before validation, so a test that checks
nothing cannot be cited as evidence that a criterion is met.

WHAT IT JUDGES
Only the test files this run created or changed (the diff against the base
branch, limited to the repo's test globs), with the production files this run
changed shown read-only for reference. Same blocking classes as unit-test mode:
ASSERTION, CORRECTNESS, ISOLATION, SECURITY, CONTRACT. Everything else is a
[NOTE]. A test that exposes a likely production defect is a [NOTE] starting
'SUSPECTED DEFECT:' and goes to the PR; production code is code_review's, so this
gate never sends work to coding.

GATE (state_machine.py, test_review_gate)
  VERDICT: PASS                  -> validation
  CHANGES_REQUESTED (blocking)   -> unit_testing with the issues as feedback,
                                    then the build gate, then this review again;
                                    bounded by max_unit_test_review_retries
                                    (default 2), then halt (gate unit_test_review)
  verdict file not written       -> halt at once, no retry used (stale verdict)

SKIPPED (by exception, never a model call) when unit_testing is skipped
(skip_phases, or unit_tests: none), when unit_test_review is in skip_phases, or
when this run wrote no test file (e.g. a no-tests reason was accepted).
Unit-test mode runs the same phase as its second step (unit_testing ->
unit_test_review -> raise_pr) with its own framing (unit_test_mode.review_task,
review_dossier and review_feedback). There it is never skipped.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

PHASE_ID = "unit_test_review"
VERDICT_FILE = ".harness/unit-test-review.md"
_CODE_EXT = (".java", ".kt", ".ts")
_FILE_CAP = 40_000
_DIFF_CAP = 20_000
_TOTAL_CAP = 200_000
_MAX_PROD_FILES = 12


def _git(repo_root: Path, *args) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True,
                           text=True, timeout=60)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _base_ref() -> str:
    try:
        import handoff as _HO
        return _HO.base_ref_from_env()
    except Exception:
        return ""


def _changed(repo_root: Path) -> list:
    """Files this run changed: against the base branch when it is known (the
    workflow sets HARNESS_BASE_BRANCH), else the working tree's changes."""
    root = Path(repo_root)
    changed = []
    try:
        import handoff as _HO
        changed = _HO.changed_files(root, _base_ref())
    except Exception:
        changed = []
    if not changed:
        out = _git(root, "status", "--porcelain", "--untracked-files=all")
        for ln in out.splitlines():
            if not ln.strip():
                continue
            path = ln[3:].strip()
            if " -> " in path:                     # a rename: keep the new name
                path = path.split(" -> ", 1)[1]
            changed.append(path.strip('"'))
    return [c.replace("\\", "/") for c in dict.fromkeys(changed)
            if not c.startswith((".harness/", "audit/", "metrics/"))]


def test_files(repo_root, cfg) -> list:
    """Test files (code, not resources) this run created or changed."""
    root = Path(repo_root)
    return sorted(f for f in _changed(root)
                  if f.endswith(_CODE_EXT) and cfg.is_test_file(f) and (root / f).is_file())


def skip_reason(run, repo_root, cfg) -> str:
    """Why the phase does not run for this run, or '' when it runs."""
    from unit_test_mode import is_unit_test
    if is_unit_test(run):
        # The review is the point of the mode's second phase: never skipped
        # (fail closed — with no test file the gate fails, it does not pass).
        return ""
    skip = list(getattr(cfg, "skip_phases", None) or [])
    if "unit_testing" in skip:
        return ("unit_testing is skipped for this repo (skip_phases or unit_tests: none) "
                "— there are no AI-written tests to review")
    if PHASE_ID in skip:
        return "unit_test_review is in skip_phases"
    if not test_files(repo_root, cfg):
        return "this run wrote or changed no test file — nothing to review"
    return ""


def _read(path: Path, cap: int) -> str | None:
    try:
        t = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    if len(t) > cap:
        t = t[:cap] + "\n... [TRUNCATED by harness — file cap reached]"
    return t


def _on_base(repo_root: Path, base: str, rel: str) -> bool:
    if not base:
        return False
    return bool(_git(repo_root, "cat-file", "-t", f"{base}:{rel}").strip())


def dossier(repo_root, run, cfg, log=print) -> str | None:
    """Review material: every test file this run wrote or changed (full text,
    plus the diff for a test that already existed on the base branch, so a
    weakened assertion is visible), and the production files this run changed.
    None when there is no test file to review."""
    root = Path(repo_root)
    tests = test_files(root, cfg)
    if not tests:
        return None
    base = _base_ref()
    parts, modified = [], 0
    for rel in tests:
        t = _read(root / rel, _FILE_CAP)
        if t is None:
            continue
        if _on_base(root, base, rel):
            modified += 1
            diff = _git(root, "diff", base, "--", rel)
            if len(diff) > _DIFF_CAP:
                diff = diff[:_DIFF_CAP] + "\n... [TRUNCATED by harness — diff cap reached]"
            parts.append(f"--- EXISTING TEST FILE CHANGED BY THIS RUN (full current content): "
                         f"{rel} ---\n{t}")
            if diff.strip():
                parts.append(f"--- DIFF OF {rel} AGAINST THE BASE BRANCH (a removed or "
                             f"loosened assertion is a (CONTRACT) issue) ---\n{diff}")
        else:
            parts.append(f"--- NEW TEST FILE WRITTEN BY THIS RUN: {rel} ---\n{t}")
    prod = [f for f in (getattr(run, "changed_main_files", None) or [])
            if (root / f).is_file()]
    if not prod:
        prod = [f for f in _changed(root)
                if f.endswith(_CODE_EXT) and cfg.is_source_file(f) and (root / f).is_file()]
    for rel in prod[:_MAX_PROD_FILES]:
        t = _read(root / rel, _FILE_CAP)
        if t is not None:
            parts.append(f"--- PRODUCTION CODE CHANGED BY THIS RUN (reference only, already "
                         f"reviewed): {rel} ---\n{t}")
    d = "\n\n".join(parts)
    if len(d) > _TOTAL_CAP:
        d = d[:_TOTAL_CAP] + "\n... [TRUNCATED by harness — dossier cap reached]"
    log(f"  [{PHASE_ID}] dossier: {len(tests)} test file(s) ({modified} already on the base "
        f"branch), {min(len(prod), _MAX_PROD_FILES)} production file(s), {len(d)} chars")
    return d


def task(run, rr: str, dossier_text: str | None, src_main: str, src_test: str,
         story: str | None = None) -> str:
    """The phase prompt. Unit-test mode keeps its own framing (tests for
    existing, unchanged code; classes under test from the batch)."""
    import unit_test_mode as _UTm
    if _UTm.is_unit_test(run):
        return _UTm.review_task(run, rr, dossier_text, src_main, src_test,
                                verdict_rel=VERDICT_FILE)
    from unit_test_mode import review_rules
    head = (f"Unit-test review for story {run.feature_id}.\n"
            f"  STORY: {run.story if story is None else story}\n")
    rules = review_rules(rr, verdict_rel=VERDICT_FILE, build_mode=True)
    if dossier_text:
        return (head + "ALL review material is INLINE below — every test file this run "
                "wrote or changed (with its diff when the file already existed) and the "
                "production files this run changed. Do NOT read any other file; reads "
                "are disabled for this phase.\n" + rules +
                "\n\n================ REVIEW MATERIAL (inlined by harness) ================\n\n"
                f"{dossier_text}\n\n================ END REVIEW MATERIAL ================\n")
    return (head + f"Read (read-only) the test files under {src_test} that this run "
            f"created or changed, and the production code they test under {src_main}.\n"
            + rules)


def feedback(issues_block: str, run=None) -> str:
    """What unit_testing is told when the review sends it back."""
    import unit_test_mode as _UTm
    if run is not None and _UTm.is_unit_test(run):
        return _UTm.review_feedback(issues_block)
    return ("An INDEPENDENT reviewer requested changes to the UNIT TESTS you wrote. Fix "
            "the tests to address every issue below. Do NOT change production code; it "
            "was reviewed separately. Do not weaken or delete a test to make an issue go "
            "away.\n"
            f"Reviewer issues:\n{issues_block}")
