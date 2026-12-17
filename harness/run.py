"""
run.py — the harness CLI.

Usage:
  python run.py init   --repo <path> --feature PC-1-fullname --story "Add getFullName() to Owner"
  python run.py run    --repo <path>            # drive until a gate or completion
  python run.py approve --repo <path>           # approve current gate, continue
  python run.py reject  --repo <path> --feedback "..."   # reject, re-run phase
  python run.py status --repo <path>

Phase 3: uses FakeAgentRunner (no SDK, no credits). Add --misbehave <phase_id> to
watch the interlock halt the run on an out-of-bounds write.

Phase 4 will add  --real  to swap in the Copilot SDK runner.
"""
from __future__ import annotations
import argparse
import sys
import os
import time
from pathlib import Path

from state import RunState
from state_machine import StateMachine
from executor import PhaseExecutor
from fake_runner import FakeAgentRunner


def _harness_dir(repo: Path) -> Path:
    return repo / ".harness"


def _build_machine(repo: Path, misbehave: str | None = None,
                   real: bool = False, model: str | None = None) -> StateMachine:
    if real:
        from sdk_runner import SdkAgentRunner, DEFAULT_MODEL
        runner = SdkAgentRunner(model=model or DEFAULT_MODEL)
    else:
        runner = FakeAgentRunner(misbehave_in=misbehave)
    executor = PhaseExecutor(runner, repo_root=repo, harness_dir=_harness_dir(repo))
    return StateMachine(executor, harness_dir=_harness_dir(repo))


def cmd_init(args):
    repo = Path(args.repo).resolve()
    hd = _harness_dir(repo)
    hd.mkdir(parents=True, exist_ok=True)
    from phases import MODES, first_phase

    # build (story -> code -> PR) or analysis (bug report -> root-cause and
    # impact document -> document-only PR). An unknown value stops the run here
    # rather than silently running the other mode.
    from phases import normalize_mode, analysis_kind_for_mode, MODE_INPUTS
    mode = str(getattr(args, "mode", None) or "build").strip().lower()
    # bug-analysis / story-analysis (and the original "analysis" = bug) all run
    # analysis mode; the kind picks the skill, template and wording.
    _akind = analysis_kind_for_mode(mode)
    if mode.replace("_", "-") in ("unit-test", "unittest") or _akind:
        mode = normalize_mode(mode)
    if mode not in MODES:
        print(f"::error title=Unknown mode::mode must be one of {', '.join(MODE_INPUTS)} "
              f"(got '{mode}').")
        sys.exit(1)

    # A config.yaml that does not parse would otherwise run on the built-in
    # defaults (resume_basis.config_yaml_problem). Stop here with the line.
    from resume_basis import config_yaml_problem
    _cfg_problem = config_yaml_problem(hd)
    if _cfg_problem:
        print(f"::error title=Config file::{_cfg_problem}")
        print(f"  [harness] HALTED before any build or model call: {_cfg_problem}")
        print("  Fix .harness/config.yaml on the base (story) branch, then start the run again.")
        sys.exit(1)

    # UNIT-TEST MODE: tests for existing code (unit_test_mode.py). No story is
    # needed and no other repo is read; what to test comes from the workflow's
    # test_targets input or the repo's `unit_test:` config. Checked here, before
    # any build or model call.
    if mode == "unit-test":
        _init_unit_test(args, repo, hd)
        return

    # Mandatory on a fresh run, like the story. A resume never comes through here.
    from reference_repos import fresh_run_problem
    _rl_problem = fresh_run_problem(repo)
    if _rl_problem:
        print(f"::error title=Repo list::{_rl_problem}")
        print(f"  [harness] HALTED before any model call: {_rl_problem}")
        sys.exit(1)

    # Story precedence: explicit --story flag, else the story's own file
    # (stories/<feature_id>-story.md or stories/<feature_id>.md), else the
    # configured shared file (stories/current-story.md).
    story = getattr(args, "story", None)
    story_rel = None
    if not story:
        from config import HarnessConfig
        from story_source import FileStorySource, resolve_story_file
        cfg = HarnessConfig.load(hd)
        path, per_story = resolve_story_file(repo, args.feature, cfg.story_file, mode)
        story = FileStorySource(path).get_story()
        rel = path.relative_to(repo) if path.is_relative_to(repo) else path
        story_rel = str(rel).replace("\\", "/")
        if per_story:
            print(f"Read story from {rel}")
        else:
            print(f"Read story from {rel} (no {args.feature}-story.md found next to it)")
            print(f"::warning title=Shared story file::No story file named for "
                  f"{args.feature} - using {rel}. Make sure it holds this story.")

    run = RunState(feature_id=args.feature, story=story,
                   current_phase=first_phase(mode).id, mode=mode,
                   analysis_kind=_akind or "bug")
    from story_source import story_hash
    run.story_path = story_rel
    run.story_sha256 = story_hash(story)
    # Stamped once, at init, so duration measures the whole run rather than the
    # last resumed segment. GitHub LOGIN only — never the email address.
    import os
    from datetime import datetime, timezone
    run.started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run.actor = os.environ.get("GITHUB_ACTOR")
    from resume_basis import stamp as _stamp_basis
    _stamp_basis(run, hd, os.environ.get("HARNESS_BASE_BRANCH"))
    run.save(hd)

    # Keep harness working files out of merged branches: add any missing
    # .gitignore entries (fresh runs only; the change ships in the PR).
    try:
        from config import HarnessConfig as _HCg
        if _HCg.load(hd).manage_gitignore:
            from gitignore import ensure as _ensure_gitignore
            _added = _ensure_gitignore(repo)
            if _added:
                print(f"::notice title=.gitignore updated::Added {', '.join(_added)} "
                      f"to .gitignore — review it in the harness PR.")
    except Exception as _e:
        print(f"  [gitignore] skipped ({type(_e).__name__}: {_e})")

    print(f"Initialized run for '{args.feature}' at {hd} (mode: {mode}"
          + (f", {run.analysis_kind} analysis" if mode == "analysis" else "") + ")")
    print(f"First phase: {run.current_phase}")


