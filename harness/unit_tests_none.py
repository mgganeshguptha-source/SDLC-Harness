"""
unit_tests_none.py — a repo with no unit-test set-up (config: unit_tests: none).

WHY
Some repos have no test sources and no test libraries in their build (dx_mpa:
Gradle, JUnit declared only in a generated-stubs module, no Mockito). The
toolkit's backend defaults ask for "JUnit 5 + Mockito" tests on every story, so
the planner lists Mockito as a needed class, the External Classes check finds
no source for it, and the run stops with MANUAL CHANGE REQUIRED — on every
story in that repo (OP014-41576, 2026-12-07). Writing "no unit tests" into each
story is fragile: the toolkit default and the story's own test rows still pull
the other way.

WHAT `unit_tests: none` DOES
  - config: unit_testing joins skip_phases (no AI test writing; its build gate
    still runs when runs_build is true) and the coverage gate is off
    (min_coverage 0): with no tests there is nothing to measure.
  - prompts (context, design, prompt_steps, coding, code_review): the repo has
    no unit-test set-up; this overrides any default test constraint; do not
    write tests, test classes or test dependencies, and do not list
    test-framework classes as needed. Verification is planned as manual checks.
  - External Classes check: rows for test-framework packages are dropped before
    the halt decision, deterministically, and logged — so a planner that still
    lists Mockito does not stop the run.
  - PR Evidence: says no unit tests were written because of this setting.
  - unit-test mode: refused at init — it exists only to write tests.
  - ANALYSIS mode: the bug_analysis phase is told which repos it can see
    (this repo and every cloned reference repo whose .harness/config.yaml is
    committed) are set to none, and writes their regression rows and
    acceptance criteria as manual checks. If the published document still
    asks for automated tests in such a repo, the PR checklist says so.

Default is `unit_tests: required` (today's behaviour).
"""
from __future__ import annotations

import re

NONE = "none"
REQUIRED = "required"
VALUES = (REQUIRED, NONE)

# Packages whose classes exist only for tests. A plan row for one of these is
# never a reason to stop a repo that writes no tests.
TEST_FRAMEWORK_PREFIXES = (
    "org.junit", "junit.", "org.mockito", "org.assertj", "org.hamcrest",
    "org.testng", "reactor.test", "org.springframework.test",
    "org.springframework.boot.test", "io.mockk", "org.easymock", "org.powermock",
    "com.github.tomakehurst.wiremock", "org.testcontainers", "net.bytebuddy",
    "org.skyscreamer.jsonassert", "io.rest-assured", "io.restassured",
    "jasmine", "karma", "@angular/core/testing", "jest", "@testing-library",
)

PROMPT_PHASES = ("context", "design", "prompt_steps", "coding", "code_review")


def parse(value) -> str:
    v = str(value or REQUIRED).strip().lower()
    return v if v in VALUES else REQUIRED


def is_none(cfg) -> bool:
    return parse(getattr(cfg, "unit_tests", REQUIRED)) == NONE


def is_test_framework(name: str) -> bool:
    """True for a class or package name (e.g. 'org.mockito.*', 'Mockito
    (org.mockito)', 'org.junit.jupiter.api.Test') that belongs to a test
    framework."""
    n = (name or "").strip().strip("`").lower()
    for token in re.findall(r"[@\w./-]+", n):
        token = token.rstrip(".*")
        if any(token == p.rstrip(".") or token.startswith(p.rstrip(".") + ".")
               or token.startswith(p.rstrip(".") + "/") for p in TEST_FRAMEWORK_PREFIXES):
            return True
    return n.split(" ")[0] in ("mockito", "junit", "assertj", "hamcrest", "testng")


def split_external(flagged: list) -> tuple:
    """(kept, dropped): External Classes rows, test-framework rows dropped."""
    kept, dropped = [], []
    for c in flagged or []:
        (dropped if is_test_framework(getattr(c, "name", "")) else kept).append(c)
    return kept, dropped


