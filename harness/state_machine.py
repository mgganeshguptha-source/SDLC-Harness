"""
state_machine.py — the deterministic engine.

It walks PHASES in order. For each phase it asks a PhaseExecutor to run the phase
and return an ExitCode. The machine NEVER advances on the model's say-so; it advances
only on ExitCode.OK. Every other code maps to a specific, non-negotiable transition:

    OK                 -> record completion; if human_gate, pause for approval; else advance
    AWAITING_APPROVAL  -> pause (handled via OK + human_gate, kept for explicit executors)
    REJECTED           -> stay on the same phase, carry feedback back in
    BOUNDARY_VIOLATION -> HALT (an interlock tripped — the whole point)
    ITERATION_CAP      -> HALT (credit guard)
    VALIDATION_FAILED  -> HALT (e.g. mvn test red)
    ARTIFACT_MISSING   -> HALT (phase didn't produce its pinned output)
    SDK_ERROR / CONFIG_ERROR -> HALT

The executor is injected (dependency injection), so this engine is testable with a
fake executor — zero SDK, zero credits. That is the claude-shepherd AgentRunner seam,
one layer up.
"""
from __future__ import annotations
import re
import time
from pathlib import Path
from typing import Protocol

from contracts import ExitCode, label
from phases import PHASES, Phase, PhaseKind, next_phase, phase_by_id
from state import RunState
import halt_gates as HG


# ---- HARNESS BUILD/TEST GATE ----
# On by default: after 'unit_testing' the harness builds the code, runs the
# tests and the coverage gate, and loops back on red / low coverage. Switch off
# with runs_build: false in .harness/config.yaml (see config.harness_runs_build) when the runner
# cannot build the repo; the AC conformance phase then judges by reading code.
from config import harness_runs_build


class PhaseExecutor(Protocol):
    """Anything that can run a phase and return an ExitCode.

    In Phase 3 we implement FakeExecutor (no SDK). In Phase 4, SdkExecutor (real Copilot).
    The state machine doesn't know or care which it's given.
    """
    def run_phase(self, phase: Phase, run: RunState) -> ExitCode: ...


# Codes that mean "stop the machine and surface to a human/operator"
_HALTING = {
    ExitCode.BOUNDARY_VIOLATION,
    ExitCode.ITERATION_CAP,
    ExitCode.VALIDATION_FAILED,
    ExitCode.ARTIFACT_MISSING,
    ExitCode.SDK_ERROR,
    ExitCode.CONFIG_ERROR,
}


def _read_phase_credits(when: str, phase_id: str, settle: int, log=print):
    """Read the account's AI-credit counter around a single phase attempt.

    `when` is "before" or "after" (only the "after" read waits). `settle` is the
    wait in seconds, from the service repo's config.yaml (credit_settle_seconds):
        > 0  -> wait `settle` seconds before the "after" read, so GitHub's
                account-level counter (which LAGS the requests that produced it)
                has time to catch up — a more accurate per-phase figure.
        0    -> read IMMEDIATELY, no wait. The figure is rough (the counter may
                not have moved yet) but the run is faster. Per-phase MODEL is
                recorded regardless; only credit accuracy is affected.

    Returns a float (credits consumed this billing month) or None when the counter
    is unreadable (org-billed seats, missing token permission). NEVER raises: a
    billing read must never be the reason a phase fails.
    """
    try:
        if when == "after" and settle > 0:
            log(f"  [credits] phase '{phase_id}': waiting {settle}s for the "
                f"billing counter to settle")
            time.sleep(settle)
        from ai_credits import read_credits_used
        return read_credits_used(log=log)
    except Exception as e:
        log(f"  [credits] phase '{phase_id}' {when}-read failed "
            f"({e.__class__.__name__}) — recording None")
        return None


# Maven paths/goals that identify a failure as belonging to TEST sources.
_TEST_PATH = re.compile(r"[/\\]src[/\\]test[/\\]", re.IGNORECASE)
_TEST_GOAL = re.compile(r"(maven-compiler-plugin[^\n]*?:testCompile"
                        r"|:testCompile\b"
                        r"|Failed to execute goal[^\n]*testCompile)", re.IGNORECASE)
_MAIN_PATH = re.compile(r"[/\\]src[/\\]main[/\\]", re.IGNORECASE)
# Angular / TypeScript (backlog B4): "src/app/x.component.spec.ts:12:5 - error TS2345"
_TS_ERROR = re.compile(r"([\w./\\-]+\.ts):\d+:\d+\s*-\s*error\s+TS\d+", re.IGNORECASE)

# Mockito misuse, by SHORT class name as well as package: surefire's summary
# line prints only the simple name ("» WrongTypeOfReturnValue"), so a package-
# only match missed it (petclinic-rest-api PC-101, 2026-11-01). Every one of
# these is the test's own fault — production code cannot cause them.
_MOCKITO_MISUSE = (
    "org.mockito.exceptions.misusing",
    "wrongtypeofreturnvalue", "unfinishedstubbing", "unnecessarystubbing",
    "invalidusewiththematchers", "invaliduseofmatchers", "missingmethodinvocation",
    "potentialstubbingproblem", "cannotstubvoidmethodwithreturnvalue",
    "unfinishedverification", "notamockexception", "nullinsteadofmockexception",
)

# A surefire report: "<exception>: msg" followed by "\tat <frame>" lines.
_FRAME = re.compile(r"^\s*at\s+([\w$.]+)\.([\w$<>]+)\(", re.MULTILINE)
# Exception line that opens a test's stack trace in a surefire report.
_EXC_LINE = re.compile(r"^([\w$.]+(?:Exception|Error|Throwable|Failure|Problem|Value))"
                       r"(?::|$)", re.MULTILINE)
# Assertion types: a failing assertion is the normal "production is wrong"
# signal and is NEVER classified test-side by the frame rule below.
_ASSERTION_TYPES = ("assertionerror", "assertionfailederror", "comparisonfailure",
                    "multipleFailuresError".lower(), "opentest4j")
# Failing test classes named by surefire/maven:
#   "Tests run: 4, ... <<< FAILURE! -- in org.x.FooTest"
#   "[ERROR] org.x.FooTest.method -- Time elapsed ... <<< ERROR!"
#   "[ERROR]   FooTest.method:28 ..." (summary)
_FAILING_IN = re.compile(r"<<<\s*(?:FAILURE|ERROR)!\s*--\s*in\s+([\w$.]+)")
_FAILING_METHOD = re.compile(r"^\[ERROR\]\s+([\w$.]+)\.([\w$]+)\s+--\s+Time elapsed",
                             re.MULTILINE)
_FAILING_SUMMARY = re.compile(r"^\[ERROR\]\s+([A-Z][\w$]*)\.([\w$]+):\d+", re.MULTILINE)
# Gradle console: "OverlayUtilTest > twinsLayan_assignsIds() FAILED", and for a
# parameterized test "OverlayUtilTest > m(long) > com.x.OverlayUtilTest.m(long)[1]
# FAILED". Without this a Gradle repo never reported its failing tests, so the
# "only this run's tests fail" protection below never applied (OP014-41576).
_GRADLE_FAILING = re.compile(
    r"^\s*([A-Za-z_][\w$.]*)\s+>\s+([A-Za-z_][\w$]*)\s*(?:\([^)]*\))?"
    r"(?:\s+>[^\n]*?)?\s+FAILED\s*$", re.MULTILINE)


def _test_class_names(repo_root) -> tuple[set, set]:
    """Simple class names of every Java/Kotlin file under src/test and src/main
    (any module). Used to decide whether a stack frame is test or production
    code without guessing from package names."""
    tests, mains = set(), set()
    if not repo_root:
        return tests, mains
    try:
        root = Path(repo_root)
        for ext in ("*.java", "*.kt"):
            for p in root.rglob(ext):
                parts = p.parts
                if "target" in parts or "build" in parts or "node_modules" in parts:
                    continue
                s = p.as_posix()
                if "/src/test/" in s:
                    tests.add(p.stem)
                elif "/src/main/" in s:
                    mains.add(p.stem)
    except Exception:
        pass
    return tests, mains


def _thrown_from_test_code(text: str, repo_root) -> bool:
    """True when at least one failing test's exception was THROWN by test code
    (its first frame that is either test or production code belongs to a test
    class), none was thrown by production code, and none is an assertion.

    Example (PC-101): IllegalArgumentException from Enum.valueOf called in a
    test helper -> first own-code frame is the test class -> test-side."""
    tests, mains = _test_class_names(repo_root)
    if not tests:
        return False
    saw_test, saw_main = False, False
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = _EXC_LINE.match(ln.strip())
        if not m or ln.lstrip().startswith("at "):
            continue
        exc = m.group(1).lower()
        if any(a in exc for a in _ASSERTION_TYPES):
            return False
        for nxt in lines[i + 1:i + 40]:
            fm = _FRAME.match(nxt)
            if not fm:
                if nxt.strip().startswith(("Caused by", "...")) or not nxt.strip():
                    break
                continue
            simple = fm.group(1).rsplit(".", 1)[-1].split("$", 1)[0]
            if simple in tests:
                saw_test = True
                break
            if simple in mains:
                saw_main = True
                break
    return saw_test and not saw_main