def _init_unit_test(args, repo: Path, hd: Path) -> None:
    import os
    from datetime import datetime, timezone
    import unit_test_mode as UT
    import unit_tests_none as UTN
    from config import HarnessConfig
    from story_source import story_hash
    if UTN.is_none(HarnessConfig.load(hd, repo_root=repo)):
        msg = ("this repo is set to unit_tests: none in .harness/config.yaml (no "
               "unit-test set-up), and unit-test mode only writes tests. Add a test "
               "set-up and change the setting first.")
        print(f"::error title=Unit-test mode::{msg}")
        print(f"  [harness] HALTED before any build or model call: {msg}")
        sys.exit(1)
    requested = (getattr(args, "test_targets", None) or "").strip()
    problem, files, note = UT.init_problem(repo, hd, requested)
    if note:
        print(f"  [unit-test] {note}")
    if problem:
        print(f"::error title=Unit-test scope::{problem}")
        print(f"  [harness] HALTED before any build or model call: {problem}")
        sys.exit(1)
    cfg = HarnessConfig.load(hd, repo_root=repo)
    s = UT.settings(cfg)
    notes, notes_rel = UT.task_notes(repo, args.feature, cfg.story_file)
    if notes_rel:
        print(f"Read task notes from {notes_rel}")
    story = getattr(args, "story", None) or UT.story_text(args.feature, requested, s, notes)
    run = RunState(feature_id=args.feature, story=story,
                   current_phase="unit_testing", mode="unit-test")
    run.story_path = notes_rel
    run.story_sha256 = story_hash(story)
    run.unit_test = {"requested": requested, "candidates": files,
                     "min_coverage": s.min_coverage, "metric": s.coverage_metric}
    run.started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run.actor = os.environ.get("GITHUB_ACTOR")
    from resume_basis import stamp as _stamp_basis
    _stamp_basis(run, hd, os.environ.get("HARNESS_BASE_BRANCH"))
    run.save(hd)
    try:
        if cfg.manage_gitignore:
            from gitignore import ensure as _ensure_gitignore
            _added = _ensure_gitignore(repo)
            if _added:
                print(f"::notice title=.gitignore updated::Added {', '.join(_added)} "
                      f"to .gitignore — review it in the harness PR.")
    except Exception as _e:
        print(f"  [gitignore] skipped ({type(_e).__name__}: {_e})")
    print(f"Initialized run for '{args.feature}' at {hd} (mode: unit-test)")
    print(f"  [unit-test] {len(files)} production file(s) in scope; target "
          f"{s.min_coverage:.1f}% {s.coverage_metric}; batch of up to "
          f"{s.max_classes_per_run} chosen after the baseline build")
    print(f"First phase: {run.current_phase}")


def _load(repo: Path) -> RunState:
    run = RunState.load(_harness_dir(repo))
    if run is None:
        print("No run found. Run `init` first.")
        sys.exit(2)
    return run


def cmd_run(args):
    repo = Path(args.repo).resolve()
    run = _load(repo)
    sm = _build_machine(repo, misbehave=args.misbehave,
                        real=getattr(args, "real", False), model=getattr(args, "model", None))
    run = sm.run_until_pause(run)
    _report(run)


