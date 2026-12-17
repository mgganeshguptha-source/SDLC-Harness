"""
state.py — the harness run state, persisted to .harness/run-state.json.

State is NOT ephemeral chat. A run is resumable: if the machine halts on a human
gate, the human can come back later, and the orchestrator reloads exactly where it
stopped. This is the "pinned state, not vibes" property of a harness.
"""
from __future__ import annotations
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional


@dataclass
class RunState:
    feature_id: str                       # e.g. "PC-1-fullname"
    story: str                            # the user story text
    current_phase: str                    # phase id we are on / paused at
    status: str = "running"               # running | awaiting_approval | halted | done
    # Which phase sequence this run walks (phases.phases_for): "build" (story ->
    # code -> PR) or "analysis" (bug report -> root-cause and impact document ->
    # document-only PR). Set once at init from the workflow's `mode` input.
    mode: str = "build"
    # Analysis mode only: "bug" (analyze-bug) or "story" (analyze-story). Set
    # once at init from the workflow's mode (bug-analysis / story-analysis;
    # plain "analysis" is bug). Older run-state files have no value: bug.
    analysis_kind: str = "bug"
    # Analysis mode: repo-relative path the harness copied the approved-for-
    # review analysis document to (the story folder). The PR step carries
    # exactly this file. None until the analysis gate passes.
    analysis_doc: Optional[str] = None
    # Analysis mode (release_scope.py): the bug report's Release PRs and the
    # files they changed, and the fix files found outside them. Keys: status
    # (not_given | none | resolved), repo, prs [{number, files}], other_repos,
    # files (repo-relative), flagged (files outside the release). Empty in
    # build and unit-test runs.
    release_scope: dict = field(default_factory=dict)
    # Unit-test mode (unit_test_mode.py): what the run is adding tests for and
    # how coverage moved. Keys: requested (the workflow's test_targets text),
    # candidates (count of eligible production files), targets (repo-relative
    # files in THIS batch), coverage_before / coverage_after ({file: pct|None}),
    # remaining (below-target files left for a later run), metric, min_coverage.
    # Empty in build and analysis runs.
    unit_test: dict = field(default_factory=dict)
    # Build mode (coverage_start.py): coverage of the changed lines or classes measured
    # before unit_testing, with the target, so the first pass knows both. Keys:
    # fingerprint, files, target, metric, scope, measured, pct, covered, missed,
    # per_file, note, basis, lines. Empty when the coverage gate is off.
    coverage_start: dict = field(default_factory=dict)
    # Where the story text came from and a hash of it, so a resume can tell
    # whether the developer has edited the story since the run started.
    story_path: Optional[str] = None
    story_sha256: Optional[str] = None
    # Story attachments sent to models (attachments.py): one entry per file
    # actually sent — name, kind, size, sha256, what it was converted from.
    attachments: list = field(default_factory=list)
    # Input guard result for the latest check: confirm_no_phi (the developer's
    # workflow checkbox), who confirmed, whether the PII scan ran, and how many
    # findings (types and locations only — never the values).
    input_guard: dict = field(default_factory=dict)
    # Contract hand-off (handoff.py). dependencies: the story's "Requires a new
    # or changed contract from" line and the upstream contracts attached.
    # contract_output: the contract this run produced for downstream stories
    # (status published | missing | blocked_pii | none).
    dependencies: dict = field(default_factory=dict)
    contract_output: dict = field(default_factory=dict)
    # Other repos the context phase read (reference_repos.py): one entry per
    # repo with repo, branch, commit, source (default/override) and reason.
    reference_repos: list = field(default_factory=list)
    # Every set of questions the context gate halted on, oldest first:
    # {"run_id", "story_sha256", "questions": [...]}. Developers often answer
    # under their own heading without repeating the question, so later phases
    # need the questions to know what each answer answers.
    clarification_log: list = field(default_factory=list)
    completed_phases: list = field(default_factory=list)
    # approvals[phase_id] = "approved" | "rejected"
    approvals: dict = field(default_factory=dict)
    # last human feedback on a rejection, fed back into the phase
    last_feedback: Optional[str] = None
    # per-phase iteration counters (credit guard bookkeeping)
    iterations: dict = field(default_factory=dict)
    # how many times validation has failed and looped back (retry cap bookkeeping)
    validation_attempts: int = 0
    # how many times the per-change coverage gate has failed and looped back to
    # unit_testing (separate cap from test-failure retries).
    coverage_attempts: int = 0
    # repo-relative src/main files the coding phase actually wrote this run. Used
    # by the per-change coverage gate to scope coverage to ONLY the changed classes.
    changed_main_files: list = field(default_factory=list)
    # The story overrode a SCOPE_MISMATCH blocker (scope_gate.py, #20).
    scope_override: str = ""
    # unit_testing wrote no test and gave this reason (tests_written.py, #7).
    no_tests_reason: str = ""
    # --- observability ---
    # WHICH gate stopped the run, from the closed vocabulary in halt_gates.py.
    # Free text here would not aggregate, which is the whole point of recording it.
    halt_gate: Optional[str] = None
    # Free text for an `other` halt only — never a substitute for halt_gate.
    halt_detail: Optional[str] = None
    # Wall-clock seconds per phase, summed across every entry into that phase.
    # Separates model latency from Maven build time, which token counts cannot.
    phase_durations: dict = field(default_factory=dict)
    started_at: Optional[str] = None       # ISO-8601 UTC, set by init
    # GitHub login of whoever triggered the run. LOGIN, never email: logins are
    # already public in the repo, emails are personal data under BCBSM's regime.
    actor: Optional[str] = None
    # Real credits consumed, from the GitHub billing-API delta. None when the
    # billing endpoint was unreadable (org-billed seats) — never guessed.
    credits_actual: Optional[float] = None
    # Paths the write-boundary interlock refused during the LAST phase, so the
    # halt message can name them instead of telling the developer to go and read
    # the log. Reset at the start of every phase.
    denied_writes: list = field(default_factory=list)
    # Where the previous validation loopback sent the work. Used to alternate:
    # if a build failure was sent to one phase and the build is still red, sending
    # it to the same phase again is unlikely to help, and no classifier is
    # reliable enough to be trusted twice in a row.
    last_validation_loopback: str = ""
    # API spec file hashes (repo-relative path -> sha256) taken when a red build
    # is routed to 'coding'. While set, the coding phase may not change those
    # files (contract freeze in a fix loop). Cleared when the build goes green.
    contract_snapshot: dict = field(default_factory=dict)
    # Baseline build check (baseline.py): the result of building the untouched
    # base code before the first AI phase. status pass | tolerated | failed |
    # environment; failing_tests = '<class>#<method>' ids that already failed
    # on the base branch and are ignored at the build gate; base_commit,
    # store_commit, checked_at, reused (taken from harness-metrics, not built).
    # Empty for runs started before the check existed or with runs_build false.
    baseline: dict = field(default_factory=dict)

    # how many times the AC-conformance gate has failed and looped back
    # (independent of the review, validation and coverage budgets).
    ac_attempts: int = 0
    # how many times an UNVERIFIABLE criterion sent work to unit_testing to add
    # a test (unverifiable_handling: test_then_checklist). Separate budget.
    ac_test_attempts: int = 0
    # Validation-only re-run for criteria that came back with NO verdict. A
    # missing verdict means nobody checked, not that the code is wrong, so it
    # never goes to coding. ac_recheck: the ids the next validation pass rules on
    # (empty = all of them); the attempts count is per validation round.
    ac_recheck: list = field(default_factory=list)
    ac_recheck_attempts: int = 0
    # how many times the code-review gate has failed and looped back to coding
    # (independent budget from validation and coverage retries).
    review_attempts: int = 0
    # how many times the unit-test review gate (build mode) has failed and looped
    # back to unit_testing (independent budget, unit_test_review.py).
    unit_test_review_attempts: int = 0
    # how many times the coding phase created production files the plan never
    # approved (scope gate). Bounded, then halt for a human.
    scope_attempts: int = 0
    # how many times the compile check after coding failed and sent coding back
    # (compile_check.py). Bounded by max_compile_fix_retries, then halt.
    compile_attempts: int = 0
    # Which gate last sent work back to coding: "build" (build gate or compile
    # check), "review", "ac", or "" (none). In a "build" loop coding may edit
    # only a limited set of files (fix_scope.py).
    fix_loop: str = ""
    # cumulative token usage across all phases (for credit estimation)
    total_tokens: dict = field(default_factory=dict)
    # per-phase token usage + the model used, in execution order, for the
    # phase-by-phase report (build_context = N tokens, running total, ...).
    phase_token_log: list = field(default_factory=list)
    # per-phase MODEL, one entry per phase ATTEMPT in execution order (loopbacks
    # append a new entry). Recorded before the SDK call, so a phase that errors
    # still records which model it tried. Entry: {"phase": id, "model": name}.
    phase_model_log: list = field(default_factory=list)
    # per-phase CREDIT reading, one entry per phase attempt (loopbacks append).
    # Credits are read from GitHub's billing counter before and after each phase;
    # the delta is an ESTIMATE — the counter is account-level, not per-request, so
    # the figure is valid only if nothing else on the account ran during the phase.
    # `credits_actual` (the run-level before/after delta) stays the authoritative
    # total. Entry:
    #   {"phase": id, "model": name, "credits": float|None,
    #    "before": float|None, "after": float|None, "is_estimate": True}
    # `credits` is None when the counter was unreadable (org-billed seats) —
    # stored cleanly, never guessed. Account-counter fields are only populated
    # when config.credit_source is "account".
    phase_credit_log: list = field(default_factory=list)

    # --- SDK-reported usage (config.credit_source: "sdk", the default) ---
    # Reported by the Copilot SDK per session (one session per phase attempt),
    # so these belong to THIS run alone — correct under concurrency and on
    # org-billed seats. Raw units, exactly as the SDK reports them:
    #   premium cost = premium-request cost, multipliers applied
    #   nano-AIU     = token-priced nano-AI units
    # GitHub bills in AI credits and documents no conversion from either unit,
    # so nothing is converted here. None means "not reported", never "free".
    total_premium_cost: Optional[float] = None
    total_nano_aiu: Optional[float] = None
    # Per ACTUAL model across the run: {model_id: {requests, input, output,
    # cache_read, cache_write, premium_cost, nano_aiu}}. Differs from the
    # configured model under `auto`. Entries from older runs may lack the cache keys.
    model_usage: dict = field(default_factory=dict)
    # "session_metrics" (getMetrics), "event_sum" (per-call fallback),
    # "mixed" (both across phases), or None (nothing reported).
    cost_source: Optional[str] = None

    # --- what this run started from (resume_basis.py) ---
    # The base (story) branch, recorded at init. A resume with a blank `base`
    # uses it; a resume with a different base is refused.
    base_branch: str = ""
    # .harness/config.yaml as the last attempt read it, so a resume can log
    # which settings changed on the base branch since then.
    config_snapshot: dict = field(default_factory=dict)
    # One entry per resume that discarded the run's code:
    #   {"run_id", "base_commit", "restored": n, "deleted": n}
    code_discards: list = field(default_factory=list)

    # --- lessons (lessons.py, memory step 1) ---
    # Gate failures this feature's runs captured and how each was resolved
    # (validated / inconclusive / superseded). Keys: seq, open (unresolved ids),
    # records {id: record}, touched ("<run id>|<lesson id>"), files {run id:
    # file name}. Kept here so a resume can resolve a lesson its halt left open.
    lessons: dict = field(default_factory=dict)

    # ---- persistence ----
    def save(self, harness_dir: Path) -> None:
        p = harness_dir / "run-state.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, harness_dir: Path) -> Optional["RunState"]:
        p = harness_dir / "run-state.json"
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls(**_migrate_unit_test_review(data))


