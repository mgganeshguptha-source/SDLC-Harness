"""
resume.py — re-enter a halted run at a chosen phase, without redoing the phases
that already passed.

THE PROBLEM THIS SOLVES
RunState has always been resumable: it persists to .harness/run-state.json and
records completed_phases + current_phase, which is exactly how the coverage and
review loopbacks already work mid-run. But every CI run starts on a clean runner
with a fresh checkout and calls `run.py init` unconditionally, which overwrites
that state. So the resume capability was built and then discarded on every run.

The visible cost: a halt at code_review forced a full restart, re-running context
(~120K tokens) and prompt_steps (~474K tokens, ~4 credits) to arrive back at the
same failure — the two phases LEAST likely to need redoing. And because those
phases are non-deterministic, the restart could produce a different plan, so the
human's fix might no longer even apply.

WHAT RESUMING MEANS
The working branch (harness-wip/<feature>) carries the source the agent wrote,
.harness/run-state.json, and the artifacts. It belongs to the harness: a
developer edits ONLY the story (base) branch — the story, its attachments and
.harness/config.yaml (see resume_basis.py). Re-running with resume=true checks
the working branch out, takes the developer-owned files from the base branch,
and calls this module, which rewinds the state and hands back to autorun.

With discard_code_on_resume: true (the default) a run that reached coding
re-enters at coding with the code it wrote put back to the base version, so a
bad attempt is redone from the approved plan instead of fixed by hand.
With false the code is kept; the workflow merges the latest base into the
working branch first, so a fix the developer pushed there is included. If the
two conflict, the resume stops with the options (merge_conflict_message).

WHY THE COUNTERS MUST BE RESET
A run halts at code_review precisely because review_attempts hit its cap. Resuming
without clearing that counter would re-halt on the first gate evaluation, before
the agent looked at the human's fix at all. The same applies to the per-phase run
cap. A human intervention is a genuinely new attempt, and the budgets should
reflect that.

WHY last_feedback IS CLEARED
It holds the reviewer's complaint about code that no longer exists. Feeding a
stale objection into a phase working on fixed code sends it chasing a defect that
has already been repaired.

RESUME IS NOT ALWAYS RIGHT
If the defect was upstream — an ambiguous context or a wrong plan — resuming
preserves the bad plan and the run will fail again further down. Restart is
correct when the problem is in the specification; resume is correct when it is
local to the code. That is a human judgement, which is why this is an explicit
choice at trigger time and never a default.
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path

from phases import PHASES, phases_for
from state import RunState

_PHASE_IDS = [p.id for p in PHASES]


def _phase_ids(run=None) -> list:
    """Phase ids of the sequence this run walks (build unless the run says
    analysis). A resume keeps the mode the run was started in."""
    return [p.id for p in phases_for(getattr(run, "mode", None))]


def _phase_index(phase_id: str, run=None) -> int:
    try:
        return _phase_ids(run).index(phase_id)
    except ValueError:
        return -1


def rewind(run: RunState, start_phase: str, log=print) -> RunState:
    """Rewind `run` so the next autorun begins at `start_phase`.

    Everything strictly BEFORE start_phase keeps its completed status; the target
    phase and everything after it are cleared, so they genuinely re-run rather
    than being skipped as already-done.
    """
    ids = _phase_ids(run)
    idx = _phase_index(start_phase, run)
    if idx < 0:
        raise SystemExit(
            f"Unknown phase '{start_phase}' for a {getattr(run, 'mode', 'build')} "
            f"run. Valid phases: {', '.join(ids)}"
        )

    keep = set(ids[:idx])
    dropped = [p for p in run.completed_phases if p not in keep]

    run.completed_phases = [p for p in run.completed_phases if p in keep]
    run.current_phase = start_phase
    run.status = "running"

    # A human intervention is a fresh attempt: the caps that stopped the run must
    # not immediately stop it again before the agent sees the fix.
    run.review_attempts = 0
    run.unit_test_review_attempts = 0
    run.validation_attempts = 0
    run.coverage_attempts = 0
    run.scope_attempts = 0
    run.ac_attempts = 0
    run.ac_test_attempts = 0
    run.ac_recheck = []
    run.ac_recheck_attempts = 0

    # Per-phase iteration budgets for the target phase and everything after it;
    # phases before it keep their history.
    # The global per-phase RUN cap (__runs__:<phase>) is reset for EVERY phase:
    # a loopback from a later phase can re-enter an earlier one (a red build
    # after unit_testing goes back to coding), and a count carried over from the
    # halted run made that re-entry hit the cap at once, so the resume never got
    # its fresh attempt (petclinic-rest-api PC-101, 2026-11-01).
    for key in list(run.iterations.keys()):
        if key.startswith("__runs__:"):
            run.iterations[key] = 0
        elif key not in keep:
            run.iterations[key] = 0

    # A contract freeze belongs to the halted fix loop, not to the new attempt.
    run.contract_snapshot = {}
    # ... and so do the build-fix file limit and the compile-check budget.
    run.fix_loop = ""
    run.compile_attempts = 0

    # Approvals for re-run phases are stale — the artifact they approved is about
    # to be regenerated.
    for pid in list(run.approvals.keys()):
        if pid not in keep:
            run.approvals.pop(pid, None)

    # Stale objection about code that may no longer exist.
    run.last_feedback = None

    log(f"  [resume] re-entering at '{start_phase}'")
    log(f"  [resume] keeping completed: {run.completed_phases or '(none)'}")
    if dropped:
        log(f"  [resume] will re-run: {dropped}")
    log("  [resume] retry budgets reset (review, validation, coverage, scope)")
    return run


def refresh_story(run: RunState, repo: Path, base_ref: str, story_file: str,
                  log=print) -> RunState:
    """Bring the story up to date on resume, when that is safe.

    Clarifications are answered by editing the story on the BASE branch. The
    working branch a resume runs on still holds the story as it was when the
    run started, and run-state.json holds the text that was read then — so
    without this a resume at `context` re-reads the OLD story and asks the same
    questions again.

      - Re-entering at or before context: nothing downstream was built
        from the old text, so the story is replaced by the base branch's copy.
        An unchanged story is reported loudly — the same questions will return.
      - Re-entering later: the plan and code were built from the original text,
        so it is kept; a changed story is reported, since only a fresh run (or
        resuming at context) will use it.
    A story that cannot be read from the base branch never fails the resume;
    the run continues with the text it has.
    """
    from story_source import read_story_from_ref, story_hash
    old_hash = run.story_sha256 or story_hash(run.story)
    try:
        text, path = read_story_from_ref(repo, base_ref, run.feature_id, story_file,
                                         getattr(run, "mode", None) or "build")
    except Exception as e:
        log(f"  [resume] could not read the story from {base_ref} ({e}) — "
            f"keeping the story this run started with")
        return run
    new_hash = story_hash(text)

    # The first story-reading phase: context in a build run, bug_analysis in an
    # analysis run (where it is the only phase, so the story is always reloaded).
    _reader = phases_for(getattr(run, "mode", None))[0].id if getattr(run, "mode", "build") != "build" \
        else "context"
    if _phase_index(run.current_phase, run) <= _phase_index(_reader, run):
        if new_hash == old_hash:
            log(f"  [resume] story {path} on {base_ref} is UNCHANGED since the last "
                f"attempt — the {_reader} phase will likely ask the same questions. "
                f"Answer them in the story (as acceptance criteria) first.")
            print(f"::warning title=Story unchanged::{path} on {base_ref} has not "
                  f"changed since the last attempt.")
        else:
            log(f"  [resume] story reloaded from {path} on {base_ref} "
                f"({old_hash[:12]} -> {new_hash[:12]})")
        run.story = text
        run.story_path = path
        run.story_sha256 = new_hash
    elif new_hash != old_hash:
        log(f"  [resume] story {path} changed on {base_ref} since this run started. "
            f"Resuming at '{run.current_phase}' keeps the ORIGINAL story, because "
            f"the plan and code were built from it. To use the new text, start "
            f"a fresh run.")
        print(f"::warning title=Story changed::{path} changed on {base_ref}; "
              f"this resume keeps the original story.")
    return run


def refresh_attachments(run: RunState, repo: Path, base_ref: str, cfg, log=print) -> None:
    """Bring the story's attachments folder in line with the base branch.

    Like the story, attachments are added and changed by the developer on the
    BASE (story) branch, while a resume runs on the working branch, which
    only has them as they were when the run started. Replace the folder with
    the base branch's copy (or remove it when the base no longer has one).
    Never fails the resume; the input guard re-checks whatever is there.
    """
    import shutil
    import subprocess
    from attachments import resolve_dir
    try:
        folder = resolve_dir(repo, cfg, run.feature_id)
        rel = str(folder.relative_to(repo.resolve())).replace("\\", "/")
    except Exception as e:
        log(f"  [resume] attachments: could not resolve the folder ({e}) — not refreshed")
        return

    def _git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")

    listing = _git("ls-tree", "--name-only", base_ref, "--", rel)
    on_base = listing.returncode == 0 and bool(listing.stdout.strip())
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
    if not on_base:
        log(f"  [resume] attachments: {rel}/ is not on {base_ref} — none for this resume")
        return
    co = _git("checkout", base_ref, "--", rel)
    if co.returncode != 0:
        log(f"  [resume] attachments: could not check out {rel}/ from {base_ref} "
            f"({co.stderr.strip()[:200]})")
        return
    n = sum(1 for p in folder.rglob("*") if p.is_file()) if folder.exists() else 0
    log(f"  [resume] attachments: {rel}/ refreshed from {base_ref} ({n} file(s))")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Rewind a halted harness run so it resumes at a chosen phase.")
    ap.add_argument("--repo", required=True,
                    help="Path to the service repo (the one holding .harness/)")
    ap.add_argument("--phase", default=None,
                    help="Phase id to re-enter at. Defaults to where the run "
                         "halted (or to coding when discard_code_on_resume "
                         "discards the code).")
    ap.add_argument("--base-ref", default=None,
                    help="Git ref of the base (story) branch, e.g. origin/PM_Sep. "
                         "The story and attachments are refreshed from it, and "
                         "the code is discarded back to it.")
    ap.add_argument("--base-merge-conflict", default=None,
                    help="File listing the files the workflow could not merge "
                         "from the base branch into the working branch on this "
                         "resume (one per line). The resume stops on a conflict "
                         "unless the code is being discarded.")
    ap.add_argument("--config-before", default=None,
                    help="The working branch's config.yaml before the workflow "
                         "replaced it with the base copy; used to report changes "
                         "for runs that recorded no config snapshot.")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    harness_dir = repo / ".harness"
    run = RunState.load(harness_dir)

    if run is None:
        print(f"  [resume] no run-state.json under {harness_dir}", file=sys.stderr)
        print("  [resume] nothing to resume — this looks like a first run. "
              "Re-trigger without resume, or check that the working branch "
              "was checked out.", file=sys.stderr)
        return 2

    print(f"  [resume] loaded state: feature={run.feature_id!r} "
          f"status={run.status!r} halted_at={run.current_phase!r}")

    # The config now comes from the base branch: a broken file must stop the
    # resume, not run it on the built-in defaults.
    from resume_basis import (config_yaml_problem, discard_code, merge_conflict_message,
                              read_config_dict, read_merge_conflict,
                              report_config_changes)
    problem = config_yaml_problem(harness_dir)
    if problem:
        print(f"::error title=Config file::{problem}")
        print(f"  [resume] HALTED: {problem}. Fix .harness/config.yaml on the base "
              f"(story) branch, then resume again.")
        return 2
    from config import HarnessConfig
    cfg = HarnessConfig.load(harness_dir)

    mode = (getattr(run, "mode", None) or "build")
    ids = _phase_ids(run)
    code_phase = ("unit_testing" if mode == "unit-test"
                  else "coding" if "coding" in ids else None)
    halted = run.current_phase
    target = args.phase or halted
    do_discard = False
    if cfg.discard_code_on_resume and code_phase:
        ci = _phase_index(code_phase, run)
        if _phase_index(target, run) > ci:
            if args.phase:
                msg = (f"start_phase '{args.phase}' is after '{code_phase}', but "
                       f"discard_code_on_resume is true, so the code would be "
                       f"discarded and '{code_phase}' must run again. To keep the "
                       f"code and resume at '{args.phase}', set "
                       f"discard_code_on_resume: false in .harness/config.yaml on "
                       f"the base branch. Otherwise leave start_phase blank.")
                print(f"::error title=Resume refused::{msg}")
                print(f"  [resume] {msg}")
                return 2
            print(f"  [resume] halted at '{halted}', after '{code_phase}': "
                  f"discard_code_on_resume is true, so the code is redone from "
                  f"the approved plan — re-entering at '{code_phase}'")
            target = code_phase
        do_discard = (_phase_index(halted, run) >= ci
                      or code_phase in (run.completed_phases or []))
        if do_discard and not args.base_ref:
            print("::error title=Resume refused::The base branch could not be "
                  "fetched, so the code cannot be discarded back to it.")
            print("  [resume] HALTED: no base ref to discard the code against.")
            return 2
        if not do_discard:
            print(f"  [resume] '{code_phase}' has not run yet — no code to discard")
    elif code_phase:
        print("  [resume] discard_code_on_resume is false — the code on the "
              "working branch is kept, with the latest base branch merged into it")

    # The workflow merged the latest base into the working branch before this
    # step. A conflict in a file the harness does not own was left unmerged.
    conflict = read_merge_conflict(args.base_merge_conflict)
    if conflict:
        base_name = (args.base_ref or "")
        if base_name.startswith("origin/"):
            base_name = base_name[len("origin/"):]
        base_name = base_name or getattr(run, "base_branch", "") or "the story branch"
        if do_discard:
            print(f"  [resume] the latest '{base_name}' conflicts with the run's code in "
                  f"{len(conflict)} file(s) — no action needed: the code is discarded "
                  f"and rebuilt from '{base_name}', so your changes there are the "
                  f"starting point")
        else:
            msg = merge_conflict_message(base_name, run.feature_id, conflict)
            print(f"::error title=Story branch conflicts with the run's code::"
                  f"Your changes on '{base_name}' and the code this run wrote change "
                  f"the same lines in {len(conflict)} file(s). Option A: merge "
                  f"origin/{base_name} into harness-wip/{run.feature_id} yourself, "
                  f"push, resume. Option B: set discard_code_on_resume: true on "
                  f"'{base_name}' and resume (your manual changes are kept). "
                  f"Details in the log.")
            print(msg)
            import os
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                try:
                    with open(summary, "a", encoding="utf-8") as fh:
                        fh.write("### Resume stopped: story branch conflicts with the run's code\n\n")
                        fh.write("```\n" + msg + "\n```\n")
                except OSError:
                    pass
            return 2

    rewind(run, target)

    if args.base_ref:
        before = read_config_dict(Path(args.config_before)) if args.config_before else None
        report_config_changes(run, harness_dir, args.base_ref, run.completed_phases,
                              fallback_old=before)
    if args.base_ref and mode == "unit-test":
        # Unit-test runs have no story to refresh: the batch and the task text
        # were fixed when the run started, and the shared story file belongs to
        # some other story.
        print("  [resume] unit-test run — task and batch kept as started")
    elif args.base_ref:
        refresh_story(run, repo, args.base_ref, cfg.story_file)
        refresh_attachments(run, repo, args.base_ref, cfg)

    if do_discard:
        try:
            discard_code(run, repo, args.base_ref, cfg)
        except Exception as e:
            print(f"::error title=Discard failed::{e}")
            print(f"  [resume] HALTED: the code could not be discarded ({e}). "
                  f"Nothing was changed on the working branch's commit; "
                  f"harness-wip-backup/{run.feature_id} holds it.")
            return 2
    run.save(harness_dir)
    print(f"  [resume] state saved — autorun will start at '{run.current_phase}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