def cmd_autorun(args):
    """CI driver: run all phases end to end, auto-approving human gates.
    The deterministic guarantees (boundaries, validation, coverage, retry cap)
    still fully apply — only the *human* approval is automated here."""
    repo = Path(args.repo).resolve()
    run = _load(repo)
    sm = _build_machine(repo, real=True, model=getattr(args, "model", None))

    # Where cost comes from (config.credit_source):
    #   "sdk" (default) — the Copilot SDK reports each session's usage directly;
    #       nothing is read here and the report is printed by _report_sdk_cost.
    #   "account" — the older run-level billing-counter delta below: one read
    #       before the first phase, one after the last. Valid only while this
    #       account is the sole consumer during the run, and unavailable on
    #       org-billed seats.
    try:
        from config import HarnessConfig as _HCs
        _credit_source = str(getattr(_HCs.load(_harness_dir(repo)),
                                     "credit_source", "sdk") or "sdk").lower()
    except Exception:
        _credit_source = "sdk"

    credits_before = None
    if _credit_source == "account":
        try:
            from ai_credits import read_credits_used
            credits_before = read_credits_used(log=print)
        except Exception:
            credits_before = None

    # BASELINE BUILD CHECK (baseline.py): with runs_build on, build the untouched
    # base code once before the first AI phase. A base that does not build halts
    # here, before any model call; tests that already fail are recorded and
    # ignored at the build gate. A failure of the check itself never blocks a run.
    _baseline_ok = True
    try:
        import baseline as _baseline
        _baseline_ok = _baseline.ensure(run, repo, _harness_dir(repo), log=print)
    except Exception as _e:
        print(f"  [baseline] check skipped ({type(_e).__name__}: {_e})")

    # UNIT-TEST MODE: measure coverage on the baseline build's report and pick
    # this run's batch (unit_test_mode.prepare). No model call. Stops the run
    # here when everything in scope already meets the target.
    if _baseline_ok:
        try:
            import unit_test_mode as _UT
            if _UT.is_unit_test(run):
                _baseline_ok = _UT.prepare(run, repo, _harness_dir(repo), log=print)
        except Exception as _e:
            print(f"::error title=Unit-test scope::could not choose the batch "
                  f"({type(_e).__name__}: {_e})")
            run.status = "halted"
            run.halt_gate = "other"
            run.halt_detail = f"unit-test scope: {type(_e).__name__}"
            run.save(_harness_dir(repo))
            _baseline_ok = False

    max_cycles = 50
    for _ in range(max_cycles if _baseline_ok else 0):
        run = sm.run_until_pause(run)
        if run.status == "awaiting_approval":
            print(f"  [auto-approve] gate: {run.current_phase}")
            run = sm.resolve_gate(run, approved=True)
        elif run.status in ("done", "halted", "needs_input"):
            break

    credits_after = None
    if credits_before is not None:
        # GitHub's billing counter lags the requests that produced it. Reading it
        # the instant the last phase returns catches a figure that is still
        # settling, so the delta UNDER-reports: measured on run 33167xxxxx, the
        # harness reported 28.12 while the settled page figure moved by ~37.
        # A short pause recovers most of that. It is not a guarantee — the delta
        # is labelled a lower bound in the report for the same reason.
        #
        # When per-phase credit reads ran (phase_credit_log populated), the
        # counter was already read + settled after the FINAL phase, so this
        # run-level pause would just wait a second time for nothing. Skip it and
        # read straight through. Otherwise honour the service repo's
        # credit_settle_seconds (0 => read immediately).
        _per_phase_ran = bool(getattr(run, "phase_credit_log", None))
        try:
            from config import HarnessConfig as _HCw
            _LAG_WAIT = int(getattr(_HCw.load(_harness_dir(repo)),
                                    "credit_settle_seconds", 30))
        except Exception:
            _LAG_WAIT = 30
        if _per_phase_ran:
            print("  [credits] per-phase reads already settled the counter — "
                  "skipping the run-level wait")
        elif _LAG_WAIT > 0:
            print(f"  [credits] waiting {_LAG_WAIT}s for the billing counter to settle")
            time.sleep(_LAG_WAIT)
        try:
            from ai_credits import read_credits_used
            credits_after = read_credits_used(log=print)
        except Exception:
            credits_after = None

    _report(run)
    if _credit_source == "account":
        _report_actual_credits(credits_before, credits_after)
    else:
        try:
            from config import HarnessConfig as _HCc
            _cc = _HCc.load(_harness_dir(repo))
            _npc = float(getattr(_cc, "nano_aiu_per_credit", 1e9))
            _usd = float(getattr(_cc, "usd_per_ai_credit", 0.01))
        except Exception:
            _npc, _usd = 1e9, 0.01
        _report_sdk_cost(run, _npc, _usd)

    # Persist the actual credit delta onto the state so the metrics record can
    # carry it — it is computed here and nowhere else.
    if credits_before is not None and credits_after is not None:
        _d = round(credits_after - credits_before, 2)
        run.credits_actual = _d if not (credits_before == 0 and credits_after == 0) else None

    # One metrics record per run, written last and failing silently by design:
    # observability must never be the reason a build goes red.
    try:
        from config import HarnessConfig as _HCm
        import metrics as _metrics
        _metrics.emit(run, repo, _HCm.load(_harness_dir(repo)))
    except Exception as _e:
        print(f"  [metrics] not emitted ({type(_e).__name__})")
    # exit non-zero if the harness halted or needs human input (CI job fails visibly)
    if run.status in ("halted", "needs_input"):
        import sys as _sys
        _sys.exit(1)


def _fmt_num(v, spec):
    """Format a number, or '--' when it was not reported (never print a fake 0)."""
    return format(v, spec) if isinstance(v, (int, float)) else "--"


