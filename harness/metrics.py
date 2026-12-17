"""
metrics.py — one metrics record per run.

WHY ONE FILE PER RUN, NOT ONE SHARED JSONL
A single appended file is the obvious design and the wrong one here: two runs
finishing at once both fetch, append and push, and the second conflicts. Writing
to a unique path per run means no two runs ever touch the same file, so git
merges them cleanly with no locking and no retry logic.

Aggregation is unaffected — `cat metrics/**/*.json | jq -s` gives the same JSONL
you would have had, and pandas reads the directory just as happily. The
concurrency problem simply never arises.

    metrics/2026/08/BOOK-1-jdoe-20260814-093012.json

Date-partitioned so a repo with thousands of runs does not end up with one
directory holding all of them.

WRITTEN ONCE, AT THE END
The record is written after the run finishes, `if: always()`, so halted runs are
captured too — those are the interesting ones. Building it incrementally per
phase would leave a partial, misleading record whenever a run crashed, and
RunState already holds everything needed at the end.

FLAT SCHEMA, DELIBERATELY
No nesting: `tokens_coding`, not `tokens: {coding: ...}`. Flat fields map
straight to columns when this eventually moves to a table, and `jq` queries stay
one-liners. Every record carries schema_version because fields WILL be added, and
a loader needs to tell an old record from a new one rather than guess.

WHAT IS DELIBERATELY ABSENT
No story text, no acceptance-criteria text, no code, no file paths, no email
addresses. Ids and counts only. At BCBSM a metrics file containing story bodies
is a PHI/PII question, and the boundary is far cheaper to draw now than to
retrofit across records already written.

The developer identity captured is the GitHub LOGIN, never the email: logins are
already public in the repository, emails are personal data.

A NOTE ON THE ACTOR FIELD
Recording who triggered a run makes cohort analysis possible — did onboarding
help, is a team converging. It also makes it trivially possible to rank
individuals by halt rate, which would be a misuse: a high halt rate usually means
hard stories or a thin repo, not a weak developer, and once people believe they
are measured on it they will write stories that please the gate rather than
stories that are correct.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

# v3: SDK-reported usage — premium_cost_* / nano_aiu_* per phase, per run and
# per actual model, credit_source, cost_reported_by; model_<phase> now names the
# model the SDK reports as actually used (the configured one as fallback).
# v4: story_path / story_sha256, clarification_items (question texts),
# decisions_available (approved decision files the run could reuse).
# v5: confirm_no_phi (workflow checkbox), input_guard (PII scan summary, no
# values), attachments (name/kind/size/sha256 of files sent to models).
# v6: dependencies (the story's contract line + upstream contracts attached),
# contract_output (contract produced for downstream stories: status, file).
# v7: reference_repos (other repos the context phase read: repo, branch, commit).
# v8: mode (build | analysis) and analysis_doc (the document an analysis run
# published for review). Records written before v8 are build runs.
# v9: baseline_status / baseline_failing_tests / baseline_reused (baseline.py)
# and the baseline_build halt gate.
# v10: mode may be "unit-test"; unit_test_targets / unit_test_remaining /
# unit_test_min_coverage / unit_test_metric / unit_test_coverage_before /
# unit_test_coverage_after (unit_test_mode.metrics_fields) on those runs only.
# v11: already-failing tests (failing_tests.metrics_fields): baseline_failing_edited
# (build and unit-test runs with a baseline), unit_test_failing_in_scope /
# unit_test_repair_failing / unit_test_failing_repaired / unit_test_failing_restored
# (unit-test runs).
# v12: model_stalls (model requests that never returned, stall_guard.py) and
# compile_fix_runs (compile-fix runs of coding, not counted in max_phase_runs).
# v13: release_scope_status / release_scope_prs / release_scope_flagged / fix_repos
# (analysis mode, release_scope.py) and the release_scope halt gate.
# v14: loopback_unit_test_review (build mode, unit_test_review.py) and the
# unit_test_review halt gate.
# v15: per-model cache tokens — usage_<model>_cache_read / usage_<model>_cache_write
# — and the run-level tokens_cache_write. Lets a run's nano-AIU be checked per
# model against GitHub's per-token prices. cache_read is part of input, not extra.
# v16: estimated cost — est_ai_credits_total / est_usd_total, plus the rates
# used (est_nano_aiu_per_credit / est_usd_per_ai_credit), so a reader never has
# to guess which repo config produced the figure. ESTIMATES (see _cost_estimate).
# v17: analysis_kind (bug | story) on analysis-mode runs, null otherwise. Before
# v17 a bug analysis and a story analysis were indistinguishable in the record.
# v18: ac_recheck_runs — validation repeated for criteria with no verdict (not a
# loop to coding; loopback_ac counts only NOT_MET from v18 on).
SCHEMA_VERSION = 18

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(part: str, fallback: str = "unknown") -> str:
    """Make a value safe for a filename without silently colliding."""
    cleaned = _SAFE.sub("-", str(part or "")).strip("-")
    return cleaned or fallback


def _env(*names: str) -> str | None:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration_sec(started_at: str | None) -> float | None:
    if not started_at:
        return None
    try:
        t0 = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - t0).total_seconds(), 1)
    except Exception:
        return None


def _phase_sequence(run) -> str:
    """Phases in the order they ran, repeats included.

    Kept as a flat comma string rather than a list: it stays one column in a
    table later, and the loopbacks are readable straight from it — a sequence
    ending "coding,code_review,coding,code_review" tells the whole story.
    """
    seq = list(getattr(run, "phase_history", None) or run.completed_phases or [])
    cur = getattr(run, "current_phase", None)
    if cur and (not seq or seq[-1] != cur):
        seq.append(cur)
    return ",".join(seq)


def _cost_estimate(nano_aiu, cfg) -> dict:
    """ESTIMATED AI credits and USD for this run, with the rates that produced them.

    Same arithmetic and rates as the run log's "ESTIMATED AI CREDITS" banner
    (run._credit_estimate_lines): nano-AIU / nano_aiu_per_credit = credits, and
    credits x usd_per_ai_credit = USD. The nano-AIU-to-credit rate is inferred
    from sample runs, not documented by GitHub, so these are estimates to be
    reconciled against the organization's billing report before quoting.

    Every value is null rather than 0 when it cannot be computed (no nano-AIU
    reported, or a rate of 0 / unusable), so a missing figure never reads as free.
    """
    npc = getattr(cfg, "nano_aiu_per_credit", 1e9) if cfg is not None else 1e9
    upc = getattr(cfg, "usd_per_ai_credit", 0.01) if cfg is not None else 0.01
    try:
        npc = float(npc)
    except (TypeError, ValueError):
        npc = 0.0
    try:
        upc = float(upc)
    except (TypeError, ValueError):
        upc = 0.0
    credits = usd = None
    if npc > 0 and isinstance(nano_aiu, (int, float)) and not isinstance(nano_aiu, bool):
        credits = round(float(nano_aiu) / npc, 4)
        if upc > 0:
            usd = round(credits * upc, 4)
    return {
        "est_ai_credits_total": credits,
        "est_usd_total": usd,
        "est_nano_aiu_per_credit": npc if npc > 0 else None,
        "est_usd_per_ai_credit": upc if upc > 0 else None,
    }


def build_record(run, repo_root: Path, cfg=None, log=print) -> dict:
    """Assemble the metrics record from RunState plus the run's artifacts.

    Every lookup is defensive: a metrics record must never be the reason a run
    fails, so a missing field becomes null rather than an exception.
    """
    # run-state.json survives a resume, so the run-level totals cover every run
    # of the feature. A metrics record is ONE run: sum this run's entries only,
    # and carry the cumulative figure separately.
    from state import this_run_entries, sum_entries
    this_run = this_run_entries(run)
    t = sum_entries(this_run)
    cumulative = dict(getattr(run, "total_tokens", None) or {})
    durations = dict(getattr(run, "phase_durations", None) or {})

    rec = {
        "schema_version": SCHEMA_VERSION,

        # --- identity ---
        "run_id": _env("GITHUB_RUN_ID") or "local",
        "feature_id": getattr(run, "feature_id", None),
        "mode": getattr(run, "mode", None) or "build",
        # bug | story on analysis runs (schema 17), null for build and unit-test.
        "analysis_kind": ((str(getattr(run, "analysis_kind", None) or "bug").lower())
                          if (getattr(run, "mode", None) or "") == "analysis" else None),
        "analysis_doc": getattr(run, "analysis_doc", None),
        "repo": _env("GITHUB_REPOSITORY"),
        "actor": getattr(run, "actor", None) or _env("GITHUB_ACTOR"),
        "engine_ref": _env("HARNESS_ENGINE_REF"),
        "toolkit_ref": _env("HARNESS_TOOLKIT_REF"),

        # --- timing ---
        "started_at": getattr(run, "started_at", None),
        "finished_at": _iso_now(),
        "duration_sec": _duration_sec(getattr(run, "started_at", None)),

        # --- outcome ---
        "status": getattr(run, "status", None),
        "halt_gate": getattr(run, "halt_gate", None),
        "halt_detail": getattr(run, "halt_detail", None),
        "halt_phase": (getattr(run, "current_phase", None)
                       if getattr(run, "status", None) != "done" else None),
        "resumed": bool(_env("HARNESS_RESUMED") == "true"),
        # Which revision of the story this run used — a clarification halt on
        # the same hash as the previous run means nobody answered the questions.
        "story_path": getattr(run, "story_path", None),
        "story_sha256": getattr(run, "story_sha256", None),

        # --- input guard (schema 5) ---
        # The developer's confirm_no_phi checkbox, whether the PII scan ran, and
        # how many findings (types only — never values). Attachments: what was
        # sent to models, by name, kind, size and hash.
        "confirm_no_phi": (_env("HARNESS_CONFIRM_NO_PHI") == "true"
                           if _env("HARNESS_CONFIRM_NO_PHI") is not None else None),
        "input_guard": dict(getattr(run, "input_guard", None) or {}) or None,
        "attachments": list(getattr(run, "attachments", None) or []),

        # --- contract hand-off (schema 6) ---
        "dependencies": dict(getattr(run, "dependencies", None) or {}) or None,
        "contract_output": dict(getattr(run, "contract_output", None) or {}) or None,

        # --- baseline build check (schema 9) ---
        # pass | tolerated | failed | environment, or null when the check did
        # not run (runs_build false, analysis mode, older runs). Count only —
        # test names stay in the run's audit folder.
        "baseline_status": (getattr(run, "baseline", None) or {}).get("status"),
        "baseline_failing_tests": (
            len((getattr(run, "baseline", None) or {}).get("failing_tests") or [])
            if (getattr(run, "baseline", None) or {}).get("status") else None),
        "baseline_reused": (getattr(run, "baseline", None) or {}).get("reused"),

        # --- reference repos (schema 7) ---
        "reference_repos": list(getattr(run, "reference_repos", None) or []),

        # --- flow ---
        "phases_run": len(getattr(run, "completed_phases", None) or []),
        "phase_seq": _phase_sequence(run),
        # Model requests that never returned and were retried / gave up (B9).
        "model_stalls": _stall_count(run),
        # Compile-fix runs of coding (not counted against max_phase_runs, #15).
        "compile_fix_runs": int(getattr(run, "compile_attempts", 0) or 0),
        "loopback_review": getattr(run, "review_attempts", 0),
        "loopback_unit_test_review": getattr(run, "unit_test_review_attempts", 0),
        "loopback_coverage": getattr(run, "coverage_attempts", 0),
        "loopback_validation": getattr(run, "validation_attempts", 0),
        "loopback_scope": getattr(run, "scope_attempts", 0),
        "loopback_ac": getattr(run, "ac_attempts", 0),
        "ac_recheck_runs": getattr(run, "ac_recheck_attempts", 0),

        # --- cost ---
        # credit_source says which method produced the cost fields below:
        #   "sdk"     -> premium_cost_* / nano_aiu_* (SDK-reported, raw units)
        #   "account" -> credits_actual / credits_<phase> (billing-counter delta)
        "credit_source": (str(getattr(cfg, "credit_source", "sdk") or "sdk").lower()
                          if cfg is not None else None),
        "cost_reported_by": getattr(run, "cost_source", None),
        "premium_cost_total": t["premium_cost"],
        "nano_aiu_total": t["nano_aiu"],
        "credits_actual": getattr(run, "credits_actual", None),
        "tokens_total": t["input"] + t["output"],
        "tokens_input": t["input"],
        "tokens_output": t["output"],
        "tokens_cache_read": t["cache_read"],
        "tokens_cache_write": t["cache_write"],
        "tokens_total_all_runs": (cumulative.get("input", 0) or 0)
                                 + (cumulative.get("output", 0) or 0),
    }

    # --- estimated cost (schema 16) ---
    # This run's nano-AIU converted with the repo's configured rates. Estimates,
    # labelled as such; the rates travel with the figure.
    rec.update(_cost_estimate(rec.get("nano_aiu_total"), cfg))

    # Per-phase tokens and durations, flattened.
    for entry in this_run:
        pid = entry.get("phase")
        if pid:
            key = f"tokens_{pid}"
            rec[key] = rec.get(key, 0) + int(entry.get("phase_tokens") or 0)
    for pid, secs in durations.items():
        rec[f"dur_{pid}"] = secs

    # Per-phase MODEL and CREDITS (schema v2). model_<phase> is the model that ran
    # the phase; credits_<phase> is the estimated credit cost SUMMED across every
    # attempt of that phase (loopbacks add up). Credits are an estimate — the
    # account-level counter is not per-request — so credits_actual stays the
    # authoritative total. A phase whose credit reads were all unreadable
    # (org-billed seats, or per-phase reads disabled) emits NO credits_<phase>
    # key at all, rather than a 0 that would understate cost. On a loopback the
    # model can differ per attempt; the LAST attempt's model wins the model_<phase>
    # slot (it is the one that produced the phase's final output).
    _credit_sums: dict = {}
    _credit_seen: dict = {}
    for entry in (getattr(run, "phase_credit_log", None) or []):
        pid = entry.get("phase")
        if not pid:
            continue
        model = entry.get("model")
        if model:
            rec[f"model_{pid}"] = model      # last attempt wins
        c = entry.get("credits")
        if c is not None:
            _credit_sums[pid] = round(_credit_sums.get(pid, 0.0) + float(c), 4)
            _credit_seen[pid] = True
    for pid, total in _credit_sums.items():
        if _credit_seen.get(pid):
            rec[f"credits_{pid}"] = total

    # SDK-reported cost per phase (schema v3), summed across every attempt of
    # the phase so a loopback's cost is included. Like credits_<phase>, a phase
    # with no reported figure emits NO key rather than a misleading 0.
    _pc: dict = {}
    _na: dict = {}
    for entry in (getattr(run, "phase_credit_log", None) or []):
        pid = entry.get("phase")
        if not pid:
            continue
        if isinstance(entry.get("premium_cost"), (int, float)):
            _pc[pid] = round(_pc.get(pid, 0.0) + float(entry["premium_cost"]), 6)
        if isinstance(entry.get("nano_aiu"), (int, float)):
            _na[pid] = _na.get(pid, 0.0) + float(entry["nano_aiu"])
    for pid, v in _pc.items():
        rec[f"premium_cost_{pid}"] = v
    for pid, v in _na.items():
        rec[f"nano_aiu_{pid}"] = v

    # Per ACTUAL model across the run, flattened: usage_<model>_<metric>. The
    # model id is made key-safe (gpt-5.4-mini -> gpt-5.4-mini; anything outside
    # [A-Za-z0-9._-] becomes '_'). models_used lists them for easy filtering.
    _mu = dict(getattr(run, "model_usage", None) or {})
    rec["models_used"] = ",".join(sorted(_mu)) or None
    for mid, m in _mu.items():
        key = _SAFE.sub("_", str(mid))
        for metric in ("requests", "input", "output", "cache_read", "cache_write",
                       "premium_cost", "nano_aiu"):
            v = m.get(metric)
            if isinstance(v, (int, float)):
                rec[f"usage_{key}_{metric}"] = v

    try:
        from unit_test_mode import metrics_fields
        rec.update(metrics_fields(run))
    except Exception:
        pass
    try:
        from failing_tests import metrics_fields as _ft_fields
        rec.update(_ft_fields(run))
    except Exception:
        pass
    if (getattr(run, "mode", None) or "") == "analysis":
        try:
            from release_scope import metrics_fields as _rs_fields
            rec.update(_rs_fields(run))
        except Exception:
            pass

    _add_context_metrics(rec, repo_root, cfg, log)
    _add_validation_metrics(rec, repo_root, log)
    return rec


def _add_context_metrics(rec: dict, repo_root: Path, cfg, log) -> None:
    """Quality score, feasibility, design trigger, AC and clarification counts."""
    rec.update({"quality_score": None, "feasibility": None, "design_required": None,
                "ac_total": None, "ac_assumed": None, "clarifications": None,
                "clarification_items": None, "blockers": None,
                "decisions_available": None})
    # How many approved decision files the service had for this run to reuse.
    try:
        n = set()
        for pattern in (getattr(cfg, "knowledge_paths", None) or []):
            n.update(f.resolve() for f in repo_root.glob(str(pattern).lstrip("/"))
                     if f.is_file())
        rec["decisions_available"] = len(n)
    except Exception:
        pass
    try:
        from clarification import scan_context
        out_dir = getattr(cfg, "context_output_dir", ".github/story-context-files")
        cr = scan_context(repo_root, out_dir)
        rec["feasibility"] = cr.verdict
        rec["design_required"] = cr.design_required
        rec["clarifications"] = len(cr.items)
        # The question texts, so the report can spot a question asked again —
        # in the same story or in another one. Capped to keep records small.
        rec["clarification_items"] = [i[:300] for i in cr.items[:20]] or None
        rec["blockers"] = len(cr.blockers)

        d = repo_root / out_dir
        files = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if files:
            text = files[0].read_text(encoding="utf-8", errors="replace")
            m = re.search(r"\*\*Total\*\*\s*\|\s*\*\*(\d+)\s*/\s*(\d+)\*\*", text)
            if m:
                # Normalised to a percentage so the number stays comparable if the
                # number of scoring dimensions ever changes.
                rec["quality_score"] = round(
                    100 * int(m.group(1)) / max(int(m.group(2)), 1))
            ids = set(re.findall(r"^[\s\-\*>\u2022]*\**\s*(AC-[0-9]+(?:\.[0-9]+)*)\s*:",
                                 text, re.MULTILINE))
            rec["ac_total"] = len(ids) or None
            rec["ac_assumed"] = len(re.findall(r"\[ASSUMED\]", text)) or 0
    except Exception as e:
        log(f"  [metrics] context metrics unavailable ({type(e).__name__})")


def _add_validation_metrics(rec: dict, repo_root: Path, log) -> None:
    """Per-AC conformance counts and coverage."""
    rec.update({"ac_met": None, "ac_not_met": None, "ac_unverifiable": None,
                "ac_verdict": None, "coverage_pct": None})
    try:
        from ac_validation import scan_validation
        vr = scan_validation(repo_root, repo_root / ".harness")
        if vr.verdict != "MISSING":
            rec["ac_verdict"] = vr.verdict
            rec["ac_met"] = len(vr.met)
            rec["ac_not_met"] = len(vr.not_met)
            rec["ac_unverifiable"] = len(vr.unverifiable) + len(vr.unvalidated)
    except Exception:
        pass
    try:
        report = repo_root / ".harness" / "validation-report.txt"
        if report.is_file():
            m = re.search(r"coverage[^0-9]{0,20}([0-9]+(?:\.[0-9]+)?)\s*%",
                          report.read_text(encoding="utf-8", errors="replace"),
                          re.IGNORECASE)
            if m:
                rec["coverage_pct"] = float(m.group(1))
    except Exception:
        pass


def write_record(rec: dict, repo_root: Path, log=print) -> Path | None:
    """Write the record to metrics/<yyyy>/<mm>/<feature>-<actor>-<yyyymmdd>-<HHMMSS><EDT|EST>.json
    (state.run_label). The Actions run id stays inside the record (run_id).

    Returns the path, or None on failure — a metrics write must NEVER fail a run.
    """
    try:
        # Year/month folder from the same run stamp as the file name (US Eastern,
        # set once per run), so a run near midnight at month end is not filed
        # under a different month than its name says.
        import os
        stamp = (os.environ.get("HARNESS_RUN_STAMP") or "").strip()
        if len(stamp) >= 6 and stamp[:6].isdigit():
            yyyy, mm = stamp[:4], stamp[4:6]
        else:
            now = datetime.now(timezone.utc)
            yyyy, mm = now.strftime("%Y"), now.strftime("%m")
        d = repo_root / "metrics" / yyyy / mm
        d.mkdir(parents=True, exist_ok=True)
        from state import run_label
        name = f"{run_label(rec.get('feature_id'))}.json"
        p = d / name
        p.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
        log(f"  [metrics] wrote {p.relative_to(repo_root)}")
        return p
    except Exception as e:
        log(f"  [metrics] could not write metrics record ({type(e).__name__}: {e})")
        return None


def emit(run, repo_root: Path, cfg=None, log=print) -> Path | None:
    """Build and write the record. Swallows every error by design."""
    try:
        return write_record(build_record(run, repo_root, cfg, log), repo_root, log)
    except Exception as e:
        log(f"  [metrics] record not emitted ({type(e).__name__}: {e})")
        return None


def _stall_count(run) -> int:
    try:
        import stall_guard as _SG
        return _SG.total(run)
    except Exception:
        return 0
