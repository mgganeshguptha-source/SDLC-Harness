"""
config.py — externalized harness configuration (read from .harness/config.yaml).

Keeps the test command, working module, and validation scope out of code, matching
the toolkit convention of config-driven behaviour. If config.yaml is absent, sane
defaults for spring-petclinic on Windows are used.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from pathlib import Path
import os
import re


# Source/test layout per stack (backlog B4). Keys match repo_stacks values.
STACK_PATHS = {
    "backend":          (["src/main/**"], ["src/test/**"]),
    "kotlin":           (["src/main/**"], ["src/test/**"]),
    "angular-frontend": (["src/app/**"], ["src/app/**/*.spec.ts"]),
    "frontend":         (["src/app/**"], ["src/app/**/*.spec.ts"]),
    "mobile-frontend":  (["src/app/**"], ["src/app/**/*.spec.ts"]),
    "ionic":            (["src/app/**"], ["src/app/**/*.spec.ts"]),
}
# Code files recorded as "changed production source" (coverage scope, dossiers).
STACK_EXTENSIONS = {
    "backend":          (".java", ".kt"),
    "kotlin":           (".kt", ".java"),
    "angular-frontend": (".ts", ".html", ".scss", ".css"),
    "frontend":         (".ts", ".html", ".scss", ".css"),
    "mobile-frontend":  (".ts", ".html", ".scss", ".css"),
    "ionic":            (".ts", ".html", ".scss", ".css"),
}
FRONTEND_STACKS = {"angular-frontend", "frontend", "mobile-frontend", "ionic"}
# Phases a repo may skip by config (backlog B5). unit_test_review is skipped on
# its own whenever unit_testing is (unit_test_review.skip_reason).
SKIPPABLE_PHASES = ("unit_testing", "unit_test_review")


def _config_runs_build(harness_dir) -> bool | None:
    """`runs_build` from the service's .harness/config.yaml, or None when the file
    does not set it."""
    if harness_dir is None or yaml is None:
        return None
    try:
        p = Path(harness_dir) / "config.yaml"
        if not p.is_file():
            return None
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    v = data.get("runs_build") if isinstance(data, dict) else None
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("false", "0", "no", "off")


def runs_build_source(harness_dir=None) -> str:
    """Where harness_runs_build() took its value from, for the log."""
    if _config_runs_build(harness_dir) is not None:
        return ".harness/config.yaml"
    return "default (not set in .harness/config.yaml)"


def harness_runs_build(harness_dir=None) -> bool:
    """True when the harness builds the code and runs the unit tests itself.

    Controls the baseline build check, the compile check after coding, the
    deterministic validation gate after 'unit_testing' (build + tests), the
    coverage gate and its loopback. Set it false when the runner cannot build
    the repo — the developer then builds and runs the tests locally before
    approving the PR, and the validation and raise_pr prompts say so.

    ONE place sets it: `runs_build` in the service's .harness/config.yaml, next
    to test_command. Not set there = ON. The caller workflow's `runs_build`
    input and the HARNESS_RUNS_BUILD env var are no longer read (2026-11-16).
    """
    from_config = _config_runs_build(harness_dir)
    return True if from_config is None else from_config

try:
    import yaml  # pyyaml
except Exception:
    yaml = None


def _module_is_generated(repo_root: Path, module: str) -> bool:
    """Heuristic: does this module look like GENERATED/openapi code rather than the
    hand-written application? Naming-independent signals, in priority order:

      1. Its pom.xml runs an OpenAPI/codegen plugin (openapi-generator, swagger-codegen,
         or a build-helper wiring generated-sources) — the strongest signal.
      2. Its sources live under a generated-sources path, or every *.java sits in an
         `api`/`model`/`generated` package with NO Spring wiring (no @SpringBootApplication,
         @RestController, @Service, @Configuration, @Component).

    A module that has real Spring wiring is the APPLICATION module, not generated.
    """
    mpom = repo_root / module / "pom.xml"
    try:
        if mpom.exists():
            ptext = mpom.read_text(encoding="utf-8", errors="replace").lower()
            for marker in ("openapi-generator", "swagger-codegen", "openapi-generator-maven-plugin",
                           "generated-sources", "build-helper-maven-plugin"):
                if marker in ptext:
                    return True
    except Exception:
        pass
    # Inspect the module's Java sources for Spring wiring.
    src = repo_root / module / "src" / "main" / "java"
    try:
        spring_markers = ("@SpringBootApplication", "@RestController", "@Service",
                          "@Configuration", "@Component", "@Repository")
        saw_java = False
        for jf in src.rglob("*.java"):
            saw_java = True
            head = jf.read_text(encoding="utf-8", errors="replace")
            if any(mk in head for mk in spring_markers):
                return False  # has Spring wiring => application module, not generated
        # Java present but ZERO Spring wiring anywhere => looks generated (stubs/DTOs only).
        if saw_java:
            return True
    except Exception:
        pass
    return False


def detect_application_module(repo_root: Path) -> str | None:
    """Auto-detect the application (hand-written) module in a multi-module repo.

    BCBSM services are aggregator repos: a root pom.xml with packaging=pom lists
    sub-modules, typically <svc>-application (hand-written) and <svc>-openapi-code
    (generated). Module folder names do NOT match the repo name, so we read the
    layout from the POM/filesystem rather than guessing from the repo name.

    Strategy (naming-independent):
      1. Read <modules> from the root pom.xml.
      2. Keep modules that contain src/main/java (candidate hand-written code).
      3. If more than one qualifies, DROP any that look generated (openapi/codegen
         plugin, or Java with no Spring wiring). This resolves the common
         two-module case where the generated module also ships .java stubs.
      4. If exactly one remains, return it. Otherwise None (caller uses the explicit
         target_module override).

    Returns the module directory name (repo-relative), or None when genuinely
    ambiguous or single-module.
    """
    try:
        root_pom = repo_root / "pom.xml"
        if not root_pom.exists():
            return None
        text = root_pom.read_text(encoding="utf-8", errors="replace")
        mods = re.findall(r"<module>\s*([^<]+?)\s*</module>", text)
        if not mods:
            return None
        candidates = []
        for m in mods:
            m = m.strip().strip("/")
            if (repo_root / m / "src" / "main" / "java").is_dir():
                candidates.append(m)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            # Disambiguate: drop modules that look generated.
            non_generated = [m for m in candidates
                             if not _module_is_generated(repo_root, m)]
            if len(non_generated) == 1:
                return non_generated[0]
        # Still ambiguous (0, or >1 real app modules): use explicit override.
        return None
    except Exception:
        return None


def detect_generated_modules(repo_root: Path, application_module: str | None) -> list:
    """Return the non-application sub-modules (generated stubs, etc.) so they can
    be write-excluded. Any <module> that is NOT the application module is treated
    as protected/generated for write purposes."""
    try:
        root_pom = repo_root / "pom.xml"
        if not root_pom.exists():
            return []
        text = root_pom.read_text(encoding="utf-8", errors="replace")
        mods = [m.strip().strip("/") for m in
                re.findall(r"<module>\s*([^<]+?)\s*</module>", text)]
        return [m for m in mods if m and m != application_module]
    except Exception:
        return []


# Old skill names that repos' phase_skills may still use. "security-review" was
# one folder holding the Angular security checklist; it was split per stack.
# The old name expands to itself (a toolkit not yet renamed still loads) plus
# the per-stack skills, which skill_stacks then filters to this repo's stack.
SKILL_ALIASES = {
    "security-review": ["security-review", "security-review-backend",
                        "security-review-angular"],
}

# Phases added after repos began overriding phase_skills; see skills_for_phase.
_PHASES_ADDED_LATER = frozenset({"repo_instructions", "bug_analysis", "story_analysis",
                                 "unit_test_review"})

# Analysis mode's skills when config.yaml names none for the kind: the
# phase_skills key "bug_analysis" (mode bug-analysis / analysis) or
# "story_analysis" (mode story-analysis). Both kinds run the bug_analysis
# phase; story_analysis is a phase_skills key only, not a phase.
ANALYSIS_SKILL_KEYS = {"bug": "bug_analysis", "story": "story_analysis"}
ANALYSIS_SKILL_DEFAULTS = {"bug": ["analyze-bug"], "story": ["analyze-story"]}

# Analysis mode's phase. It reads the bug's evidence (stack trace, logs,
# screenshots), which arrives as story attachments, so it always receives them
# — whatever a repo's attachment_phases override lists.
ANALYSIS_PHASE = "bug_analysis"

UNVERIFIABLE_HANDLING = ("test_then_checklist", "checklist", "loopback")


def _unverifiable_handling(data: dict) -> str:
    """unverifiable_handling from config.yaml. An explicit value wins (an
    unknown one falls back to the default, safely: it never sends work to
    coding). Without it, a legacy halt_on_inconclusive key keeps its old
    meaning - true looped back like NOT_MET, false let the run continue - so an
    existing config behaves as before, plus the reviewer checklist."""
    raw = data.get("unverifiable_handling")
    if raw is not None:
        v = str(raw).strip().lower()
        return v if v in UNVERIFIABLE_HANDLING else UNVERIFIABLE_HANDLING[0]
    if "halt_on_inconclusive" in data:
        return "loopback" if bool(data.get("halt_on_inconclusive")) else "checklist"
    return UNVERIFIABLE_HANDLING[0]


def _switch(value, default: bool) -> bool:
    """An on/off setting. Empty means the default; a quoted "false" is off
    (bool("false") would be True)."""
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() not in ("false", "no", "off", "0")


@dataclass
class HarnessConfig:
    # Command to run tests. {test_filter} is substituted (or removed) at runtime.
    # On Windows petclinic ships mvnw.cmd; on *nix it's ./mvnw.
    test_command: str = "mvnw.cmd test"
    # Optional targeted filter for a fast loop. Empty => full suite.
    test_filter: str = "OwnerTest"
    # Seconds before the test run is killed (guards a hung build).
    test_timeout: int = 600
    # Seconds a phase's model session may run before the harness stops waiting
    # for it. A phase cut off this way usually leaves no artifact, so the run
    # halts at that phase's gate (e.g. CONTEXT FILE MISSING). Large repos need
    # more time in the read-heavy phases (context, prompt_steps).
    phase_timeout: int = 300
    # Stall guard (backlog B9, stall_guard.py): a model request open with NO
    # session event for this many seconds is a hung request; the session is
    # aborted, files put back and the phase run ONCE more within the same
    # phase timeout. 0 = off. Must be under half the phase's timeout, else the
    # guard is off for that phase.
    stall_timeout: int = 180
    # Per-phase override of phase_timeout, keyed by phase id, e.g. {context: 600}.
    phase_timeouts: dict = field(default_factory=dict)
    # Most other repos (from .harness/repo_list.yaml) one run may clone and read.
    # A build run reads them in `context` to plan a change in THIS repo; an
    # analysis run reads them in `bug_analysis` to follow a bug across services
    # and decide which repo the fix belongs in, so it gets a higher default.
    # Each clone is a shallow, one-branch checkout; the model reads only the
    # files it opens, so the limit bounds clone time and phase time, not tokens.
    reference_repos_max: int = 3
    reference_repos_max_analysis: int = 5
    # Start-of-run check that every repo and branch in .harness/repo_list.yaml
    # exists (repo_list_check.py): analysis runs halt on a wrong one, build runs
    # warn. False: no check; the run halts later if a repo it needs cannot be
    # cloned (gate reference_repo).
    repo_list_check: bool = True
    # Bug analysis: after this many halts on open questions in one run, the next
    # attempt publishes the document even if it still cannot decide (verdict
    # 'Not established', final form: open causes and the evidence that would
    # settle each one). 0 turns the limit off; an 'Evidence unavailable:' line
    # in the bug report still publishes it.
    analysis_max_clarification_rounds: int = 2
    # Default model for live runs.
    model: str = "gpt-5-mini"
    # Per-phase model override. A phase uses phase_models[phase_id] if present,
    # else falls back to `model`. Put cheap models on simple phases, stronger
    # models on coding/testing.
    phase_models: dict = field(default_factory=dict)
    # --- cost estimation (token -> credit -> $) ---
    # GitHub Copilot moved to USAGE-BASED billing on 2026-06-01. Under that model
    # there are no "premium request multipliers" (that is the legacy request-based
    # system) and there are NO zero-cost "included" models: every model is priced
    # PER TOKEN, and the total converts to AI credits at 1 credit = $0.01.
    #
    # Rates below are USD per 1M tokens: [input, cached_input, output].
    # Source: docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing
    # (verified 2026-07-12). Rates change — re-check when they do.
    #
    # NOTE on gpt-5-mini: it was previously treated as free ("included"). That is
    # WRONG under usage-based billing — it bills at $0.25/$0.025/$2.00 per 1M.
    # Treating it as 0 under-reported a real run by ~2.2x (7.3 cr est vs 16 cr billed).
    model_rates: dict = field(default_factory=lambda: {
        # OpenAI
        "gpt-5-mini":        [0.25, 0.025, 2.00],
        "gpt-5.4-mini":      [0.75, 0.075, 4.50],
        "gpt-5.4-nano":      [0.20, 0.02,  1.25],
        "gpt-5.4":           [2.50, 0.25, 15.00],
        "gpt-5.3-codex":     [1.75, 0.175, 14.00],
        "gpt-5.5":           [5.00, 0.50, 30.00],
        # Anthropic (also carry a cache-WRITE rate, see cache_write_rates)
        "claude-haiku-4.5":  [1.00, 0.10,  5.00],
        "claude-sonnet-4.5": [3.00, 0.30, 15.00],
        "claude-sonnet-4.6": [3.00, 0.30, 15.00],
        "claude-sonnet-5":   [2.00, 0.20, 10.00],
        "claude-opus-4.5":   [5.00, 0.50, 25.00],
        # Google
        "gemini-2.5-pro":    [1.25, 0.125, 10.00],
        "gemini-3-flash":    [0.50, 0.05,  3.00],
        "gemini-3.5-flash":  [1.50, 0.15,  9.00],
        # Fine-tuned / others
        "raptor-mini":       [0.25, 0.025, 2.00],
        "mai-code-1-flash":  [0.75, 0.075, 4.50],
    })
    # Anthropic models bill cache WRITES separately (USD per 1M tokens). The SDK
    # does not report cache-write tokens, so we cannot price them — they are the
    # main known source of UNDER-estimation on Anthropic phases. Kept here for
    # documentation and future use if the SDK starts reporting them.
    cache_write_rates: dict = field(default_factory=lambda: {
        "claude-haiku-4.5":  1.25,
        "claude-sonnet-4.5": 3.75,
        "claude-sonnet-4.6": 3.75,
        "claude-sonnet-5":   2.50,
        "claude-opus-4.5":   6.25,
    })
    # Deterministic normalization run by the HARNESS before validation.
    # spring-javaformat:apply rewrites files to the project's required format.
    # Empty string => skip. This is a fixed, known goal — not arbitrary execution.
    pre_validation_command: str = "mvnw.cmd spring-javaformat:apply"
    # Compile check after coding (compile_check.py). Blank => derived from a
    # plain Maven test_command (the goal becomes `compile`); "off" => no check.
    compile_command: str = ""
    # When validation fails, loop back to this phase to fix the code, carrying the
    # failure as feedback. Empty string => don't loop, just halt.
    validation_loopback_phase: str = "coding"
    # Where to loop back when the red build is the TEST code's own fault (it will
    # not COMPILE) rather than a production defect. 'coding' cannot fix this — it
    # may only write src/main — so sending test-compilation failures there burns
    # the retry budget and tempts the model to mutate production code instead.
    test_failure_loopback_phase: str = "unit_testing"
    # GLOBAL cap on how many times any ONE phase may execute in a single run,
    # across every loop type combined.
    #
    # The review / coverage / validation budgets are independent counters that do
    # not see each other, and every loopback resets iterations[phase] to 0. So a
    # phase can re-enter far more often than any single cap suggests: observed in
    # run 31257053514, unit_testing ran SIX times (2 coverage retries + 3
    # validation retries + the original) while each individual counter stayed
    # inside its limit. This is the backstop that makes "it will stop" true
    # regardless of which combination of gates is firing.
    max_phase_runs: int = 3

    # --- feasibility half of the context gate ---
    # How to treat [BLOCKER] lines written by the context phase's feasibility pass.
    #   blocking  -> a classified blocker halts the run (default)
    #   advisory  -> blockers reported, run continues
    #   off       -> feasibility is not assessed at all
    # Only the FEASIBILITY half is affected. [NEEDS CLARIFICATION] always blocks —
    # an ambiguous story can never be guessed into code, regardless of this setting.
    # A (SCOPE_MISMATCH) blocker — the story belongs to another repository —
    # also halts in every mode, off included (backlog #20, scope_gate.py). A
    # story can override it with "**Scope confirmed:** this repository".
    # Non-blocking modes announce themselves on EVERY run: a gate that is quietly
    # switched off is worse than no gate, because the log still looks assured —
    # the same failure mode as a formatter that silently never ran.
    blocker_gate: str = "blocking"

    # --- AC conformance gate ---
    # How to treat the validation phase's per-criterion verdicts.
    #   blocking  -> NOT_MET or an unvalidated criterion halts / loops back
    #   advisory  -> reported, run continues
    #   off       -> the gate does not scan
    # Non-blocking modes announce themselves on every run.
    ac_gate: str = "blocking"
    # Where a NOT_MET criterion sends the work. 'coding' by default: an
    # unimplemented criterion is a production-code gap, not a test gap.
    ac_loopback_phase: str = "coding"
    max_ac_retries: int = 2
    # What an UNVERIFIABLE criterion (no NOT_MET) does under ac_gate: blocking.
    # UNVERIFIABLE means "no evidence", not "wrong code", so by default it never
    # goes to coding: sending it there asks the model to change code without
    # knowing what is wrong, and correct code gets rewritten to satisfy a gate.
    #   test_then_checklist (default) -> "Resolve by: TEST" criteria go to
    #       unit_testing to add a test (production code is frozen there), at most
    #       max_unverifiable_test_retries times; "Resolve by: MANUAL" criteria,
    #       TEST ones when unit_testing is skipped, and anything still
    #       UNVERIFIABLE afterwards go to the PR as a reviewer checklist.
    #   checklist  -> never loop; every UNVERIFIABLE goes to the PR checklist.
    #   loopback   -> legacy: treated like NOT_MET (ac_loopback_phase, then halt).
    # Unset: derived from the legacy halt_on_inconclusive when that key is in
    # config.yaml (true -> loopback, false -> checklist), else the default.
    unverifiable_handling: str = "test_then_checklist"
    max_unverifiable_test_retries: int = 1
    # Legacy switch, kept so existing config files still load. Read only when
    # unverifiable_handling is not set (see above).
    halt_on_inconclusive: bool = True
    # How many times a RED build or failing tests (the build/test gate after
    # unit_testing) is sent back for a fix before halting for a person.
    # Guards against loops burning credits.
    max_build_test_fix_retries: int = 3
    # How many times code that does not COMPILE (the compile check right after
    # coding) is sent back to coding for a fix before halting. These fix runs
    # are not counted against max_phase_runs (backlog #15): they ask "can it be
    # made to compile?", max_phase_runs asks "are the gates converging?".
    max_compile_fix_retries: int = 3
    # --- coverage gate ---
    # If > 0, the harness checks line coverage after tests and fails validation
    # when coverage is below this percent. 0 => coverage gate disabled.
    min_coverage: float = 0.0
    # Coverage scope:
    #   "changed" => gate ONLY on the classes the coding phase wrote this run
    #                (per-change coverage — "did MY change get tested").
    #   "global"  => gate on the whole module (legacy behaviour).
    #   "changed_lines" => only the lines this run added or changed in those
    #                classes (Java/JaCoCo: needs the JaCoCo XML report next to the
    #                CSV - Maven's jacoco:report writes jacoco.xml by default;
    #                jacococli needs --xml). Falls back to "changed" when no XML
    #                is found. Frontend (Istanbul) measures per changed file.
    #                Use it on large existing classes, where "the changed class"
    #                is mostly code the story never touched.
    coverage_scope: str = "changed"
    # On a coverage MISS (tests pass but coverage below threshold), loop back to
    # THIS phase to add more tests. Distinct from validation_loopback_phase, which
    # handles RED tests. Coverage is a test problem => loop to unit_testing.
    coverage_loopback_phase: str = "unit_testing"
    # Max coverage-driven retries before halting for a human (separate budget from
    # max_build_test_fix_retries, which governs red-test loopbacks).
    max_coverage_retries: int = 2
    # Goal that produces the JaCoCo CSV. report binds to prepare-package, so we
    # explicitly invoke jacoco:report after tests. Scoped to the filter if set.
    coverage_command: str = "mvnw.cmd jacoco:report"
    # Where JaCoCo writes the CSV (repo-relative).
    coverage_csv: str = "target/site/jacoco/jacoco.csv"
    # Which metric to gate on: LINE, BRANCH, INSTRUCTION, METHOD.
    coverage_metric: str = "LINE"
    # Where the harness reads the user story from (repo-relative). A file named
    # for the story in the same folder wins: stories/<feature_id>-story.md or
    # stories/<feature_id>.md (see story_source.resolve_story_file). This file
    # is the fallback when no such file exists.
    story_file: str = "stories/current-story.md"
    # Directory the clarification gate scans for the newest context file.
    context_output_dir: str = ".github/story-context-files"
    # ---- selective capability loading ----
    # Master switch: if False, fall back to loading ALL capability files every phase.
    selective_capability: bool = True
    # Which stacks this repo contains. Instruction subfolders NOT in this list are
    # excluded entirely (e.g. a backend-only repo skips angular-frontend/ and
    # mobile-frontend/). Values match the instruction subfolder names. Files
    # directly under instructions/ (not in a stack subfolder) are always considered
    # (these are the cross-cutting guardrails like hipaa, logging-standards).
    # Set to [] or ["*"] to include all stacks.
    repo_stacks: list = field(default_factory=lambda: ["backend"])
    # Glob(s) representing the files each phase is concerned with. An instruction
    # file loads in a phase if its `applyTo` glob intersects the phase's scope.
    # applyTo "**" files are always-on guardrails (load in every phase).
    # Keyed by phase id.
    phase_file_scope: dict = field(default_factory=lambda: {
        # bug_analysis (analysis mode) reads the same code as context; a repo
        # override that does not name it falls back to its context scope
        # (file_scope_for_phase).
        "bug_analysis": ["src/main/java/**", "src/main/**"],
        "context":      ["src/main/java/**", "src/main/**"],
        "prompt_steps": ["src/main/java/**", "src/main/**"],
        "coding":       ["src/main/java/**"],
        "unit_testing": ["src/test/java/**"],
        # Same scope as unit_testing: test-writing standards load for the reviewer
        # of the tests. A repo override without this key falls back to its
        # unit_testing scope (file_scope_for_phase).
        "unit_test_review": ["src/test/java/**"],
        "documentation": ["docs/**"],
        "raise_pr":     [],
    })
    # Which named skills (folder names under .github/skills) load in which phase.
    # Skills have no path scope, so this mapping is explicit.
    phase_skills: dict = field(default_factory=lambda: {
        # One per stack; skill_stacks below keeps only this repo's.
        "repo_instructions": ["build-copilot-instructions-backend",
                              "build-copilot-instructions-angular-frontend",
                              "build-copilot-instructions-mobile-frontend"],
        "context":      ["build-context", "analyze-service"],
        # Analysis mode. Both kinds run the bug_analysis phase; the mode picks
        # the list: bug-analysis (or analysis) -> bug_analysis,
        # story-analysis -> story_analysis. See analysis_skills().
        "bug_analysis": ["analyze-bug"],
        "story_analysis": ["analyze-story"],
        "prompt_steps": ["build-prompt-steps"],
        # analyze-service is deliberately NOT loaded here. It recursively traces
        # downstream API calls — far heavier than a design phase needs, and in run
        # 33167xxxxx it drove 24 exploration tool calls and 228K tokens until the
        # phase ran out of turns without ever writing design.md. build-design does
        # its own bounded read of the code.
        "design":       ["build-design"],
        # Security review per stack (skill_stacks keeps the repo's own):
        # security-review-backend (Java / Spring), security-review-angular
        # (Angular / Ionic). The old name "security-review" still works — see
        # SKILL_ALIASES.
        "coding":       ["security-review-backend", "security-review-angular"],
        # code-review-backend: reuse of existing methods, the changed class's
        # existing patterns, backend standards (OP018-6426 review comments).
        "code_review":  ["security-review-backend", "security-review-angular",
                         "code-review-backend", "review-angular-code"],
        "unit_testing": [],
        # No skill: the production review skills (security/code review) would
        # pull the reviewer of the TESTS back to judging production code.
        "unit_test_review": [],
        "validation":   ["build-validation"],
        # build-contract: the optional contract summary for the next story,
        # used when the change touches contract files (handoff.py).
        "documentation": ["build-contract"],
        # pr-description: the reviewer-facing PR body (why, visuals, reviewer
        # notes, merge risk). The engine appends the Evidence section itself
        # (pr_evidence.py). Not loaded in unit-test mode (sdk_runner).
        "raise_pr":     ["pr-description"],
    })
    # Stack tags for skills, so phase_skills can be filtered by repo_stacks the
    # same way instruction subfolders already are. A skill listed here loads ONLY
    # if one of its stacks is in repo_stacks; a skill NOT listed here is
    # stack-neutral and always loads.
    #
    # Why (run 31252416919): repo_stacks=["backend"] correctly excluded Angular
    # INSTRUCTIONS, but phase_skills was applied verbatim, so review-angular-code
    # — a skill about Angular naming conventions, RxJS and NgRx — was loaded to
    # review a Java WebFlux service. An Angular code-quality rubric pointed at
    # reactive Java is a standing invitation to nitpick style, which is what the
    # reviewer then did.
    skill_stacks: dict = field(default_factory=lambda: {
        "review-angular-code": ["angular-frontend", "ionic", "frontend"],
        "security-review-backend": ["backend", "kotlin"],
        "code-review-backend": ["backend", "kotlin"],
        "security-review-angular": ["angular-frontend", "frontend", "mobile-frontend", "ionic"],
        "build-copilot-instructions-backend": ["backend"],
        "build-copilot-instructions-angular-frontend": ["angular-frontend", "frontend"],
        "build-copilot-instructions-mobile-frontend": ["mobile-frontend", "ionic"],
    })
    # --- code review gate ---
    # Reviewer model. Should DIFFER from the coding model (independent reviewer).
    # If empty, model_for_phase falls back to phase_models/default like any phase.
    # A same-as-coding value is allowed but the harness WARNS (per user choice).
    review_model: str = ""
    # On a review MISS (reviewer reports issues), loop back to this phase.
    review_loopback_phase: str = "coding"
    # Max review-driven retries before halting for a human (independent budget).
    max_review_retries: int = 2
    # --- unit-test review gate (build mode, unit_test_review.py) ---
    # The reviewer of the TESTS this run wrote; review_model is used for it too.
    # Findings loop back to unit_testing, never to coding, within their own
    # budget, so test findings cannot use up the production review's retries.
    max_unit_test_review_retries: int = 2

    # --- SCOPE GATE ---
    # How many times the coding phase may be sent back for CREATING production
    # files the approved plan never listed, before halting for a human. Unplanned
    # EDITS to existing files are only warned about; only new-file creation trips
    # this gate.
    max_scope_retries: int = 2

    # --- MULTI-MODULE MAVEN (backlog #10) ---
    # The hand-written application module (repo-relative dir name). BCBSM services
    # are aggregator repos: root pom + <svc>-application (code) + <svc>-openapi-code
    # (generated). Empty => single-module repo (petclinic) OR auto-detect at load.
    # An explicit value here OVERRIDES auto-detection (escape-hatch for odd repos).
    target_module: str = ""
    # Modules that are generated / must never be hand-edited (repo-relative dirs).
    # Auto-populated at load with every non-application module unless set here.
    generated_module: list = field(default_factory=list)
    # Always-deny write globs — deny WINS over a phase's allowed_writes. Protects
    # generated code even when it sits inside an otherwise-writable module.
    # The generated module(s) are added automatically; these are extra patterns.
    write_exclude: list = field(default_factory=lambda: [
        "**/generated/**",       # generated sources
        "**/*MapperImpl.java",   # MapStruct-generated mapper impls
    ])

    # --- source and test paths (frontend support, backlog B4) ---
    # Where production code and unit tests live, as repo-relative globs. Empty =>
    # preset from repo_stacks (STACK_PATHS below): backend src/main/** and
    # src/test/**; Angular / Ionic src/app/** with specs as src/app/**/*.spec.ts.
    # The coding phase may write source_globs MINUS test_globs; unit_testing may
    # write test_globs only. The same globs drive the dossiers, the prompts, the
    # scope gate and changed-file detection. Module-prefixed like allowed_writes
    # in a multi-module Maven repo.
    source_globs: list = field(default_factory=list)
    test_globs: list = field(default_factory=list)

    # --- phases skipped by config (backlog B5) ---
    # Only "unit_testing" may be skipped. Its build gate still runs (compile +
    # the repo's existing tests + coverage), but the AI writes no tests — for
    # repos without a maintained unit-test suite. Empty => no phase skipped.
    skip_phases: list = field(default_factory=list)
    # "required" (default) or "none": the repo has no unit-test set-up (no test
    # sources, no test libraries). "none" skips unit_testing, turns the coverage
    # gate off, tells the planning/coding/review phases not to write tests, and
    # stops test-framework classes (JUnit, Mockito...) from halting the run as
    # missing external classes. unit_tests_none.py has the details.
    unit_tests: str = "required"

    # --- unit-test mode (unit_test_mode.py) ---
    # Read only by a run started with mode: unit-test. Raw mapping from the
    # service repo's `unit_test:` block; unit_test_mode.settings() applies the
    # defaults and validates it. Keys: scope (repo | packages | classes),
    # packages, classes, exclude, use_default_excludes, min_coverage,
    # coverage_metric, max_classes_per_run, max_phase_runs.
    unit_test: dict = field(default_factory=dict)

    # --- coverage report format (backlog B5) ---
    #   "auto"     => jacoco for backend stacks, istanbul for frontend stacks
    #   "jacoco"   => JaCoCo CSV at coverage_csv (Java)
    #   "istanbul" => Istanbul coverage-summary.json (Karma/Jest json-summary)
    coverage_format: str = "auto"
    # Istanbul json-summary location (repo-relative). Blank => searched for under
    # coverage/ (any depth), outside node_modules.
    coverage_json: str = ""

    # --- which unit tests the build gate runs (backlog B8) ---
    #   "all"     => test_command as written: the whole suite (default)
    #   "changed" => frontend (Karma / ng test) only: run just the spec files this
    #                run wrote or changed, passed to ng test as --include=<file>.
    #                For repos whose existing specs are out of date and do not
    #                compile. The baseline check then runs compile_command (a
    #                build) instead of the test suite. Ignored for backend stacks.
    # test_command may hold {spec_files} to say where the --include list goes;
    # without it the list is appended (after " -- " for npm/yarn test scripts).
    test_scope: str = "all"

    # --- audit branch retention (compliance policy — the SERVICE repo owns this) ---
    # The immutable per-run audit branch (harness-audit/<feature>/<stamp>-<outcome>-<run_id>)
    # is written on every run, success OR halt. Whether it is RETAINED afterwards is
    # a compliance decision, not an engine decision — so it lives here in the service
    # repo's .harness/config.yaml, where the team that owns the repo (and its
    # retention obligations) sets it.
    #   True  (default) -> keep the audit branch. The safe default: for a healthcare
    #                      client the full run trail should persist unless someone
    #                      with retention authority chooses otherwise.
    #   False           -> the workflow deletes the audit branch after pushing it,
    #                      for repos where the run trail is captured elsewhere and
    #                      per-run branches are unwanted clutter.
    # The engine only records this value into run-summary.json; the workflow acts on
    # it. Deleting is never the engine's job (the engine never mutates remote refs).
    retain_audit_branch: bool = True

    # --- where per-run cost comes from ---
    #   "sdk"     (default) -> the Copilot SDK reports each session's usage and
    #             cost directly (session.usage.getMetrics). Per-phase and per-
    #             model, belongs to THIS run only, works on org-billed seats, and
    #             needs no waiting. The billing counter is not read at all.
    #   "account" -> the older method: read the account's AI-credit billing
    #             counter before and after each phase and take the difference.
    #             Works only on personal (user-billed) seats, is skewed by any
    #             concurrent Copilot use on the account, and waits
    #             credit_settle_seconds per phase. Kept for reconciliation.
    # Any other value falls back to "sdk".
    credit_source: str = "sdk"

    # --- per-phase credit settle wait (seconds) — credit_source "account" ONLY ---
    # Ignored under the default credit_source "sdk", which never reads the counter.
    # The metrics layer reads GitHub's AI-credit counter before and after each
    # phase to estimate that phase's cost. That counter LAGS the requests that
    # produced it, so this is how long to wait after a phase finishes before
    # taking the "after" reading.
    #   > 0  -> wait this many seconds, then read (more accurate; the counter has
    #           had time to settle). Default 30.
    #   0    -> read IMMEDIATELY, no wait. Faster runs, but the per-phase figure is
    #           rough — the counter may not have caught up. Per-phase MODEL is still
    #           recorded either way; only the credit accuracy is affected.
    # Runtime cost note: a non-zero value is paid on EVERY phase attempt (loopbacks
    # too), so 30s across nine phases adds ~4.5 min of pure waiting. Lower it, or
    # set 0, on repos where fast runs matter more than per-phase credit precision.
    credit_settle_seconds: int = 30
    # nano-AIU per AI credit, used ONLY to print an ESTIMATED AI-credit figure in
    # the run log (the SDK reports nano-AIU; GitHub bills AI credits and documents
    # no conversion). 1,000,000,000 is an assumption from sample runs - validate
    # it against the organization's Copilot usage report. 0 = no estimate.
    nano_aiu_per_credit: float = 1_000_000_000.0
    # USD per AI credit for the same log estimate. 0.01 is GitHub's published
    # rate (1 AI credit = $0.01 USD); change it if the organization's contract
    # differs. 0 = show credits only.
    usd_per_ai_credit: float = 0.01

    # ---- service knowledge: how answers from earlier stories are reused ----
    # The service repo's own .github/copilot-instructions.md, inlined in every
    # phase and listed in the capability manifest. (The toolkit copy only
    # supplies .github/skills and .github/instructions.)
    load_copilot_instructions: bool = True
    # Approved decisions from earlier stories (written by the documentation
    # phase, approved in the harness PR, merged with the code). Repo-relative
    # globs; loaded into the phases below so a question answered once is not
    # asked again — by the same developer or anyone else.
    knowledge_paths: list = field(default_factory=lambda: ["docs/decisions/*.md"])
    knowledge_phases: list = field(default_factory=lambda: [
        "context", "bug_analysis", "design", "prompt_steps", "validation"])
    # Cap on the inlined knowledge, in characters. Newest files win when over.
    knowledge_max_chars: int = 40_000
    # Create .github/copilot-instructions.md when the repo has none (the
    # repo_instructions phase), and let the documentation phase add the
    # service rules this story established to it.
    manage_copilot_instructions: bool = True
    # Add the harness entries to the service repo's .gitignore on a fresh run
    # when any are missing (.harness/*, !.harness/config.yaml, audit/,
    # metrics/), and fix a whole-folder `.harness/` line. The change ships in
    # the harness PR. false => leave .gitignore alone.
    manage_gitignore: bool = True

    # ---- lessons (lessons.py, memory step 1) ----
    # Record every gate failure and how it was resolved (validated /
    # inconclusive) to metrics/lessons/ on harness-metrics. Write-only: nothing
    # is read back into a prompt and no gate changes. false => record nothing.
    lessons_capture: bool = True
    # Gate names to leave out (e.g. code_review, coverage), or "environment"
    # for config_error + sdk_error.
    lessons_capture_skip: list = field(default_factory=list)

    # ---- contract hand-off between stories in different repos (handoff.py) ----
    # Require the story line "**Requires a new or changed contract from:** None |
    # <upstream repo>" and, when a repo is named, its attached contract file.
    # Checked before any model call. false => not checked.
    dependency_gate: bool = True
    # When the change touches contract files (built-in patterns per stack plus
    # contract_files below), the documentation phase writes a contract for the
    # next story; it is PII-scanned and published to harness-metrics only.
    contract_handoff: bool = True
    # Extra repo-relative globs that form a contract in THIS repo, for layouts
    # the built-in patterns miss (e.g. "src/app/shared/bridge/**"). They are
    # also published with the contract.
    contract_files: list = field(default_factory=list)
    # The repo's OpenAPI / Swagger file(s), repo-relative. None (not set) =
    # auto-detect: any .yml/.yaml/.json outside build/test folders whose content
    # starts an OpenAPI document. [] = this repo has none. The coding phase may
    # edit these files even inside an excluded (generated) module, so an API
    # change and its OpenAPI update ship together (code-first). They are the
    # contract published for a backend story.
    api_spec_files: list | None = None
    # Where the documentation phase records this story's answered questions.
    decisions_dir: str = "docs/decisions"

    # ---- story attachments (see attachments.py) ----
    # Folder holding the story's attachments on the story branch: design
    # screenshots, error logs, requirement documents. {feature_id} is replaced.
    # A missing or empty folder means "no attachments" — nothing changes.
    attachments_dir: str = "stories/{feature_id}"
    # Phases whose model receives the attachments with its prompt.
    # bug_analysis (analysis mode) is always included: the attachments are the
    # bug's evidence. An override that leaves it out still gets it (see load).
    attachment_phases: list = field(default_factory=lambda: [
        "context", "bug_analysis", "design", "prompt_steps", "coding",
        "code_review", "validation"])
    # PII/PHI guard: scan the story and every attachment (text, converted
    # Word/PDF, OCR text of images) before ANY model call, and halt on a match.
    # ON by default. Set false only when the input is known to be mocked test
    # data (the developer still ticks confirm_no_phi on the workflow).
    attachment_pii_scan: bool = True
    # Which identifier types the scan looks for: ssn, dob, phone, email.
    attachment_pii_patterns: list = field(default_factory=lambda: [
        "ssn", "dob", "phone", "email"])
    # Exact values (case-insensitive) that are known-safe and never count as a
    # match, e.g. a team mailbox or a published support number.
    attachment_pii_allow: list = field(default_factory=list)
    # Read text out of images (and images inside Word files) with OCR so the
    # PII scan covers them. Needs Tesseract on the runner (the engine workflow
    # installs it when the story has images). If OCR is on but unavailable, the
    # run halts rather than sending an unscanned image.
    attachment_ocr: bool = True
    # Size limits, checked before any model call.
    attachment_max_file_mb: float = 10.0
    attachment_max_total_mb: float = 25.0
    attachment_max_images: int = 10

    # ---- resume (resume_basis.py) ----
    # A resume of a run that reached coding re-enters at coding with every
    # source file the run changed put back to the base version; context, design
    # and the approved plan are kept. Read from the BASE branch (a resume copies
    # config.yaml from there), so it can be switched off for one resume — e.g.
    # to re-run only unit_testing on code that is fine — by setting it false on
    # the base branch and choosing start_phase.
    discard_code_on_resume: bool = True

    @classmethod
    def load(cls, harness_dir: Path, repo_root: Path | None = None) -> "HarnessConfig":
        p = harness_dir / "config.yaml"
        data = {}
        if p.exists() and yaml is not None:
            try:
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except Exception:
                data = {}
        # repo root holds the pom.xml; .harness/ sits directly under it.
        if repo_root is None:
            repo_root = harness_dir.parent

        cfg = cls(
            test_command=data.get("test_command", cls.test_command),
            test_filter=data.get("test_filter", cls.test_filter),
            test_timeout=int(data.get("test_timeout", cls.test_timeout)),
            phase_timeout=int(data.get("phase_timeout", cls.phase_timeout) or cls.phase_timeout),
            stall_timeout=max(0, int(data.get("stall_timeout", cls.stall_timeout) or 0)),
            phase_timeouts={str(k): int(v) for k, v in (data.get("phase_timeouts") or {}).items()
                            if v is not None},
            reference_repos_max=max(0, int(data.get("reference_repos_max",
                                                    cls.reference_repos_max) or 0)),
            reference_repos_max_analysis=max(0, int(data.get(
                "reference_repos_max_analysis", cls.reference_repos_max_analysis) or 0)),
            repo_list_check=_switch(data.get("repo_list_check"), cls.repo_list_check),
            analysis_max_clarification_rounds=max(0, int(data.get(
                "analysis_max_clarification_rounds",
                cls.analysis_max_clarification_rounds) or 0)),
            model=data.get("model", cls.model),
            phase_models=data.get("phase_models") or {},
            model_rates=data.get("model_rates") or cls().model_rates,
            cache_write_rates=data.get("cache_write_rates") or cls().cache_write_rates,
            pre_validation_command=data.get("pre_validation_command", cls.pre_validation_command),
            compile_command=str(data.get("compile_command", cls.compile_command) or ""),
            validation_loopback_phase=data.get("validation_loopback_phase", cls.validation_loopback_phase),
            test_failure_loopback_phase=data.get("test_failure_loopback_phase", cls.test_failure_loopback_phase),
            max_phase_runs=int(data.get("max_phase_runs", cls.max_phase_runs)),
            blocker_gate=str(data.get("blocker_gate", cls.blocker_gate)).strip().lower(),
            ac_gate=str(data.get("ac_gate", cls.ac_gate)).strip().lower(),
            ac_loopback_phase=data.get("ac_loopback_phase", cls.ac_loopback_phase),
            max_ac_retries=int(data.get("max_ac_retries", cls.max_ac_retries)),
            halt_on_inconclusive=bool(data.get("halt_on_inconclusive", cls.halt_on_inconclusive)),
            unverifiable_handling=_unverifiable_handling(data),
            max_unverifiable_test_retries=int(data.get(
                "max_unverifiable_test_retries", cls.max_unverifiable_test_retries)),
            max_build_test_fix_retries=int(data.get("max_build_test_fix_retries",
                                                    cls.max_build_test_fix_retries)),
            max_compile_fix_retries=int(data.get("max_compile_fix_retries",
                                                 cls.max_compile_fix_retries)),
            min_coverage=float(data.get("min_coverage", cls.min_coverage)),
            coverage_scope=data.get("coverage_scope", cls.coverage_scope),
            coverage_loopback_phase=data.get("coverage_loopback_phase", cls.coverage_loopback_phase),
            max_coverage_retries=int(data.get("max_coverage_retries", cls.max_coverage_retries)),
            coverage_command=data.get("coverage_command", cls.coverage_command),
            coverage_csv=data.get("coverage_csv", cls.coverage_csv),
            coverage_metric=data.get("coverage_metric", cls.coverage_metric),
            story_file=data.get("story_file", cls.story_file),
            context_output_dir=data.get("context_output_dir", cls.context_output_dir),
            selective_capability=bool(data.get("selective_capability", cls.selective_capability)),
            repo_stacks=data.get("repo_stacks") if data.get("repo_stacks") is not None else cls().repo_stacks,
            source_globs=list(data.get("source_globs") or []),
            test_globs=list(data.get("test_globs") or []),
            skip_phases=[str(x).strip() for x in (data.get("skip_phases") or [])
                         if str(x).strip() in SKIPPABLE_PHASES],
            unit_tests=str(data.get("unit_tests") or "required").strip().lower(),
            coverage_format=(str(data.get("coverage_format", "auto")).strip().lower()
                             if str(data.get("coverage_format", "auto")).strip().lower()
                             in ("auto", "jacoco", "istanbul") else "auto"),
            coverage_json=str(data.get("coverage_json") or "").strip(),
            test_scope=(str(data.get("test_scope", "all")).strip().lower()
                        if str(data.get("test_scope", "all")).strip().lower()
                        in ("all", "changed") else "all"),
            phase_file_scope=data.get("phase_file_scope") or cls().phase_file_scope,
            phase_skills=data.get("phase_skills") or cls().phase_skills,
            skill_stacks=data.get("skill_stacks") or cls().skill_stacks,
            review_model=data.get("review_model", cls.review_model),
            review_loopback_phase=data.get("review_loopback_phase", cls.review_loopback_phase),
            max_review_retries=int(data.get("max_review_retries", cls.max_review_retries)),
            max_unit_test_review_retries=int(data.get("max_unit_test_review_retries",
                                                      cls.max_unit_test_review_retries)),
            max_scope_retries=int(data.get("max_scope_retries", cls.max_scope_retries)),
            target_module=data.get("target_module", "") or "",
            generated_module=data.get("generated_module") or [],
            write_exclude=(data.get("write_exclude")
                           if data.get("write_exclude") is not None
                           else cls().write_exclude),
            retain_audit_branch=bool(data.get("retain_audit_branch", cls.retain_audit_branch)),
            credit_settle_seconds=int(data.get("credit_settle_seconds", cls.credit_settle_seconds)),
            nano_aiu_per_credit=float(data.get("nano_aiu_per_credit", cls.nano_aiu_per_credit)),
            usd_per_ai_credit=float(data.get("usd_per_ai_credit", cls.usd_per_ai_credit)),
            load_copilot_instructions=bool(data.get("load_copilot_instructions",
                                                    cls.load_copilot_instructions)),
            knowledge_paths=(data.get("knowledge_paths")
                             if data.get("knowledge_paths") is not None
                             else cls().knowledge_paths),
            knowledge_phases=(data.get("knowledge_phases")
                              if data.get("knowledge_phases") is not None
                              else cls().knowledge_phases),
            knowledge_max_chars=int(data.get("knowledge_max_chars", cls.knowledge_max_chars)),
            discard_code_on_resume=bool(data.get("discard_code_on_resume",
                                                 cls.discard_code_on_resume)),
            manage_copilot_instructions=bool(data.get("manage_copilot_instructions",
                                                      cls.manage_copilot_instructions)),
            manage_gitignore=bool(data.get("manage_gitignore", cls.manage_gitignore)),
            lessons_capture=bool(data.get("lessons_capture", cls.lessons_capture)),
            lessons_capture_skip=[str(x) for x in (data.get("lessons_capture_skip") or [])],
            dependency_gate=bool(data.get("dependency_gate", cls.dependency_gate)),
            contract_handoff=bool(data.get("contract_handoff", cls.contract_handoff)),
            contract_files=[str(x) for x in (data.get("contract_files") or [])],
            api_spec_files=([str(x) for x in data.get("api_spec_files")]
                            if data.get("api_spec_files") is not None else None),
            decisions_dir=str(data.get("decisions_dir", cls.decisions_dir)).strip().strip("/")
                          or cls.decisions_dir,
            attachments_dir=(str(data.get("attachments_dir", cls.attachments_dir)).strip().strip("/")
                             or cls.attachments_dir),
            attachment_phases=(list(data.get("attachment_phases"))
                               if data.get("attachment_phases") is not None
                               else cls().attachment_phases),
            attachment_pii_scan=bool(data.get("attachment_pii_scan", cls.attachment_pii_scan)),
            attachment_pii_patterns=([str(x).strip().lower()
                                      for x in data.get("attachment_pii_patterns")]
                                     if data.get("attachment_pii_patterns") is not None
                                     else cls().attachment_pii_patterns),
            attachment_pii_allow=[str(x) for x in (data.get("attachment_pii_allow") or [])],
            attachment_ocr=bool(data.get("attachment_ocr", cls.attachment_ocr)),
            attachment_max_file_mb=float(data.get("attachment_max_file_mb",
                                                  cls.attachment_max_file_mb)),
            attachment_max_total_mb=float(data.get("attachment_max_total_mb",
                                                   cls.attachment_max_total_mb)),
            attachment_max_images=int(data.get("attachment_max_images",
                                               cls.attachment_max_images)),
            credit_source=(str(data.get("credit_source", cls.credit_source)).strip().lower()
                           if str(data.get("credit_source", cls.credit_source)).strip().lower()
                           in ("sdk", "account") else "sdk"),
        )

        # --- coverage threshold units normalization ---
        # `min_coverage` is compared against a JaCoCo percentage (0-100), but it is
        # natural to write it as a fraction (0.90) in YAML — and doing so silently
        # DISABLES the gate: `85.0 < 0.90` is False, so anything above 0.9% passes.
        # Accept both spellings and normalize to a percentage. A value in (0, 1] is
        # read as a fraction; anything above 1 is already a percentage. (A literal
        # 1% threshold is not a meaningful gate, so the ambiguity costs nothing.)
        if 0 < cfg.min_coverage <= 1.0:
            cfg.min_coverage = cfg.min_coverage * 100.0

        # --- multi-module resolution (backlog #10) ---
        # Precedence: explicit config value > auto-detect from pom.xml > none.
        if not cfg.target_module:
            detected = detect_application_module(repo_root)
            if detected:
                cfg.target_module = detected
        # Populate generated modules (everything that is NOT the app module) unless
        # the config named them explicitly. These become write-excluded.
        if cfg.target_module and not cfg.generated_module:
            cfg.generated_module = detect_generated_modules(repo_root, cfg.target_module)
        # Every generated module dir is an always-deny write path.
        for gm in cfg.generated_module:
            glob = f"{gm}/**"
            if glob not in cfg.write_exclude:
                cfg.write_exclude.append(glob)

        _ut = data.get("unit_test")
        cfg.unit_test = dict(_ut) if isinstance(_ut, dict) else {}

        # Repo root for OpenAPI auto-detection (api_spec_files not set).
        cfg._repo_root = repo_root
        import unit_tests_none as _UTN
        cfg.unit_tests = _UTN.parse(cfg.unit_tests)
        _UTN.apply(cfg)
        if ANALYSIS_PHASE not in cfg.attachment_phases:
            cfg.attachment_phases = list(cfg.attachment_phases) + [ANALYSIS_PHASE]
        return cfg

    def file_scope_for_phase(self, phase_id: str) -> list:
        """Instruction-file scope for a phase. bug_analysis uses the context
        scope when a repo's phase_file_scope override predates analysis mode."""
        scope = (self.phase_file_scope or {}).get(phase_id)
        if scope is None and phase_id == ANALYSIS_PHASE:
            scope = (self.phase_file_scope or {}).get("context")
        if scope is None and phase_id == "unit_test_review":
            # Overrides written before this phase existed: review the tests with
            # the instructions the test author had.
            scope = (self.phase_file_scope or {}).get("unit_testing")
        return list(scope or [])

    # ---------------------------------------------------------------- B4: paths
    def _preset_paths(self) -> tuple:
        """(source_globs, test_globs) for this repo's stacks, before module prefix."""
        stacks = [str(s).strip().lower() for s in (self.repo_stacks or [])] or ["backend"]
        if "*" in stacks:
            stacks = list(STACK_PATHS)
        src, tst = [], []
        for st in stacks:
            ps, pt = STACK_PATHS.get(st, STACK_PATHS["backend"])
            src += [g for g in ps if g not in src]
            tst += [g for g in pt if g not in tst]
        return src, tst

    def source_paths(self) -> tuple:
        """Production-code globs, module-prefixed (multi-module Maven)."""
        src = self.source_globs or self._preset_paths()[0]
        return self.module_writes(src)

    def test_paths(self) -> tuple:
        """Unit-test globs, module-prefixed (multi-module Maven)."""
        tst = self.test_globs or self._preset_paths()[1]
        return self.module_writes(tst)

    def is_test_file(self, rel: str) -> bool:
        from boundaries import _matches
        return any(_matches(rel, g) for g in self.test_paths())

    def is_source_file(self, rel: str) -> bool:
        """Production code: under a source glob and NOT a test file."""
        from boundaries import _matches
        return (any(_matches(rel, g) for g in self.source_paths())
                and not self.is_test_file(rel))

    def code_extensions(self) -> tuple:
        stacks = [str(s).strip().lower() for s in (self.repo_stacks or [])] or ["backend"]
        if "*" in stacks:
            stacks = list(STACK_EXTENSIONS)
        out = []
        for st in stacks:
            for e in STACK_EXTENSIONS.get(st, STACK_EXTENSIONS["backend"]):
                if e not in out:
                    out.append(e)
        return tuple(out)

    def phase_writes(self, phase) -> tuple:
        """A phase's allowed_writes with the Java placeholders replaced by this
        repo's source/test globs, then module-prefixed.

        phases.py keeps "src/main/**" (coding) and "src/test/**" (unit_testing) as
        the canonical tokens, so a backend repo resolves to exactly what it had
        before. A frontend repo gets src/app/** and src/app/**/*.spec.ts."""
        out = []
        for g in phase.allowed_writes:
            if g == "src/main/**":
                out += list(self.source_globs or self._preset_paths()[0])
            elif g == "src/test/**":
                out += list(self.test_globs or self._preset_paths()[1])
            else:
                out.append(g)
        res = self.module_writes(tuple(dict.fromkeys(out)))
        if "src/main/**" in phase.allowed_writes:
            res = tuple(dict.fromkeys(list(res) + self._api_specs()))
        return res

    def _api_specs(self) -> list:
        """OpenAPI files the coding phase may edit (see api_spec_files)."""
        if self.api_spec_files is not None:
            return list(self.api_spec_files)
        cached = getattr(self, "_api_specs_cache", None)
        if cached is None:
            try:
                from handoff import detect_api_specs
                cached = detect_api_specs(self._repo_root) if getattr(self, "_repo_root", None) else []
            except Exception:
                cached = []
            self._api_specs_cache = cached
        return list(cached)

    def phase_exclude(self, phase) -> list:
        """Always-deny globs for a phase: write_exclude, plus the test globs for a
        phase that writes production code (in Angular, specs sit inside src/app,
        so src/app/** alone would let coding write tests)."""
        out = list(self.write_exclude or [])
        # Reference repos sit under .harness/, which some phases may write.
        out.append(".harness/reference-repos/**")
        if "src/main/**" in phase.allowed_writes and "src/test/**" not in phase.allowed_writes:
            for g in self.test_paths():
                if g not in out:
                    out.append(g)
            # The OpenAPI file may sit in an excluded (generated) module:
            # re-include exactly that file for the code-writing phase.
            for spec in self._api_specs():
                if f"!{spec}" not in out:
                    out.append(f"!{spec}")
        return out

    def scoped_tests(self) -> bool:
        """True when the build gate runs only this run's spec files (B8):
        test_scope 'changed' on a frontend (Istanbul) repo."""
        return (str(getattr(self, "test_scope", "all") or "all") == "changed"
                and self.resolved_coverage_format() == "istanbul")

    def resolved_coverage_format(self) -> str:
        if self.coverage_format in ("jacoco", "istanbul"):
            return self.coverage_format
        stacks = {str(s).strip().lower() for s in (self.repo_stacks or [])}
        return "istanbul" if stacks & FRONTEND_STACKS and "backend" not in stacks else "jacoco"

    def module_writes(self, allowed_globs) -> tuple:
        """Rewrite a phase's allowed_writes for a multi-module repo (Option A).

        Only genuinely MODULE-SCOPED globs are prefixed: Java source and build
        output live inside the module that owns them, so src/main/**, src/test/**
        and target/** must become <module>/src/main/** etc.

        Repo-LEVEL artefacts are NOT prefixed. `docs/**` belongs to the repository,
        not to one Maven module — an aggregator repo has a single docs/ tree at the
        root describing the whole service. Prefixing it sent the documentation phase
        looking for <module>/docs/**, so the agent's correct write to docs/<story>.md
        was denied as a boundary violation (observed run 31238791178). The same
        reasoning already keeps .harness/** and .github/** at the root.

        Single-module repos (target_module empty) are unchanged — petclinic still works.
        """
        if not self.target_module:
            return tuple(allowed_globs)
        # Module-scoped ONLY: source trees and build output. Do NOT add repo-level
        # artefact dirs (docs/, .harness/, .github/) here.
        MODULE_RELATIVE = ("src/main/", "src/test/", "src/", "target/")
        out = []
        for g in allowed_globs:
            if any(g.startswith(pfx) for pfx in MODULE_RELATIVE):
                out.append(f"{self.target_module}/{g}")
            else:
                out.append(g)  # docs/**, .harness/**, .github/** stay repo-root-relative
        return tuple(out)

    def resolved_coverage_csv(self, repo_root: Path) -> Path | None:
        """Locate the JaCoCo CSV, module-aware, WITHOUT hardcoding a module name.

        `coverage_csv` is configured module-relative (target/site/jacoco/jacoco.csv)
        because that is where JaCoCo writes it *within a module*. In a single-module
        repo that is also the repo root, so the raw value works. In an aggregator
        repo the real file is <app-module>/target/site/jacoco/jacoco.csv, and reading
        the un-prefixed path finds nothing — the coverage gate then reports
        'unmeasurable' and loops until retries exhaust even though tests are green.

        Resolution order (first hit wins):
          1. the configured path as-is (absolute, or single-module repo root)
          2. the configured path prefixed with the detected application module
          3. the configured path under any <module>/ named in the root pom
          4. a bounded rglob for the configured FILENAME anywhere under the repo,
             preferring the application module, then the shallowest match

        Step 4 is the safety net: it survives an unusual JaCoCo outputDirectory, an
        aggregated report module, or a layout this code has not seen. Returns None
        only when the file genuinely does not exist (JaCoCo not configured/not run),
        which is a real, actionable failure rather than a path bug.
        """
        configured = Path(self.coverage_csv)
        if configured.is_absolute() and configured.is_file():
            return configured

        # 1. as configured, relative to the repo root (single-module case)
        cand = repo_root / configured
        if cand.is_file():
            return cand

        # 2. prefixed with the detected application module
        if self.target_module:
            cand = repo_root / self.target_module / configured
            if cand.is_file():
                return cand

        # 3. any module declared in the root pom (covers a dedicated report module)
        for mod in self._pom_modules(repo_root):
            cand = repo_root / mod / configured
            if cand.is_file():
                return cand

        # 4. last resort: find the file by name, preferring the app module, then
        #    the shallowest path (avoids picking a nested/aggregated duplicate).
        name = configured.name
        try:
            matches = [p for p in repo_root.rglob(name) if p.is_file()]
        except Exception:
            matches = []
        if matches:
            def _rank(p: Path):
                try:
                    rel = p.relative_to(repo_root)
                except Exception:
                    return (2, 99, str(p))
                in_app = (self.target_module
                          and rel.parts and rel.parts[0] == self.target_module)
                return (0 if in_app else 1, len(rel.parts), str(rel))
            return sorted(matches, key=_rank)[0]

        return None

    def coverage_csv_candidates(self, repo_root: Path) -> list:
        """Every JaCoCo CSV the changed-class coverage gate may read: the one
        resolved_coverage_csv() picks first, then every other file with the same
        name in the repo (shallowest first; build output under node_modules or
        .git ignored). A multi-module build - Gradle especially, where there is no
        root pom to name the modules - writes one report per module, and the
        changed class sits in only one of them. Reading only the first match read
        mpa-common's report for a change in mpa-data (OP014-41576, 2026-12-09)."""
        first = self.resolved_coverage_csv(repo_root)
        if first is None:
            return []
        out = [first]
        try:
            more = [p for p in repo_root.rglob(Path(self.coverage_csv).name)
                    if p.is_file() and not ({"node_modules", ".git"} & set(p.parts))]
        except Exception:
            more = []
        def _depth(p: Path):
            try:
                return (len(p.relative_to(repo_root).parts), str(p))
            except Exception:
                return (99, str(p))
        for p in sorted(more, key=_depth):
            if all(p.resolve() != q.resolve() for q in out):
                out.append(p)
        return out

    @staticmethod
    def _pom_modules(repo_root: Path) -> list:
        """<module> entries from the root pom, or [] if none/unreadable."""
        try:
            root_pom = repo_root / "pom.xml"
            if not root_pom.exists():
                return []
            text = root_pom.read_text(encoding="utf-8", errors="replace")
            return [m.strip().strip("/") for m in
                    re.findall(r"<module>\s*([^<]+?)\s*</module>", text) if m.strip()]
        except Exception:
            return []

    @staticmethod
    def source_to_class_key(rel_path: str) -> tuple | None:
        """Map a repo-relative .java source path to (package, ClassName) for CSV
        lookup — module-agnostic.

        JaCoCo's CSV keys rows by PACKAGE + CLASS, not by file path, so the gate has
        to derive the fully-qualified name from the changed-file path. Deriving it by
        a FIXED path depth (e.g. parts[3:] to skip src/main/java) breaks the moment a
        module directory sits in front, which is exactly the multi-module case: the
        derived package comes out wrong and every changed class silently misses in
        the CSV — indistinguishable from 'no coverage data'.

        Anchor on the 'src/main/java' segment positionally instead, so the same code
        works for src/main/java/... and <any-module>/src/main/java/... alike.
        Returns None for paths that are not main Java sources.
        """
        norm = str(rel_path).replace("\\", "/")
        if not norm.endswith(".java"):
            return None
        seg = norm.split("/")
        idx = None
        for i in range(len(seg) - 2):
            if seg[i] == "src" and seg[i + 1] == "main" and seg[i + 2] == "java":
                idx = i + 3
                break
        if idx is None or idx >= len(seg):
            return None
        pkg_parts = seg[idx:-1]
        class_name = seg[-1][:-len(".java")]
        return (".".join(pkg_parts), class_name)

    def skills_for_phase(self, phase_id: str) -> list:
        """Skills configured for a phase, filtered to this repo's stacks.

        A skill tagged in skill_stacks loads only when one of its stacks appears
        in repo_stacks. Untagged skills are stack-neutral and always load. An
        empty repo_stacks, or ["*"], disables filtering (include everything) —
        matching how instruction subfolders already behave.
        """
        skills = self.phase_skills or {}
        if phase_id not in skills and phase_id in _PHASES_ADDED_LATER:
            # A repo's phase_skills override REPLACES the engine default, and
            # overrides written before this phase existed cannot name it. Fall
            # back to the engine default for it rather than load nothing.
            skills = type(self)().phase_skills
        wanted = []
        for name in skills.get(phase_id, []):
            for n in SKILL_ALIASES.get(name, [name]):
                if n not in wanted:
                    wanted.append(n)
        stacks = list(self.repo_stacks or [])
        if not stacks or "*" in stacks:
            return wanted
        allowed = set(stacks)
        out = []
        for name in wanted:
            tags = (self.skill_stacks or {}).get(name)
            if not tags or allowed.intersection(tags):
                out.append(name)
        return out

    def analysis_skills(self, kind: str) -> list:
        """Skills for an analysis run of this kind ('bug' or 'story'):
        phase_skills['bug_analysis'] / phase_skills['story_analysis'] as
        configured (a repo override without the key gets the engine default),
        else — when the configured list is empty — the engine's built-in
        skill (analyze-bug / analyze-story)."""
        k = "story" if (kind or "").strip().lower() == "story" else "bug"
        names = self.skills_for_phase(ANALYSIS_SKILL_KEYS[k])
        return names or list(ANALYSIS_SKILL_DEFAULTS[k])

    def reference_repo_limit(self, mode: str | None) -> int:
        """Most reference repos one run may clone: analysis runs follow a bug
        across services, build runs only read what this repo's change needs."""
        if (mode or "build").strip().lower() == "analysis":
            return int(self.reference_repos_max_analysis)
        return int(self.reference_repos_max)

    def timeout_for_phase(self, phase_id: str) -> int:
        """Seconds the harness waits for a phase's model session:
        phase_timeouts[phase_id] if set (and positive), else phase_timeout."""
        v = (self.phase_timeouts or {}).get(phase_id)
        try:
            v = int(v) if v is not None else 0
        except (TypeError, ValueError):
            v = 0
        return v if v > 0 else int(self.phase_timeout or 300)

    def model_for_phase(self, phase_id: str) -> str:
        """Model for a phase: phase_models[phase_id] if set, else the default.
        For 'code_review', review_model wins when set (independent reviewer).
        For 'unit_test_review': phase_models[unit_test_review] if set, else
        review_model, else the default."""
        if phase_id == "code_review" and self.review_model:
            return self.review_model
        if phase_id == "unit_test_review":
            pm = (self.phase_models or {}).get(phase_id)
            return pm or self.review_model or self.model
        return (self.phase_models or {}).get(phase_id, self.model)

    def review_model_conflict(self, phase_id: str = "code_review") -> bool:
        """True when a reviewer resolves to the SAME model as the phase whose
        work it judges (code_review vs coding, unit_test_review vs
        unit_testing) — an independence smell. Caller warns; not a hard fail."""
        author = "unit_testing" if phase_id == "unit_test_review" else "coding"
        return self.model_for_phase(phase_id) == self.model_for_phase(author)

    def estimate_cost(self, model: str, input_tokens: int, output_tokens: int,
                      cached_tokens: int = 0, cache_write_tokens: int = 0) -> dict:
        """Estimate credits + USD for a phase's token usage. 1 credit = $0.01.

        Usage-based billing (GitHub, from 2026-06-01): every model bills per token.
        There is no zero-cost 'included' tier and no request multipliers.

        Token split:
          - `input_tokens`  : TOTAL prompt tokens (cache reads INCLUDED in this).
          - `cached_tokens` : the cache-read portion of the above; bills at ~10%
                              of the fresh-input rate, so we subtract and reprice.
          - `cache_write_tokens`: Anthropic-only; billed at its own higher rate.

        Returns {credits, usd, included, partial}. `included` is always False and
        is retained so older log entries/readers keep working. `partial` is True
        when a billable component exists for this model but was NOT reported by
        the SDK (so the figure is a known under-estimate).
        """
        rates = (self.model_rates or {}).get(model)
        if not rates:
            # Unknown model -> refuse to guess. A blank beats a wrong number.
            return {"credits": None, "usd": None, "included": False, "partial": False}
        in_rate, cached_rate, out_rate = rates[0], rates[1], rates[2]
        cached = max(int(cached_tokens or 0), 0)
        cwrite = max(int(cache_write_tokens or 0), 0)
        fresh_in = max(int(input_tokens or 0) - cached, 0)

        usd = (fresh_in * in_rate
               + cached * cached_rate
               + int(output_tokens or 0) * out_rate) / 1_000_000.0

        # CACHE-WRITE: reported by the SDK, but deliberately NOT priced.
        #
        # GitHub publishes a separate cache-write rate for Anthropic models
        # ($1.25/1M for Haiku 4.5), so charging it looked correct on paper. It is
        # not, measured against real billing:
        #     run 29174592092 (16 cr billed): excl. cache-write -> 14.5 cr  (91%)
        #     run 29181773991 (27 cr billed): excl. cache-write -> 25.3 cr  (94%)
        #                                     incl. cache-write -> 36.8 cr (136%)
        # Two runs, both accurate when cache-write is excluded, both badly over
        # when it is included. The most likely explanation is that the SDK's
        # cache_write counter is not the billable class GitHub's rate refers to
        # (or those tokens are already inside `input`). Either way: measurement
        # beats inference. We report the count and do not charge for it.
        cw_rate = (self.cache_write_rates or {}).get(model)
        _ = (cw_rate, cache_write_tokens)  # intentionally unused — see above

        # The estimate now runs slightly UNDER actual (~91-94%), so it is a lower
        # bound rather than an upper one.
        partial = False

        return {"credits": usd / 0.01, "usd": usd,
                "included": False, "partial": partial}

    def resolved_test_command(self) -> str:
        """Build the actual command string, applying the targeted filter if set.
        A {spec_files} placeholder (test_scope: changed, B8) is left out here;
        validation.scoped_test_command() fills it."""
        cmd = (self.test_command or "").replace("{spec_files}", "").rstrip()
        if self.test_filter:
            # Maven Surefire targeted run
            return f"{cmd} -Dtest={self.test_filter}"
        return cmd    