def _credit_estimate_lines(this_run_nano, all_runs_nano, nano_per_credit,
                           usd_per_credit: float = 0.01) -> list:
    """The ESTIMATED AI-credit and USD figures, printed loudly so they are not
    missed and labelled so they are not mistaken for a billed amount.
    nano-AIU -> credits (nano_aiu_per_credit, default 1,000,000,000) is an
    assumption taken from sample runs, not a documented GitHub rate. Credits ->
    USD (usd_per_ai_credit, default 0.01) is GitHub's published rate
    (1 AI credit = $0.01 USD). [] when the SDK reported no nano-AIU or the
    credit rate is unusable; the USD figure is left out when its rate is <= 0."""
    try:
        npc = float(nano_per_credit)
    except (TypeError, ValueError):
        return []
    if npc <= 0 or not isinstance(this_run_nano, (int, float)):
        return []
    try:
        usd = float(usd_per_credit)
    except (TypeError, ValueError):
        usd = 0.0

    def _amount(nano):
        credits = nano / npc
        return (f"{credits:,.2f}  AI credits  (~${credits * usd:,.2f} USD)" if usd > 0
                else f"{credits:,.2f}  AI credits")

    bar = "  " + "*" * 74
    out = ["", bar,
           f"  ***  ESTIMATED AI CREDITS THIS RUN:  {_amount(this_run_nano)}"]
    if isinstance(all_runs_nano, (int, float)) and all_runs_nano > this_run_nano:
        out.append(f"  ***  ESTIMATED, ALL RUNS OF THIS FEATURE (incl. resumes):  "
                   f"{_amount(all_runs_nano)}")
    out += [bar,
            f"  ESTIMATE ONLY. Assumes {npc:,.0f} nano-AIU = 1 AI credit, a rate inferred",
            "  from the sample runs seen so far - GitHub does not document it."]
    if usd > 0:
        out.append(f"  USD at ${usd:g} per AI credit (GitHub's published rate: 1 AI credit = $0.01).")
    out += ["  Covers this run's model usage only, before any included monthly allowance.",
            "  Validate against the organization's Copilot usage / billing report before",
            "  quoting. Rates: nano_aiu_per_credit, usd_per_ai_credit in .harness/config.yaml.",
            ""]
    return out


def _report_sdk_cost(run: RunState, nano_per_credit: float = 1e9,
                     usd_per_credit: float = 0.01):
    """Print this run's usage and cost as reported by the Copilot SDK.

    One row per phase ATTEMPT, so a loopback shows as a repeated phase — that is
    deliberate: it shows which re-entry consumed the budget. The figures belong
    to this run's own SDK sessions, so they are unaffected by anything else on
    the account and are available on org-billed seats.
    """
    from state import this_run_entries, sum_entries
    # run-state.json survives a resume, so the log also holds earlier runs'
    # attempts. This table is THIS run only; the cumulative figure follows it.
    rows = [e for e in this_run_entries(run)
            if e.get("cost_source") or e.get("input_tokens") or e.get("output_tokens")]
    print()
    if not this_run_entries(run):
        # Nothing was sent to a model (e.g. the run stopped at the baseline
        # build check): say so, rather than "not reported".
        print("  AI usage: none — no AI phase ran in this run.")
        return
    if not rows:
        print("  AI usage: not reported by the Copilot SDK for this run "
              "(token counts, where available, are shown above).")
        return

    print("  AI USAGE THIS RUN (reported by the Copilot SDK, per session):")
    print(f"    {'phase':<19}{'model(s) actually used':<30}"
          f"{'input':>11}{'output':>9}{'premium':>10}{'nano-AIU':>16}")
    for e in rows:
        models = ",".join(e.get("models_used") or []) or f"({e.get('model') or '?'})"
        print(f"    {str(e.get('phase',''))[:18]:<19}{models[:29]:<30}"
              f"{_fmt_num(e.get('input_tokens'), ',d'):>11}"
              f"{_fmt_num(e.get('output_tokens'), ',d'):>9}"
              f"{_fmt_num(e.get('premium_cost'), '.4f'):>10}"
              f"{_fmt_num(e.get('nano_aiu'), ',.0f'):>16}")
    t = sum_entries(rows)
    print(f"    {'TOTAL':<19}{'':<30}"
          f"{_fmt_num(t['input'], ',d'):>11}"
          f"{_fmt_num(t['output'], ',d'):>9}"
          f"{_fmt_num(t['premium_cost'], '.4f'):>10}"
          f"{_fmt_num(t['nano_aiu'], ',.0f'):>16}")
    if len(rows) < len(run.phase_token_log or []):
        tk = run.total_tokens or {}
        print(f"    {'ALL RUNS':<19}{'(this feature, incl. resumes)':<30}"
              f"{_fmt_num(tk.get('input'), ',d'):>11}"
              f"{_fmt_num(tk.get('output'), ',d'):>9}"
              f"{_fmt_num(run.total_premium_cost, '.4f'):>10}"
              f"{_fmt_num(run.total_nano_aiu, ',.0f'):>16}")

    for _ln in _credit_estimate_lines(t.get("nano_aiu"), run.total_nano_aiu,
                                      nano_per_credit, usd_per_credit):
        print(_ln)

    if run.model_usage:
        print("\n  by model (all runs of this feature, incl. resumes):")
        for mid, m in sorted(run.model_usage.items()):
            print(f"    {mid:<30} requests={m.get('requests', 0):<5} "
                  f"in={_fmt_num(m.get('input'), ',d')} out={_fmt_num(m.get('output'), ',d')} "
                  f"premium={_fmt_num(m.get('premium_cost'), '.4f')} "
                  f"nano-AIU={_fmt_num(m.get('nano_aiu'), ',.0f')}")

    print(f"\n  Source: {run.cost_source or 'none'} "
          f"(session_metrics = SDK session.usage.getMetrics; event_sum = per-call "
          f"fallback; mixed = both)")
    print("  Units are the SDK's own: premium-request cost (multipliers applied) and")
    print("  nano-AI units. GitHub bills in AI credits and documents no nano-AIU")
    print("  conversion; the AI-credit / USD figure above is an ESTIMATE, not a")
    print("  billed amount — reconcile against the organization billing report before")
    print("  quoting a cost. '--' means not reported, not zero.")
    print("  Note: the SDK's usage APIs are marked experimental in the pinned version.")