def _migrate_unit_test_review(data: dict) -> dict:
    """Unit-test mode's review phase was called code_review before it became
    unit_test_review. A run-state file saved by the older engine names the old
    phase; rename it everywhere a phase id is a value or key, and carry the
    review loop count over, so an in-flight run resumes on the renamed phase.
    Build and analysis runs are untouched (their code_review is a real phase)."""
    mode = str(data.get("mode") or "").strip().lower().replace("_", "-")
    if mode not in ("unit-test", "unittest"):
        return data
    old, new = "code_review", "unit_test_review"
    if data.get("current_phase") == old:
        data["current_phase"] = new
    if isinstance(data.get("completed_phases"), list):
        data["completed_phases"] = [new if p == old else p for p in data["completed_phases"]]
    for key in ("approvals", "iterations", "phase_durations"):
        d = data.get(key)
        if isinstance(d, dict) and old in d and new not in d:
            d[new] = d.pop(old)
    if data.get("halt_gate") == old:
        data["halt_gate"] = new
    if data.get("review_attempts") and not data.get("unit_test_review_attempts"):
        data["unit_test_review_attempts"] = data.get("review_attempts")
        data["review_attempts"] = 0
    return data


# ---- per-run accounting ----
# run-state.json survives a resume, so phase_token_log and the run-level totals
# accumulate across every GitHub run of a feature. Each log entry is stamped
# with the run that produced it, so reports and metrics can show THIS run alone.

