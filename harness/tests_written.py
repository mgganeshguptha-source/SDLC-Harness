"""
tests_written.py — unit_testing must write a test, or say why none is needed
(backlog #7).

WHY
unit_testing could finish "OK" without writing a single test. With the build
gate off, or with min_coverage 0 (the Angular build-only setup), nothing
noticed: the PR went out with production changes and no tests. Some stories
genuinely need none (a template-only or config-only change), so a blanket halt
is wrong too.

WHAT IT DOES (after unit_testing finishes OK; not when the phase is skipped by
skip_phases)
  - the phase wrote or changed at least one test file    -> carry on
  - this story already has tests: the phase changed none
    now, but an earlier pass or run of the story wrote
    some (a resume re-enters with them in place), and no
    gate sent the phase back to change them              -> carry on; the build and
                                                            coverage gates judge them
  - nothing to test: build mode and coding changed no
    production file                                      -> carry on
  - build mode, no test written, and the phase wrote a
    reason to .harness/no-tests.md                       -> carry on; the reason
                                                            goes into the PR body
  - otherwise                                            -> back to unit_testing
                                                            ONCE with feedback;
                                                            the second time, halt
                                                            (gate no_tests)
Unit-test mode accepts no reason: writing tests is the whole point of the run.

A test file is a file under the repo's test globs with a code extension
(.java, .kt, .ts) — a JSON test resource on its own is not a test.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

NO_TESTS_FILE = ".harness/no-tests.md"
PR_MARKER = "<!-- harness:no-tests-reason -->"
_COUNTER = "__no_tests__"
_CODE_EXT = (".java", ".kt", ".ts")
_MIN_REASON = 20          # characters; "n/a" is not a reason


def _files(repo_root: Path) -> list:
    try:
        r = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                           cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:
        pass
    skip = {".git", "node_modules", "target", ".harness", "dist"}
    return [p.relative_to(repo_root).as_posix() for p in repo_root.rglob("*")
            if p.is_file() and not (skip & set(p.relative_to(repo_root).parts))]


def snapshot(repo_root, cfg) -> dict:
    """{test file: content hash} for every test file in the tree now."""
    repo_root = Path(repo_root)
    out = {}
    for rel in _files(repo_root):
        rel = rel.replace("\\", "/")
        if not rel.endswith(_CODE_EXT) or not cfg.is_test_file(rel):
            continue
        try:
            out[rel] = hashlib.sha1((repo_root / rel).read_bytes()).hexdigest()
        except Exception:
            continue
    return out


def written(before: dict, after: dict) -> list:
    """Test files added or changed between two snapshots (deletions excluded)."""
    return sorted(f for f, h in after.items() if before.get(f) != h)


def already_written(repo_root, cfg) -> list:
    """Test files this story added or changed against its base branch, whatever pass
    or run wrote them. [] when git cannot tell."""
    try:
        import handoff as _HO
        files = _HO.changed_files(Path(repo_root), _HO.base_ref_from_env())
    except Exception:
        return []
    return sorted(f for f in files
                  if f.endswith(_CODE_EXT) and cfg.is_test_file(f)
                  and (Path(repo_root) / f).is_file())


def read_reason(repo_root) -> str:
    try:
        t = (Path(repo_root) / NO_TESTS_FILE).read_text(encoding="utf-8").strip()
    except Exception:
        return ""
    return t if len(t) >= _MIN_REASON else ""


def prompt_note(rr: str, unit_test_mode: bool) -> str:
    """Told to unit_testing up front, so a reasoned 'no tests' is not a surprise."""
    if unit_test_mode:
        return ""
    return (f"\nIF THIS CHANGE NEEDS NO NEW OR CHANGED TEST (for example a template-, "
            f"style- or configuration-only change with no logic to test), write no test "
            f"and instead write one or two sentences saying why to {rr}/{NO_TESTS_FILE} "
            f"(the .harness folder exists). The harness puts that reason in the pull "
            f"request. Finishing with neither a test nor that file sends this phase "
            f"back.\n")


def after_phase(sm, run, phase, before: dict | None) -> bool:
    """True = the run was sent back or halted here (and saved)."""
    if before is None or phase.id != "unit_testing":
        return False
    if getattr(sm, "_validator", None) is not None:
        return False                    # tests inject their own gate (as compile_check)
    import halt_gates as HG
    import unit_test_mode as UT
    from config import HarnessConfig
    repo_root = Path(sm.repo_root)
    cfg = HarnessConfig.load(sm.harness_dir, repo_root=repo_root)
    new = written(before, snapshot(repo_root, cfg))
    if new:
        run.iterations.pop(_COUNTER, None)
        run.no_tests_reason = ""
        sm.log(f"  [tests] unit_testing wrote or changed {len(new)} test file(s)")
        return False
    # On a resume the story's tests are already on the working branch. "They cover
    # it" is a valid answer then; insisting on a change bought a second Opus pass
    # for nothing (OP014-39827). Not when a gate sent the phase back: that feedback
    # asked for a change.
    if run.approvals.get(phase.id) != "rejected":
        have = already_written(repo_root, cfg)
        if have:
            run.iterations.pop(_COUNTER, None)
            run.no_tests_reason = ""
            sm.log(f"  [tests] no change needed: this story already has {len(have)} test "
                   f"file(s), e.g. {have[0]} — on to the build gate")
            return False
    ut = UT.is_unit_test(run)
    if not ut and not (getattr(run, "changed_main_files", None) or []):
        sm.log("  [tests] no test written; coding changed no production file — nothing "
               "to test")
        return False
    reason = "" if ut else read_reason(repo_root)
    if reason:
        run.no_tests_reason = reason[:2000]
        sm.log(f"  [tests] no test written; reason given in {NO_TESTS_FILE} "
               f"(goes into the PR): {reason.splitlines()[0][:160]}")
        return False

    tries = int(run.iterations.get(_COUNTER, 0) or 0)
    what = ("the classes in this batch" if ut
            else "the production files this run changed: "
            + ", ".join((run.changed_main_files or [])[:8]))
    if tries == 0:
        fb = (f"NO TESTS WRITTEN: the unit_testing phase finished without writing or "
              f"changing any test file, for {what}. Write the tests now."
              + ("" if ut else f" If this change truly needs no test, write the reason "
                 f"to {NO_TESTS_FILE} instead."))
        sm.log(f"  ! NO TESTS WRITTEN — looping back to 'unit_testing' once")
        run.iterations[_COUNTER] = 1
        run.iterations[phase.id] = 0
        run.approvals[phase.id] = "rejected"
        run.last_feedback = fb
        run.current_phase = phase.id
        run.status = "running"
        run.save(sm.harness_dir)
        return True

    msg = ("\n  ================ NO TESTS WRITTEN: HALTED ================\n"
           f"  unit_testing finished twice without writing a test for {what}.\n"
           + ("" if ut else f"  It also gave no reason in {NO_TESTS_FILE}.\n")
           + "  A person decides: add the tests on harness-wip/"
           + f"{run.feature_id} and resume\n"
             "  from validation, or add guidance to the story and resume from\n"
             "  unit_testing.\n"
             "  =========================================================\n")
    sm.log(msg)
    run.status = "halted"
    run.halt_gate = HG.NO_TESTS
    run.halt_detail = "unit_testing wrote no test"
    run.last_feedback = msg
    run.save(sm.harness_dir)
    return True


def add_to_pr_body(repo_root, run) -> bool:
    """State in the PR why the change carries no test. Written by the harness."""
    reason = (getattr(run, "no_tests_reason", "") or "").strip()
    f = Path(repo_root) / ".harness" / "pr-body.md"
    if not reason or not f.is_file():
        return False
    text = f.read_text(encoding="utf-8")
    if PR_MARKER in text:
        return False
    quoted = "\n".join("> " + ln for ln in reason.splitlines())
    f.write_text(text.rstrip() + "\n\n" + PR_MARKER + "\n## No unit tests in this change\n\n"
                 "The test-writing phase wrote no test and gave this reason. Check that "
                 "you agree before approving.\n\n" + quoted + "\n", encoding="utf-8")
    return True
