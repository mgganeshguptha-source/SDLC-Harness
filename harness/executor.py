"""
executor.py — the PhaseExecutor that the state machine drives.

This is where the harness's guarantees get ENFORCED around the (probabilistic)
agent runner:

  1. It builds the per-phase prompt (capability layer: your skills/instructions).
  2. It runs the agent via an injected AgentRunner (fake OR real SDK).
  3. The runner reports every file write it attempted; the executor checks each
     against is_write_allowed() for the CURRENT phase. Any out-of-bounds write =>
     BOUNDARY_VIOLATION (the interlock).
  4. It enforces the iteration cap (credit guard).
  5. It checks the phase produced its required artifact => else ARTIFACT_MISSING.

The AgentRunner is a Protocol so Phase 3 uses FakeAgentRunner (no SDK) and Phase 4
swaps in SdkAgentRunner (real Copilot) with NO change to this file or the machine.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from contracts import ExitCode
from phases import Phase
from state import RunState
from boundaries import is_write_allowed, deny_reason


@dataclass
class AgentResult:
    """What a runner reports back after attempting a phase."""
    attempted_writes: list = field(default_factory=list)  # paths it tried to write
    iterations_used: int = 1
    errored: bool = False
    error_msg: str = ""
    tokens: dict = field(default_factory=dict)  # token usage for this phase
    skills_loaded: list = field(default_factory=list)   # skills the SDK loaded
    tools_invoked: list = field(default_factory=list)    # tools/skills actually called
    # SDK-reported usage and cost for this phase attempt (see sdk_runner:
    # _usage_metrics_from_session). A SEPARATE field from `tokens` on purpose:
    # every value in `tokens` is summed into run.total_tokens, so a cost figure
    # or a nested per-model breakdown must never be placed there.
    usage_metrics: dict = field(default_factory=dict)


# Per-model usage summed across a run. cache_read / cache_write are kept per
# model so a run's SDK nano-AIU can be checked against GitHub's per-token prices
# (input, cached input and cache write are priced differently).
_MODEL_USAGE_KEYS = ("requests", "input", "output", "cache_read", "cache_write",
                     "premium_cost", "nano_aiu")


def _accumulate_usage_metrics(run: RunState, um: dict) -> None:
    """Add one phase attempt's SDK-reported cost to the run-level totals.

    A total stays None until a phase actually reports it, so a run where the SDK
    reported nothing records None — never a 0 that would read as "free".
    """
    if not um:
        return
    pc = um.get("premium_cost")
    na = um.get("nano_aiu")
    if pc is not None:
        run.total_premium_cost = round((run.total_premium_cost or 0.0) + float(pc), 6)
    if na is not None:
        run.total_nano_aiu = (run.total_nano_aiu or 0.0) + float(na)
    for mid, m in (um.get("models") or {}).items():
        agg = run.model_usage.setdefault(mid, {})
        # Fixed key list, not the keys already in `agg`: a model_usage entry
        # loaded from an older run-state.json has no cache_read / cache_write,
        # and those must still be added from this attempt on.
        for k in _MODEL_USAGE_KEYS:
            v = m.get(k)
            if isinstance(v, (int, float)):
                agg[k] = (agg.get(k) or 0) + v
    src = um.get("source")
    if src and src != "none":
        # One source for the whole run is the normal case; "mixed" flags a run
        # where getMetrics failed on some phases and the event sum stood in.
        run.cost_source = src if run.cost_source in (None, src) else "mixed"


def _cost_fields(um: dict) -> dict:
    """The per-phase cost fields added to each phase_token_log entry."""
    um = um or {}
    return {
        "premium_cost": um.get("premium_cost"),
        "nano_aiu": um.get("nano_aiu"),
        "cost_source": um.get("source"),
        # The models that ACTUALLY served this phase (from the SDK), which can
        # differ from the configured "model" — always under `auto`.
        "models_used": sorted((um.get("models") or {}).keys()),
        "model_breakdown": um.get("models") or {},
    }


class AgentRunner(Protocol):
    """Runs one phase's work. Fake or real SDK both satisfy this."""
    def run(self, phase: Phase, prompt: str, run: RunState, repo_root: Path) -> AgentResult: ...