def _report_actual_credits(before, after):
    """Print the REAL credit delta and its cost, or say plainly that it failed.

    This is the ONLY cost figure the harness reports. The per-token estimate was
    removed: two cost numbers in one report invite the wrong one being quoted, and
    this one is GitHub's own.
    """
    print()
    if before is None or after is None:
        print("  Unable to fetch the ai credits usage due to api failure, "
              "refer to github.com for actual credit used")
        print("  (github.com/settings/copilot/features -> Usage / 'Included usage'.")
        print("   Needs a fine-grained PAT with 'Plan' user permission (read);")
        print("   unavailable where Copilot is billed via an org/enterprise.)")
        return

    delta = after - before
    # A run that consumed nothing is not a real outcome — every phase calls a model.
    # Two readings of exactly 0.00 therefore mean the billing endpoint answered but
    # reported no usage for this account, not that the run was free. That happens
    # when the Copilot licence is billed through an org/enterprise (user-level usage
    # is not reported), or the plan does not itemise AI credits. Printing "0.00
    # credits" as though it were a cost figure would be actively misleading, so say
    # what it actually means.
    if before == 0 and after == 0:
        print("  Unable to fetch the ai credits usage due to api failure, "
              "refer to github.com for actual credit used")
        print("  (The billing API responded but reported no usage for this account.")
        print("   Expected when the Copilot licence is billed through an organization")
        print("   or enterprise — user-level credit reporting is unavailable there.")
        print("   The run itself was unaffected.)")
        return

    print(f"  ACTUAL AI CREDITS USED THIS RUN: {delta:.2f} "
          f"(≈ ${delta * 0.01:.4f})   [1 credit = $0.01]")
    print(f"  billing counter {before:.2f} -> {after:.2f}")
    print("  Treat this as a LOWER BOUND: GitHub's counter settles after the run,")
    print("  so a reading taken now can still be catching up.")
    if delta < 0:
        # Only happens across a billing-period reset mid-run.
        print("  ! negative delta — the billing period reset during this run;")
        print("    treat the figure above as unreliable and check GitHub Billing.")
    elif delta == 0:
        print("  ! zero delta — GitHub's counter may not have caught up yet.")
        print("    Re-check github.com/settings/copilot/features in a few minutes.")
    print("  Source: GitHub billing API (consumed credits, gross of the included allowance).")
    print("  Valid only if this account made no other Copilot requests during the run.")


def cmd_approve(args):
    repo = Path(args.repo).resolve()
    run = _load(repo)
    sm = _build_machine(repo)  # no execution here; runner choice irrelevant
    if run.status != "awaiting_approval":
        print(f"Nothing to approve (status: {run.status})")
        return
    run = sm.resolve_gate(run, approved=True)
    print(f"Approved. Advanced to: {run.current_phase} ({run.status})")
    print(f">>> Execute it with:  python run.py run --repo {args.repo} --real --model <model>")


def cmd_reject(args):
    repo = Path(args.repo).resolve()
    run = _load(repo)
    sm = _build_machine(repo)
    if run.status != "awaiting_approval":
        print(f"Nothing to reject (status: {run.status})")
        return
    run = sm.resolve_gate(run, approved=False, feedback=args.feedback or "")
    print(f"Rejected '{run.current_phase}'. It will re-run with your feedback on next `run`.")


def _run_id() -> str:
    """A unique-per-run identifier for the audit subfolder. In CI, GitHub's
    run id is stable and collision-free; locally we fall back to a UTC
    timestamp. This makes audit/<feature>/<run_id>/ unique per run so context,
    run-summary, and every other artifact are retained rather than overwritten."""
    import os
    from datetime import datetime, timezone
    rid = os.environ.get("GITHUB_RUN_ID")
    if rid:
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
        return f"{rid}-{attempt}" if attempt and attempt != "1" else rid
    return datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")