def _failing_test_classes(output: str) -> list:
    """Simple names of the test classes the build reports as failing."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(output or ""))
    names = set()
    for m in _FAILING_IN.finditer(text):
        names.add(m.group(1).rsplit(".", 1)[-1])
    for m in _FAILING_METHOD.finditer(text):
        names.add(m.group(1).rsplit(".", 1)[-1])
    for m in _FAILING_SUMMARY.finditer(text):
        names.add(m.group(1))
    for m in _GRADLE_FAILING.finditer(text):
        names.add(m.group(1).rsplit(".", 1)[-1])
    return sorted(n for n in names if n and n[0].isupper())


def _failing_test_methods(output: str) -> list:
    """'Class.method' for each failing test, for the loopback instruction."""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(output or ""))
    out = []
    for m in _FAILING_METHOD.finditer(text):
        out.append(f"{m.group(1).rsplit('.', 1)[-1]}.{m.group(2)}")
    if not out:
        for m in _FAILING_SUMMARY.finditer(text):
            out.append(f"{m.group(1)}.{m.group(2)}")
    for m in _GRADLE_FAILING.finditer(text):
        out.append(f"{m.group(1).rsplit('.', 1)[-1]}.{m.group(2)}")
    return sorted(dict.fromkeys(out))


def _tests_written_this_run(repo_root) -> set:
    """Simple names of test classes this run added or changed (vs the story
    branch), including uncommitted work. Empty when it cannot be determined."""
    try:
        import handoff as _HO
        changed = _HO.changed_files(Path(repo_root), _HO.base_ref_from_env())
    except Exception:
        return set()
    out = set()
    for f in changed:
        if "/src/test/" in f"/{f}" and f.endswith((".java", ".kt", ".spec.ts")):
            name = Path(f).name
            out.add(name[:-8] if name.endswith(".spec.ts") else Path(f).stem)
    return out


def _failing_tests_all_new(repo_root, failing_methods: list) -> bool:
    """True when EVERY failing test method was added by this run: its test file
    is new on this branch, or the method name does not appear in the base
    branch's version of that file. False when any failing test already existed
    (a pre-existing test going red is a real regression signal, so production
    code stays a candidate), or when it cannot be determined.

    Method level, not class level: unit_testing usually extends an existing test
    class, so "the class changed" would also cover an old test that the new
    production code broke (OP014-41576 extended OverlayUtilTest)."""
    if not failing_methods:
        return False
    try:
        import handoff as _HO
        base = _HO.base_ref_from_env()
        changed = _HO.changed_files(Path(repo_root), base)
        mb = _HO._git(Path(repo_root), "merge-base", base, "HEAD") if base else ""
    except Exception:
        return False
    if not mb:
        return False
    by_class = {}
    for f in changed:
        if "/src/test/" in f"/{f}" and f.endswith((".java", ".kt")):
            by_class.setdefault(Path(f).stem, []).append(f)
    base_text = {}
    for fm in failing_methods:
        cls, _, meth = fm.rpartition(".")
        if not cls or not meth or cls not in by_class:
            return False              # failing test in a file this run did not touch
        for f in by_class[cls]:
            if f not in base_text:
                base_text[f] = _HO._git(Path(repo_root), "show", f"{mb}:{f}")
            if base_text[f] and re.search(r"\b" + re.escape(meth) + r"\s*\(", base_text[f]):
                return False          # the method existed on the base branch
    return True


def _scope_detail(repo_root, run) -> str:
    """Name the unplanned files and the approved list.

    The scope message explained WHY the halt matters but never said WHICH files
    caused it, so a developer had to diff the plan against the working tree by
    hand to find out. The two lists side by side make the gap obvious.
    """
    try:
        from execution_record import _approved_paths_from_plan
        pf = repo_root / ".harness" / "prompt-steps.md"
        approved = sorted(_approved_paths_from_plan(pf.read_text(encoding="utf-8"))) \
            if pf.is_file() else []
    except Exception:
        approved = []
    written = sorted(getattr(run, "changed_main_files", None) or [])
    from execution_record import path_approved as _pa
    unplanned = [w for w in written if not (_pa(w, approved) or any(
        w.endswith(a) or a.endswith(w) for a in approved))]
    out = ""
    if unplanned:
        out += "  Files NOT in the plan:\n"
        for u in unplanned[:10]:
            out += f"    - {u}\n"
        if len(unplanned) > 10:
            out += f"    ... and {len(unplanned) - 10} more\n"
    if approved:
        out += "  The plan approved:\n"
        for a in approved[:10]:
            out += f"    - {a}\n"
        if len(approved) > 10:
            out += f"    ... and {len(approved) - 10} more\n"
    return out


def _failure_is_in_tests(output: str, repo_root=None) -> bool:
    """True when a red build is the TEST code's fault rather than production code's.

    Deliberately CONSERVATIVE: it returns True only when there is positive evidence
    of a test-side compilation problem AND no evidence of a main-side one. Getting
    this wrong in the permissive direction is the dangerous case — routing a genuine
    production defect to the unit_testing phase invites the tests to be bent until
    they pass, which is precisely the failure mode the frozen-main interlock exists
    to prevent. When the signal is mixed or absent, fall back to the historical
    behaviour (production code is at fault) so the mirror interlock still holds.

    Note this is about COMPILATION ownership, not about assertions failing. A test
    that compiles but fails its assertion is left routed to 'coding': a red
    assertion is the normal signal that production code is wrong, and that is the
    whole point of the gate.
    """
    if not output:
        return False
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(output))

    # ---- signatures that are unambiguously the TEST's own fault ----
    # A failing assertion usually means production is wrong, but some runtime
    # failures can only come from the test itself, and routing those to 'coding'
    # sends work to a phase that may not write test files at all. Observed in run
    # 33199xxxxx: an unstubbed mock returned null, the NPE was classified
    # main-side, and 'coding' was asked twice to fix a defect in a test it is
    # forbidden from touching.
    low = text.lower()
    test_only = (
        # Mockito misuse: unnecessary stubbing, wrong argument matchers, wrong
        # return type, etc. — by package OR short name (see _MOCKITO_MISUSE).
        any(sig in low for sig in _MOCKITO_MISUSE)
        # An unstubbed mock returns null; the NPE then names the mocked method.
        or ("nullpointerexception" in low
            and "because the return value of" in low
            and "mock" not in low.split("nullpointerexception")[0][-200:])
    )
    if test_only:
        return True

    # A runtime error (not an assertion) whose first own-code frame is in a test
    # class was thrown by the test itself — e.g. a test helper calling
    # Enum.valueOf("DONE") on a generated enum. Needs the repo to tell test
    # classes from production ones; skipped when repo_root is not given.
    if repo_root is not None and _thrown_from_test_code(text, repo_root):
        return True

    # TypeScript compile errors name the file: a spec file => the test's fault,
    # any other .ts => production code. Mixed => production (conservative).
    ts_files = [m.group(1).replace("\\", "/") for m in _TS_ERROR.finditer(text)]
    if ts_files:
        ts_test = [f for f in ts_files if f.endswith(".spec.ts")]
        return bool(ts_test) and len(ts_test) == len(ts_files)

    compile_failure = ("COMPILATION ERROR" in text.upper()
                       or "Compilation failure" in text
                       or "cannot find symbol" in text
                       or "no suitable method found" in text
                       or "is ambiguous" in text)
    if not compile_failure:
        # Assertion failures and runtime errors stay with 'coding' — see docstring.
        return False

    error_lines = [ln for ln in text.splitlines() if "[ERROR]" in ln]
    scope = "\n".join(error_lines) if error_lines else text

    test_hits = len(_TEST_PATH.findall(scope))
    main_hits = len(_MAIN_PATH.findall(scope))

    if _TEST_GOAL.search(text) and main_hits == 0:
        return True
    # Require test evidence and NO main evidence before diverting.
    return test_hits > 0 and main_hits == 0


class StateMachine:
    def __init__(self, executor: PhaseExecutor, harness_dir: Path, repo_root: Path = None,
                 log=print, validator=None):
        self.executor = executor
        self.harness_dir = harness_dir
        # repo_root is where the validation gate runs mvn; fall back to executor's.
        self.repo_root = repo_root or getattr(executor, "repo_root", harness_dir.parent)
        self.log = log
        # validator(repo_root, harness_dir, log) -> object with .passed/.summary/.exit_code/.output_tail
        # Defaults to the real mvn-test gate; tests inject a fake to avoid shelling out.
        self._validator = validator

    def _phase(self, pid: str) -> Phase:
        # Any mode's phase (build or analysis); ids are unique across modes.
        return phase_by_id(pid)

    def step(self, run: RunState) -> RunState:
        """Execute exactly ONE phase and apply the resulting transition.

        Returns the updated RunState. Caller loops `step` until status is
        'done', 'halted', or 'awaiting_approval'.
        """
        phase = self._phase(run.current_phase)

        # ---- GLOBAL PER-PHASE RUN CAP ----
        # Counted here, at the single point every phase execution passes through,
        # so it holds no matter which gate caused the re-entry. The review,
        # coverage and validation budgets are separate counters that cannot see
        # each other, and each loopback resets iterations[phase] to 0 — so without
        # this a phase can run far more often than any one cap implies
        # (run 31257053514: unit_testing ran 6x while every individual counter
        # stayed within limits, burning ~15 minutes and the credit budget on a
        # failure the agent could not diagnose).
        #
        # Stored under a namespaced key in the existing iterations dict because
        # that dict already persists across saves; the "__runs__:" prefix cannot
        # collide with a phase id and is never reset by the loopback handlers.
        _cfg_cap = None
        try:
            from config import HarnessConfig as _HCcap
            from unit_test_mode import apply_overrides as _UTo
            _cfg_cap = _UTo(_HCcap.load(self.harness_dir), run).max_phase_runs
        except Exception:
            _cfg_cap = None
        # A re-entry the compile check asked for (compile_check.py) is not a
        # gate failing to converge: it has its own budget, max_compile_fix_retries,
        # and is not counted here (backlog #15 — OP018-6434 spent the coding
        # budget on two compile fixes and halted before the reviewer's feedback
        # reached coding).
        _uncounted = int(run.iterations.pop(f"__uncounted__:{phase.id}", 0) or 0)
        if _uncounted and _cfg_cap and _cfg_cap > 0:
            _why_unc = "compile-fix run" if phase.id == "coding" else "repeat pass"
            self.log(f"  [harness] {_why_unc} of '{phase.id}' — not counted against "
                     f"max_phase_runs ({int(run.iterations.get(f'__runs__:{phase.id}', 0))}"
                     f"/{_cfg_cap} used)")
        if _cfg_cap and _cfg_cap > 0 and not _uncounted:
            _key = f"__runs__:{phase.id}"
            _ran = int(run.iterations.get(_key, 0)) + 1
            run.iterations[_key] = _ran
            if _ran > _cfg_cap:
                self.log(f"\n=== Phase '{phase.id}' : {phase.title} ===")
                self.log(f"  ! PHASE_RUN_CAP — '{phase.id}' has already run "
                         f"{_ran - 1} time(s) (cap {_cfg_cap}); halting instead of "
                         f"looping again.")
                self.log("    The gates kept sending work back to this phase and it "
                         "did not converge.")
                # Name the gate that did the sending. Without this the operator gets
                # a generic "read the last output" message and has to scroll back
                # through several loops to work out which check was unsatisfied —
                # and the gate's own halt message, with its remedies, never printed
                # because the cap fired first.
                _last = (getattr(run, "halt_detail", None) or "")
                _hint = {
                    "coverage": ("The coverage gate was the last to send work back. Ways "
                                 "forward:\n"
                                 "      1. Resume with discard_code_on_resume: false and "
                                 "start_phase 'unit_testing' (set on the story branch) "
                                 "to keep the code and retry the tests.\n"
                                 "      2. If the uncovered lines are not meaningfully "
                                 "testable (config classes, data holders, defensive "
                                 "branches), lower min_coverage in the SERVICE repo's "
                                 ".harness/config.yaml — with a reason.\n"
                                 "      3. Resume from 'unit_testing' for a fresh set of "
                                 "attempts. Weakest option: same inputs, different sample.\n"),
                    "code_review": ("The reviewer kept requesting changes. Read "
                                    ".harness/review.md. Resume to redo the code from "
                                    "the plan, or correct the story on its branch and "
                                    "resume from 'context'.\n"),
                    "test_build": ("The build kept failing. Read the failure tail above. "
                                   "Fix any config on the story branch, then resume — "
                                   "the code is redone from the plan.\n"),
                }.get(_last.split(":")[0].strip().lower() if _last else "", "")
                if _hint:
                    self.log("    " + _hint)
                else:
                    self.log("    Read the phase's last output and the gate that preceded "
                             "it, fix the underlying cause, then resume.")
                self.log(f"    Resume with: feature_id={run.feature_id}, resume=true")
                run.status = "halted"
                run.halt_gate = HG.PHASE_RUN_CAP
                run.halt_reason = (
                    f"PHASE_RUN_CAP: phase '{phase.id}' exceeded max_phase_runs="
                    f"{_cfg_cap} across all loopback types (review/coverage/validation "
                    f"budgets are independent and combined to re-enter it repeatedly)."
                )
                run.save(self.harness_dir)
                return run

        # ---- BY-EXCEPTION PHASES ----
        # The design phase runs only when the story needs one. That judgement is
        # made by the CONTEXT phase, which is the only phase that has read both
        # the story and the codebase, and is recorded in context.md as
        # "DESIGN REQUIRED: YES/NO".
        #
        # Most stories follow a pattern the codebase already establishes and have
        # no open design question. Producing a design document for every one of
        # them costs a model invocation per run and, worse, trains reviewers to
        # skim past design documents — so the ones that matter stop being read.
        #
        # A MISSING marker skips too. That keeps behaviour identical to today for
        # context files written before this phase existed, rather than silently
        # adding a phase (and its cost) to every in-flight story. It is logged,
        # so the absence is visible rather than assumed.
        # ---- REPO INSTRUCTIONS: by exception ----
        # Creates .github/copilot-instructions.md only when the repo has none
        # (or manage_copilot_instructions is off). An existing file is never
        # regenerated here; the documentation phase adds to it at the end.
        if phase.id == "repo_instructions":
            _ri = self.repo_root / ".github" / "copilot-instructions.md"
            try:
                from config import HarnessConfig as _HCri
                _manage = bool(_HCri.load(self.harness_dir).manage_copilot_instructions)
            except Exception:
                _manage = True
            if _ri.is_file() or not _manage:
                self.log(f"\n=== Phase '{phase.id}' : {phase.title} ===")
                self.log("  [repo_instructions] " + (
                    ".github/copilot-instructions.md exists — skipping."
                    if _ri.is_file() else
                    "manage_copilot_instructions is off — skipping."))
                if phase.id not in run.completed_phases:
                    run.completed_phases.append(phase.id)
                nxt = next_phase(phase.id, getattr(run, "mode", None))
                run.current_phase = nxt.id if nxt else run.current_phase
                run.status = "running" if nxt else "done"
                run.save(self.harness_dir)
                return run

        if phase.id == "design":
            try:
                from clarification import scan_context as _scan_d
                from config import HarnessConfig as _HCd
                _cfgd = _HCd.load(self.harness_dir)
                _dr = _scan_d(self.repo_root, _cfgd.context_output_dir,
                              check_feasibility=False).design_required
            except Exception as _e:
                self.log(f"  [design] could not read the design trigger ({_e!r}) — skipping")
                _dr = "MISSING"
            if _dr != "YES":
                self.log(f"\n=== Phase '{phase.id}' : {phase.title} ===")
                if _dr == "NO":
                    self.log("  [design] not required — the context phase judged this "
                             "story to follow an existing pattern. Skipping.")
                else:
                    self.log("  [design] no DESIGN REQUIRED marker in the context file "
                             "— skipping (context may predate the design phase).")
                if phase.id not in run.completed_phases:
                    run.completed_phases.append(phase.id)
                nxt = next_phase(phase.id, getattr(run, "mode", None))
                if nxt is None:
                    run.status = "done"
                else:
                    run.current_phase = nxt.id
                    run.status = "running"
                run.save(self.harness_dir)
                return run

        # ---- UNIT TEST REVIEW: by exception ----
        # Build mode only reaches it after unit_testing; it is skipped when there
        # are no AI-written tests to review (unit_test_review.skip_reason). A
        # skip is a plain advance: no model call and no gate.
        if phase.id == "unit_test_review":
            try:
                import unit_test_review as _UTRs
                from config import HarnessConfig as _HCutr
                _utr_why = _UTRs.skip_reason(
                    run, self.repo_root,
                    _HCutr.load(self.harness_dir, repo_root=self.repo_root))
            except Exception as _e:
                # Fail CLOSED: an error deciding the skip runs the review.
                self.log(f"  [unit_test_review] could not decide whether to skip "
                         f"({type(_e).__name__}: {_e}) — running the review")
                _utr_why = ""
            if _utr_why:
                self.log(f"\n=== Phase '{phase.id}' : {phase.title} ===")
                self.log(f"  [unit_test_review] skipped: {_utr_why}")
                if phase.id not in run.completed_phases:
                    run.completed_phases.append(phase.id)
                nxt = next_phase(phase.id, getattr(run, "mode", None))
                if nxt is None:
                    run.status = "done"
                else:
                    run.current_phase = nxt.id
                    run.status = "running"
                run.save(self.harness_dir)
                return run

        self.log(f"\n=== Phase '{phase.id}' : {phase.title} ===")

        # Denials are per-attempt: a phase that is re-entered should report what
        # IT refused, not what a previous attempt did.
        run.denied_writes = []

        # Same for a declared blocker. A resumed run whose human fixed the pom
        # must not halt again on the declaration that asked them to.
        try:
            _bf = self.repo_root / ".harness" / "blocked.md"
            if _bf.is_file():
                _bf.unlink()
        except Exception:
            pass

        _t_start = time.time()

        # Timestamp taken BEFORE the phase runs. The review gate uses it to prove
        # review.md was actually (re)written by THIS attempt — see the stale-verdict
        # guard below. Sub-second resolution matters on fast reruns, so subtract a
        # small epsilon to tolerate coarse filesystem mtime granularity.
        _phase_started = time.time() - 1.0

        # Per-phase cost attribution, one entry per phase ATTEMPT (loopbacks
        # append another). Where the figure comes from is config.credit_source:
        #   "sdk" (default): the Copilot SDK reports this session's cost itself;
        #       the executor records it on the phase_token_log entry it appends
        #       during this attempt, and it is copied here. No billing-counter
        #       read, so no settle wait.
        #   "account": read the account-level billing counter before and (after
        #       a credit_settle_seconds wait) after the phase; the delta is an
        #       estimate, skewed by any concurrent use of the account.
        try:
            from config import HarnessConfig as _HCc
            _cfgc = _HCc.load(self.harness_dir)
            _settle = int(getattr(_cfgc, "credit_settle_seconds", 30))
            _credit_source = str(getattr(_cfgc, "credit_source", "sdk") or "sdk").lower()
        except Exception:
            _settle = 30
            _credit_source = "sdk"
        _account_reads = (_credit_source == "account")
        _credits_before = (_read_phase_credits("before", phase.id, _settle, self.log)
                           if _account_reads else None)
        # Mark where this attempt's phase_token_log entries will start, so the
        # SDK figures below are taken from THIS attempt only.
        _tok_log_start = len(run.phase_token_log)

        # The documentation phase may ADD service rules to an existing
        # copilot-instructions.md; it must never gut it. Snapshot it so a
        # rewrite that loses much of the file can be undone below.
        _ri_path = self.repo_root / ".github" / "copilot-instructions.md"
        _ri_before = None
        if phase.id == "documentation" and _ri_path.is_file():
            try:
                _ri_before = _ri_path.read_text(encoding="utf-8")
            except Exception:
                _ri_before = None

        # Phases a repo skips by config (backlog B5: skip_phases: [unit_testing]).
        # The AI does no work, but the phase's gates still run — for unit_testing
        # that is the build gate: compile, the repo's existing tests, coverage.
        try:
            from config import HarnessConfig as _HCsk
            from unit_test_mode import apply_overrides as _UTsk
            _skip = phase.id in (_UTsk(_HCsk.load(self.harness_dir), run).skip_phases or [])
        except Exception:
            _skip = False
        # ---- INPUT GUARD: before ANY model call ----
        # The developer's confirm_no_phi checkbox, the PII scan of the story and
        # its attachments, and the attachment type/size rules (attachments.py).
        # Deterministic; a failure halts here, so nothing reaches a model.
        if not _skip and phase.kind == PhaseKind.MODEL:
            if self._dependency_gate(run, phase):
                return run
            if self._input_guard(run, phase):
                return run
            if self._prepare_reference_repos(run, phase):
                return run
            if self._prepare_release_scope(run, phase):
                return run

        # Tests that already failed on the base branch: snapshot their methods
        # before a phase that may edit tests (failing_tests.py).
        _ft_before = None
        if not _skip:
            try:
                import baseline as _BLg
                import failing_tests as _FTg
                _ft_before = _FTg.before_phase(run, self.repo_root, phase.id,
                                               _BLg.known_failing(run))
            except Exception as _e:
                self.log(f"  [failing-tests] snapshot skipped ({type(_e).__name__})")

        # unit_testing must write a test or say why none is needed (#7).
        _tw_before = None
        if not _skip and phase.id == "unit_testing":
            try:
                import tests_written as _TWb
                from config import HarnessConfig as _HCtw
                _tw_before = _TWb.snapshot(self.repo_root,
                                           _HCtw.load(self.harness_dir, repo_root=self.repo_root))
            except Exception as _e:
                self.log(f"  [tests] snapshot skipped ({type(_e).__name__})")

        # Build mode: measure where coverage starts and give the first
        # unit_testing pass the target and the starting point (coverage_start.py).
        if not _skip and phase.id == "unit_testing":
            try:
                import coverage_start as _CS
                if _CS.prepare(run, self.repo_root, self.harness_dir, log=self.log):
                    run.save(self.harness_dir)
            except Exception as _e:
                self.log(f"  [coverage-start] skipped ({type(_e).__name__})")

        if _skip:
            self.log(f"  [harness] '{phase.id}' skipped by config (skip_phases) — "
                     f"no AI work; its gates still run.")
            code = ExitCode.OK
        else:
            code = self.executor.run_phase(phase, run)
        self.log(f"--> exit {int(code)} ({label(code)})")
        # A validation re-check that wrote no file is "still no verdict", not a
        # failed phase: the first pass is kept, and its verdicts stand.
        if (phase.id == "validation" and code == ExitCode.ARTIFACT_MISSING
                and getattr(run, "ac_recheck", None)):
            from ac_validation import FIRST_PASS as _FP
            if (self.harness_dir / _FP).is_file():
                self.log("  [harness] the re-check wrote no validation.md — the first "
                         "pass's verdicts are kept")
                code = ExitCode.OK

        # ---- ALREADY-FAILING TEST GUARD (failing_tests.py) ----
        # Unit-test mode: an edit to an already-failing test that is not an
        # allowed repair is put back; a deleted one sends the phase back.
        # Build mode: edits are recorded and marked in the PR, nothing reverted.
        if _ft_before and code == ExitCode.OK:
            try:
                import failing_tests as _FTa
                _fb = _FTa.after_phase(run, self.repo_root, phase.id, _ft_before, self.log)
            except Exception as _e:
                _fb = ""
                self.log(f"  [failing-tests] guard skipped ({type(_e).__name__})")
            if _fb:
                self.log(f"  ! ALREADY-FAILING TEST DELETED — looping back to "
                         f"'{phase.id}' to restore it")
                run.iterations[phase.id] = 0
                run.approvals[phase.id] = "rejected"
                run.last_feedback = _fb
                run.current_phase = phase.id
                run.status = "running"
                run.save(self.harness_dir)
                return run

        if _tw_before is not None and code == ExitCode.OK:
            try:
                import tests_written as _TWa
                if _TWa.after_phase(self, run, phase, _tw_before):
                    return run
            except Exception as _e:
                self.log(f"  [tests] check skipped ({type(_e).__name__}: {_e})")

        # Contract hand-off: the documentation phase wrote the contract for the
        # next story (when the change touched contract files). Stamp, PII-scan
        # and stage it for harness-metrics; never fails the run.
        if phase.id == "documentation" and code == ExitCode.OK:
            self._finalize_contract(run)

        # Context asked for another repo: clone it and run context once more,
        # BEFORE the clarification and feasibility gates. The repo may well
        # answer what this pass could only ask.
        # Analysis mode does the same in bug_analysis, before the analysis gate:
        # the other repo may hold the root cause this pass could only suspect.
        if phase.id in ("context", "bug_analysis") and \
                code in (ExitCode.OK, ExitCode.AWAITING_APPROVAL):
            if self._reference_request(run, phase, _phase_started):
                return run

        # The harness, not the model, tells the reviewer which repos were read.
        if phase.id == "raise_pr" and code == ExitCode.OK:
            # Evidence from the gate outputs (build, AC verdicts, code review,
            # loop-backs, test files) — first, directly under the model's part.
            try:
                import pr_evidence as _PE
                if _PE.add_to_pr_body(self.repo_root, run):
                    self.log("  [pr] evidence section added to the PR body")
            except Exception as _e:
                self.log(f"  [pr] evidence section skipped ({type(_e).__name__})")
            try:
                from reference_repos import add_to_pr_body
                add_to_pr_body(self.repo_root, getattr(run, "reference_repos", None) or [])
            except Exception as _e:
                self.log(f"  [reference] PR note skipped ({type(_e).__name__})")
            # ... and which tests were already failing before the change.
            try:
                import baseline as _BLp
                if _BLp.add_to_pr_body(self.repo_root, run):
                    self.log("  [baseline] already-failing tests listed in the PR body")
            except Exception as _e:
                self.log(f"  [baseline] PR note skipped ({type(_e).__name__})")
            # The story overrode a SCOPE_MISMATCH blocker (scope_gate.py, #20).
            try:
                import scope_gate as _SCGp
                if _SCGp.add_to_pr_body(self.repo_root, run):
                    self.log("  [harness] scope override noted in the PR body")
            except Exception as _e:
                self.log(f"  [harness] scope PR note skipped ({type(_e).__name__})")
            # unit_testing wrote no test and said why (tests_written.py, #7).
            try:
                import tests_written as _TWp
                if _TWp.add_to_pr_body(self.repo_root, run):
                    self.log("  [tests] no-tests reason added to the PR body")
            except Exception as _e:
                self.log(f"  [tests] PR note skipped ({type(_e).__name__})")
            # Unit-test mode: the measured before/after coverage table, the
            # files left for a later batch and any suspected defects.
            try:
                import unit_test_mode as _UTp
                if _UTp.add_to_pr_body(self.repo_root, run):
                    self.log("  [unit-test] coverage table added to the PR body")
            except Exception as _e:
                self.log(f"  [unit-test] PR note skipped ({type(_e).__name__})")

        if _ri_before is not None:
            try:
                _after = (_ri_path.read_text(encoding="utf-8")
                          if _ri_path.is_file() else "")
                if len(_after) < 0.9 * len(_ri_before):
                    _ri_path.write_text(_ri_before, encoding="utf-8")
                    self.log("  ! copilot-instructions.md lost more than 10% of its "
                             "content in the documentation phase — restored the "
                             "original. Only additions are accepted.")
                elif _after != _ri_before:
                    self.log("  [documentation] copilot-instructions.md updated with "
                             "this story's service rules (review it in the PR).")
            except Exception:
                pass

        _credits_after = (_read_phase_credits("after", phase.id, _settle, self.log)
                          if _account_reads else None)
        _phase_credits = None
        if _credits_before is not None and _credits_after is not None:
            _delta = round(_credits_after - _credits_before, 4)
            # A zero/zero pair means the counter read as 0 both times (no usage
            # visible) — record 0.0 only if it actually moved; otherwise None so a
            # blank counter is not mistaken for a free phase.
            _phase_credits = _delta if not (_credits_before == 0 and _credits_after == 0) else None

        # SDK-reported cost for this attempt, summed over the entries the executor
        # appended during it. None when nothing was reported — never 0.
        _attempt = [e for e in run.phase_token_log[_tok_log_start:]
                    if e.get("phase") == phase.id]
        _pc_vals = [e["premium_cost"] for e in _attempt
                    if isinstance(e.get("premium_cost"), (int, float))]
        _na_vals = [e["nano_aiu"] for e in _attempt
                    if isinstance(e.get("nano_aiu"), (int, float))]
        _models_used = sorted({m for e in _attempt for m in (e.get("models_used") or [])})

        # The CONFIGURED model is the tail of phase_model_log (sdk_runner appended
        # it before the SDK call). The model reported for the phase prefers what
        # the SDK says actually ran, which is the only truthful answer under
        # `auto`; it falls back to the configured one for a fake/no-SDK run.
        try:
            _configured_model = (run.phase_model_log[-1].get("model")
                                 if run.phase_model_log else None)
        except Exception:
            _configured_model = None
        _phase_model = "+".join(_models_used) if _models_used else _configured_model
        try:
            run.phase_credit_log.append({
                "phase": phase.id,
                "model": _phase_model,
                "configured_model": _configured_model,
                "credits": _phase_credits,
                "before": _credits_before,
                "after": _credits_after,
                "premium_cost": round(sum(_pc_vals), 6) if _pc_vals else None,
                "nano_aiu": sum(_na_vals) if _na_vals else None,
                "credit_source": _credit_source,
                # The account delta is an estimate; SDK figures are reported.
                "is_estimate": _account_reads,
            })
        except Exception:
            pass

        # Accumulate, don't overwrite: a phase re-entered by a loopback should
        # report the total time it consumed across the run, not just the last go.
        _elapsed = round(time.time() - _t_start, 1)
        run.phase_durations[phase.id] = round(
            run.phase_durations.get(phase.id, 0.0) + _elapsed, 1)

        # ---- SCOPE GATE ----
        # The coding phase created production file(s) the approved plan never listed.
        # Loop back with the violation as explicit feedback — told plainly, the model
        # usually retreats to the authorised files. Bounded: if it keeps inventing
        # classes, that is a planning problem and a human must look.
        # ---- FIX-LOOP FILE LIMIT (fix_scope.py) ----
        # Coding, sent back to fix a red build, edited a file outside what a
        # build-fix may touch. The executor reverted the edit and wrote the
        # message; a person decides, so there is no redo.
        if code == ExitCode.FIX_SCOPE_VIOLATION:
            run.status = "halted"
            run.halt_gate = HG.SCOPE
            run.save(self.harness_dir)
            return run

        # ---- RELEASE SCOPE (build run after an approved analysis) ----
        # The lead rejected a fix outside the release; the run changed it anyway.
        if code == ExitCode.OK and phase.id == "coding" and \
                (getattr(run, "mode", None) or "build") == "build":
            if self._release_scope_build_gate(run):
                return run

        if code == ExitCode.SCOPE_VIOLATION:
            from config import HarnessConfig as _HC
            cfg = _HC.load(self.harness_dir)
            max_scope = getattr(cfg, "max_scope_retries", 2)
            run.scope_attempts += 1
            if run.scope_attempts <= max_scope:
                self.log(f"  ! SCOPE_VIOLATION — looping back to '{phase.id}' to redo the "
                         f"change WITHIN the approved plan "
                         f"(attempt {run.scope_attempts}/{max_scope})")
                run.iterations[phase.id] = 0
                run.approvals[phase.id] = "rejected"
                run.current_phase = phase.id      # redo the SAME phase
                run.status = "running"
                run.save(self.harness_dir)
                return run

            halt_msg = (
                "\n  ================ SCOPE GATE: HALTED ================\n"
                f"  The '{phase.id}' phase created production files outside the approved\n"
                f"  plan {run.scope_attempts - 1} time(s) in a row, even after being told not to.\n"
                "  The harness did NOT let the unplanned files stand.\n"
                "  Why this matters : inventing new classes to dodge a failing build\n"
                "                     poisons every downstream phase — the reviewer and\n"
                "                     the test author end up reasoning over two\n"
                "                     contradictory versions of the same class.\n"
                "  Likely root cause: the plan is wrong or incomplete for what the story\n"
                "                     actually needs, OR the build failure has a cause the\n"
                "                     coding model cannot see (check validation-report.txt).\n"
                "  Recommendation   : a human should read the plan's Impacted Files block\n"
                "                     against the real failure, then re-plan. The change\n"
                "                     has NOT advanced.\n"
                + _scope_detail(self.repo_root, run) +
                "  ===================================================\n"
            )
            self.log(halt_msg)
            run.last_feedback = halt_msg
            run.status = "halted"
            run.halt_gate = HG.SCOPE
            run.save(self.harness_dir)
            return run

        # ---- CONTRACT FREEZE (fix loop) ----
        # A red build sent back to 'coding' must be fixed WITHOUT changing the API
        # contract: the contract was set by the first coding pass against the
        # story and plan, and a fix loop that edits it is fitting the contract to
        # the tests. Snapshot taken when the failure was routed here.
        if code == ExitCode.OK and getattr(run, "contract_snapshot", None):
            try:
                from config import HarnessConfig as _HCf
                _cfgf = _HCf.load(self.harness_dir, repo_root=self.repo_root)
                if phase.id == _cfgf.validation_loopback_phase:
                    _now = self._contract_hashes(_cfgf)
                    _changed = sorted(p for p in set(_now) | set(run.contract_snapshot)
                                      if _now.get(p) != run.contract_snapshot.get(p))
                    if _changed:
                        _m = (
                            "\n  ============ CONTRACT CHANGED IN A FIX LOOP: HALTED ============\n"
                            f"  The '{phase.id}' phase was sent back to fix a red build and\n"
                            "  changed the API contract file(s) to do it:\n"
                            + "".join(f"    - {p}\n" for p in _changed) +
                            "  A fix must not reshape the contract to make tests pass — that\n"
                            "  is the tests (or the fix) being wrong, and a human must decide.\n"
                            "  Ways forward:\n"
                            "    1. Resume: with discard_code_on_resume: true the code\n"
                            "       (contract change included) is redone from the plan.\n"
                            "    2. If the story really needs a different contract, correct the\n"
                            "       story on its branch and start a fresh run.\n"
                            "  ===============================================================\n"
                        )
                        self.log(_m)
                        run.last_feedback = _m
                        run.status = "halted"
                        run.halt_gate = HG.SCOPE
                        run.halt_detail = "contract changed during a build-fix loop"
                        run.save(self.harness_dir)
                        return run
            except Exception as _e:
                self.log(f"  [harness] contract freeze check skipped ({type(_e).__name__})")

        # ---- PLAN PATH CHECK ----
        # Runs after prompt_steps, before any code is written. The planning phase
        # can produce a perfectly reasonable-looking plan against packages that do
        # not exist — it did on run OP0-014, inferring com.example.bookservice from
        # the project name without reading the tree. The coding phase cannot create
        # directories, so such a plan is unexecutable, and discovering that in
        # coding costs a full expensive phase. A directory listing costs nothing.
        if phase.id == "prompt_steps" and code == ExitCode.OK:
            try:
                from plan_check import (check_plan, check_external, external_declaration,
                                        check_placeholders, placeholder_message,
                                        halt_message as _plan_msg)
                from config import HarnessConfig as _HCp
                _cfgp = _HCp.load(self.harness_dir, repo_root=self.repo_root)
                _pf = self.repo_root / ".harness" / "prompt-steps.md"
                _pr = check_plan(self.repo_root, _pf, _cfgp.target_module, log=self.log)
                if _pr.halts:
                    _m = _plan_msg(_pr, _pf)
                    self.log(_m)
                    run.status = "halted"
                    run.halt_gate = HG.SCOPE
                    run.halt_detail = ("plan changes files outside this repository"
                                       if _pr.outside else
                                       "plan references directories that do not exist")
                    run.last_feedback = _m
                    run.save(self.harness_dir)
                    return run
                # External classes: same stage, same reason. Finding a missing
                # dependency in coding costs a full phase (OP018-6434).
                _ext = check_external(_pf, log=self.log)
                # unit_tests: none — test-framework classes are never a reason
                # to stop a repo that writes no tests (unit_tests_none.py).
                import unit_tests_none as _UTN
                if _ext and _UTN.is_none(_cfgp):
                    _ext, _drop = _UTN.split_external(_ext)
                    if _drop:
                        self.log("  [harness] unit_tests: none — ignored test-framework "
                                 "row(s) in External Classes: "
                                 + ", ".join(c.name for c in _drop))
                _ev = ""
                if _ext:
                    # The table is the planning model's judgement and it reads
                    # only the module's own POM. Before halting a person, ask
                    # Maven whether the class is really off the classpath
                    # (OP018-6434: CXF was inherited from the root POM).
                    import classpath_check as _CP
                    _vr = _CP.verify(_ext, self.repo_root, _cfgp, log=self.log)
                    _ext, _ev = _vr.still_flagged, _CP.evidence_note(_vr)
                if _ext:
                    from blocked import halt_message as _blocked_msg
                    _d = external_declaration(_ext, self.repo_root, _cfgp.target_module,
                                              getattr(run, "reference_repos", None) or [])
                    _m = _blocked_msg(run.feature_id, phase.id, _d, verified=_ev,
                                      repo_root=self.repo_root)
                    self.log(_m)
                    run.status = "halted"
                    run.halt_gate = HG.MANUAL_CHANGE_REQUIRED
                    run.halt_detail = f"plan needs external classes: {_d.missing}"[:200]
                    run.last_feedback = _m
                    run.save(self.harness_dir)
                    return run
                # A planned path that still holds a <placeholder> cannot be coded,
                # even when the table above raised nothing (OP018-6434).
                _ph = check_placeholders(_pf, log=self.log, repo_root=self.repo_root,
                                         target_module=_cfgp.target_module)
                if _ph:
                    _m = placeholder_message(_ph, _pf)
                    self.log(_m)
                    run.status = "halted"
                    run.halt_gate = HG.SCOPE
                    run.halt_detail = "plan contains placeholder file paths"
                    run.last_feedback = _m
                    run.save(self.harness_dir)
                    return run
            except Exception as _e:
                self.log(f"  [harness] plan path check skipped ({type(_e).__name__})")

        # ---- DECLARED BLOCKER: a phase asked for human help ----
        # Checked before everything else, including the success path: a phase can
        # complete its writes and still be unable to finish the job, and that
        # declaration must not be buried under a green exit code.
        #
        # This is the counterpart to the write boundary. The boundary stops an
        # agent doing what it must not; this lets it SAY what it needs instead of
        # thrashing against the rule. A run that halts here has cost one phase,
        # not three retries and a confusing cap message.
        try:
            from blocked import (read_declaration, looks_like_build_file,
                                 halt_message, BLOCKED_FILE)
            _decl = read_declaration(self.repo_root)
            _detected = None if _decl.declared else looks_like_build_file(
                getattr(run, "denied_writes", None))
        except Exception:
            _decl, _detected, BLOCKED_FILE = None, None, ".harness/blocked.md"

        # A declaration that names a file this phase IS allowed to write is not a
        # manual change — the phase misread its scope. Observed on PC-101
        # (2026-11-01): the reviewer asked for a fix in JdbcOwnerRepositoryImpl
        # (an existing src/main file the plan did not list), and coding declared
        # MANUAL_CHANGE_REQUIRED instead of editing it, halting the run. Send it
        # back ONCE with the permission spelled out; a second false declaration
        # halts as before.
        if _decl is not None and _decl.declared and not _detected and _decl.file:
            try:
                from boundaries import is_write_allowed as _iwa
                from config import HarnessConfig as _HCd
                _cfgd = _HCd.load(self.harness_dir, repo_root=self.repo_root)
                _target = _decl.file.strip().strip("`").strip()
                _writable = _iwa(_target, _cfgd.phase_writes(phase),
                                 repo_root=str(self.repo_root),
                                 exclude_globs=_cfgd.phase_exclude(phase))
                _key = f"__false_block__:{phase.id}"
                if _writable and int(run.iterations.get(_key, 0)) < 1:
                    run.iterations[_key] = int(run.iterations.get(_key, 0)) + 1
                    self.log(f"  ! '{phase.id}' declared MANUAL_CHANGE_REQUIRED for "
                             f"{_target}, which this phase IS allowed to write — "
                             f"sending it back to make the change itself.")
                    try:
                        (self.repo_root / BLOCKED_FILE).unlink()
                    except Exception:
                        pass
                    run.last_feedback = (
                        f"You declared MANUAL_CHANGE_REQUIRED for {_target}, but you ARE "
                        f"allowed to edit that file: it is existing application source "
                        f"inside your write area. Editing an existing file that the plan "
                        f"did not list is permitted when the change needs it — it is "
                        f"recorded as a scope addition for the human reviewer. Make the "
                        f"change yourself now. What you asked for was:\n"
                        f"  NEEDS: {_decl.needs}\n  SUGGESTED: {getattr(_decl, 'suggested', '')}\n"
                        + (f"\nThe earlier feedback for this phase was:\n{run.last_feedback}\n"
                           if run.last_feedback else "")
                    )
                    run.iterations[phase.id] = 0
                    run.approvals[phase.id] = "rejected"
                    run.current_phase = phase.id
                    run.status = "running"
                    run.save(self.harness_dir)
                    return run
            except Exception as _e:
                self.log(f"  [harness] blocked-file check skipped ({type(_e).__name__})")

        if _decl is not None and (_decl.declared or _detected):
            msg = halt_message(run.feature_id, phase.id, _decl, _detected,
                               repo_root=self.repo_root)
            if _detected and not _decl.declared:
                msg += ("  (The phase tried to write this file rather than declaring it.\n"
                        "   The write was refused; nothing was changed.)\n")
            self.log(msg)
            run.status = "halted"
            run.halt_gate = HG.MANUAL_CHANGE_REQUIRED
            run.halt_detail = (_decl.needs or f"manual change needed in {_detected}")[:200]
            run.last_feedback = msg
            run.save(self.harness_dir)
            return run

        # ---- COMPILE CHECK (compile_check.py) ----
        # After coding, before code review: the harness compiles the production
        # code, because no phase can. A compile error goes straight back to
        # coding instead of being reviewed and tested first.
        if code == ExitCode.OK:
            try:
                import compile_check as _CC
                if _CC.after_phase(self, run, phase):
                    return run
            except Exception as _e:
                self.log(f"  [compile] check skipped ({type(_e).__name__}: {_e})")

        # ---- apply the transition ----
        if code in _HALTING:
            run.status = "halted"
            run.halt_gate = HG.from_exit_code(code)

            # A write-boundary halt previously produced no summary at all — just
            # "HALTED by an interlock, inspect the log above". The individual
            # denials ARE logged as they happen, but they sit among dozens of
            # approved-read lines, so the developer had to reconstruct what went
            # wrong. Say it plainly, once, at the point of failure.
            if run.halt_gate == HG.WRITE_BOUNDARY:
                _denied = getattr(run, "denied_writes", None) or []
                msg = (
                    "\n  ============= WRITE BOUNDARY: HALTED =============\n"
                    f"  The '{phase.id}' phase tried to write outside the paths it is\n"
                    "  allowed to touch. The write was refused; nothing was changed.\n"
                )
                if _denied:
                    msg += "  Refused:\n"
                    for d in _denied[:10]:
                        msg += f"    - {d}\n"
                    if len(_denied) > 10:
                        msg += f"    ... and {len(_denied) - 10} more\n"
                else:
                    msg += ("  Search this log for '! ' lines in the phase above to see\n"
                            "  which paths were refused.\n")
                msg += (
                    "  Why this matters : each phase owns one kind of output. Coding writes\n"
                    "                     production source, unit testing writes tests, and\n"
                    "                     generated code is nobody's to hand-edit. Letting a\n"
                    "                     phase write outside that removes the guarantee the\n"
                    "                     gate exists to give.\n"
                    "  Common causes    : the story asks for something the phase does not own\n"
                    "                     (tests during coding, an OpenAPI spec edit); the\n"
                    "                     change needs a new dependency, which means editing\n"
                    "                     pom.xml — outside src/main and therefore refused;\n"
                    "                     or the plan put a file in a module the phase cannot\n"
                    "                     write to.\n"
                    "  Recommendation   : decide whether the refused write was legitimate. If\n"
                    "                     it was, the story or the plan is asking the wrong\n"
                    "                     phase to do it — fix the story's scope, or make the\n"
                    "                     change by hand and resume. If it was not, the story\n"
                    "                     should say so explicitly in Out of Scope.\n"
                    "  ==================================================\n"
                )
                self.log(msg)
                run.last_feedback = msg

            # SDK / model-call failure. Previously this halted silently, and in
            # the CONTEXT phase it was worse: the executor reported OK, the
            # context gate found no context file, and the run showed up as
            # needs_input / "NEEDS_CLARIFICATION" — sending developers to fix a
            # story that was never the problem. sdk_runner now reports a fatal
            # session.error as an error, and this names it plainly.
            if run.halt_gate in (HG.SDK_ERROR, HG.CONFIG_ERROR):
                _why = (getattr(self.executor, "last_error", None)
                        or getattr(run, "halt_detail", None) or "")
                _low = str(_why).lower()
                if ("personal access tokens are not supported" in _low
                        or "third-party user token" in _low):
                    _action = ("The Copilot MODEL credential is a classic PAT, which "
                               "Copilot rejects. Set COPILOT_MODEL_TOKEN (the engine "
                               "workflow defaults it to the Actions token) and check "
                               "`copilot-requests: write` in the caller and engine job.")
                elif any(s in _low for s in ("401", "403", "unauthorized", "forbidden",
                                              "bad credentials")):
                    _action = ("The model credential was refused. Check the token "
                               "kind, expiry, SSO authorisation and Copilot policy.")
                elif any(s in _low for s in ("429", "rate limit", "quota")):
                    _action = "Rate limit or quota reached. Wait, then resume."
                elif _low.startswith("attachment:"):
                    _action = ("A story attachment could not be sent to this phase's "
                               "model — see the Error line. Fix the model choice or the "
                               "attachments on the story branch, then resume.")
                else:
                    _action = ("Read the '[diag] ERROR EVENT' / 'SDK exception' lines "
                               "above for the cause.")
                msg = (
                    "\n  ============== SDK / INFRASTRUCTURE ERROR: HALTED ==============\n"
                    f"  Phase  : {phase.id}\n"
                    f"  Error  : {str(_why)[:400] or '(no message captured)'}\n"
                    "  This is the harness's plumbing (auth, network, Copilot CLI), not\n"
                    "  the story or the code. No phase will be retried.\n"
                    f"  Action : {_action}\n"
                    f"  Resume : feature_id={run.feature_id}, resume=true\n"
                    "  ================================================================\n"
                )
                self.log(msg)
                run.last_feedback = msg

            run.save(self.harness_dir)
            return run

        if code == ExitCode.REJECTED:
            # stay put; feedback already recorded on run by the gate
            run.approvals[phase.id] = "rejected"
            run.status = "running"
            run.save(self.harness_dir)
            return run

        if code in (ExitCode.OK, ExitCode.AWAITING_APPROVAL):
            if phase.id not in run.completed_phases:
                run.completed_phases.append(phase.id)
            # Keep what repo_instructions wrote: documentation edits the same
            # file later, and a resume that discards the code must be able to
            # give back this phase's output (resume_basis.discard_code).
            if phase.id == "repo_instructions":
                try:
                    from resume_basis import snapshot_repo_instructions
                    snapshot_repo_instructions(self.repo_root)
                except Exception as _e:
                    self.log(f"  [repo_instructions] snapshot skipped ({_e!r})")

            # ---- CONTEXT GATE (clarifications + feasibility) ----
            # One scan, two markers, one halt path:
            #   [NEEDS CLARIFICATION] -> the STORY is ambiguous; the BA answers it
            #   [BLOCKER]: (CLASS)    -> THIS REPO cannot build it as written;
            #                            re-scope, sequence, or move it
            # The remedies differ, so the log distinguishes them even though the
            # mechanism is shared. Neither may be silently guessed into code.
            if getattr(phase, "scan_clarifications", False):
                from clarification import scan_context as _scan
                from config import HarnessConfig as _HC
                _cfg = _HC.load(self.harness_dir)
                _bmode = (getattr(_cfg, "blocker_gate", "blocking") or "blocking").strip().lower()

                cr = _scan(self.repo_root, _cfg.context_output_dir,
                           check_feasibility=(_bmode != "off"),
                           written_after=_phase_started)

                # --- no context file: a failed phase, not a story question ---
                # Reporting this as NEEDS_CLARIFICATION sent developers to edit
                # a story that was never the problem. Halt it as a missing
                # artifact so the metrics count it as a harness failure too.
                if cr.missing:
                    run.completed_phases = [p for p in run.completed_phases
                                            if p != phase.id]
                    msg = (
                        "\n  ============ CONTEXT FILE MISSING: HALTED ============\n"
                        f"  The '{phase.id}' phase finished without writing a context "
                        f"file in {_cfg.context_output_dir}.\n"
                        "  This is a failed phase (model output, turn budget or SDK),\n"
                        "  NOT a question about the story. Do not edit the story.\n"
                        "  Action : read the phase log above, then re-run with "
                        "resume=true.\n"
                        "  =====================================================\n"
                    )
                    self.log(msg)
                    run.last_feedback = msg
                    run.status = "halted"
                    run.halt_gate = HG.ARTIFACT_MISSING
                    run.halt_detail = "context: no context file written"
                    run.save(self.harness_dir)
                    return run

                # Report the feasibility posture BEFORE any halt, so the operator
                # can always tell whether the check ran. A gate that is quietly
                # switched off is worse than no gate: the log still looks assured.
                if _bmode == "off":
                    self.log("  [harness] feasibility check: OFF (blocker_gate: off) "
                             "— story feasibility was not assessed")
                elif _bmode != "blocking":
                    self.log("  [harness] feasibility check is ADVISORY — blockers "
                             "will be reported but will NOT halt this run")
                if cr.verdict == "MISSING" and _bmode != "off":
                    self.log("  [harness] feasibility: no VERDICT line in the context "
                             "file — the assessment may not have run")
                if cr.downgraded:
                    self.log("  [harness] feasibility: NO_GO asserted without a "
                             "recognised blocker class — downgraded to GO")
                for a in cr.advisory:
                    self.log("      (note) " + a)

                # --- clarifications: always blocking ---
                if cr.items:
                    self.log(f"  ! NEEDS_CLARIFICATION — {len(cr.items)} item(s) "
                             f"unresolved in {cr.scanned_file}")
                    for it in cr.items:
                        self.log("      • " + it)
                    _sp = getattr(run, "story_path", None) or "the story file"
                    # Name the branch the resume will actually read: the
                    # workflow's `base` input, or the "Use workflow from" branch
                    # when base is blank (set by harness.yml). "BASE branch" on
                    # its own was read as the dev base (e.g. master).
                    import os as _os
                    _bb = (_os.environ.get("HARNESS_BASE_BRANCH") or "").strip()
                    _where = (f"on branch '{_bb}' (the run's base: the `base` input, "
                              f"or the \"Use workflow from\" branch when base is blank)"
                              if _bb else
                              "on the run's base branch (the `base` input, or the "
                              "\"Use workflow from\" branch when base is blank)")
                    self.log(
                        f"    Answer each question in {_sp} {_where} — preferably as "
                        f"a new acceptance criterion — then re-run with resume=true "
                        f"and the SAME base. The resume re-reads the story and "
                        f".harness/config.yaml from that branch.")
                    try:
                        from state import current_run_id
                        run.clarification_log.append({
                            "run_id": current_run_id(),
                            "story_sha256": getattr(run, "story_sha256", None),
                            "questions": list(cr.items),
                        })
                    except Exception:
                        pass
                    run.status = "needs_input"
                    run.halt_gate = HG.CLARIFICATION
                    run.halt_detail = f"{len(cr.items)} open question(s) in the context file"
                    run.save(self.harness_dir)
                    return run

                # --- every story criterion must still be there ---
                # From here on the context file is the ONLY list of criteria
                # (ac_validation.prompt_block), so one dropped here would never be
                # built or checked. Found now it costs one context pass; found later
                # it costs the run.
                if self._story_criteria_gate(run, phase):
                    return run

                # --- wrong repository: halts in EVERY blocker_gate mode (#20) ---
                # OP014-39782: context said SCOPE_MISMATCH, blocker_gate was
                # advisory, and prompt_steps + coding were spent on a story that
                # could not be done here. A person can override per story with
                # "**Scope confirmed:** this repository" in the story file.
                if cr.scope_blockers:
                    import scope_gate as _SCG
                    _ov = _SCG.override(run, self.repo_root)
                    if _ov:
                        self.log(f"  [harness] SCOPE_MISMATCH overridden by the story "
                                 f"('{_ov}') — the run continues; noted in the PR")
                        run.scope_override = "; ".join(cr.scope_blockers)[:1000]
                        cr.blockers = [b for b in cr.blockers
                                       if not b.startswith("(SCOPE_MISMATCH)")]
                    else:
                        _m = _SCG.halt_message(cr.scope_blockers, cr.scanned_file,
                                               getattr(run, "story_path", None))
                        self.log(_m)
                        run.last_feedback = _m
                        run.status = "needs_input"
                        run.halt_gate = HG.FEASIBILITY
                        run.halt_detail = "story belongs to another repository"
                        run.save(self.harness_dir)
                        return run

                # --- acceptance criteria tagged for other repositories ---
                # A multi-repo bug analysis tags each AC "[repo: <name>]"; the
                # same document is the story for each repository's build run,
                # and each run checks only its own criteria. When none is left
                # for this repository, the story belongs elsewhere.
                try:
                    import ac_validation as _ACV
                    _this = _ACV.current_repo_name(self.repo_root)
                    _here, _else = _ACV.split_by_repo(
                        _ACV._context_acs(self.repo_root, ".github/story-context-files"),
                        _this)
                except Exception:
                    _here, _else = [], {}
                if _else:
                    _by = {}
                    for _a, _r in _else.items():
                        _by.setdefault(_r, []).append(_a)
                    self.log("  [harness] acceptance criteria for other repositories "
                             "(checked by their own build runs, not here): "
                             + "; ".join(f"{', '.join(v)} -> {k}" for k, v in _by.items()))
                if _else and not _here:
                    import scope_gate as _SCG
                    if _SCG.override(run, self.repo_root):
                        self.log("  [harness] every acceptance criterion is tagged for "
                                 "another repository, but the story confirms this "
                                 "repository — the run continues")
                    else:
                        _m = ("\n========== EVERY ACCEPTANCE CRITERION IS FOR ANOTHER "
                              "REPOSITORY ==========\n"
                              f"This repository: {_this or '(unknown)'}\n"
                              + "\n".join(f"  {', '.join(v)}  ->  {k}" for k, v in _by.items())
                              + "\nNothing in this story is checked here. Run the story in "
                              "the repository named above. If this repository does have "
                              "work in it, tag those criteria [repo: <this repository>] in "
                              "the story (or add '**Scope confirmed:** this repository') "
                              "and start a fresh run.\n"
                              "===================================================")
                        self.log(_m)
                        run.last_feedback = _m
                        run.status = "needs_input"
                        run.halt_gate = HG.FEASIBILITY
                        run.halt_detail = "every acceptance criterion is for another repository"
                        run.save(self.harness_dir)
                        return run

                # --- blockers: blocking unless the gate is advisory/off ---
                if cr.blockers:
                    self.log(f"  ! NOT_FEASIBLE — {len(cr.blockers)} blocker(s) in "
                             f"{cr.scanned_file}")
                    for b in cr.blockers:
                        self.log("      • " + b)
                    if _bmode == "blocking":
                        self.log("    The story cannot be built in this repository as "
                                 "written. Re-scope it, sequence it behind the work "
                                 "that adds the missing piece, or move it to the "
                                 "service that owns the concern. To proceed anyway, "
                                 "set blocker_gate: advisory in .harness/config.yaml.")
                        run.status = "needs_input"
                        run.halt_gate = HG.FEASIBILITY
                        run.halt_detail = str(cr.blockers[0])[:200]
                        run.save(self.harness_dir)
                        return run

                _v = cr.verdict if cr.verdict in ("GO", "NO_GO") else "not assessed"
                self.log(f"  [harness] context gate: clarifications clear | "
                         f"feasibility {_v}")

            # ---- ANALYSIS GATE (analysis mode) ----
            # The model wrote the bug-analysis document. An open
            # [NEEDS CLARIFICATION] line means the evidence did not establish a
            # root cause: halt for the reporter rather than publish a guess.
            # Otherwise the harness stamps the document with the source it read
            # and copies it to the story folder for the document-only PR.
            if getattr(phase, "analysis_gate", False):
                if self._analysis_gate(run, phase):
                    return run

            # ---- AC CONFORMANCE GATE ----
            # Distinct from the review gate directly below. Review asks whether
            # the code that EXISTS is correct; this asks whether every acceptance
            # criterion HOLDS. A well-written change can pass review with a
            # criterion silently unimplemented — nothing in the diff is wrong,
            # because the problem is code that is absent.
            #
            # The gate checks COUNT as well as verdict: a validator that rules on
            # six of seven criteria and reports PASS is indistinguishable in the
            # log from one that checked all seven, so a criterion with no verdict
            # is treated as unvalidated rather than satisfied. Same rule as the
            # prompt-steps coverage matrix — a blank cell must never read as a pass.
            if getattr(phase, "validation_gate", False):
                from config import HarnessConfig as _HCv
                _cfgv = _HCv.load(self.harness_dir)
                _amode = (getattr(_cfgv, "ac_gate", "blocking") or "blocking").strip().lower()
                if _amode == "off":
                    self.log("  [harness] AC conformance gate: OFF (ac_gate: off) "
                             "— criteria were not checked")
                else:
                    import ac_validation as _ACG
                    _asked = list(getattr(run, "ac_recheck", None) or [])
                    if _asked:
                        # This pass ruled only on the criteria the first one
                        # missed: put the two together before judging.
                        _got = _ACG.merge_recheck(self.harness_dir, _asked)
                        run.ac_recheck = []
                        self.log(f"  [harness] re-check: verdict for {len(_got)} of "
                                 f"{len(_asked)} criteria"
                                 + (f" ({', '.join(_got)})" if _got else ""))
                    vr = _ACG.scan_validation(self.repo_root, self.harness_dir,
                                              _cfgv.context_output_dir)
                    if _asked:
                        _ACG.restate_verdict(self.harness_dir, vr)
                    if _amode != "blocking":
                        self.log("  [harness] AC conformance gate is ADVISORY — "
                                 "unmet criteria will NOT halt this run")
                    self.log(f"  [harness] AC conformance: {vr.verdict} "
                             f"(met {len(vr.met)} · not met {len(vr.not_met)} · "
                             f"unverifiable {len(vr.unverifiable)})")
                    for ac in vr.not_met:
                        self.log(f"      ! {ac} NOT MET")
                    for ac in vr.unverifiable:
                        _rb = "test can settle it" if ac in vr.unverifiable_test else "needs a person"
                        self.log(f"      ? {ac} could not be verified ({_rb})")
                    for ac in vr.unvalidated:
                        self.log(f"      ? {ac} has no verdict — not validated")
                    if vr.code_read:
                        self.log(f"      (met on code reading, no test: {', '.join(vr.code_read)})")

                    # UNVERIFIABLE means "no evidence", not "wrong code" (backlog
                    # 27). Only the legacy 'loopback' handling sends it to coding;
                    # otherwise it goes to unit_testing to add a test, or to the PR
                    # as a reviewer checklist - never to a production-code rewrite.
                    _uh = getattr(_cfgv, "unverifiable_handling", "test_then_checklist")
                    _loop_unver = bool(vr.unverifiable) and _uh == "loopback"
                    # NO VERDICT means nobody checked the criterion. It says nothing
                    # about the code, so it never goes to coding, which cannot write
                    # a verdict (OP014-39827: two loops, 58% of the run's cost, the
                    # same five still missing). Validation alone runs once more, for
                    # the missing ones only, BEFORE any NOT_MET goes to coding, so
                    # coding gets one complete list.
                    if _amode == "blocking" and vr.nothing_checked:
                        _m = (f"validation gave no verdict on any of the {vr.declared} "
                              f"acceptance criteria")
                        self.log(f"  ! AC_NOT_CHECKED — {_m}. Validation itself did not "
                                 "work, so nothing is known about the code; it is not sent "
                                 "to coding. Check the validation phase's log above and "
                                 ".harness/validation.md, then re-run with resume=true.")
                        run.status = "needs_input"
                        run.halt_gate = HG.AC_CONFORMANCE
                        run.halt_detail = _m
                        run.save(self.harness_dir)
                        return run
                    if vr.unvalidated and _amode == "blocking":
                        if (int(getattr(run, "ac_recheck_attempts", 0) or 0) < 1
                                and _ACG.keep_first_pass(self.harness_dir)):
                            run.ac_recheck_attempts = 1
                            run.ac_recheck = list(vr.unvalidated)
                            self.log(f"  ! NO VERDICT on {', '.join(vr.unvalidated)} — running "
                                     "validation once more for these only; the code is not "
                                     "sent back")
                            run.iterations[phase.id] = 0
                            run.iterations[f"__uncounted__:{phase.id}"] = 1
                            run.current_phase = phase.id
                            run.status = "running"
                            run.save(self.harness_dir)
                            return run
                    if vr.unvalidated:
                        self.log(f"  [harness] {', '.join(vr.unvalidated)}: not checked by the "
                                 "harness — listed in the PR as unticked reviewer checks, "
                                 "never counted as met")
                    _blocking = bool(vr.not_met) or _loop_unver

                    if _blocking and _amode == "blocking":
                        run.ac_attempts = getattr(run, "ac_attempts", 0) + 1
                        _loop = _cfgv.ac_loopback_phase
                        if _loop and run.ac_attempts <= _cfgv.max_ac_retries:
                            self.log(f"  ! AC_NOT_MET — looping back to '{_loop}' "
                                     f"(attempt {run.ac_attempts}/{_cfgv.max_ac_retries})")
                            # A new round after the fix may re-check once again.
                            run.ac_recheck_attempts = 0

                            def _nm(a):
                                d = vr.details.get(a, {})
                                return (f"- {a}: acceptance criterion NOT MET"
                                        + (f"\n  Criterion: {d['criterion']}" if d.get("criterion") else "")
                                        + (f"\n  Gap: {d['gap']}" if d.get("gap") else "")
                                        + (f"\n  Where: {d['where']}" if d.get("where") else ""))
                            _detail = "\n".join(
                                [_nm(a) for a in vr.not_met] +
                                ([f"- {a}: could not be verified" for a in vr.unverifiable]
                                 if _loop_unver else []))
                            run.last_feedback = (
                                "AC CONFORMANCE FAILED. The code does not satisfy every "
                                "acceptance criterion in context.md. Fix the production "
                                "code so each criterion below holds as written — do NOT "
                                "reword or narrow a criterion to fit the code.\n"
                                + _detail + "\n\nFull detail: .harness/validation.md")
                            run.fix_loop = "ac"
                            run.iterations[_loop] = 0
                            run.approvals[_loop] = "rejected"
                            run.current_phase = _loop
                            run.status = "running"
                            run.save(self.harness_dir)
                            return run
                        self.log("    Retry budget exhausted. The delivered code does "
                                 "not meet the acceptance criteria — a human needs to "
                                 "decide whether the code or the criteria are wrong. "
                                 "See .harness/validation.md.")
                        run.status = "needs_input"
                        run.halt_gate = HG.AC_CONFORMANCE
                        run.halt_detail = (", ".join(vr.not_met + (vr.unverifiable if _loop_unver
                                                                   else []))
                                           + f" not met after {_cfgv.max_ac_retries} attempt(s) "
                                           "to fix the code")[:200]
                        run.save(self.harness_dir)
                        return run

                    if vr.unverifiable and _amode == "blocking" and not _loop_unver:
                        _ut = "unit_testing"
                        _ut_on = _ut not in (_cfgv.skip_phases or [])
                        _cap = int(getattr(_cfgv, "max_unverifiable_test_retries", 1) or 0)
                        _done = int(getattr(run, "ac_test_attempts", 0) or 0)
                        if (_uh == "test_then_checklist" and vr.unverifiable_test
                                and _ut_on and _done < _cap):
                            run.ac_test_attempts = _done + 1
                            run.ac_recheck_attempts = 0
                            self.log(f"  ! AC_UNVERIFIABLE — looping back to '{_ut}' to add "
                                     f"tests (attempt {run.ac_test_attempts}/{_cap}); "
                                     "production code is not sent back")
                            _lines = []
                            for a in vr.unverifiable_test:
                                d = vr.details.get(a, {})
                                _lines.append(f"- {a}: {d.get('criterion', '')}".rstrip()
                                              + (f"\n  What would settle it: {d['would_resolve']}"
                                                 if d.get("would_resolve") else ""))
                            run.last_feedback = (
                                "AC EVIDENCE MISSING. The acceptance check could not decide "
                                "the criteria below because no test exercises them. Add "
                                "tests that do — assert exactly what each criterion "
                                "requires. Do NOT change production code; it is not known "
                                "to be wrong. If a test shows the code does not meet a "
                                "criterion, keep the test as written (failing) rather "
                                "than weakening it.\n" + "\n".join(_lines)
                                + "\n\nFull detail: .harness/validation.md")
                            run.fix_loop = "ac_test"
                            run.iterations[_ut] = 0
                            run.approvals[_ut] = "rejected"
                            run.current_phase = _ut
                            run.status = "running"
                            run.save(self.harness_dir)
                            return run
                        _why = ""
                        if _uh == "test_then_checklist" and vr.unverifiable_test:
                            _why = ("unit_testing is skipped for this repo" if not _ut_on
                                    else "test attempts used")
                        self.log(f"  [harness] {len(vr.unverifiable)} criterion(s) could not be "
                                 "verified by the harness — listed in the PR as a reviewer "
                                 "checklist; the run continues"
                                 + (f" ({_why})" if _why else ""))

            # ---- CODE REVIEW GATE ----
            # After code_review, parse the independent reviewer's structured verdict.
            # CHANGES_REQUESTED => loop back to coding with the issues as feedback,
            # bounded by max_review_retries; on exhaustion halt + flag for a human.
            if getattr(phase, "review_gate", False):
                from review import parse_review
                from config import HarnessConfig as _HC
                from unit_test_mode import apply_overrides as _UTr
                cfg = _UTr(_HC.load(self.harness_dir), run)
                rv = parse_review(self.repo_root / ".harness" / "review.md",
                                  written_after=_phase_started)

                # STALE VERDICT => the reviewer produced NOTHING this attempt and
                # the file on disk is a leftover. Looping back would re-feed an
                # already-fixed issue and burn the retry cap for nothing (exactly
                # what happened in run 29181773991). This is a harness/permission
                # fault, so halt at once and name it — do NOT spend a retry.
                if rv.stale:
                    self.log("  ! CODE REVIEW GATE: STALE VERDICT — review.md was not "
                             "written during this attempt.")
                    halt_msg = (
                        "\n  ============ CODE REVIEW GATE: HALTED (STALE VERDICT) ============\n"
                        "  The reviewer did NOT write a verdict on this attempt; the\n"
                        "  review.md on disk is left over from an earlier attempt.\n"
                        "  This is a HARNESS/PERMISSION failure, not a code defect —\n"
                        "  the stale verdict was NOT used, and no retry was consumed.\n"
                        f"  Reviewer file      : {rv.scanned_file}\n"
                        "  Likely cause       : the reviewer could not write its output\n"
                        "                       file (e.g. read permission on its own\n"
                        "                       artifact was denied — create/edit must\n"
                        "                       read the target before writing it), so it\n"
                        "                       emitted the verdict to chat instead.\n"
                        "  Recommendation     : inspect the phase's permission decisions in\n"
                        "                       the log above ('read denied' lines), then\n"
                        "                       re-run. The change has NOT advanced.\n"
                        "  ==================================================================\n"
                    )
                    self.log(halt_msg)
                    run.last_feedback = halt_msg
                    run.status = "halted"
                    run.halt_gate = HG.CODE_REVIEW
                    run.save(self.harness_dir)
                    return run

                if rv.passed:
                    if getattr(rv, "downgraded", False):
                        # Never silent: the reviewer's verdict and the gate's
                        # decision differ, and the log must show both.
                        self.log("  ! code review: the reviewer wrote CHANGES_REQUESTED "
                                 "but labelled every finding as non-blocking "
                                 "([NOTE] or a style class) — gate: PASS. Findings "
                                 "kept for the human reviewer:")
                        for a in rv.advisory:
                            self.log("      • " + a)
                    self.log("  [harness] code review gate: PASS")
                else:
                    run.review_attempts += 1
                    loop = cfg.review_loopback_phase
                    reason = ("no parseable VERDICT in review.md"
                              if not rv.parse_ok else "reviewer requested changes")
                    if getattr(rv, "unclassified", None):
                        self.log(f"  [harness] code review: {len(rv.unclassified)} finding(s) "
                                 "carry no recognised class — treated as blocking, not "
                                 "as notes")
                    import unit_test_mode as _UTm
                    if loop and run.review_attempts <= cfg.max_review_retries:
                        self.log(f"  ! CODE_REVIEW_CHANGES_REQUESTED ({reason}) — looping "
                                 f"back to '{loop}' "
                                 f"(attempt {run.review_attempts}/{cfg.max_review_retries})")
                        for it in rv.issues:
                            self.log("      • " + it)
                        issues_block = "\n".join(f"- {i}" for i in rv.issues) or "- (see review.md)"
                        run.halt_detail = "code_review: changes requested"
                        # A reviewer-ordered fix is not a build-fix loop: the
                        # file limit of fix_scope.py does not apply to it.
                        run.fix_loop = "review"
                        run.last_feedback = (
                            "An INDEPENDENT code reviewer requested changes. Fix the "
                            "production code to address every issue below. Do not edit "
                            "tests. Do not argue with the review — implement the fixes.\n"
                            f"Reviewer issues:\n{issues_block}"
                        )
                        if _UTm.is_unit_test(run):
                            # Unit-test mode: the reviewer judged the TESTS and the
                            # loop goes to unit_testing; production stays frozen.
                            run.fix_loop = ""
                            run.last_feedback = _UTm.review_feedback(issues_block)
                        run.iterations[loop] = 0
                        run.approvals[loop] = "rejected"
                        run.current_phase = loop
                        run.status = "running"
                        run.save(self.harness_dir)
                        return run

                    # review retries exhausted -> HALT and flag for human
                    self.log(f"  ! CODE_REVIEW_CHANGES_REQUESTED — retries exhausted "
                             f"({run.review_attempts - 1}/{cfg.max_review_retries}); halting")
                    issues_block = "\n".join(f"    - {i}" for i in rv.issues) or "    - (see review.md)"
                    halt_msg = (
                        "\n  ================ CODE REVIEW GATE: HALTED ================\n"
                        f"  What was attempted : the harness looped back to "
                        f"'{cfg.review_loopback_phase}' {run.review_attempts - 1} time(s) "
                        f"to address independent-reviewer findings.\n"
                        f"  Current status     : reviewer still reports "
                        f"{'an unparseable verdict' if not rv.parse_ok else 'unresolved issues'} "
                        f"after {cfg.max_review_retries} retries (NOT passed).\n"
                        f"  Outstanding issues :\n{issues_block}\n"
                        f"  Reviewer file      : {rv.scanned_file}\n"
                        "  Recommendation     : a human should review the change and the "
                        "reviewer notes together — either the code needs a fix the coding "
                        "model can't converge on, or the review is over-strict and a person "
                        "should adjudicate. The change has NOT advanced to testing.\n"
                        "  =========================================================\n"
                    )
                    self.log(halt_msg)
                    run.last_feedback = halt_msg
                    run.status = "halted"
                    run.halt_gate = HG.CODE_REVIEW
                    run.save(self.harness_dir)
                    return run

            # ---- UNIT TEST REVIEW GATE (build mode, unit_test_review.py) ----
            # The independent reviewer judged the TESTS this run wrote. Findings
            # go back to unit_testing (then the build gate, then this review
            # again), never to coding, within their own retry budget.
            if getattr(phase, "test_review_gate", False):
                from review import parse_review as _parse_utr
                from config import HarnessConfig as _HCutg
                import unit_test_review as _UTRg
                _cfgu = _HCutg.load(self.harness_dir)
                _vf = self.repo_root / _UTRg.VERDICT_FILE
                rv = _parse_utr(_vf, written_after=_phase_started)
                if rv.stale:
                    self.log("  ! UNIT TEST REVIEW GATE: STALE VERDICT — "
                             f"{_UTRg.VERDICT_FILE} was not written during this attempt.")
                    halt_msg = (
                        "\n  ========= UNIT TEST REVIEW GATE: HALTED (STALE VERDICT) =========\n"
                        "  The reviewer did NOT write a verdict on this attempt; the file\n"
                        "  on disk is left over from an earlier attempt. This is a\n"
                        "  HARNESS/PERMISSION failure, not a test defect — no retry was used.\n"
                        f"  Reviewer file      : {rv.scanned_file}\n"
                        "  Recommendation     : check the phase's permission lines ('read\n"
                        "                       denied') in the log above, then resume.\n"
                        "  ===================================================================\n"
                    )
                    self.log(halt_msg)
                    run.last_feedback = halt_msg
                    run.status = "halted"
                    run.halt_gate = HG.UNIT_TEST_REVIEW
                    run.save(self.harness_dir)
                    return run
                if rv.passed:
                    if getattr(rv, "downgraded", False):
                        self.log("  ! unit test review: the reviewer wrote CHANGES_REQUESTED "
                                 "but labelled every finding as non-blocking — gate: PASS. "
                                 "Findings kept for the human reviewer:")
                        for a in rv.advisory:
                            self.log("      • " + a)
                    self.log("  [harness] unit test review gate: PASS")
                else:
                    run.unit_test_review_attempts = int(
                        getattr(run, "unit_test_review_attempts", 0) or 0) + 1
                    _cap = int(getattr(_cfgu, "max_unit_test_review_retries", 2) or 0)
                    _reason = ("no parseable VERDICT in the verdict file"
                               if not rv.parse_ok else "reviewer requested changes")
                    if getattr(rv, "unclassified", None):
                        self.log(f"  [harness] unit test review: {len(rv.unclassified)} "
                                 "finding(s) carry no recognised class — treated as "
                                 "blocking, not as notes")
                    _loop = "unit_testing"
                    if run.unit_test_review_attempts <= _cap:
                        self.log(f"  ! UNIT_TEST_REVIEW_CHANGES_REQUESTED ({_reason}) — "
                                 f"looping back to '{_loop}' "
                                 f"(attempt {run.unit_test_review_attempts}/{_cap})")
                        for it in rv.issues:
                            self.log("      • " + it)
                        _ib = ("\n".join(f"- {i}" for i in rv.issues)
                               or f"- (see {_UTRg.VERDICT_FILE})")
                        run.halt_detail = "unit_test_review: changes requested"
                        run.fix_loop = ""
                        run.last_feedback = _UTRg.feedback(_ib, run)
                        run.iterations[_loop] = 0
                        run.approvals[_loop] = "rejected"
                        run.current_phase = _loop
                        run.status = "running"
                        run.save(self.harness_dir)
                        return run
                    self.log(f"  ! UNIT_TEST_REVIEW_CHANGES_REQUESTED — retries exhausted "
                             f"({run.unit_test_review_attempts - 1}/{_cap}); halting")
                    _ib = ("\n".join(f"    - {i}" for i in rv.issues)
                           or f"    - (see {_UTRg.VERDICT_FILE})")
                    halt_msg = (
                        "\n  ============= UNIT TEST REVIEW GATE: HALTED =============\n"
                        f"  What was attempted : the harness looped back to 'unit_testing' "
                        f"{run.unit_test_review_attempts - 1} time(s) to address the "
                        f"test reviewer's findings.\n"
                        f"  Current status     : reviewer still reports "
                        f"{'an unparseable verdict' if not rv.parse_ok else 'unresolved issues'} "
                        f"after {_cap} retries (NOT passed).\n"
                        f"  Outstanding issues :\n{_ib}\n"
                        f"  Reviewer file      : {rv.scanned_file}\n"
                        "  Recommendation     : a person should look at the tests and the "
                        "findings together — fix the tests by hand, or judge the review "
                        f"over-strict. The run has NOT advanced to "
                        f"{getattr(next_phase(phase.id, getattr(run, 'mode', None)), 'id', 'the next phase')}.\n"
                        "  ==========================================================\n"
                    )
                    self.log(halt_msg)
                    run.last_feedback = halt_msg
                    run.status = "halted"
                    run.halt_gate = HG.UNIT_TEST_REVIEW
                    run.save(self.harness_dir)
                    return run

            # ---- DETERMINISTIC VALIDATION GATE ----
            # The harness (not the agent) runs the tests. Red => halt before advancing.
            # Switchable — see harness_runs_build() at the top of this file.
            _runs_build = harness_runs_build(self.harness_dir)
            if phase.validate_after and not _runs_build:
                from config import runs_build_source as _rbs
                self.log("  [harness] build/test gate: OFF — the harness does not "
                         "compile or run tests; the developer builds and runs them "
                         f"locally before approving the PR. (runs_build from: "
                         f"{_rbs(self.harness_dir)})")
            if phase.validate_after and _runs_build:
                if self._validator is not None:
                    vr = self._validator(self.repo_root, self.harness_dir, self.log)
                else:
                    from validation import run_validation
                    import baseline as _BL
                    # Tests that already failed on the base branch before this
                    # run changed anything (baseline.py) do not fail the gate.
                    import unit_test_mode as _UTv
                    # Unit-test mode measures this run's batch against the
                    # unit_test coverage target; build mode the changed classes.
                    _ovr = None
                    if _UTv.is_unit_test(run):
                        from config import HarnessConfig as _HCv
                        _ovr = _UTv.apply_overrides(_HCv.load(self.harness_dir), run)
                    vr = run_validation(self.repo_root, self.harness_dir, log=self.log,
                                        changed_files=_UTv.coverage_targets(run),
                                        known_failing=_BL.gate_known_failing(run) or None,
                                        config_override=_ovr)
                # A build may change files no phase may write (npm ci empties a
                # committed node_modules/; npm install rewrites package-lock.json).
                # Put them back so later phases and the commits never carry them
                # (OP018-6418 Story 2, 2026-11-11).
                try:
                    from protected_paths import restore_worktree
                    _restored = restore_worktree(self.repo_root, self.harness_dir)
                    if _restored:
                        self.log(f"  [protected] restored {len(_restored)} file(s) the build "
                                 f"changed outside the allowed paths, e.g. {_restored[0]}")
                except Exception as _e:
                    self.log(f"  [protected] restore skipped ({type(_e).__name__})")
                self.log(f"  [harness] validation: {vr.summary} (exit {vr.exit_code})")
                if vr.passed:
                    # The fix loop is over: lift the contract freeze.
                    run.contract_snapshot = {}
                    run.fix_loop = ""
                    try:
                        import unit_test_mode as _UTa
                        if _UTa.is_unit_test(run):
                            _UTa.record_after(run, self.repo_root, self.harness_dir, self.log)
                    except Exception as _e:
                        self.log(f"  [unit-test] coverage-after skipped ({type(_e).__name__})")
                    # Which already-failing tests still fail on the final code
                    # (the PR body marks the ones this change happened to fix).
                    if (getattr(run, "baseline", None) or {}).get("status") == "tolerated":
                        run.baseline["still_failing"] = list(
                            getattr(vr, "tolerated_tests", None) or [])
                if not vr.passed:
                    from config import HarnessConfig
                    import unit_test_mode as _UTf
                    cfg = _UTf.apply_overrides(HarnessConfig.load(self.harness_dir), run)
                    _ut_mode = _UTf.is_unit_test(run)

                    kind = getattr(vr, "failure_kind", None) or "test"

                    # ============================================================
                    # ENVIRONMENT FAILURE: the build could not run at all (e.g.
                    # ./mvnw not executable, not found, JVM launch failed). This is
                    # OUR PLUMBING, not the work — no coding or unit_testing phase
                    # can fix it, so halt immediately with CONFIG_ERROR instead of
                    # looping model phases against an unfixable error (which would
                    # burn the retry budget and real credits for nothing).
                    # ============================================================
                    if kind == "environment":
                        self._halt_environment(run, phase, vr,
                                               getattr(vr, "env_reason", None),
                                               getattr(vr, "env_hint", ""))
                        # MUST return the run. This branch used to end in a bare
                        # `return`, handing None back to run_until_pause, which
                        # then crashed on `None.status` (AttributeError at the
                        # `while run.status == "running"` line) after the halt.
                        return run

                    # ============================================================
                    # UNATTRIBUTABLE REPEAT: the build failed, a phase changed the
                    # code, and it failed again with the SAME error — and that
                    # error names no source file, no test and no compile error.
                    # Nothing the code phases own can be the cause, so another
                    # loopback only burns credits. This catches environment faults
                    # the signature list in validation.py does not know yet.
                    # One loopback is still allowed first: a single failure with
                    # no source reference is not proof on its own.
                    # ============================================================
                    try:
                        import zlib
                        from validation import is_code_attributable
                        _err = "\n".join(ln.strip() for ln in (vr.output_tail or "").splitlines()
                                         if "[ERROR]" in ln or "[FATAL]" in ln)
                        _fp = zlib.crc32((_err or vr.output_tail or "").encode("utf-8", "replace"))
                        _prev_fp = run.iterations.get("__validation_fp__")
                        run.iterations["__validation_fp__"] = int(_fp)
                        # A coverage miss is never an environment fault: the
                        # build ran and the tests passed. An unchanged figure
                        # after a retry is the coverage gate's to judge (its own
                        # retry budget), not a reason to call the setup broken.
                        if (kind != "coverage" and _prev_fp is not None
                                and int(_prev_fp) == int(_fp)
                                and not is_code_attributable(vr.output_tail)):
                            from validation import environment_hint as _ehint
                            self._halt_environment(run, phase, vr, "unattributable",
                                                   _ehint("unattributable"))
                            return run
                    except Exception as _e:
                        self.log(f"  [harness] repeat-failure check skipped ({type(_e).__name__})")

                    # ============================================================
                    # COVERAGE MISS: tests pass but per-change coverage < target.
                    # Loop back to unit_testing to ADD TESTS (never touch source),
                    # on a SEPARATE retry budget. On exhaustion, halt with a
                    # detailed, human-actionable message.
                    # ============================================================
                    if kind == "coverage":
                        # ---- NOTHING CHANGED: not a coverage problem at all ----
                        # If the coding phase produced no production changes there is
                        # nothing for the coverage gate to measure, and looping back
                        # to unit_testing "to add tests" cannot possibly succeed —
                        # there is no changed class to cover. Observed in run
                        # 33164146030: the story was already implemented in the repo,
                        # the coding agent made zero write requests, and the harness
                        # still looped twice and burned ~15 credits before halting
                        # with a message about coverage thresholds that sent the
                        # operator looking at JaCoCo rather than at the story.
                        #
                        # Halt immediately with the actual cause.
                        _changed = _UTf.coverage_targets(run)
                        if not _changed and not _ut_mode:
                            self.log("\n  ============ NO PRODUCTION CHANGES ============\n")
                            self.log("  The coding phase produced no changes under the "
                                     "application module's main source.")
                            self.log("  Coverage cannot be measured because there is no "
                                     "changed class to measure — this is NOT a coverage "
                                     "shortfall, and adding tests cannot resolve it.")
                            self.log("")
                            self.log("  Most likely: this story is ALREADY IMPLEMENTED in "
                                     "the repository, so the coding phase found the work "
                                     "done and wrote nothing.")
                            self.log("  Check the log for the coding phase — if it made no "
                                     "write requests, that is what happened.")
                            self.log("")
                            self.log("  Other possibilities: the plan scoped the change "
                                     "outside src/main, or the story asks for something "
                                     "the codebase already does.")
                            self.log("  ==============================================\n")
                            run.status = "halted"
                            run.halt_gate = HG.OTHER
                            run.halt_detail = ("no production changes were made — story may "
                                               "already be implemented")
                            run.last_feedback = (
                                "The coding phase made no changes to production source. "
                                "Coverage cannot be measured. Verify whether this story is "
                                "already implemented in the repository."
                            )
                            run.save(self.harness_dir)
                            return run

                        run.coverage_attempts += 1
                        cov_loop = cfg.coverage_loopback_phase
                        if cov_loop in (cfg.skip_phases or []):
                            # Nothing can add tests: the loopback phase is skipped.
                            self.log(f"  ! coverage below target, and '{cov_loop}' is "
                                     f"skipped by config — no phase can add tests; halting.")
                            cov_loop = None
                            run.coverage_attempts = cfg.max_coverage_retries + 1
                        pct = getattr(vr, "coverage_pct", None)
                        target = getattr(vr, "coverage_target", None) or cfg.min_coverage
                        measured = getattr(vr, "coverage_classes", []) or []
                        pct_str = f"{pct:.1f}%" if isinstance(pct, (int, float)) else "unmeasurable"

                        if cov_loop and run.coverage_attempts <= cfg.max_coverage_retries:
                            self.log(
                                f"  ! COVERAGE_BELOW_THRESHOLD — looping back to "
                                f"'{cov_loop}' to add tests "
                                f"(attempt {run.coverage_attempts}/{cfg.max_coverage_retries}); "
                                f"changed-class coverage {pct_str} < {target:.1f}%")
                            run.last_feedback = (
                                "The tests PASS, but per-change code coverage is below the "
                                f"required {target:.1f}% for the changed class(es). "
                                f"Current changed-class coverage: {pct_str}. "
                                "ADD or STRENGTHEN unit tests to cover the untested branches "
                                "and lines of the changed production code. "
                                "You MUST NOT modify any production/source code — only add "
                                "tests under src/test. "
                                + (f"Classes measured: {', '.join(measured)}. " if measured else "")
                                + "Coverage detail:\n" + vr.output_tail
                            )
                            if _ut_mode:
                                # Per-class figures, so the next attempt knows where
                                # the missing lines are, not just the batch total.
                                try:
                                    _s = _UTf.settings(cfg)
                                    _ok, _pf = _UTf.measure(self.repo_root, cfg, _changed, _s)
                                    if _ok:
                                        run.last_feedback += (
                                            "\nCoverage per class now (lowest first — add "
                                            "tests where it is lowest):\n" + "\n".join(
                                                f"  - {f}: {(_pf[f]['pct'] if _pf[f]['pct'] is not None else 0):.1f}% "
                                                f"({_pf[f]['covered']}/{_pf[f]['total']})"
                                                for f in sorted(_changed, key=lambda x: (_pf[x]['pct'] or 0))))
                                except Exception:
                                    pass
                            # reset ONLY the unit_testing iteration budget so it can act
                            # Recorded so a later PHASE_RUN_CAP halt can name the gate
                            # that kept sending work back, instead of a generic message.
                            run.halt_detail = "coverage: below threshold"
                            run.iterations[cov_loop] = 0
                            run.approvals[cov_loop] = "rejected"
                            run.current_phase = cov_loop
                            run.status = "running"
                            run.save(self.harness_dir)
                            return run

                        # coverage retries exhausted -> HALT with recommendation
                        self.log(
                            f"  ! COVERAGE_BELOW_THRESHOLD — retries exhausted "
                            f"({run.coverage_attempts - 1}/{cfg.max_coverage_retries}); halting")
                        halt_msg = (
                            "\n  ================ COVERAGE GATE: HALTED ================\n"
                            f"  What was attempted : the harness looped back to "
                            f"'{cfg.coverage_loopback_phase}' {run.coverage_attempts - 1} "
                            f"time(s) to add unit tests, without modifying production code.\n"
                            f"  Current status     : changed-class {cfg.coverage_metric} "
                            f"coverage = {pct_str}, required = {target:.1f}% "
                            f"(NOT met).\n"
                            f"  Changed class(es)  : "
                            f"{', '.join(_changed) if _changed else '(none recorded)'}\n"
                            f"  Measured in report : "
                            f"{', '.join(measured) if measured else '(none matched JaCoCo rows)'}\n"
                            "  The tests that DO exist are green; only the coverage "
                            "threshold blocks the PR.\n"
                            "  Ways forward:\n"
                            "    1. Keep the code and retry the tests: set\n"
                            "       discard_code_on_resume: false on the story branch and\n"
                            "       resume with start_phase 'unit_testing'.\n"
                            "    2. If the uncovered lines are not meaningfully testable "
                            "(Spring @Configuration classes, data holders, defensive "
                            "branches), lower min_coverage in the SERVICE repo's "
                            ".harness/config.yaml — and record why. Do this because the "
                            "bar is wrong, not because this run failed.\n"
                            "    3. Resume from "
                            f"'{cfg.coverage_loopback_phase}' for a fresh set of attempts. "
                            "Weakest option: same inputs, different sample.\n"
                            "  ======================================================\n"
                        )
                        self.log(halt_msg)
                        self.log("  --- coverage/report tail ---\n" + vr.output_tail)
                        run.last_feedback = halt_msg
                        run.status = "halted"
                        run.halt_gate = HG.COVERAGE
                        run.save(self.harness_dir)
                        return run

                    # ============================================================
                    # BUILD/TEST FAILURE (red): loop back to whichever phase OWNS
                    # the broken file.
                    #
                    # Historically this always went to 'coding' with feedback that
                    # said "Do not edit tests". That is correct when production code
                    # is at fault, and actively harmful when the TEST is the thing
                    # that will not compile: 'coding' may only write src/main, so it
                    # structurally CANNOT fix a broken test. Observed in run
                    # 31253969777 — a reactive WebClient mock in
                    # CatalogClientImplUnitTest failed to compile on Mockito generic
                    # wildcards; the harness sent it to 'coding' three times, which
                    # flailed at production code and even invented a duplicate
                    # BookController in the wrong package, then halted with the
                    # retry budget spent and the actual defect untouched.
                    # ============================================================
                    run.validation_attempts += 1
                    test_side = _failure_is_in_tests(vr.output_tail, self.repo_root)
                    _failing = _failing_test_classes(vr.output_tail)
                    _written = _tests_written_this_run(self.repo_root)
                    # Every failing test is one THIS run wrote: no existing test
                    # broke. Used below to stop production code being bent to fit
                    # tests the harness itself may have got wrong.
                    _only_new_tests = bool(_failing) and bool(_written) and \
                        set(_failing) <= _written
                    # Stricter: every failing test METHOD is new in this run. Then
                    # the red build is the new tests' problem until a person says
                    # otherwise - they were written by a phase that cannot run
                    # them, and often cannot see all of the code (OP014-41576:
                    # 13 new tests failed on Mockito stubbing; the failure was
                    # sent to coding, which removed a production null-check to
                    # make them pass). Production code is never changed to fit
                    # tests this run invented; a pre-existing test going red
                    # still follows the normal routing.
                    _new_methods_only = (not _ut_mode) and _failing_tests_all_new(
                        self.repo_root, _failing_test_methods(vr.output_tail))
                    if _new_methods_only:
                        test_side = True

                    # ALTERNATE ON REPEAT. A failing test can be the fault of
                    # either side, and no heuristic reads a stack trace reliably
                    # enough to be right twice. If the previous attempt sent this
                    # to one phase and the build is still red, that phase either
                    # could not fix it or fixed the wrong thing — so try the other
                    # one rather than spending the whole retry budget on a
                    # classification that has already been shown not to work.
                    _prev = getattr(run, "last_validation_loopback", "") or ""
                    _would_be = (cfg.test_failure_loopback_phase if test_side
                                 else cfg.validation_loopback_phase)
                    if _ut_mode:
                        # Production code is frozen: every red build is the
                        # tests' to fix, and there is no other side to try.
                        test_side = True
                    elif _new_methods_only:
                        # Stay on the test side for every retry; never alternate
                        # to coding. When the budget runs out, a person decides.
                        self.log("  [harness] every failing test was written by this run — "
                                 "routing to the test side; production code is not "
                                 "changed to fit new tests")
                        if run.validation_attempts > cfg.max_build_test_fix_retries:
                            self._halt_new_tests_red(run, cfg, vr, _failing)
                            return run
                    elif _prev and _prev == _would_be and run.validation_attempts > 1:
                        # NEVER flip from the test side to production when every
                        # failing test is one this run wrote. The test author has
                        # already had a go; sending the failure to 'coding' tells
                        # it to "fix the production code so tests pass", and it
                        # will bend the code — and the API contract — to fit tests
                        # that may simply be wrong. Observed on petclinic-rest-api
                        # PC-101 (2026-11-01): tests forced an impossible enum value
                        # into a typed DTO; 'coding' then loosened openapi.yml to
                        # `type: object` and mapped every IllegalArgumentException
                        # to 400 API-wide. A human must decide which side is wrong.
                        if test_side and _only_new_tests:
                            self._halt_new_tests_red(run, cfg, vr, _failing)
                            return run
                        test_side = not test_side
                        self.log(f"  [harness] '{_prev}' already had this failure and the "
                                 f"build is still red — routing to the other side instead")
                    _methods = _failing_test_methods(vr.output_tail)
                    _names = ", ".join(_methods or _failing) or "(see output below)"
                    if _ut_mode:
                        loopback = cfg.test_failure_loopback_phase
                        fix_instruction = _UTf.RED_BUILD_INSTRUCTION.format(names=_names)
                    elif test_side:
                        loopback = cfg.test_failure_loopback_phase
                        fix_instruction = (
                            "The build FAILED while compiling or running the TESTS. "
                            "The defect is in the TEST code, not the production code.\n"
                            f"Failing tests: {_names}\n"
                            "Fix THESE tests (edit them in place), or delete a test that "
                            "checks something the production code cannot do. Do NOT add "
                            "new test files or new test classes to work around them, and "
                            "do NOT ask for production code changes.\n"
                            "A test must reach the code the way real callers do: for a "
                            "request-validation rule (an invalid enum value, a malformed "
                            "body) send the raw request through the HTTP layer (e.g. "
                            "MockMvc) and assert the status — never force an impossible "
                            "value into a typed DTO with reflection, mocks or "
                            "Enum.valueOf. Check a YAML/JSON file by parsing it, not with "
                            "a layout-dependent regex. Failure output:\n"
                        )
                    else:
                        loopback = cfg.validation_loopback_phase
                        fix_instruction = (
                            "The test build FAILED. Fix the production code so tests pass. "
                            "Do not edit tests.\n"
                            f"Failing tests: {_names}\n"
                            "Make the smallest production change that satisfies the story. "
                            "Do NOT change the API contract file (OpenAPI) or widen types "
                            "(Object, a raw type, `type: object`) to make a test compile or "
                            "pass, and do NOT add API-wide exception mappings for a case "
                            "the story limits to one field. If a failing test asks for "
                            "behaviour the story does not require, say so in one line "
                            "starting 'TEST DEFECT:' and leave the production code as it "
                            "is. Failure output:\n"
                        )
                        # Contract freeze for this fix loop: snapshot the API spec
                        # files now; the post-coding check halts if they change.
                        run.contract_snapshot = self._contract_hashes(cfg)
                        # ... and limit which files the fix may edit (fix_scope.py).
                        run.fix_loop = "build"
                    if loopback in (cfg.skip_phases or []):
                        # e.g. existing specs are broken and unit_testing is skipped:
                        # sending work to a skipped phase would only repeat the gate.
                        self.log(f"  ! build failure routed to '{loopback}', which is "
                                 f"skipped by config — halting for a human.")
                        loopback = None
                    if loopback and run.validation_attempts <= cfg.max_build_test_fix_retries:
                        # CONDITIONAL TRANSITION (known edge, not dynamic):
                        # red build -> back to the phase that owns the broken file,
                        # carrying the failure as feedback, and let it fix + re-validate.
                        # Log the failure detail on EVERY loopback, not only on the
                        # final one. Previously the tail went into last_feedback for
                        # the agent but never to the operator, so a run that looped
                        # three times showed three identical "BUILD FAILURE (exit 1)"
                        # lines and nothing about WHY — the actual compile error was
                        # invisible in the log that a human reads.
                        self.log("  --- build/test failure tail ---\n" + vr.output_tail)
                        self.log(f"  ! VALIDATION_FAILED ({'test-side' if test_side else 'main-side'}) "
                                 f"— looping back to '{loopback}' "
                                 f"(attempt {run.validation_attempts}/{cfg.max_build_test_fix_retries})")
                        run.halt_detail = "test_build: build or tests failing"
                        run.last_feedback = fix_instruction + vr.output_tail
                        # reset iteration budget for the loopback phase so it can act
                        run.last_validation_loopback = loopback
                        run.iterations[loopback] = 0
                        run.approvals[loopback] = "rejected"  # forces re-run semantics
                        run.current_phase = loopback
                        run.status = "running"
                        run.save(self.harness_dir)
                        return run

                    # retries exhausted (or loopback disabled) -> halt for a human
                    self.log(f"  ! VALIDATION_FAILED — retries exhausted "
                             f"({run.validation_attempts-1}/{cfg.max_build_test_fix_retries}); halting")
                    self.log("  --- test output tail ---\n" + vr.output_tail)
                    run.status = "halted"
                    run.halt_gate = HG.TEST_BUILD
                    run.save(self.harness_dir)
                    return run

            if phase.human_gate and run.approvals.get(phase.id) != "approved":
                # pause for the human; resolve_gate() resumes us
                run.status = "awaiting_approval"
                run.save(self.harness_dir)
                return run

            # advance
            nxt = next_phase(phase.id, getattr(run, "mode", None))
            if nxt is None:
                run.status = "done"
            else:
                run.current_phase = nxt.id
                run.status = "running"
            run.save(self.harness_dir)
            return run

        # unknown code — fail safe by halting
        run.status = "halted"
        run.halt_gate = HG.OTHER
        run.halt_detail = f"unmapped exit code {int(code)}"
        run.save(self.harness_dir)
        return run

    def _contract_hashes(self, cfg) -> dict:
        """sha256 of each API spec file (repo-relative path -> hex, '' if absent)."""
        import hashlib
        out = {}
        try:
            if getattr(cfg, "api_spec_files", None) is None and \
                    not getattr(cfg, "_repo_root", None):
                # Auto-detection needs the repo root; reload with it.
                from config import HarnessConfig as _HCh
                cfg = _HCh.load(self.harness_dir, repo_root=self.repo_root)
            specs = list(cfg._api_specs())
        except Exception:
            specs = []
        for rel in specs:
            p = Path(self.repo_root) / rel
            try:
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
            except Exception:
                out[rel] = ""
        return out

    def _halt_new_tests_red(self, run: RunState, cfg, vr, failing: list) -> None:
        """Halt when tests written by this run are still red after the test side
        had its attempt: never bend production code to fit them."""
        names = ", ".join(_failing_test_methods(vr.output_tail) or failing)
        msg = (
            "\n  ============ NEW TESTS STILL FAILING: HALTED ============\n"
            "  Every failing test was written by this run, and they are still red\n"
            f"  after '{cfg.test_failure_loopback_phase}' tried to fix them:\n"
            f"    {names}\n"
            "  No existing test is failing. The harness does NOT send this to\n"
            f"  '{cfg.validation_loopback_phase}': changing production code to fit tests\n"
            "  that may be wrong is how a contract gets bent.\n"
            "  Ways forward:\n"
            "    1. Read the failing tests against the story. If the story is\n"
            "       unclear about the behaviour they test, clarify it on its branch\n"
            "       and resume from 'context'.\n"
            "    2. Resume as is for one more automatic attempt — weakest option.\n"
            "  ========================================================\n"
        )
        self.log("  --- build/test failure tail ---\n" + vr.output_tail)
        self.log(msg)
        run.last_feedback = msg
        run.status = "halted"
        run.halt_gate = HG.TEST_BUILD
        run.halt_detail = "test_build: tests written by this run still failing"
        run.save(self.harness_dir)

    def _analysis_gate(self, run: RunState, phase: Phase) -> bool:
        """Analysis mode: halt on open questions, else publish the document.
        Returns True when it HALTED the run."""
        import analysis as AN
        from config import HarnessConfig as _HCan
        doc = AN.workspace_doc(self.repo_root)
        questions = AN.scan(doc)
        _kind = AN.run_kind(run)
        # ---- VERDICT (bug analysis) ----
        # Defect / Not a defect / Not established. The final form of
        # 'Not established' is published instead of halting again: the bug
        # report declares the evidence unavailable, or the clarification-round
        # limit is reached (analysis.final_form).
        try:
            _cfgv = _HCan.load(self.harness_dir)
            _max_rounds = int(getattr(_cfgv, "analysis_max_clarification_rounds", 2) or 0)
        except Exception:
            _max_rounds = 2
        _final, _final_why = AN.final_form(run, _max_rounds)
        try:
            _vtext = doc.read_text(encoding="utf-8", errors="replace")
        except OSError:
            _vtext = ""
        _verdict = AN.verdict(_vtext) if _kind == AN.KIND_BUG else None
        if questions and _final and _verdict == AN.VERDICT_NOT_ESTABLISHED:
            self.log(f"  [verdict] Not established (final form: {_final_why}) — "
                     f"published with {len(questions)} open evidence item(s) instead "
                     f"of halting again")
            questions = []
        elif questions and _final:
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            self.log(f"  ! ANALYSIS INCOMPLETE — {_final_why}, so the analysis must be "
                     f"published in its final form (verdict 'Not established', no open "
                     f"questions), but it still has {len(questions)} open question(s) "
                     f"and verdict '{_verdict or 'none'}'. It was NOT published. "
                     f"Re-run with resume=true; the analysis phase runs again.")
            run.status = "halted"
            run.halt_gate = HG.ARTIFACT_MISSING
            run.halt_detail = "analysis: final form expected (verdict Not established)"
            run.save(self.harness_dir)
            return True
        if questions:
            # The phase did not complete: its document is not reviewable yet.
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            self.log(f"  ! NEEDS_CLARIFICATION — the analysis has {len(questions)} "
                     f"open question(s); it was NOT published for review:")
            for q in questions:
                self.log("      • " + q)
            _sp = getattr(run, "story_path", None) or f"the {AN.input_name(_kind)}"
            import os as _os
            _bb = (_os.environ.get("HARNESS_BASE_BRANCH") or "").strip()
            _where = f"on branch '{_bb}'" if _bb else "on the run's base branch"
            if _kind == AN.KIND_STORY:
                self.log(
                    f"    The story leaves these questions open. Answer them in {_sp} "
                    f"{_where} (the answer itself, or a design or contract file in "
                    f"the story's folder), then re-run with resume=true and the SAME "
                    f"base. The draft is in this run's audit folder as "
                    f"bug-analysis.md.")
            else:
                self.log(
                    f"    The evidence was not enough to name a root cause. Add what is "
                    f"asked for to {_sp} {_where} (a stack trace, the log lines, exact "
                    f"reproduction steps, or the answer itself; files go in the story's "
                    f"folder), then re-run with resume=true and the SAME base. The draft "
                    f"is in this run's audit folder as bug-analysis.md.")
                _left = (_max_rounds - AN.clarification_rounds(run) - 1) if _max_rounds else None
                self.log(
                    "    If the evidence cannot be supplied, add a line "
                    "'Evidence unavailable: <what, and why>' to the bug report instead: "
                    "the next run then publishes the analysis as verdict 'Not "
                    "established', with the open causes and what would settle each."
                    + (f" After {max(_left, 0)} more round(s) of questions it does so "
                       f"anyway (analysis_max_clarification_rounds={_max_rounds})."
                       if _left is not None else ""))
            try:
                from state import current_run_id
                run.clarification_log.append({
                    "run_id": current_run_id(),
                    "story_sha256": getattr(run, "story_sha256", None),
                    "questions": list(questions),
                })
            except Exception:
                pass
            run.status = "needs_input"
            run.halt_gate = HG.CLARIFICATION
            run.halt_detail = f"analysis: {len(questions)} open question(s)"
            run.save(self.harness_dir)
            return True
        # ---- STORY CONTENT ----
        # The document becomes the build run's story: it must carry a suggested
        # code fix and acceptance criteria the reviewer can edit.
        import release_scope as RS
        try:
            _ctext = doc.read_text(encoding="utf-8", errors="replace")
            # The document is copied to other repos: name this one in its tags,
            # tables and headings instead of "this repo".
            _named = RS.name_this_repo(_ctext, RS.this_repository(self.repo_root))
            if _named != _ctext:
                doc.write_text(_named, encoding="utf-8")
                _ctext = _named
                self.log("  [analysis] 'this repo' replaced by the repository's name")
        except OSError:
            _ctext = ""
        _cprob = AN.content_problems(_ctext)
        if _kind == AN.KIND_BUG:
            _cprob = _cprob + AN.verdict_problems(_ctext, final=_final)
        if _cprob:
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            self.log("  ! ANALYSIS INCOMPLETE — the document cannot be the build "
                     "run's story: " + "; ".join(_cprob) + ". It was NOT published. "
                     "Re-run with resume=true; the analysis phase runs again.")
            run.status = "halted"
            run.halt_gate = HG.ARTIFACT_MISSING
            run.halt_detail = ("analysis: " + "; ".join(_cprob))[:200]
            run.save(self.harness_dir)
            return True

        # ---- RELEASE SCOPE (release_scope.py) ----
        # The harness, not the model, compares the fix's files with the files
        # the release's pull requests changed. Files outside them are flagged
        # in the document for the reviewer; a missing file list halts.
        _scope = dict(getattr(run, "release_scope", None) or {})
        try:
            _cfgrs = _HCan.load(self.harness_dir, repo_root=self.repo_root)
            _is_test = _cfgrs.is_test_file
        except Exception:
            _is_test = None
        try:
            _text = doc.read_text(encoding="utf-8", errors="replace")
        except OSError:
            _text = ""
        import reference_repos as _RRg
        _this = RS.this_repository(self.repo_root)
        _res = RS.check(_text, _scope, self.repo_root, is_test=_is_test, this_repo=_this,
                        clone_root=lambda r: _RRg.clone_path(self.repo_root, r))
        if not _res["ok"] and _verdict in (AN.VERDICT_NOT_DEFECT,
                                           AN.VERDICT_NOT_ESTABLISHED):
            # No fix, so no files: a missing table means the same as 'None.'.
            _res = {"ok": True, "problem": None, "rows": [], "flagged": [],
                    "inside": [], "tests": [], "repos": [], "this_repo": _this}
        if not _res["ok"]:
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            self.log(f"  ! RELEASE SCOPE — {_res['problem']}. The document was NOT "
                     f"published. Re-run with resume=true; the analysis phase runs "
                     f"again and must list the files.")
            run.status = "halted"
            run.halt_gate = HG.RELEASE_SCOPE
            run.halt_detail = "analysis: no table of the fix's files"
            run.save(self.harness_dir)
            return True
        _scope["fix_repos"] = list(_res["repos"])
        run.release_scope = _scope
        if _res["repos"]:
            self.log("  [fix-location] the fix changes files in: " + ", ".join(_res["repos"]))
        if _scope.get("status") == RS.RESOLVED:
            _scope["flagged"] = [f"{f['repo']}:{f['file']}" for f in _res["flagged"]]
            run.release_scope = _scope
            if _res["flagged"]:
                self.log(f"  [release-scope] {len(_res['flagged'])} file(s) the fix "
                         f"would change are OUTSIDE the release PRs — flagged for the "
                         f"reviewer:")
                for f in _res["flagged"]:
                    self.log(f"      • {f['repo']}: {f['file']}")
            else:
                self.log("  [release-scope] every application file the fix changes "
                         "is inside the release PRs")
        else:
            self.log(f"  [release-scope] no release PRs in the {AN.input_name(_kind)} "
                     f"— not checked")
        # ---- CONTRACT DEPENDENCIES, per repo ----
        # A fix in several repos needs a contract requirement for each: the
        # bug report's single line cannot be right for a provider and its
        # consumer. Every fix repo must have a filled row, or nothing is
        # published.
        _crow = AN.contract_rows(_text, _this)
        _cprob2 = AN.contract_problems(_crow, _res["repos"],
                                       always=(_kind == AN.KIND_STORY))
        if _cprob2:
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            self.log("  ! ANALYSIS INCOMPLETE — " + "; ".join(_cprob2) + ". The document "
                     "was NOT published. Re-run with resume=true; the analysis phase "
                     "runs again.")
            run.status = "halted"
            run.halt_gate = HG.ARTIFACT_MISSING
            run.halt_detail = ("analysis: " + "; ".join(_cprob2))[:200]
            run.save(self.harness_dir)
            return True
        _per_repo = None
        if len(_res["repos"]) > 1 or (_kind == AN.KIND_STORY and _res["repos"]):
            _have = {RS.short(r): v for r, v in (_crow or {}).items()}
            _per_repo = {r: _have[RS.short(r)] for r in _res["repos"]}
            for r, v in _per_repo.items():
                self.log(f"  [dependencies] {r} requires a new or changed contract from: {v}")
        # ---- BUILD ORDER (harness-derived, from the contract rows) ----
        _order_block = None
        if _per_repo and (len(_res["repos"]) > 1 or _kind == AN.KIND_STORY):
            _steps, _owarn = AN.build_order(_res["repos"], _per_repo)
            for i, st in enumerate(_steps, 1):
                self.log(f"  [build-order] step {i}: {st['repo']}"
                         + (f" (after {', '.join(st['after'])})" if st["after"] else ""))
            for w in _owarn:
                self.log(f"  [build-order] WARNING: {w}")
            _order_block = AN.build_order_block(
                run.feature_id, _steps, _owarn,
                AN.doc_rel(_HCan.load(self.harness_dir), run.feature_id))
        try:
            cfg = _HCan.load(self.harness_dir)
            rel = AN.publish(self.repo_root, cfg, run,
                             scope_block=RS.block(_scope, _res),
                             per_repo_contracts=_per_repo,
                             order_block=_order_block)
            AN.write_pr_body(self.repo_root, run, rel,
                             scope_lines=RS.pr_body_lines(_scope, _res)
                             + self._analysis_test_setup_line(run, _res, _text))
        except Exception as e:
            msg = (f"analysis document could not be published "
                   f"({type(e).__name__}: {e})")
            self.log("  ! " + msg)
            run.completed_phases = [p for p in run.completed_phases if p != phase.id]
            run.status = "halted"
            run.halt_gate = HG.ARTIFACT_MISSING
            run.halt_detail = msg[:200]
            run.save(self.harness_dir)
            return True
        run.analysis_doc = rel
        if _verdict:
            self.log(f"  [verdict] {_verdict}"
                     + (f" ({AN.verdict_reason(_text)})"
                        if _verdict == AN.VERDICT_NOT_DEFECT else ""))
        self.log(f"  [analysis] document published to {rel} "
                 f"(reviewed in the pull request; no code was changed)")
        return False

    def _dependency_gate(self, run: RunState, phase: Phase) -> bool:
        """The story's mandatory contract line and its attached upstream
        contracts (handoff.py). Returns True when it HALTED the run."""
        import handoff as HO
        # Unit-test mode has no story and changes no contract: nothing to check.
        if (getattr(run, "mode", None) or "") == "unit-test":
            return False
        # A story analysis finds the contracts between repos (its Contract
        # dependencies table): the story itself need not name them.
        if (getattr(run, "mode", None) or "") == "analysis":
            import analysis as _ANk
            if _ANk.run_kind(run) == _ANk.KIND_STORY:
                return False
        try:
            from config import HarnessConfig as _HCdg
            cfg = _HCdg.load(self.harness_dir)
            if not getattr(cfg, "dependency_gate", True):
                return False
            _story_dep = run.story
            # A build from an approved analysis that spans several repos: use
            # this repo's own row (analysis.contract_for). No row for this
            # repo: the fix-location check before context stops the run.
            import analysis as _ANd
            if _ANd.is_analysis_build(run):
                import release_scope as _RSd
                _own = _ANd.contract_for(run.story or "", _RSd.this_repository(self.repo_root))
                if _own == "":
                    return False
                if _own is not None:
                    _story_dep = (f"**{HO.LINE_LABEL}:** {_own}\n\n" + (run.story or ""))
            res = HO.check_dependencies(self.repo_root, cfg, run.feature_id, _story_dep)
        except Exception as e:
            res = HO.DepResult(ok=False, gate=HG.DEPENDENCIES_MISSING,
                               problems=[f"the dependency check could not run ({e})"])
        run.dependencies = res.summary()
        if res.ok:
            req = res.requirement
            if req is not None and req.status == "repos":
                self.log(f"  [dependencies] needs a changed contract from: "
                         f"{', '.join(req.repos)} — attached: "
                         f"{', '.join(c['file'] for c in res.contracts) or '(none)'}")
            elif req is not None:
                self.log("  [dependencies] Requires a new or changed contract from: None")
            for w in res.warnings:
                self.log(f"  [dependencies] warning: {w}")
            return False
        msg = HO.gate_message(res, run.feature_id)
        self.log(msg)
        run.status = "halted"
        run.halt_gate = res.gate or HG.DEPENDENCIES_MISSING
        run.halt_detail = (res.problems[0] if res.problems else "dependencies")[:200]
        run.last_feedback = msg
        run.save(self.harness_dir)
        return True

    def _reference_halt(self, run: RunState, problem: str) -> bool:
        msg = ("\n  ================ REFERENCE REPO: HALTED ================\n"
               f"  {problem}\n\n"
               "  Fix .harness/repo_list.yaml if the repo or branch is wrong. Check the\n"
               "  token can read the repo if access failed.\n"
               "    Fresh run : fix the file on the story branch.\n"
               "    Resume    : fix the file on the story branch, resume=true.\n"
               "  ========================================================\n")
        self.log(msg)
        run.status = "halted"
        run.halt_gate = HG.REFERENCE_REPO
        run.halt_detail = problem[:200]
        run.last_feedback = msg
        run.save(self.harness_dir)
        return True

    def _analysis_test_setup_line(self, run: RunState, res: dict, text: str) -> str:
        """PR checklist line: a fix repo set to unit_tests: none, but the
        document still asks for automated tests there. Never stops the run."""
        try:
            import unit_tests_none as _UTNg
            import release_scope as _RSg
            none = _UTNg.repos_without_tests(self.repo_root,
                                             _RSg.this_repository(self.repo_root),
                                             getattr(run, "reference_repos", None) or [])
            line = _UTNg.analysis_pr_line(none, res.get("repos") or [], text)
            if line:
                self.log("  [test-setup] a fix repo is set to unit_tests: none but the "
                         "regression scope asks for automated tests — flagged in the PR")
            return line
        except Exception:
            return ""

    def _prepare_release_scope(self, run: RunState, phase: Phase) -> bool:
        """Analysis mode: read the bug report's Release PRs line and fetch the
        files those pull requests changed, before the model is called. Runs on
        every entry, so a resume picks up an edited line. True when it HALTED."""
        from config import ANALYSIS_PHASE
        import release_scope as RS
        # BUILD run after an approved analysis: every file the analysis flagged
        # as outside the release must carry the lead's decision before any
        # planning starts.
        if phase.id == "context" and (getattr(run, "mode", None) or "build") == "build":
            try:
                from config import HarnessConfig as _HCrsb
                rel, dec = RS.approved_doc_decisions(
                    self.repo_root, _HCrsb.load(self.harness_dir), run.feature_id, run)
            except Exception:
                rel, dec = None, {}
            import analysis as _ANb
            if (getattr(run, "story_path", None) or "").lower().endswith(_ANb.DOC_SUFFIX) \
                    and not _ANb.is_published(run.story):
                self.log(f"  ! {run.story_path} is named like an analysis but has no "
                         "harness stamp ('Analysed source' block) — built as an ordinary "
                         "story: no release-scope or fix-location check. If it is an "
                         "approved analysis, copy the published file unedited.")
            if _ANb.is_analysis_build(run):
                _bp = _ANb.content_problems(run.story or "", for_build=True)
                if _bp:
                    self.log(f"  ! STORY — the approved analysis "
                             f"{run.story_path} cannot be built as it stands: "
                             + "; ".join(_bp) + ".")
                    self.log("    Fix it on the story branch, then start the build "
                             "run again.")
                    run.status = "halted"
                    run.halt_gate = HG.CLARIFICATION
                    run.halt_detail = ("analysis story: " + "; ".join(_bp))[:200]
                    run.save(self.harness_dir)
                    return True
            # The analysis may put the fix in another repo. This build run can
            # change only its own repo, so it stops and says where to run.
            if _ANb.is_analysis_build(run):
                _where = RS.fix_repos(run.story or "")
                _me = RS.this_repository(self.repo_root)
                if _where and _me and RS.short(_me) not in [RS.short(w) for w in _where]:
                    self.log(f"  ! FIX LOCATION — the approved analysis {run.story_path} "
                             f"puts the fix in {', '.join(_where)}, not in {_me}.")
                    self.log("    Run the build in that repo instead: copy this document "
                             "to its story folder as "
                             f"stories/{run.feature_id}/{run.feature_id}-analysis.md on "
                             "its story branch, then start the build run there. A build "
                             "run changes only the repo it runs in.")
                    run.status = "halted"
                    run.halt_gate = HG.RELEASE_SCOPE
                    run.halt_detail = ("analysis puts the fix in " + ", ".join(_where))[:200]
                    run.save(self.harness_dir)
                    return True
            open_rows = sorted(f for f, d in dec.items() if d == "undecided")
            if open_rows:
                self.log(f"  ! RELEASE SCOPE — the approved analysis {rel} flags "
                         f"{len(open_rows)} file(s) outside the release with no "
                         f"reviewer decision:")
                for f in open_rows:
                    self.log("      • " + f)
                self.log("    Replace 'Approve / Reject' with Approve or Reject for each "
                         "row in its 'Release scope check' table on the story branch, "
                         "then start the build run again.")
                run.status = "halted"
                run.halt_gate = HG.RELEASE_SCOPE
                run.halt_detail = f"approved analysis: {len(open_rows)} undecided release-scope row(s)"
                run.save(self.harness_dir)
                return True
            # Record this repo's share of the analysis and the release's files,
            # so the PR body can flag files the build adds outside both. Never
            # stops the run.
            if _ANb.is_analysis_build(run):
                try:
                    bs = RS.build_scope(self.repo_root, run.story or "")
                except Exception as e:
                    bs = {"mode": "build", "status": "unreadable",
                          "error": f"{type(e).__name__}: {e}"[:200], "analysis_files": []}
                run.release_scope = bs
                self.log(f"  [release-scope] build from approved analysis: "
                         f"{len(bs.get('analysis_files') or [])} file(s) listed for "
                         f"this repo; release files: {bs.get('status')}"
                         + (f" ({len(bs.get('files') or [])})" if bs.get("files") else ""))
                if bs.get("status") == "unreadable":
                    self.log(f"  [release-scope] WARNING: {bs.get('error')} — the PR "
                             f"will say the release files were not compared")
            return False
        if phase.id != ANALYSIS_PHASE:
            return False
        try:
            scope = RS.resolve(self.repo_root, run.story)
        except RuntimeError as e:
            self.log(f"  ! RELEASE SCOPE — the release pull requests could not be "
                     f"read: {e}")
            self.log("    Fix the **Release PRs:** line in the bug report (numbers "
                     "of pull requests in this repository, or None), or give the "
                     "token read access to them, then re-run with resume=true.")
            run.status = "halted"
            run.halt_gate = HG.RELEASE_SCOPE
            run.halt_detail = f"release PRs unreadable: {str(e)[:160]}"
            run.save(self.harness_dir)
            return True
        run.release_scope = scope
        if scope.get("status") == RS.RESOLVED:
            prs = ", ".join(f"#{p['number']}" for p in scope["prs"]) or "(none here)"
            self.log(f"  [release-scope] release PRs {prs}: "
                     f"{len(scope['files'])} file(s) in this folder")
            if scope.get("other_repos"):
                self.log(f"  [release-scope] other repositories, not checked: "
                         f"{', '.join(scope['other_repos'])}")
        return False

    def _story_criteria_gate(self, run: RunState, phase) -> bool:
        """After context (build mode): every numbered criterion of the story is in
        the context file, as itself or split (AC-3 -> AC-3.1, AC-3.2). Missing:
        context runs once more with the list, then the run stops for a person.
        True = the run was sent back or stopped here (and saved)."""
        if phase.id != "context" or (getattr(run, "mode", None) or "build") != "build":
            return False
        try:
            import ac_validation as _ACS
            from config import HarnessConfig as _HCs
            cfg = _HCs.load(self.harness_dir)
            if (getattr(cfg, "ac_gate", "blocking") or "blocking").strip().lower() == "off":
                return False
            d = cfg.context_output_dir
            missing = _ACS.missing_story_acs(run.story or "", self.repo_root, d)
            lost = {} if missing else _ACS.story_values_not_carried(
                run.story or "", self.repo_root, d)
            _file, acs = _ACS.context_criteria(self.repo_root, d)
            n_story = len(_ACS.story_criteria(run.story or "",
                                              _ACS.current_repo_name(self.repo_root)))
        except Exception as e:
            self.log(f"  [harness] story criteria check skipped ({type(e).__name__}: {e})")
            return False
        if not missing:
            run.iterations.pop("__story_acs__", None)
            if n_story:
                self.log(f"  [harness] criteria: the story's {n_story} are all in the context "
                         f"file ({len(acs)} there); from here on only that list is used")
            for a, vals in lost.items():
                self.log(f"  [harness] note: story {a} names {', '.join(vals)}, which no "
                         f"criterion in the context file mentions — check it was not dropped")
            return False
        ids = ", ".join(a for a, _t in missing)
        listed = "\n".join(f"- {a}: {t}" for a, t in missing)
        if int(run.iterations.get("__story_acs__", 0) or 0) < 1:
            self.log(f"  ! STORY CRITERIA MISSING from the context file: {ids} — running "
                     "context once more")
            run.iterations["__story_acs__"] = 1
            run.iterations[phase.id] = 0
            run.iterations[f"__uncounted__:{phase.id}"] = 1
            run.approvals[phase.id] = "rejected"
            run.last_feedback = (
                "Your context file dropped acceptance criteria the story has. Write a new, "
                "complete context file that keeps everything the previous one got right and "
                "carries these as well, under the story's own numbers (split one only as "
                "AC-3.1, AC-3.2):\n" + listed)
            run.current_phase = phase.id
            run.status = "running"
            run.save(self.harness_dir)
            return True
        self.log(f"  ! STORY CRITERIA STILL MISSING from the context file: {ids}. Stopping "
                 f"before any code is written:\n{listed}\n    Check that each is clear and "
                 "still wanted in the story (remove it there if not), then re-run with "
                 "resume=true.")
        run.status = "needs_input"
        run.halt_gate = HG.AC_CONFORMANCE
        run.halt_detail = f"story criteria missing from the context file: {ids}"[:200]
        run.save(self.harness_dir)
        return True

    def _release_scope_build_gate(self, run: RunState) -> bool:
        """After coding in a build run: a file the approved analysis's reviewer
        rejected (or left undecided) must be unchanged. True when it HALTED.
        Nothing is reverted: the change stays on the WIP branch for the person
        who decides."""
        import release_scope as RS
        try:
            from config import HarnessConfig as _HCrg
            rel, dec = RS.approved_doc_decisions(
                self.repo_root, _HCrg.load(self.harness_dir), run.feature_id, run)
        except Exception:
            return False
        barred = {f for f, d in dec.items() if d != "approve"}
        if not barred:
            return False
        try:
            import pr_evidence as _PE
            changed = set(_PE._changed(self.repo_root))
        except Exception:
            changed = set()
        hit = sorted(barred & changed)
        if not hit:
            return False
        self.log(f"  ! RELEASE SCOPE — coding changed {len(hit)} file(s) the approved "
                 f"analysis {rel} did not approve outside the release:")
        for f in hit:
            self.log(f"      • {f} ({dec[f]})")
        self.log("    The run stops here. Either approve the file in the analysis "
                 "(story branch) and re-run, or re-plan the fix without it.")
        run.status = "halted"
        run.halt_gate = HG.RELEASE_SCOPE
        run.halt_detail = "coding changed rejected file(s): " + ", ".join(hit)[:150]
        run.save(self.harness_dir)
        return True

    def _prepare_reference_repos(self, run: RunState, phase: Phase) -> bool:
        """Only context (build) or bug_analysis (analysis) reads these repos:
        later phases start with them gone, and the phase re-entered on a new
        runner gets them back. True when it HALTED."""
        import reference_repos as RR
        if phase.id not in ("context", "bug_analysis"):
            if RR.remove_clones(self.repo_root):
                self.log("  [reference] clones removed; later phases use the context file")
            return False
        records = getattr(run, "reference_repos", None) or []
        missing = [r for r in records
                   if not RR.clone_path(self.repo_root, r["repo"]).is_dir()]
        if not missing:
            return False
        try:
            entries = RR.load(self.repo_root) or []
            for r in missing:
                entry = RR.find(entries, r["repo"]) or RR.RepoEntry(
                    r["repo"], r["branch"], r["source"])
                r.update(branch=entry.branch, source=entry.source,
                         commit=RR.clone(entry, self.repo_root))
                self.log(f"  [reference] {RR.record_line(r)}")
        except (ValueError, RuntimeError) as e:
            return self._reference_halt(run, str(e))
        return False

    def _reference_request(self, run: RunState, phase: Phase, started: float) -> bool:
        """Act on REFERENCE REPO NEEDED lines. True when the run should not move
        on: it halted, or context is going round once more."""
        import reference_repos as RR
        from clarification import _newest_context_file
        from config import HarnessConfig as _HCrr
        cfg = _HCrr.load(self.harness_dir)
        analysis = phase.id == "bug_analysis"
        if analysis:
            import analysis as _ANrr
            f = _ANrr.workspace_doc(self.repo_root)
            if not f.is_file():
                return False
        else:
            f = _newest_context_file(self.repo_root, cfg.context_output_dir, started)
        if f is None:
            return False
        limit = cfg.reference_repo_limit(getattr(run, "mode", None))
        have = {r["repo"].lower() for r in run.reference_repos}
        have |= {n.rsplit("/", 1)[-1] for n in have}
        asked = [q for q in RR.parse_requests(f.read_text(encoding="utf-8", errors="replace"))
                 if q["repo"].lower() not in have]
        if not asked:
            return False
        if run.iterations.get("__reference_pass__"):
            self.log(f"  ! [reference] one round only; not cloning "
                     f"{', '.join(q['repo'] for q in asked)}")
            return False
        try:
            entries = RR.load(self.repo_root)
        except ValueError as e:
            return self._reference_halt(run, str(e))
        names = ", ".join(q["repo"] for q in asked)
        if len(asked) + len(run.reference_repos) > limit:
            key = "reference_repos_max_analysis" if analysis else "reference_repos_max"
            return self._reference_halt(
                run, f"{phase.id} asked for {names}, over the limit of {limit} repos "
                     f"per run ({key} in .harness/config.yaml). "
                     + ("Raise the limit, or narrow the bug report to the path that "
                        "matters." if analysis else "Narrow the story, or split it."))
        chosen = []
        for q in asked:
            entry = RR.find(entries or [], q["repo"])
            if entry is None:
                return self._reference_halt(
                    run, f"Context asked for '{q['repo']}', which is not in "
                         f"{RR.REPO_LIST_FILE}. Add it, then run again. Reason given: "
                         f"{q['reason'] or '(none)'}")
            chosen.append((entry, q["reason"]))
        added = []
        for entry, reason in chosen:
            try:
                commit = RR.clone(entry, self.repo_root)
            except RuntimeError as e:
                return self._reference_halt(run, str(e))
            added.append({"repo": entry.name, "branch": entry.branch, "commit": commit,
                          "source": entry.source, "reason": reason})
            self.log(f"  [reference] {RR.record_line(added[-1])}")
        run.reference_repos.extend(added)
        RR.write_job_summary(added)
        run.iterations["__reference_pass__"] = 1
        run.iterations[phase.id] = 0
        run.approvals[phase.id] = "rejected"
        if analysis:
            run.last_feedback = (
                "You asked for other repos and they are now checked out; see REFERENCE "
                "REPOS below. Read your previous analysis document, .harness/bug-analysis.md, "
                "follow the bug into those repos, then write the complete document again: "
                "update the execution path, root cause, impact and fix with what they show, "
                "state which repo the fix belongs in, keep what still holds, and drop any "
                "question those repos answer. Remove the REFERENCE REPO NEEDED lines.")
        else:
            run.last_feedback = (
                "You asked for other repos and they are now checked out; see REFERENCE "
                f"REPOS below. Read your previous context file, {f.name}, then write a new, "
                "complete context file that fills only that gap. Keep what still holds, and "
                "drop any question those repos answer.")
        run.current_phase = phase.id
        run.status = "running"
        run.save(self.harness_dir)
        self.log(f"  [reference] running '{phase.id}' once more with {len(added)} repo(s)")
        return True

    def _finalize_contract(self, run: RunState) -> None:
        import handoff as HO
        try:
            from config import HarnessConfig as _HCfc
            cfg = _HCfc.load(self.harness_dir)
            if not getattr(cfg, "contract_handoff", True):
                return
            changed = (HO.changed_files(self.repo_root, HO.base_ref_from_env())
                       or list(getattr(run, "changed_main_files", None) or []))
            HO.finalize(self.repo_root, cfg, run, changed, log=self.log)
            run.save(self.harness_dir)
        except Exception as e:
            self.log(f"  [contract] skipped ({type(e).__name__}: {e})")

    def _input_guard(self, run: RunState, phase: Phase) -> bool:
        """Run the input guard for this phase. Returns True when it HALTED the run."""
        import os
        import attachments as AT
        try:
            from config import HarnessConfig as _HCig
            cfg = _HCig.load(self.harness_dir)
            res = AT.prepare(self.repo_root, cfg, run.feature_id, run.story, log=self.log)
            send_here = phase.id in (cfg.attachment_phases or [])
        except Exception as e:  # fail CLOSED
            res = AT.GuardResult(ok=False, problems=[
                f"the input guard could not run ({type(e).__name__}: {str(e)[:200]})"])
            send_here = False

        summary = res.summary()
        summary["phase"] = phase.id
        summary["actor"] = os.environ.get("GITHUB_ACTOR")
        run.input_guard = summary
        if res.ok:
            run.attachments = [{k: it.get(k) for k in
                                ("name", "kind", "bytes", "sha256", "source", "converted_from")}
                               for it in res.items]
            conf = {True: "yes", False: "NO", None: "n/a (not CI)"}[res.confirmed]
            scan = ("on" if res.pii_scan else "OFF (attachment_pii_scan: false)")
            self.log(f"  [input-guard] confirm_no_phi={conf} | PII scan {scan} | "
                     f"story + {len(res.items)} attachment file(s) | findings 0")
            if res.items:
                where = "sent to this phase" if send_here else "not sent to this phase"
                for it in res.items:
                    frm = f" <- {it['source']}" if it.get("converted_from") else ""
                    self.log(f"  [attachments] {it['name']} ({it['kind']}, {it['bytes']} B, "
                             f"sha256 {it['sha256'][:12]}){frm} — {where}")
            for n in res.notes:
                self.log(f"  [input-guard] note: {n}")
            return False

        msg = AT.guard_message(res, run.feature_id, phase.id)
        self.log(msg)
        run.status = "halted"
        run.halt_gate = HG.INPUT_GUARD
        first = (str(res.findings[0]) if res.findings else
                 (res.problems[0] if res.problems else "input guard"))
        run.halt_detail = f"input guard: {first}"[:200]
        run.last_feedback = msg
        run.save(self.harness_dir)
        return True

    def _halt_environment(self, run: RunState, phase: Phase, vr, reason, hint: str) -> None:
        """Halt on a build failure that no phase can fix, with a reason-specific
        remedy. CONFIG_ERROR is an INFRA gate: it is reported as our plumbing,
        not as the work being unacceptable."""
        run.status = "halted"
        run.halt_gate = HG.CONFIG_ERROR
        run.halt_detail = f"environment ({reason or 'unknown'}): {vr.summary}"[:200]
        msg = (
            "\n  ================ ENVIRONMENT FAILURE: HALTED ================\n"
            "  The build could not be completed for a reason outside the code —\n"
            "  no phase can fix it, so the harness stopped instead of looping.\n"
            f"  Detail : {vr.summary}\n"
            f"  Reason : {reason or 'unknown'}\n"
            f"  Action : {hint or 'Read the tail below and fix the build environment.'}\n"
            f"  Resume : feature_id={run.feature_id}, resume=true\n"
            "  --- build output tail ---\n"
            f"{vr.output_tail}\n"
            "  ============================================================\n"
        )
        self.log(msg)
        run.last_feedback = msg
        run.save(self.harness_dir)

    def resolve_gate(self, run: RunState, approved: bool, feedback: str = "") -> RunState:
        """Apply a human decision to a phase that is awaiting approval."""
        phase = self._phase(run.current_phase)
        if run.status != "awaiting_approval":
            raise RuntimeError(f"Phase '{phase.id}' is not awaiting approval")

        if approved:
            run.approvals[phase.id] = "approved"
            run.last_feedback = None
            # stamp the execution record with the human's approval (coding phase)
            if getattr(phase, "record_execution", False):
                try:
                    from execution_record import stamp_approval
                    stamp_approval(self.harness_dir / "prompt-steps.md", True)
                except Exception:
                    pass
            nxt = next_phase(phase.id, getattr(run, "mode", None))
            if nxt is None:
                run.status = "done"
            else:
                run.current_phase = nxt.id
                run.status = "running"
        else:
            run.approvals[phase.id] = "rejected"
            run.last_feedback = feedback
            if getattr(phase, "record_execution", False):
                try:
                    from execution_record import stamp_approval
                    stamp_approval(self.harness_dir / "prompt-steps.md", False, feedback)
                except Exception:
                    pass
            run.status = "running"   # re-run the same phase with feedback
        run.save(self.harness_dir)
        return run

    def run_until_pause(self, run: RunState, max_steps: int = 50) -> RunState:
        """Drive steps until the machine needs a human or finishes (or safety cap)."""
        steps = 0
        while run.status == "running" and steps < max_steps:
            # Lessons (lessons.py): a write-only observer of each step. It reads
            # the retry counters and the halt before and after, records gate
            # failures and what cleared them, and never changes the run's path.
            try:
                import lessons as _lessons
                _snap = _lessons.before(run)
            except Exception:
                _lessons, _snap = None, None
            run = self.step(run)
            if _lessons is not None and _snap is not None:
                _lessons.observe(_snap, run, self.repo_root, self.harness_dir, log=self.log)
            steps += 1
        return run
