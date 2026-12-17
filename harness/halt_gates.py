"""
halt_gates.py — the closed vocabulary for WHY a run stopped.

WHY THIS IS A FIXED SET AND NOT FREE TEXT
Free-text halt reasons do not aggregate. "review failed", "code review retries
exhausted" and "review gate" are one event stored three ways, and every query
then needs a normalisation step written by hand, retroactively, against records
whose original meaning has to be guessed at. The information needed to
disambiguate them is gone by the time anyone wants the number.

A closed set costs one line per gate at the point it halts — the gate already
knows which one it is — and makes halt_gate groupable, which is the entire
reason to record it.

THE SPLIT THAT MATTERS MOST
INFRA gates (sdk_error, config_error) are OUR problems: expired tokens, a missing
Maven wrapper, network. Every other value is the harness working correctly and
refusing to ship something. Without that distinction, "40% of runs halted" reads
as a broken pipeline when it may be 35% good gates and 5% expired tokens — two
findings that call for opposite responses.

ADDING A VALUE
Add it here, bump schema_version in the metrics record. The constraint is only
that the set is closed AT WRITE TIME; it is not frozen forever. `OTHER` exists so
an unmapped halt is visible in the data as a missing value rather than silently
polluting an existing one.
"""
from __future__ import annotations

# --- gates that stopped the run because the WORK is not acceptable ---
CLARIFICATION = "clarification"      # open [NEEDS CLARIFICATION] in context.md
FEASIBILITY = "feasibility"          # classified [BLOCKER]; this repo cannot build it
WRITE_BOUNDARY = "write_boundary"    # a phase wrote outside its allowed paths
SCOPE = "scope"                      # unplanned or duplicate class
CODE_REVIEW = "code_review"          # reviewer verdict, retries exhausted
UNIT_TEST_REVIEW = "unit_test_review"  # test reviewer verdict, retries exhausted
COVERAGE = "coverage"                # below the coverage bar after retries
TEST_BUILD = "test_build"            # compilation or test failure after retries
AC_CONFORMANCE = "ac_conformance"    # acceptance criteria NOT_MET after retries
ARTIFACT_MISSING = "artifact_missing"  # a phase produced no required artifact
ITERATION_CAP = "iteration_cap"      # a phase burned its model-turn budget
PHASE_RUN_CAP = "phase_run_cap"      # one phase re-entered past the global cap
NO_TESTS = "no_tests"                # unit_testing wrote no test, twice (#7)
# A phase DECLARED it needs a change it is not permitted to make — a new
# dependency in pom.xml, a build-config edit — and stopped rather than working
# around it. Distinct from write_boundary: nothing was breached, the phase asked.
MANUAL_CHANGE_REQUIRED = "manual_change_required"
# The story or an attachment failed the input guard before any model call:
# possible PII/PHI found, the developer did not confirm the input is free of it,
# or an attachment the harness cannot send (unsupported type, too large, a
# scanned PDF, OCR unavailable). Nothing was sent to a model.
INPUT_GUARD = "input_guard"
# The story has no (or an unfilled) "**Requires a new or changed contract
# from:**" line. Mandatory in every story; None is a valid value.
DEPENDENCIES_MISSING = "dependencies_missing"
# The story names an upstream repo but its contract file is not attached, or
# the attached contract was produced by a different repo (handoff.py).
CONTRACT_MISSING = "contract_missing"
# The context phase asked for a repo that could not be used: not in
# .harness/repo_list.yaml, over the limit, or the clone failed.
REFERENCE_REPO = "reference_repo"
# Analysis mode: the bug report names release pull requests, and either one of
# them could not be read, or the analysis did not list the files its fix
# changes, so the fix cannot be checked against the release (release_scope.py).
RELEASE_SCOPE = "release_scope"

# The untouched base code does not build with the repo's test_command, before
# any AI phase ran (baseline.py). Not the story's fault and not our plumbing:
# the developer fixes the base branch and starts a fresh run.
BASELINE_BUILD = "baseline_build"

# --- gates that stopped the run because OUR PLUMBING failed ---
SDK_ERROR = "sdk_error"              # auth, network, Copilot CLI
CONFIG_ERROR = "config_error"        # bad config, missing wrapper, bad paths

# --- escape hatch ---
OTHER = "other"                      # unmapped; halt_detail carries the text