def cmd_collect_audit(args):
    """Collect the run's audit artifacts into audit/<feature>/<label>/ for
    permanent retention in the repo. Gathers: the context file(s), prompt-steps.md
    (which includes the appended EXECUTION RECORD), validation-report.txt,
    pr-body.md, and a run-summary with token/cost totals. The PR step then commits
    this folder. Each run writes to its OWN subfolder, named
    <feature>-<actor>-<yyyymmdd>-<HHMMSS><EDT|EST> (state.run_label), so re-running the
    same feature never overwrites a prior run's trail. The JaCoCo report
    (jacoco.csv / jacoco.xml) is kept under coverage/ as evidence of the
    measured run."""
    import shutil, json, os
    from state import this_run_entries, sum_entries, run_label
    repo = Path(args.repo).resolve()
    run = _load(repo)
    feature = run.feature_id
    run_id = _run_id()
    label = run_label(feature)

    def _sum_this_run(r):
        return sum_entries(this_run_entries(r))
    audit_dir = repo / "audit" / feature / label
    audit_dir.mkdir(parents=True, exist_ok=True)

    hd = _harness_dir(repo)
    ctx_dir = repo / ".github" / "story-context-files"

    # Audit-branch retention is a compliance policy the SERVICE repo owns
    # (.harness/config.yaml). The engine does not act on it — it only records the
    # resolved value here so the workflow, which owns remote refs, can honour it.
    # Load defensively: a missing/broken config must never break audit collection,
    # so fall back to the safe default (retain).
    try:
        from config import HarnessConfig
        _cfg_a = HarnessConfig.load(hd, repo_root=repo)
        retain_audit_branch = _cfg_a.retain_audit_branch
        credit_source = str(getattr(_cfg_a, "credit_source", "sdk") or "sdk").lower()
    except Exception:
        _cfg_a = None
        retain_audit_branch = True
        credit_source = "sdk"

    copied = []
    # newest context file (the agent may write a timestamped name)
    if ctx_dir.is_dir():
        ctxs = sorted(ctx_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if ctxs:
            dst = audit_dir / "context.md"
            shutil.copy2(ctxs[0], dst); copied.append("context.md")
    # planning + audit files from the workspace
    # run-state.json and blocked.md are the resume state, kept here so ONE folder
    # holds everything about the run.
    # bug-analysis.md: analysis mode's document (the published copy when the
    # analysis gate passed, the draft with its open questions when it halted).
    for name in ("design.md", "prompt-steps.md", "review.md", "unit-test-review.md",
                 "validation.md",
                 "validation-report.txt", "pr-body.md", "capability-manifest.json",
                 "run-state.json", "blocked.md", "bug-analysis.md",
                 "unplanned-edits.patch"):
        src = hd / name
        if src.exists():
            shutil.copy2(src, audit_dir / name); copied.append(name)

    # Contract hand-off (handoff.py): the contract this run produced for the
    # next story. Kept in the run's audit folder AND at a fixed place,
    # contracts/<feature_id>/, so the downstream developer finds the latest one
    # without knowing the run label. Both live on harness-metrics only.
    try:
        _cd = hd / "contract"
        _out = getattr(run, "contract_output", None) or {}
        if _cd.is_dir() and _out.get("status") == "published":
            _fixed = repo / "contracts" / feature
            if _fixed.exists():
                shutil.rmtree(_fixed, ignore_errors=True)
            for _dst in (audit_dir / "contract", _fixed):
                shutil.copytree(_cd, _dst, dirs_exist_ok=True)
            copied.append(f"contract/ ({len(_out.get('files') or [])} file(s))")
    except Exception as _e:
        print(f"  (contract not kept: {type(_e).__name__}: {_e})")

    # Story attachments: the guard's manifest (what was sent, by name/kind/size/
    # sha256 — runner paths dropped). The files themselves stay on the story
    # branch; the audit records exactly which versions the models saw.
    try:
        _am = hd / "attachments" / "manifest.json"
        if _am.is_file():
            import json as _json
            _m = _json.loads(_am.read_text(encoding="utf-8"))
            for _it in _m.get("items", []):
                _it.pop("path", None)
            (audit_dir / "attachments-manifest.json").write_text(
                _json.dumps(_m, indent=2), encoding="utf-8")
            copied.append("attachments-manifest.json")
    except Exception:
        pass

    # Coverage evidence: the JaCoCo report the coverage gate measured. It lives
    # under the module's target/ on the runner and is discarded with the job,
    # so keep the CSV (what the gate read) and the XML next to it.
    try:
        _csv = _cfg_a.resolved_coverage_csv(repo) if _cfg_a is not None else None
        if _csv is not None and _csv.is_file():
            cov_dir = audit_dir / "coverage"
            cov_dir.mkdir(exist_ok=True)
            for f in (_csv, _csv.with_name("jacoco.xml")):
                if f.is_file():
                    shutil.copy2(f, cov_dir / f.name)
                    copied.append(f"coverage/{f.name}")
    except Exception as e:
        print(f"  (coverage report not kept: {type(e).__name__}: {e})")

    # a machine-readable run summary (tokens, cost, phases, status)
    summary = {
        "feature": feature,
        "run_id": run_id,
        "run_label": label,
        "status": run.status,
        # build | analysis, and (analysis) the document the PR carries.
        "mode": getattr(run, "mode", "build"),
        "analysis_doc": getattr(run, "analysis_doc", None),
        # Compliance policy from the service repo's .harness/config.yaml. The
        # workflow reads this to decide whether to keep the per-run audit branch.
        "retain_audit_branch": retain_audit_branch,
        "completed_phases": run.completed_phases,
        # THIS run's tokens; total_tokens_all_runs includes earlier runs of the
        # feature (a resume carries run-state.json forward).
        "total_tokens": _sum_this_run(run),
        "total_tokens_all_runs": run.total_tokens,
        "phase_token_log": run.phase_token_log,
        "actor": os.environ.get("GITHUB_ACTOR") or getattr(run, "actor", None),
        # SDK-reported usage for the whole run (credit_source "sdk").
        "sdk_usage": {
            "total_premium_cost": getattr(run, "total_premium_cost", None),
            "total_nano_aiu": getattr(run, "total_nano_aiu", None),
            "model_usage": getattr(run, "model_usage", None) or {},
            "reported_by": getattr(run, "cost_source", None),
        },
        # How the cost figures in this record were obtained. Cost is never
        # derived from token counts.
        "cost_source": (
            {
                "method": "sdk",
                "is_estimate": False,
                "basis": "Copilot SDK session.usage.getMetrics, one session per "
                         "phase attempt, summed for the run; per-call "
                         "assistant.usage events as fallback.",
                "units": "premium-request cost (multipliers applied) and nano-AI "
                         "units, as reported by the SDK. Not converted to AI "
                         "credits or dollars: GitHub documents no conversion.",
                "caveat": "SDK usage APIs are experimental in the pinned SDK "
                          "version. Reconcile with the organization billing "
                          "report before quoting a cost.",
            } if credit_source != "account" else {
                "method": "account",
                "is_estimate": False,
                "basis": "GitHub billing API — consumed AI credits (grossQuantity), "
                         "read once before and once after the run. 1 credit = $0.01.",
                "endpoint": "GET /users/{username}/settings/billing/ai_credit/usage",
                "caveat": "The delta is account-wide: it is accurate only while this "
                          "account makes no other Copilot requests during the run.",
                "unavailable_when": "Copilot licence billed via an org/enterprise "
                                    "(user-level endpoint returns no usage), or the "
                                    "token lacks 'Plan' user permission (read).",
            }
        ),
    }
    (audit_dir / "run-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    copied.append("run-summary.json")

    print(f"Collected audit trail into audit/{feature}/{label}/:")
    for c in copied:
        print(f"  - {c}")


def cmd_status(args):
    repo = Path(args.repo).resolve()
    run = _load(repo)
    _report(run)


def _is_open_question(run) -> bool:
    """The run stopped for [NEEDS CLARIFICATION] items. Every other needs_input
    stop used to print that text too (OP014-39827 stopped at the acceptance
    criteria and told the developer to answer questions that did not exist)."""
    return (run.status == "needs_input"
            and getattr(run, "halt_gate", None) in (None, "clarification"))


def stop_reason(run) -> list:
    """The closing lines for a stopped run: which phase, which gate, what exactly."""
    import halt_gates as _HG
    gate = getattr(run, "halt_gate", None)
    label = _HG.LABELS.get(gate, "stopped by an interlock")
    detail = " ".join(str(getattr(run, "halt_detail", None) or "").split())
    word = "HALTED" if run.status == "halted" else "NEEDS A PERSON"
    out = [f"\n>>> {word} at '{run.current_phase}': {label}."]
    if detail:
        out.append(f">>> Reason: {detail}")
    out.append(">>> Details and what to do are in the log above, where the phase stopped.")
    return out


def _report(run: RunState):
    print("\n--- HARNESS STATUS ---")
    print(f"feature : {run.feature_id}")
    print(f"mode    : {getattr(run, 'mode', 'build')}")
    print(f"phase   : {run.current_phase}")
    print(f"status  : {run.status}")
    print(f"done    : {run.completed_phases}")

    # Per-phase TOKEN breakdown. No cost estimate: actual credits are read from
    # GitHub's billing API before/after the run (see _report_actual_credits), so a
    # second, token-priced guess would only invite the two figures to be confused.
    # Tokens are still shown per phase because they are what makes a phase runaway
    # visible — which loop burned the budget — and that is independent of pricing.
    from state import this_run_entries, sum_entries
    _this = this_run_entries(run)
    _earlier = len(run.phase_token_log or []) - len(_this)
    if _this:
        print("\n  token usage by phase (this run):")
        for e in _this:
            # The model the SDK reports as actually used, when known; otherwise
            # the configured one (which, under `auto`, just says "auto").
            _used = ",".join(e.get("models_used") or [])
            model = f"[{_used or e.get('model','')}]"
            print(f"    {e['phase']:<14}{model:<22} "
                  f"{e['phase_tokens']:>7} tok")

    # Per-phase CREDIT breakdown (estimate). One row per phase attempt, so a
    # loopback shows as a repeated phase — that is deliberate: it reveals which
    # re-entry burned credits. Credits are the account-level counter delta around
    # each phase, valid only if nothing else ran on the account during it, hence
    # "est". A blank cell means the counter was unreadable (org-billed seats).
    # Shown only when the account counter was actually read (credit_source
    # "account"); under the default "sdk" source every cell would be "--" and the
    # SDK cost table printed after this report is the one that matters.
    _pcl = [e for e in (getattr(run, "phase_credit_log", None) or [])
            if e.get("credit_source", "account") == "account"]
    if _pcl:
        print("\n  credits by phase (estimate — account-level counter):")
        _sum = 0.0
        _any = False
        for e in _pcl:
            _c = e.get("credits")
            _model = f"[{e.get('model') or ''}]"
            if _c is None:
                print(f"    {e['phase']:<14}{_model:<22}      -- cr")
            else:
                _sum += _c
                _any = True
                print(f"    {e['phase']:<14}{_model:<22} {_c:>7.2f} cr")
        if _any:
            print(f"    {'(sum est.)':<14}{'':<22} {_sum:>7.2f} cr")
        print("    note: per-phase figures are estimates; the authoritative total "
              "is the run-level actual-credits delta below.")

    # Aggregate token counts. Cost is NOT derived from these — the billed figure
    # comes from GitHub's billing API delta printed below.
    if _this:
        t = sum_entries(_this)
        print(f"\n  totals (this run): input={t['input']} output={t['output']} "
              f"cache_read={t['cache_read']} cache_write={t['cache_write']}")
        print(f"          total tokens (in+out) = {t['input'] + t['output']}")
    tk = run.total_tokens or {}
    tin, tout = tk.get("input", 0), tk.get("output", 0)
    if _earlier and (tin or tout):
        print(f"  totals (all runs of this feature, incl. {_earlier} earlier phase "
              f"attempt(s)): input={tin} output={tout} "
              f"total (in+out) = {tin + tout}")

    if run.status == "awaiting_approval":
        print(f"\n>>> Phase '{run.current_phase}' awaits your review.")
        print(">>> Run:  python run.py approve --repo <path>")
        print(">>>   or: python run.py reject  --repo <path> --feedback \"...\"")
    elif run.status in ("halted", "needs_input") and not _is_open_question(run):
        for ln in stop_reason(run):
            print(ln)
    elif run.status == "needs_input" and getattr(run, "mode", "build") == "analysis":
        import analysis as _ANr
        _k = _ANr.run_kind(run)
        print(f"\n>>> NEEDS INPUT: the {_k} analysis has open [NEEDS CLARIFICATION] items.")
        if _k == _ANr.KIND_STORY:
            print(">>> Answer them in the story, then re-run with resume=true.")
        else:
            print(">>> Add the missing evidence to the bug report, then re-run with resume=true.")
    elif run.status == "needs_input":
        print("\n>>> NEEDS INPUT: the context has unresolved [NEEDS CLARIFICATION] items.")
        print(">>> Resolve them in the story, then re-run from the context phase.")
    elif run.status == "done":
        print("\n>>> All phases complete.")


def main():
    # Print each line as it is written. In CI stdout is a pipe, which Python
    # block-buffers: the log then arrives in bursts and shows nothing while a
    # long build runs.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    p = argparse.ArgumentParser(prog="harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init"); pi.add_argument("--repo", required=True)
    pi.add_argument("--feature", required=True)
    pi.add_argument("--story", default=None, help="story text; if omitted, read from config.story_file")
    pi.add_argument("--mode", default="build",
                    help="build (default): story -> code -> PR. analysis: bug report -> "
                         "root-cause and impact document -> document-only PR, no code. "
                         "unit-test: unit tests for existing code until the coverage "
                         "target is met -> test-only PR.")
    pi.add_argument("--test-targets", dest="test_targets", default="",
                    help="unit-test mode only: packages, classes or paths to cover, comma "
                         "separated. Blank = the repo's unit_test config.")
    pi.set_defaults(func=cmd_init)

    pr = sub.add_parser("run"); pr.add_argument("--repo", required=True)
    pr.add_argument("--misbehave", default=None, help="phase id to inject an out-of-bounds write")
    pr.add_argument("--real", action="store_true", help="use the live Copilot SDK (spends credits)")
    pr.add_argument("--model", default=None, help="override the model string")
    pr.set_defaults(func=cmd_run)

    pa = sub.add_parser("approve"); pa.add_argument("--repo", required=True)
    pa.add_argument("--misbehave", default=None, help="phase id to inject an out-of-bounds write on the auto-continued phase")
    pa.add_argument("--real", action="store_true", help="use the live Copilot SDK (spends credits)")
    pa.add_argument("--model", default=None, help="override the model string")
    pa.set_defaults(func=cmd_approve)

    prj = sub.add_parser("reject"); prj.add_argument("--repo", required=True)
    prj.add_argument("--feedback", default=""); prj.set_defaults(func=cmd_reject)

    ps = sub.add_parser("status"); ps.add_argument("--repo", required=True)
    ps.set_defaults(func=cmd_status)

    par = sub.add_parser("autorun"); par.add_argument("--repo", required=True)
    par.add_argument("--model", default=None, help="override the model string")
    par.set_defaults(func=cmd_autorun)


    pca = sub.add_parser("collect-audit"); pca.add_argument("--repo", required=True)
    pca.set_defaults(func=cmd_collect_audit)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