def prompt_block(phase_id: str) -> str:
    if phase_id not in PROMPT_PHASES:
        return ""
    return (
        "REPO TEST SET-UP: NONE (.harness/config.yaml unit_tests: none). This repo "
        "has no unit-test set-up: no test sources and no test libraries in its "
        "build. This overrides any default test constraint from the toolkit, the "
        "instructions or the story (for example 'JUnit 5 + Mockito tests', or "
        "'automated test (to add)' rows). Do not write unit tests, test classes, "
        "test fixtures or test dependencies, and do not list test-framework "
        "classes (JUnit, Mockito, AssertJ, Hamcrest, Reactor Test, Spring Test) "
        "as needed classes. Plan and report verification as manual checks; in "
        "review, do not raise missing unit tests as a finding.\n"
    )


def evidence_line() -> list:
    return ["**Unit tests:** none written — this repo has no unit-test set-up "
            "(`unit_tests: none` in `.harness/config.yaml`). Verify the change with "
            "the story's manual checks before approving.", ""]


def apply(cfg) -> None:
    """Make the config consistent with unit_tests: none (called at load)."""
    if not is_none(cfg):
        return
    sp = list(getattr(cfg, "skip_phases", None) or [])
    if "unit_testing" not in sp:
        sp.append("unit_testing")
    cfg.skip_phases = sp
    cfg.min_coverage = 0.0


# ---------------------------------------------------------------- analysis mode

def setting_in(repo_dir) -> str | None:
    """The unit_tests value in <repo_dir>/.harness/config.yaml: "none",
    "required", or None when there is no config (not set = required, but the
    analysis only acts on an explicit none)."""
    from pathlib import Path
    p = Path(repo_dir) / ".harness" / "config.yaml"
    if not p.is_file():
        return None
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8", errors="replace")) or {}
    except Exception:
        return None
    return parse(data.get("unit_tests")) if isinstance(data, dict) else None


def repos_without_tests(repo_root, this_repo: str | None, reference_repos) -> list:
    """Repos the analysis can see that are set to unit_tests: none: this repo
    (its own config) and each cloned reference repo (its committed config)."""
    import reference_repos as RR
    out = []
    if setting_in(repo_root) == NONE:
        out.append(this_repo or "this repo")
    for r in reference_repos or []:
        name = r.get("repo") if isinstance(r, dict) else None
        if name and setting_in(RR.clone_path(repo_root, name)) == NONE:
            out.append(name)
    return out


def analysis_prompt_block(repos: list) -> str:
    if not repos:
        return ""
    names = ", ".join(repos)
    return (
        f"REPOS WITH NO UNIT-TEST SET-UP: {names} (unit_tests: none in their "
        f".harness/config.yaml). Unit tests cannot be written there. For any "
        f"change in these repos, write the regression scope rows with method "
        f"'Manual check' (never 'Automated test (to add)') and give the steps a "
        f"person follows, and write the acceptance criteria as results a person "
        f"can check by hand. Do not name test classes for them.\n"
    )


def automated_rows_in(doc_text: str) -> bool:
    """True when the document's Regression scope asks for automated tests."""
    import re
    m = re.search(r"(?ims)^#{1,6}\s*\d*\.?\s*Regression scope.*?(?=^#{1,6}\s)", doc_text or "")
    body = m.group(0) if m else ""
    return bool(re.search(r"automated test", body, re.IGNORECASE))


def analysis_pr_line(no_test_repos: list, fix_repos: list, doc_text: str) -> str:
    """A PR checklist line when a fix repo has no test set-up but the document
    still asks for automated tests. '' otherwise."""
    from release_scope import short
    hit = [r for r in fix_repos or [] if short(r) in {short(x) for x in no_test_repos}]
    if not hit or not automated_rows_in(doc_text):
        return ""
    return (f"- [ ] **Test set-up:** {', '.join(f'`{r}`' for r in hit)} is set to "
            f"`unit_tests: none`, but the regression scope still asks for automated "
            f"tests. Change those rows to manual checks before building.\n")