HALT_GATES = frozenset({
    CLARIFICATION, FEASIBILITY, WRITE_BOUNDARY, SCOPE, CODE_REVIEW, UNIT_TEST_REVIEW,
    COVERAGE, TEST_BUILD, AC_CONFORMANCE, ARTIFACT_MISSING, ITERATION_CAP,
    PHASE_RUN_CAP, NO_TESTS, MANUAL_CHANGE_REQUIRED, INPUT_GUARD, DEPENDENCIES_MISSING,
    CONTRACT_MISSING, REFERENCE_REPO, RELEASE_SCOPE, BASELINE_BUILD, SDK_ERROR, CONFIG_ERROR,
    OTHER,
})

# Halts caused by our own plumbing rather than by the work being unacceptable.
# Report these separately: they are a reliability problem, not a quality signal.
INFRA_GATES = frozenset({SDK_ERROR, CONFIG_ERROR})

# Human-readable labels for logs and reports.
LABELS = {
    CLARIFICATION: "Story ambiguous — clarification needed",
    FEASIBILITY: "Not feasible in this repository",
    WRITE_BOUNDARY: "Phase wrote outside its allowed paths",
    SCOPE: "Unplanned or duplicate code",
    CODE_REVIEW: "Code review requested changes",
    UNIT_TEST_REVIEW: "Unit test review requested changes",
    COVERAGE: "Coverage below the required bar",
    TEST_BUILD: "Tests failed to build or pass",
    AC_CONFORMANCE: "Acceptance criteria not met, or not checked",
    ARTIFACT_MISSING: "Phase produced no artifact",
    ITERATION_CAP: "Phase exhausted its turn budget",
    PHASE_RUN_CAP: "Phase re-entered too many times",
    NO_TESTS: "Test phase wrote no test and gave no reason",
    MANUAL_CHANGE_REQUIRED: "A human must make a change the harness cannot",
    INPUT_GUARD: "Story or attachment blocked by the input guard (PII/PHI, type, size)",
    DEPENDENCIES_MISSING: "Story has no 'Requires a new or changed contract from' line",
    CONTRACT_MISSING: "Upstream contract not attached (or wrong one attached)",
    REFERENCE_REPO: "Reference repo not listed, over the limit, or not cloned",
    RELEASE_SCOPE: "Release PRs unreadable, or the fix's files not listed",
    BASELINE_BUILD: "Base branch does not build (before any harness change)",
    SDK_ERROR: "Infrastructure or authentication failure",
    CONFIG_ERROR: "Configuration error",
    OTHER: "Unclassified halt",
}


def is_valid(gate: str | None) -> bool:
    return gate is None or gate in HALT_GATES


def is_infra(gate: str | None) -> bool:
    """True when the halt was our plumbing, not the work."""
    return gate in INFRA_GATES


def normalize(gate: str | None) -> str | None:
    """Coerce an unknown value to OTHER so it shows up as a gap in the data
    rather than as a new, uncountable category."""
    if gate is None:
        return None
    g = str(gate).strip().lower().replace("-", "_").replace(" ", "_")
    return g if g in HALT_GATES else OTHER


# Exit codes the state machine treats as halting, mapped to gates. Kept here
# rather than in contracts.py so the vocabulary lives in one file.
_EXIT_NAME_TO_GATE = {
    "BOUNDARY_VIOLATION": WRITE_BOUNDARY,
    "SCOPE_VIOLATION": SCOPE,
    "FIX_SCOPE_VIOLATION": SCOPE,
    "ITERATION_CAP": ITERATION_CAP,
    "VALIDATION_FAILED": TEST_BUILD,
    "ARTIFACT_MISSING": ARTIFACT_MISSING,
    "SDK_ERROR": SDK_ERROR,
    "CONFIG_ERROR": CONFIG_ERROR,
    "NEEDS_CLARIFICATION": CLARIFICATION,
}


def from_exit_code(code) -> str:
    """Map an ExitCode to its gate, by NAME rather than by value.

    Matching on the enum's name keeps this stable if the numeric values are ever
    renumbered — the label is what carries the meaning. An unmapped code returns
    OTHER, so a new exit code shows up in the data as an unclassified halt rather
    than being silently attributed to an existing gate.
    """
    name = getattr(code, "name", None) or str(code)
    return _EXIT_NAME_TO_GATE.get(str(name).upper(), OTHER)
