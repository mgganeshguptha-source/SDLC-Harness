"""
coverage_start.py — tell the first unit_testing pass where coverage starts and
where it must end (build mode).

WHY
The coverage gate after unit_testing measures the WHOLE of each changed class
(coverage_scope: changed), not only the lines the story changed. A legacy class
with no tests can therefore start far below min_coverage, and a test author who
is told only "write tests for this story" writes tests for the change, lands at
26%, and is sent back again and again (OP014-41576: 26% -> 86.8% over three
passes). The model cannot know the target or the starting point unless the
harness tells it.

WHAT THE HARNESS DOES — deterministic, no AI
  prepare()      before unit_testing, in build mode, when the coverage gate is
                 on: runs coverage_command on the code as it is now (the story's
                 production change plus the tests that already exist) and reads
                 the same report the gate reads, for the same changed classes.
                 The result is stored in run.coverage_start.
  prompt_block() the numbers and the target for the unit_testing prompt.

It measures only on a pass that is not a coverage loopback (the gate has just
measured, and its numbers are in the feedback), and only when the production
files or the test files changed since the last measurement. A resume resets
the coverage attempts, so a resume after more tests were written re-measures.

It never halts a run. When it cannot measure (no report, command error), the
prompt says so and the gate decides as before.

Skipped when: min_coverage is 0, runs_build is false, coverage_command is
empty, the repo is a frontend repo (the test command writes the report there
and the old suite may not run), unit-test mode (it measures its own batch in
unit_test_mode.prepare), or the coding phase changed no production file.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path


def _is_frontend(cfg) -> bool:
    try:
        import unit_test_mode as _UT
        return _UT._is_frontend(cfg)
    except Exception:
        return False


def applies(cfg, run, harness_dir=None) -> tuple[bool, str]:
    """(should measure, reason when not)."""
    try:
        import unit_test_mode as _UT
        if _UT.is_unit_test(run):
            return False, "unit-test mode measures its own batch"
    except Exception:
        pass
    if not (getattr(cfg, "min_coverage", 0) or 0) > 0:
        return False, "min_coverage is 0 (coverage gate off)"
    try:
        from config import harness_runs_build
        if not harness_runs_build(harness_dir):
            return False, "runs_build is false"
    except Exception:
        pass
    if not (getattr(cfg, "coverage_command", "") or "").strip():
        return False, "no coverage_command"
    if _is_frontend(cfg):
        return False, "frontend repo"
    if not list(getattr(run, "changed_main_files", None) or []):
        return False, "coding changed no production file"
    return True, ""


def fingerprint(repo_root, cfg, files: list) -> str:
    """Hash of the changed production files and every test file in the tree."""
    repo_root = Path(repo_root)
    h = hashlib.sha1()
    for rel in sorted(files):
        h.update(rel.encode("utf-8"))
        try:
            h.update((repo_root / rel).read_bytes())
        except Exception:
            h.update(b"<missing>")
    try:
        import tests_written as _TW
        for rel, digest in sorted(_TW.snapshot(repo_root, cfg).items()):
            h.update(rel.encode("utf-8"))
            h.update(digest.encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()


def _run(repo_root, cfg, log) -> tuple[int | None, str]:
    cmd = (getattr(cfg, "coverage_command", "") or "").strip()
    log(f"  [coverage-start] measuring before unit_testing: {cmd}")
    try:
        import baseline as _BL
        env = _BL.tolerant_env()
    except Exception:
        env = None
    try:
        r = subprocess.run(cmd, cwd=str(repo_root), shell=True, capture_output=True,
                           text=True, timeout=int(getattr(cfg, "test_timeout", 1800) or 1800),
                           env=env)
        return r.returncode, ((r.stdout or "") + (r.stderr or ""))[-2000:]
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def measure(repo_root, cfg, files: list, log=print) -> dict:
    """Run coverage_command and read the gate's own numbers for `files`.

    Returns {"measured": bool, "pct": float|None, "covered": int, "missed": int,
    "per_file": {file: pct|None}, "note": str}."""
    repo_root = Path(repo_root)
    out = {"measured": False, "pct": None, "covered": 0, "missed": 0,
           "per_file": {f: None for f in files}, "note": ""}
    # A report left by an earlier build would be read as today's numbers.
    stale = cfg.resolved_coverage_csv(repo_root)
    if stale is not None:
        try:
            stale.unlink()
        except Exception:
            pass
    rc, tail = _run(repo_root, cfg, log)
    csv_path = cfg.resolved_coverage_csv(repo_root)
    if csv_path is None:
        out["note"] = (f"no coverage report after coverage_command (exit {rc})")
        log(f"  [coverage-start] {out['note']} — the prompt says coverage was not measured")
        if tail.strip():
            log("  [coverage-start] command output tail:\n" + tail)
        return out
    from validation import _parse_changed_coverage, _parse_coverage
    metric = cfg.coverage_metric
    if cfg.coverage_scope in ("changed", "changed_lines"):
        pct, cov, miss, _labels = _parse_changed_coverage(csv_path, metric, files)
    else:
        pct, cov, miss = _parse_coverage(csv_path, metric), 0, 0
    try:
        import unit_test_mode as _UT
        found, per = _UT.measure(repo_root, cfg, files)
        if found:
            out["per_file"] = {f: (per.get(f) or {}).get("pct") for f in files}
    except Exception:
        pass
    out.update(measured=pct is not None, pct=pct, covered=int(cov or 0),
               missed=int(miss or 0))
    if pct is None:
        out["note"] = "the changed classes have no rows in the coverage report"
    return out


def prepare(run, repo_root, harness_dir, log=print) -> bool:
    """Measure starting coverage before unit_testing. Returns True when
    run.coverage_start was (re)written. Never raises, never halts."""
    try:
        from config import HarnessConfig
        cfg = HarnessConfig.load(Path(harness_dir), repo_root=Path(repo_root))
    except Exception as e:
        log(f"  [coverage-start] skipped (config: {type(e).__name__})")
        return False
    ok, why = applies(cfg, run, Path(harness_dir))
    if not ok:
        if why not in ("min_coverage is 0 (coverage gate off)",
                       "unit-test mode measures its own batch"):
            log(f"  [coverage-start] skipped: {why}")
        return False
    if int(getattr(run, "coverage_attempts", 0) or 0) > 0:
        log("  [coverage-start] coverage loopback — the gate's own numbers are in the "
            "feedback; not measured again")
        return False
    files = sorted(getattr(run, "changed_main_files", None) or [])
    fp = fingerprint(repo_root, cfg, files)
    prev = getattr(run, "coverage_start", None) or {}
    if prev.get("fingerprint") == fp:
        log("  [coverage-start] code and tests unchanged since the last measurement "
            "— reusing it")
        return False
    m = measure(repo_root, cfg, files, log=log)
    run.coverage_start = {
        "fingerprint": fp,
        "files": files,
        "target": float(cfg.min_coverage),
        "metric": str(cfg.coverage_metric),
        "scope": str(cfg.coverage_scope),
        **m,
    }
    if m["measured"]:
        log(f"  [coverage-start] {cfg.coverage_scope}-class {cfg.coverage_metric} coverage "
            f"now {m['pct']:.1f}% (covered={m['covered']}, missed={m['missed']}); "
            f"target {cfg.min_coverage:.1f}%")
    return True


def _fmt(p) -> str:
    return "not in the report" if p is None else f"{p:.1f}%"


def prompt_block(run) -> str:
    """Text for the unit_testing prompt. Empty when nothing was measured or
    the gate is off."""
    cs = getattr(run, "coverage_start", None) or {}
    if not cs or not cs.get("target"):
        return ""
    target = float(cs["target"])
    metric = str(cs.get("metric", "LINE"))
    scope = cs.get("scope", "changed")
    what = ("the WHOLE of each production class this story changed — every method, "
            "not only the lines the story touched"
            if scope == "changed" else "the whole module")
    lines = [
        "",
        "COVERAGE GOAL (from .harness/config.yaml, enforced by the harness after you finish):",
        f"  The harness measures {metric} coverage of {what}, and the run passes only "
        f"at {target:.0f}% or more. Below it you are sent back, and the run halts when "
        f"the retries run out.",
    ]
    loopback = int(getattr(run, "coverage_attempts", 0) or 0) > 0
    if loopback:
        lines.append("  The coverage gate's latest numbers are in the feedback above.")
    elif cs.get("measured"):
        lines.append(f"  Measured NOW, before your tests (production change plus the tests "
                     f"that already exist): {cs['pct']:.1f}% "
                     f"(covered={cs.get('covered', 0)}, missed={cs.get('missed', 0)}).")
        per = cs.get("per_file") or {}
        for f in cs.get("files") or []:
            lines.append(f"    - {f}: {_fmt(per.get(f))}")
        gap = target - float(cs["pct"])
        if gap > 0:
            lines.append(f"  You need about {gap:.0f} percentage points more in THIS pass.")
        else:
            lines.append("  The target is already met; still test the change itself.")
    else:
        note = cs.get("note") or "not measured"
        lines.append(f"  Starting coverage could not be measured ({note}); assume the "
                     f"classes have little or no coverage.")
    lines += [
        "  HOW: test the story's change first, then the rest of each class — every public "
        "method, each branch both ways, null/empty input and error paths — until the goal "
        "is reachable in this one pass. Every test must still assert real behaviour; a "
        "test that only executes code to raise the number is rejected at review.",
    ]
    return "\n".join(lines) + "\n"