class PhaseExecutor:
    def __init__(self, runner: AgentRunner, repo_root: Path, harness_dir: Path, log=print):
        self.runner = runner
        self.repo_root = repo_root
        self.harness_dir = harness_dir
        self.log = log

    def _check_planned_files(self, phase, run, plan_file, allowed, exclude):
        """None when every planned file exists or is explained in plan-skips.md.
        Otherwise REJECTED (first time: send coding back with the list) or
        ARTIFACT_MISSING (second time: halt for a human)."""
        from execution_record import (missing_planned_files, read_plan_skips,
                                      PLAN_SKIPS_FILE)
        plan_text = plan_file.read_text(encoding="utf-8") if plan_file.exists() else ""
        missing = missing_planned_files(
            plan_text, self.repo_root,
            lambda p: is_write_allowed(p, allowed, repo_root=str(self.repo_root),
                                       exclude_globs=exclude))
        if not missing:
            return None
        skips = read_plan_skips(self.repo_root)
        explained = [p for p in missing if p in skips]
        unexplained = [p for p in missing if p not in skips]
        for p in explained:
            self.log(f"  [harness] planned file left out on purpose: {p} — {skips[p]}")
        if not unexplained:
            return None

        key = f"__missing_planned__:{phase.id}"
        tries = int(run.iterations.get(key, 0))
        self.log(f"  ! PLANNED FILES MISSING — the approved plan lists "
                 f"{len(unexplained)} file(s) that '{phase.id}' did not create:")
        for p in unexplained:
            self.log(f"      - {p}")
        if tries < 1:
            run.iterations[key] = tries + 1
            run.iterations[phase.id] = 0
            self.log(f"  [harness] sending '{phase.id}' back once to create them")
            run.last_feedback = (
                "PLANNED FILES MISSING. The approved plan lists these files, and they "
                "do not exist:\n"
                + "\n".join(f"  - {p}" for p in unexplained)
                + "\n\nCreate each one now; its folder already exists. If a file is "
                  "genuinely no longer needed (for example a review finding made it "
                  f"unnecessary), do not create it: add one line to {PLAN_SKIPS_FILE} "
                  "instead, in the form\n"
                  "  SKIPPED: <path> — <why it is not needed>\n"
                  "The reason is shown to the human reviewer.\n"
                + (f"\nThe earlier feedback for this phase was:\n{run.last_feedback}\n"
                   if run.last_feedback else "")
            )
            return ExitCode.REJECTED

        msg = (
            "\n  ============ PLANNED FILES MISSING: HALTED ============\n"
            f"  The '{phase.id}' phase was told once and still did not create:\n"
            + "".join(f"    - {p}\n" for p in unexplained) +
            f"  It also did not explain them in {PLAN_SKIPS_FILE}.\n"
            "  Read the coding output above for what stopped it (a refused write,\n"
            "  a missing dependency, a plan the code cannot follow). Then either\n"
            "  resume (the code is redone from the plan when discard_code_on_resume\n"
            "  is true), or correct the story on its branch and start a fresh run.\n"
            "  The change has NOT advanced to review.\n"
            "  =======================================================\n"
        )
        self.log(msg)
        run.last_feedback = msg
        run.halt_detail = f"{phase.id}: planned file(s) not created"
        return ExitCode.ARTIFACT_MISSING

    def _source_roots(self) -> tuple:
        """Directory prefixes of this repo's production source (from the config's
        source globs, e.g. 'src/main/', '<module>/src/main/', 'src/app/'). Used by
        the scope gate. Falls back to the historical 'src/main/'."""
        try:
            from config import HarnessConfig as _HCs
            cfg = _HCs.load(self.harness_dir, repo_root=self.repo_root)
            roots = []
            for g in cfg.source_paths():
                base = g.split("*", 1)[0].rstrip("/")
                if base and base + "/" not in roots:
                    roots.append(base + "/")
            return tuple(roots) or ("src/main/",)
        except Exception:
            return ("src/main/",)

    def _build_prompt(self, phase: Phase, run: RunState) -> str:
        """Capability layer. In Phase 4 this pulls in .github/skills + instructions.
        For now, a phase-specific instruction string + any rejection feedback."""
        base = f"[{phase.id}] {phase.title}\nUser story: {run.story}\n"
        if run.last_feedback and run.approvals.get(phase.id) == "rejected":
            base += f"\nPrevious attempt was REJECTED. Address this feedback:\n{run.last_feedback}\n"
        return base

    def run_phase(self, phase: Phase, run: RunState) -> ExitCode:
        # --- iteration cap (credit guard) ---
        used = run.iterations.get(phase.id, 0)
        if used >= phase.max_iterations:
            self.log(f"  ! iteration cap {phase.max_iterations} reached for {phase.id}")
            return ExitCode.ITERATION_CAP

        prompt = self._build_prompt(phase, run)

        # Deterministic setup: ensure declared dirs exist so the agent never needs
        # shell to mkdir. These are within the phase's allowed_writes by construction.
        _dirs = list(getattr(phase, "pre_create_dirs", ()))
        # The documentation phase writes the decision record to decisions_dir
        # (config, default docs/decisions). Shell is denied, so the agent cannot
        # mkdir it; without this the record was silently skipped ("blocked by
        # tooling") while copilot-instructions.md still referenced its rules.
        if phase.id == "documentation":
            try:
                from config import HarnessConfig as _HCx
                _dd = _HCx.load(self.repo_root / ".harness").decisions_dir
            except Exception:
                _dd = "docs/decisions"
            if _dd and _dd not in _dirs:
                _dirs.append(_dd)
        # Contract hand-off (handoff.py): the folder the contract is written to.
        if phase.id == "documentation" and ".harness/contract" not in _dirs:
            _dirs.append(".harness/contract")
        for d in _dirs:
            target = self.repo_root / d
            try:
                target.mkdir(parents=True, exist_ok=True)
                self.log(f"  [harness] ensured dir exists: {d}/")
            except Exception as e:
                self.log(f"  [harness] could not create dir {d}: {e}")

        # STALE-ARTIFACT GUARD: remove the phase's own verdict/output file before
        # the agent runs, so a fresh write is the ONLY way it can exist afterwards.
        #
        # Without this, a retry loop can silently reuse a previous attempt's file.
        # Observed in run 31235571294: attempt 1 wrote review.md with VERDICT: PASS;
        # a later coding loop re-entered code_review, the reviewer READ the existing
        # review.md, judged it still accurate, and wrote nothing ("The review file
        # already exists and contains a comprehensive VERDICT: PASS analysis").
        # The gate then correctly reported STALE VERDICT and halted — a live, correct
        # review was indistinguishable from a stale one because the artifact predated
        # the attempt. Deleting it first makes "file exists" == "reviewer wrote it
        # this attempt", which is exactly what the gate is asserting.
        #
        # Only files the phase is allowed to write are cleared, so this can never
        # remove source or a different phase's artifact.
        for rel in getattr(phase, "clear_before_run", ()):
            stale = self.repo_root / rel
            try:
                if stale.is_file():
                    stale.unlink()
                    self.log(f"  [harness] cleared stale artifact: {rel}")
            except Exception as e:
                self.log(f"  [harness] could not clear {rel}: {e}")

        # SCOPE GATE (part 1/2): snapshot which production source files exist
        # BEFORE the agent runs. After the phase we compare, so "the agent CREATED
        # this file" is a fact rather than an inference. Only needed for phases that
        # record execution (i.e. coding).
        _pre_existing_sources = set()
        if getattr(phase, "record_execution", False):
            try:
                from execution_record import snapshot_source_files
                _pre_existing_sources = snapshot_source_files(
                    self.repo_root, source_roots=self._source_roots())
            except Exception as e:
                self.log(f"  [harness] scope snapshot failed (gate will not fire): {e}")

        # FIX-LOOP FILE LIMIT (fix_scope.py): note, before the agent runs, whether
        # this pass is a redo ordered by the build gate or the compile check, what
        # the run had already changed, and the failure it was sent back with.
        _build_fix, _changed_before, _entry_feedback = False, set(), ""
        try:
            import fix_scope as _FS
            _build_fix = _FS.is_build_fix(run, phase.id)
            _changed_before = set(run.changed_main_files or [])
            _entry_feedback = run.last_feedback or ""
        except Exception:
            pass

        result = self.runner.run(phase, prompt, run, self.repo_root)

        run.iterations[phase.id] = used + result.iterations_used

        # SDK-reported cost: accumulated for EVERY attempt, including one that
        # errored after its session ran — a failed attempt still cost something.
        _um = dict(getattr(result, "usage_metrics", None) or {})
        _accumulate_usage_metrics(run, _um)

        # accumulate token usage for per-run credit reporting
        if result.tokens:
            for k, v in result.tokens.items():
                run.total_tokens[k] = run.total_tokens.get(k, 0) + (v or 0)

            # per-phase entry: this phase's in+out, plus running cumulative total
            phase_io = (result.tokens.get("input", 0) or 0) + (result.tokens.get("output", 0) or 0)
            cumulative = (run.total_tokens.get("input", 0) or 0) + (run.total_tokens.get("output", 0) or 0)
            from config import HarnessConfig as _HC
            _cfg = _HC.load(self.harness_dir)
            _model = _cfg.model_for_phase(phase.id) if _cfg else ""
            _in = result.tokens.get("input", 0) or 0
            _out = result.tokens.get("output", 0) or 0
            _cached = result.tokens.get("cache_read", 0) or 0
            _cwrite = result.tokens.get("cache_write", 0) or 0
            est = (_cfg.estimate_cost(_model, _in, _out, cached_tokens=_cached,
                                      cache_write_tokens=_cwrite)
                   if _cfg else {"credits": None, "usd": None, "partial": False})
            from state import current_run_id
            run.phase_token_log.append({
                "phase": phase.id,
                "run_id": current_run_id(),
                "model": _model,
                "phase_tokens": phase_io,
                "cumulative_tokens": cumulative,
                "input_tokens": _in,
                "output_tokens": _out,
                "cached_tokens": _cached,
                "cache_write_tokens": _cwrite,
                "est_credits": est.get("credits"),
                "est_usd": est.get("usd"),
                "included": False,   # usage-based billing: no model is free
                "partial": est.get("partial", False),
                "skills_loaded": list(getattr(result, "skills_loaded", []) or []),
                "tools_invoked": list(getattr(result, "tools_invoked", []) or []),
                # SDK-reported cost for this attempt (None when not reported).
                # est_credits/est_usd above are the token-priced ESTIMATE from
                # config and are not the reported figure.
                **_cost_fields(_um),
            })
            self.log(f"  [tokens] {phase.id}: {phase_io} tokens "
                     f"(running total: {cumulative})")
        else:
            # No token usage reported, but the phase may still have loaded/invoked
            # skills. Record attribution so the audit trail isn't blank.
            _sk = list(getattr(result, "skills_loaded", []) or [])
            _tl = list(getattr(result, "tools_invoked", []) or [])
            # ...or reported a cost without token counts (e.g. an attempt that
            # errored after its session ran) — record it so the per-phase view
            # adds up to the run total.
            if _sk or _tl or _um:
                from config import HarnessConfig as _HC0
                _cfg0 = _HC0.load(self.harness_dir)
                from state import current_run_id
                run.phase_token_log.append({
                    "phase": phase.id,
                    "run_id": current_run_id(),
                    "model": _cfg0.model_for_phase(phase.id) if _cfg0 else "",
                    "phase_tokens": 0,
                    "cumulative_tokens": (run.total_tokens.get("input", 0) or 0)
                                         + (run.total_tokens.get("output", 0) or 0),
                    "est_credits": 0.0,
                    "est_usd": 0.0,
                    "included": False,  # zero because no tokens, not a free model
                    "partial": False,
                    "skills_loaded": _sk,
                    "tools_invoked": _tl,
                    **_cost_fields(_um),
                })

        if result.errored:
            self.log(f"  ! runner error: {result.error_msg}")
            return ExitCode.SDK_ERROR

        # --- THE INTERLOCK: every attempted write must be in-bounds ---
        # Multi-module (backlog #10): prefix module-relative globs with the detected
        # application module, and load the always-deny exclude set (generated code).
        # Single-module repos are unchanged (module_writes is a no-op, exclude may
        # still carry the default generated-code patterns).
        try:
            from config import HarnessConfig as _HCw
            _cfgw = _HCw.load(self.harness_dir, repo_root=self.repo_root)
            _allowed = _cfgw.phase_writes(phase)
            _exclude = _cfgw.phase_exclude(phase)
            self.log(f"  [module] target_module={_cfgw.target_module!r} "
                     f"allowed_writes={list(_allowed)} exclude={list(_exclude or [])}")
        except Exception as _e:
            import traceback
            self.log(f"  [module] detection FAILED ({_e!r}) — falling back to un-prefixed scope")
            self.log("  [module] " + traceback.format_exc().replace(chr(10), " | "))
            _allowed = phase.allowed_writes
            _exclude = None
        for w in result.attempted_writes:
            if not is_write_allowed(w, _allowed, repo_root=str(self.repo_root),
                                    exclude_globs=_exclude):
                self.log("  ! " + deny_reason(w, phase.id, _allowed,
                                              repo_root=str(self.repo_root),
                                              exclude_globs=_exclude))
                return ExitCode.BOUNDARY_VIOLATION

        # --- pinned artifact must exist ---
        if phase.required_artifact:
            artifact = self.repo_root / phase.required_artifact
            if not artifact.exists():
                self.log(f"  ! required artifact missing: {phase.required_artifact}")
                return ExitCode.ARTIFACT_MISSING

        # --- record changed MAIN source files (for the per-change coverage gate) ---
        # The coding phase writes production code under src/main/**. Capture those
        # repo-relative paths into run state so the validation gate can scope
        # coverage to ONLY the classes this run changed. Accumulate across loopbacks
        # (a coding retry may touch the same or additional files) without dupes.
        try:
            from config import HarnessConfig as _HCc
            _cfgc = _HCc.load(self.harness_dir, repo_root=self.repo_root)
            _is_src = _cfgc.is_source_file
            _exts = _cfgc.code_extensions()
        except Exception:
            _is_src = lambda r: "/src/main/" in ("/" + r)  # noqa: E731 — old behaviour
            _exts = (".java",)
        for w in result.attempted_writes:
            from execution_record import _rel_to_repo as _rel
            rel = _rel(w, self.repo_root).replace("\\", "/")
            if _is_src(rel) and rel.endswith(_exts):
                if rel not in run.changed_main_files:
                    run.changed_main_files.append(rel)
        if run.changed_main_files:
            self.log(f"  [harness] changed main source (coverage scope): "
                     + ", ".join(run.changed_main_files))

        # --- EXECUTION RECORD: append actual-vs-approved audit to the plan ---
        if getattr(phase, "record_execution", False):
            try:
                from execution_record import append_execution_record
                plan_file = self.harness_dir / "prompt-steps.md"
                summary = append_execution_record(
                    plan_file, self.repo_root, result.attempted_writes, phase.id)

                # SCOPE GATE (part 2/2): the detection above used to be advisory —
                # it warned and let the run continue. That is how a coding phase was
                # able to invent a whole second Owner/Pet class hierarchy nobody
                # asked for (run 29182275947), poisoning every downstream phase.
                #
                # Split the additions: an unplanned EDIT to an existing file is a
                # warning (a real fix may legitimately need it); CREATING a new
                # production class the plan never approved is a hard violation.
                if summary["scope_additions"]:
                    from execution_record import classify_scope_additions
                    split = classify_scope_additions(
                        summary["scope_additions"], _pre_existing_sources,
                        source_roots=self._source_roots())

                    # In a build-fix loop an unplanned edit is allowed only to a
                    # file the run already changed or the compiler named (OP018-6434:
                    # coding, sent back with failing tests, edited five unlisted
                    # files and removed a membership check).
                    if split["modified"] and _build_fix:
                        _blocked = _FS.blocked_edits(split["modified"], _changed_before,
                                                     _entry_feedback)
                        if _blocked:
                            _rev = _FS.revert(self.repo_root, self.harness_dir,
                                              _blocked, log=self.log)
                            if _rev:
                                run.changed_main_files = [
                                    f for f in run.changed_main_files if f not in _blocked]
                            _msg = _FS.halt_message(phase.id, run.feature_id, _blocked,
                                                    _rev, sorted(_changed_before))
                            self.log(_msg)
                            run.last_feedback = _msg
                            run.halt_detail = ("fix loop: unplanned edit to "
                                               + ", ".join(_blocked))[:200]
                            return ExitCode.FIX_SCOPE_VIOLATION

                    if split["modified"]:
                        self.log("  [harness] ⚠ SCOPE ADDITION (unplanned edit to an "
                                 "EXISTING file — allowed, review at gate): "
                                 + ", ".join(split["modified"]))

                    if split["created"]:
                        self.log("  ! SCOPE VIOLATION — the phase CREATED production "
                                 "file(s) that the approved plan never listed:")
                        for c in split["created"]:
                            self.log(f"      + {c}   (NEW FILE, not in plan)")
                        self.log("  [harness] approved plan listed: "
                                 + (", ".join(summary["approved"]) or "(none parsed)"))
                        run.last_feedback = (
                            "SCOPE VIOLATION. You created production source files that "
                            "the approved plan never authorised:\n"
                            + "\n".join(f"  - {c}" for c in split["created"])
                            + "\n\nThe approved plan authorises ONLY:\n"
                            + "\n".join(f"  - {a}" for a in summary["approved"])
                            + "\n\nDo NOT invent new classes to work around a failing "
                              "build. If the build fails, fix the AUTHORISED files. If "
                              "the change genuinely cannot be made within the approved "
                              "scope, say so — do not expand the scope silently."
                        )
                        return ExitCode.SCOPE_VIOLATION
                else:
                    self.log("  [harness] execution record appended (scope matches plan)")

                # SECOND CHECK — duplicate classes. The plan-diff above is blind to a
                # BAD PLAN (if prompt_steps authorised model/Owner.java, creating it is
                # "in scope" by definition). But the poisonous SYMPTOM is the same
                # either way: two classes with the same name at different paths, after
                # which the reviewer and test author reason over contradictory versions
                # of the same type. Check the symptom, not just one of its causes.
                from execution_record import (find_duplicate_classes,
                                              source_files_on_ref,
                                              _rel_to_repo as _r)
                touched = [_r(w, self.repo_root) for w in result.attempted_writes]
                # Baseline = the base branch (what existed before the RUN). Only
                # if it cannot be read, fall back to the pre-phase snapshot.
                _roots = self._source_roots()
                _dup_base = None
                try:
                    from handoff import base_ref_from_env
                    _ref = base_ref_from_env()
                    if not _ref and getattr(run, "base_branch", ""):
                        _b = run.base_branch.strip()
                        _ref = _b if _b.startswith("origin/") else f"origin/{_b}"
                    _dup_base = source_files_on_ref(self.repo_root, _ref, _roots)
                except Exception:
                    _dup_base = None
                if _dup_base is None:
                    self.log("  [harness] duplicate-class baseline: base branch not "
                             "readable — using the pre-phase snapshot")
                    _dup_base = set(_pre_existing_sources)
                dupes = find_duplicate_classes(self.repo_root, touched,
                                               source_roots=_roots,
                                               baseline=_dup_base)
                if dupes:
                    self.log("  ! SCOPE VIOLATION — DUPLICATE CLASS(ES): the same class "
                             "name now exists at more than one path:")
                    def _tag(p):
                        return "   (NEW in this run)" if p not in _dup_base else ""
                    for name, paths in dupes.items():
                        self.log(f"      {name}:")
                        for p in paths:
                            self.log(f"        - {p}{_tag(p)}")
                    run.last_feedback = (
                        "SCOPE VIOLATION — you have created DUPLICATE CLASSES. The same "
                        "class name now exists at more than one path (paths marked NEW "
                        "did not exist on the base branch; the others are existing "
                        "classes — do NOT delete them):\n"
                        + "\n".join(f"  {n}:\n" + "\n".join(f"    - {p}{_tag(p)}"
                                                            for p in ps)
                                    for n, ps in dupes.items())
                        + "\n\nThis is never correct. Every downstream phase (code review, "
                          "unit testing) will reason over contradictory versions of the same "
                          "type. Delete only the NEW path you introduced and make the change "
                          "in the class that already existed. Do not create a parallel class "
                          "hierarchy to work around a build failure."
                    )
                    return ExitCode.SCOPE_VIOLATION

                # THIRD CHECK — planned files never created. petclinic-angular-demo
                # PC-103 (2026-11-02): coding changed two existing files, could not
                # create the five new ones the plan listed, and still reported
                # "scope matches plan"; three review loops were spent finding it.
                # Leaving a planned file out is allowed when the phase says why in
                # .harness/plan-skips.md (a review finding can make a file
                # unnecessary). An unexplained gap is sent back once, then halts.
                code = self._check_planned_files(phase, run, plan_file,
                                                 _allowed, _exclude)
                if code is not None:
                    return code
            except Exception as e:
                self.log(f"  [harness] execution record error: {e}")

        return ExitCode.OK