def current_run_id() -> str:
    """The GitHub Actions run id, or "local" outside CI."""
    import os
    return os.environ.get("GITHUB_RUN_ID") or "local"


def run_label(feature_id: str | None) -> str:
    """Human-readable, unique-per-run name:
    <feature>-<actor>-<yyyymmdd>-<HHMMSS><EDT|EST>, in US Eastern time (the
    client's time zone). Used for the run's audit folder and its metrics file.
    The zone abbreviation is part of the name so the repeated hour when
    daylight saving ends is never ambiguous.

    The timestamp comes from HARNESS_RUN_STAMP, which the workflow sets ONCE at
    job start, so every step of a run (autorun writes metrics, collect-audit
    writes the audit folder) produces the same name. Outside CI, or if the
    variable is missing, the current US Eastern time is used. The Actions run id stays
    inside the files (run_id) for traceability to the run page."""
    import os, re
    from datetime import datetime, timezone
    stamp = (os.environ.get("HARNESS_RUN_STAMP") or "").strip()
    if not stamp:
        try:
            from zoneinfo import ZoneInfo
            stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d-%H%M%S%Z")
        except Exception:  # no tz database on this machine
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SUTC")
    actor = os.environ.get("GITHUB_ACTOR") or "local"
    def _clean(v, fb):
        return re.sub(r"[^A-Za-z0-9._-]+", "-", str(v or "")).strip("-") or fb
    return f"{_clean(feature_id, 'nofeature')}-{_clean(actor, 'local')}-{_clean(stamp, 'nostamp')}"


def this_run_entries(run) -> list:
    """phase_token_log entries produced by the current run (entries written
    before run stamping existed have no run_id and count as earlier runs)."""
    rid = current_run_id()
    return [e for e in (getattr(run, "phase_token_log", None) or [])
            if e.get("run_id") == rid]


def sum_entries(entries: list) -> dict:
    """Token and cost totals over phase_token_log entries. A cost stays None
    when no entry reported it, so "not reported" never reads as 0."""
    def _total(key):
        vals = [e.get(key) for e in entries if e.get(key) is not None]
        return sum(vals) if vals else None
    return {
        "input": sum(int(e.get("input_tokens") or 0) for e in entries),
        "output": sum(int(e.get("output_tokens") or 0) for e in entries),
        "cache_read": sum(int(e.get("cached_tokens") or 0) for e in entries),
        "cache_write": sum(int(e.get("cache_write_tokens") or 0) for e in entries),
        "premium_cost": _total("premium_cost"),
        "nano_aiu": _total("nano_aiu"),
    }
