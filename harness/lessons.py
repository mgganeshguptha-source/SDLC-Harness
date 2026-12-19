"""
lessons.py — capture what went wrong in a run, and what fixed it (memory step 1).

WHAT THIS IS
The first step towards a harness that learns from its own runs. It only WRITES:
nothing here is read back into a prompt, and no gate, budget or routing changes.
A later step (backlog) adds lead approval and on-failure retrieval of APPROVED
lessons; until then this is a log a person can read.

HOW IT WORKS
StateMachine.run_until_pause calls observe() around every step. A gate failure
is seen as one of the retry counters going up (review_attempts, compile_attempts,
...) or the run halting on a halt_gate. Each one becomes a CAPTURED lesson:

    gate, phase, normalised error signature, a redacted error excerpt,
    an input fingerprint, and a snapshot of the working tree (a git tree id).

When a later step of the SAME phase gets past that gate, the lesson is resolved:

    VALIDATED     same Actions run, inputs unchanged (story, .harness/config.yaml,
                  toolkit, base commit), and the agent's own edits between the
                  failing and the passing attempt are the only change. The edits
                  are summarised (files, lines added/removed) — no code is stored.
    INCONCLUSIVE  anything else, with the reason: passed in a later run (a person
                  may have changed something), an input changed, the gate passed
                  with NO code change (flaky test or reviewer variance), or the
                  edits removed or weakened tests.

A failure followed by another failure of the same gate is SUPERSEDED: the newer
one is what the next pass is measured against. A lesson still open when the run
ends stays CAPTURED (a halt); a resume can resolve it, as INCONCLUSIVE.

"Approved" is not set here. It will come from an explicit lead decision.

WHERE IT GOES
metrics/lessons/<feature>/<run label>.jsonl — one JSON record per line, the
latest state of every lesson this run touched. One file per run, like the metrics
records, so concurrent runs never write the same file. It rides to
harness-metrics with metrics/ (workflow step 8a) and is never in a PR or on WIP.
harness_report.py reads the newest state of each lesson id across files.

WHAT IS DELIBERATELY ABSENT
No source code, no diff text, no story text. Error excerpts are redacted (SSN,
DOB, phone, email patterns from attachments.py; tokens and keys; runner paths).

CONFIG (.harness/config.yaml)
    lessons_capture: true          # false = capture nothing
    lessons_capture_skip: []       # gate names to skip, or "environment"
                                   # (= config_error + sdk_error)

Every function here swallows its own errors: a lesson must never fail a run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1

# Retry counter on RunState -> the gate it counts. A counter going up means that
# gate failed and sent the work back.
COUNTERS = {
    "compile_attempts": "compile",
    "scope_attempts": "scope",
    "review_attempts": "code_review",
    "unit_test_review_attempts": "unit_test_review",
    "validation_attempts": "test_build",
    "coverage_attempts": "coverage",
    "ac_attempts": "ac_conformance",
    "ac_test_attempts": "ac_unverifiable",
}
ENVIRONMENT_GATES = {"config_error", "sdk_error"}

# Paths that are run workspace or toolkit copies, never the agent's work.
_EXCLUDE = (".harness", "audit", "metrics", "contracts", ".github/skills",
            ".github/instructions", ".github/story-context-files", "node_modules")

_TEST_PATH = re.compile(r"(^|/)(src/test/|test/|tests/|__tests__/)|"
                        r"(Test|Tests|IT)\.(java|kt)$|\.(spec|test)\.(ts|tsx|js)$")
_TEST_MARK = re.compile(r"@Test\b|@ParameterizedTest\b|\bit\(|\btest\(|\bdescribe\(")
_WEAKEN = re.compile(r"@Disabled\b|@Ignore\b|\bxit\(|\bxdescribe\(|\.skip\(|"
                     r"\bfit\(|\bfdescribe\(")

# Lines that carry the error itself, then lines that merely look like one.
_STRONG = re.compile(r"\[ERROR\]|\[ISSUE\]|\[BLOCKER\]|\[MAJOR\]|Exception\b|"
                     r"\bFAILED\b|cannot find symbol|NOT_MET|Tests run:.*Failures: [1-9]|"
                     r"error TS\d+|\berror:|"
                     r"^[-\u2022*]\s*\((?:[A-Z][A-Z _-]+)\)", re.I)
_WEAK = re.compile(r"\bERROR\b|\bFAIL\b|coverage|not found|missing|NEEDS CLARIFICATION",
                   re.I)
_SECRETS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?i)\b(bearer|token|password|passwd|secret|api[_-]?key)\b\s*[:=]\s*\S+"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
]
_RUNNER_PATH = re.compile(r"(?:/home/runner/work/[^/\s]+/[^/\s]+/|/github/workspace/|"
                          r"/__w/[^/\s]+/[^/\s]+/)")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_id() -> str:
    rid = os.environ.get("GITHUB_RUN_ID") or "local"
    att = os.environ.get("GITHUB_RUN_ATTEMPT")
    return f"{rid}-{att}" if att and att != "1" else rid


def _git(repo: Path, *args, env=None, timeout=120) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, timeout=timeout, env=env)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


# ---------------------------------------------------------------- config

def _settings(harness_dir: Path) -> tuple[bool, set]:
    try:
        from config import HarnessConfig
        cfg = HarnessConfig.load(harness_dir)
        on = bool(getattr(cfg, "lessons_capture", True))
        skip = {str(s).strip().lower() for s in (getattr(cfg, "lessons_capture_skip", None) or [])}
    except Exception:
        on, skip = True, set()
    if "environment" in skip:
        skip |= ENVIRONMENT_GATES
    return on, skip


# ---------------------------------------------------------------- text

def redact(text: str) -> str:
    """Mask personal identifiers, secrets and runner paths in an excerpt."""
    s = str(text or "")
    try:
        from attachments import _PII, mask
        for kind, pats in _PII.items():
            for rx, grp in pats:
                s = rx.sub(lambda m, k=kind, g=grp: m.group(0).replace(
                    m.group(g), mask(k, m.group(g))), s)
    except Exception:
        pass
    for rx in _SECRETS:
        s = rx.sub("[redacted]", s)
    s = _RUNNER_PATH.sub("", s)
    return s


def excerpt(text: str, max_lines: int = 5, width: int = 240) -> list:
    """The lines of a gate's message that look like the error, redacted."""
    lines = [l.strip() for l in str(text or "").splitlines() if l.strip()]
    hits = ([l for l in lines if _STRONG.search(l)]
            + [l for l in lines if _WEAK.search(l) and not _STRONG.search(l)]
            ) or lines[:max_lines]
    out = []
    for l in hits:
        r = redact(l)[:width]
        if r and r not in out:
            out.append(r)
        if len(out) >= max_lines:
            break
    return out


def normalise(line: str) -> str:
    """One error line with the run-specific parts removed, so the same problem
    in two runs gives the same text: paths, line numbers, numbers, hashes, and
    quoted free text (quoted identifiers such as a class name are kept)."""
    s = redact(line)
    s = re.sub(r"[\w./\\-]*[/\\]([\w.-]+)", r"\1", s)          # path -> file name
    s = re.sub(r"(['\"])([^'\"]*\s[^'\"]*)\1", "'…'", s)        # quoted free text
    s = re.sub(r"\b[0-9a-f]{7,40}\b", "H", s)                   # hashes
    s = re.sub(r"\d+", "#", s)                                  # numbers, lines
    s = re.sub(r"\s+", " ", s).strip()
    return s[:200]


def signature(gate: str, lines: list) -> tuple[str, str]:
    """(signature id, signature text). The id is stable across runs for the
    same gate and the same normalised first error line."""
    text = normalise(lines[0]) if lines else ""
    h = hashlib.sha1(f"{gate}|{text}".encode("utf-8")).hexdigest()[:12]
    return f"{gate}:{h}", text


# ---------------------------------------------------------------- fingerprint

def _sha_file(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except Exception:
        return None


def fingerprint(run, repo_root: Path, harness_dir: Path) -> dict:
    """Inputs a person (not the agent) controls. If any differs between the
    failing and the passing attempt, the fix cannot be credited to the agent."""
    base = (getattr(run, "baseline", None) or {}).get("base_commit")
    if not base:
        b = getattr(run, "base_branch", "") or ""
        base = (_git(repo_root, "rev-parse", f"origin/{b}") or "").strip() if b else None
    return {
        "run_id": _run_id(),
        "story_sha256": (getattr(run, "story_sha256", None) or "")[:16] or None,
        "config_sha256": _sha_file(harness_dir / "config.yaml"),
        "toolkit_ref": os.environ.get("HARNESS_TOOLKIT_REF"),
        "engine_ref": os.environ.get("HARNESS_ENGINE_REF"),
        "base_commit": (base or None) and base[:12],
    }


def _input_changes(a: dict, b: dict) -> list:
    keys = ("story_sha256", "config_sha256", "toolkit_ref", "base_commit")
    return [k for k in keys if (a or {}).get(k) != (b or {}).get(k)]


# ---------------------------------------------------------------- tree snapshot

def tree_snapshot(repo_root: Path) -> str | None:
    """A git tree id for the working tree as it is now (tracked + untracked,
    .gitignore respected, run workspace excluded), written through a temporary
    index so the real index and HEAD are untouched."""
    if _git(repo_root, "rev-parse", "--git-dir") is None:
        return None
    fd, idx = tempfile.mkstemp(prefix="lessons-index-")
    os.close(fd)
    os.unlink(idx)
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    try:
        if _git(repo_root, "rev-parse", "--verify", "HEAD") is not None:
            _git(repo_root, "read-tree", "HEAD", env=env)
        spec = ["--", "."] + [f":(exclude){p}" for p in _EXCLUDE]
        if _git(repo_root, "add", "-A", *spec, env=env, timeout=300) is None:
            return None
        out = _git(repo_root, "write-tree", env=env)
        return out.strip() if out else None
    finally:
        try:
            os.unlink(idx)
        except Exception:
            pass


def tree_diff(repo_root: Path, a: str, b: str) -> dict | None:
    """What changed between two snapshots: per-file line counts and whether
    tests were removed or weakened. Diff text is read, never stored."""
    num = _git(repo_root, "diff", "--numstat", "-M", a, b)
    st = _git(repo_root, "diff", "--name-status", "-M", a, b)
    if num is None or st is None:
        return None
    files = []
    for line in num.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            add = int(parts[0]) if parts[0].isdigit() else 0
            rem = int(parts[1]) if parts[1].isdigit() else 0
            files.append({"path": parts[-1], "added": add, "removed": rem})
    deleted_tests = [l.split("\t")[-1] for l in st.splitlines()
                     if l.startswith("D") and _TEST_PATH.search(l.split("\t")[-1])]
    weakened = bool(deleted_tests)
    patch = _git(repo_root, "diff", "-U0", a, b) or ""
    minus = sum(1 for l in patch.splitlines()
                if l.startswith("-") and not l.startswith("---") and _TEST_MARK.search(l))
    plus = sum(1 for l in patch.splitlines()
               if l.startswith("+") and not l.startswith("+++") and _TEST_MARK.search(l))
    skips = sum(1 for l in patch.splitlines()
                if l.startswith("+") and not l.startswith("+++") and _WEAKEN.search(l))
    if minus > plus or skips:
        weakened = True
    return {"files": files, "deleted_tests": deleted_tests, "tests_weakened": weakened}


def fix_summary(diff: dict) -> str:
    files = diff.get("files") or []
    if not files:
        return "No code change."
    parts = [f"{f['path']} (+{f['added']}/-{f['removed']})" for f in files[:8]]
    more = f", and {len(files) - 8} more" if len(files) > 8 else ""
    return f"Changed {len(files)} file(s): " + ", ".join(parts) + more + "."


# ---------------------------------------------------------------- store

def _store(run) -> dict:
    """The lessons part of RunState (persists across a resume with
    run-state.json): {"seq": n, "open": [ids], "records": {id: record}}."""
    s = getattr(run, "lessons", None)
    if not isinstance(s, dict):
        s = {}
    s.setdefault("seq", 0)
    s.setdefault("open", [])
    s.setdefault("records", {})
    s.setdefault("touched", [])
    s.setdefault("files", {})
    run.lessons = s
    return s


def _set_state(rec: dict, state: str, reason: str = "") -> None:
    rec["state"] = state
    rec["updated_at"] = _now()
    rec.setdefault("history", []).append(
        {"state": state, "at": rec["updated_at"], "run_id": _run_id(),
         **({"reason": reason} if reason else {})})
    if reason:
        rec["reason"] = reason


def _touch(store: dict, lid: str) -> None:
    key = f"{_run_id()}|{lid}"
    if key not in store["touched"]:
        store["touched"].append(key)


def write(run, repo_root: Path, log=print) -> Path | None:
    """Rewrite this run's lessons file with the latest state of every lesson it
    touched. Never raises."""
    try:
        store = _store(run)
        rid = _run_id()
        ids = [k.split("|", 1)[1] for k in store["touched"] if k.split("|", 1)[0] == rid]
        if not ids:
            return None
        from state import run_label
        fid = re.sub(r"[^A-Za-z0-9._-]+", "-", str(getattr(run, "feature_id", "") or "unknown"))
        d = repo_root / "metrics" / "lessons" / fid
        d.mkdir(parents=True, exist_ok=True)
        # The name is fixed at the first write of the run: outside CI run_label
        # uses the current time, which would give every write a new file.
        files = store.setdefault("files", {})
        if rid not in files:
            name = f"{run_label(getattr(run, 'feature_id', None))}.jsonl"
            if name in files.values():          # same stamp as an earlier run
                name = name[:-6] + f"-{rid}.jsonl"
            files[rid] = name
        p = d / files[rid]
        lines = []
        for lid in ids:
            rec = dict(store["records"].get(lid) or {})
            rec.pop("_tree", None)
            rec.pop("_counter", None)
            if rec:
                lines.append(json.dumps(rec, sort_keys=True))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p
    except Exception as e:
        log(f"  [lessons] could not write lessons file ({type(e).__name__}: {e})")
        return None


# ---------------------------------------------------------------- observe

def before(run) -> dict:
    """Snapshot taken just before a step."""
    return {"counters": {k: int(getattr(run, k, 0) or 0) for k in COUNTERS},
            "status": getattr(run, "status", None),
            "phase": getattr(run, "current_phase", None)}


def _clarification_questions(run) -> list:
    """The open questions this run's clarification halt recorded
    (run.clarification_log, newest entry written by this Actions run)."""
    rid = os.environ.get("GITHUB_RUN_ID") or "local"
    for entry in reversed(getattr(run, "clarification_log", None) or []):
        if isinstance(entry, dict) and str(entry.get("run_id")) == rid:
            return [str(q) for q in (entry.get("questions") or []) if str(q).strip()]
    return []


def _failure_lines(run, gate, terminal) -> list:
    """The text that describes THIS failure.
    - Clarification halt: the open questions. last_feedback is not updated at
      that halt and can hold an older instruction (e.g. the reference-repo
      re-entry text), so it is never used here.
    - Any other plain halt: halt_detail first (set at the halt), last_feedback
      only when halt_detail is empty.
    - A gate that sends work back or runs out of retries (review, compile,
      tests...): last_feedback, which that gate has just written; halt_detail
      is a short generic label."""
    if terminal and str(gate) == "clarification":
        qs = _clarification_questions(run)
        lines = []
        for q in qs:
            r = redact(" ".join(q.split()))[:240]
            if r and r not in lines:
                lines.append(r)
            if len(lines) >= 5:
                break
        if lines:
            return lines
        return excerpt(getattr(run, "halt_detail", None) or "")
    first, second = ("halt_detail", "last_feedback") if terminal else (
        "last_feedback", "halt_detail")
    lines = excerpt(getattr(run, first, None) or "")
    return lines or excerpt(getattr(run, second, None) or "")


def _capture(run, repo_root, harness_dir, store, gate, phase, counter, terminal, log):
    store["seq"] += 1
    lid = f"L-{_run_id()}-{store['seq']}"
    # A gate that ran out of retries bumped its counter and wrote last_feedback
    # in the same step: treat it like a send-back, not a plain halt.
    lines = _failure_lines(run, gate, terminal and counter is None)
    sig, sig_text = signature(gate, lines)
    rec = {
        "schema_version": SCHEMA_VERSION,
        "id": lid,
        "repo": os.environ.get("GITHUB_REPOSITORY"),
        "feature_id": getattr(run, "feature_id", None),
        "mode": getattr(run, "mode", None) or "build",
        "gate": gate,
        "phase": phase,
        "loop_to": None if terminal else getattr(run, "current_phase", None),
        "terminal": bool(terminal),
        "halt_gate": getattr(run, "halt_gate", None) if terminal else None,
        "attempt": counter,
        "signature": sig,
        "signature_text": sig_text,
        "error_excerpt": lines,
        "fingerprint": fingerprint(run, repo_root, harness_dir),
        "captured_at": _now(),
        "fix_phases": [],
        "files_changed": None,
        "fix_summary": None,
        "_tree": tree_snapshot(repo_root),
        "_counter": None,
    }
    # The counter this failure moved, so the resolver knows what "passed" means.
    for k, g in COUNTERS.items():
        if g == gate:
            rec["_counter"] = k
    _set_state(rec, "captured")
    # An open lesson for the same gate whose fix did not clear it: superseded.
    for oid in list(store["open"]):
        old = store["records"].get(oid) or {}
        if old.get("gate") == gate and old.get("phase") == phase:
            same = old.get("signature") == sig
            _set_state(old, "superseded",
                       "the next attempt failed the same way" if same
                       else "the next attempt failed differently")
            store["open"].remove(oid)
            _touch(store, oid)
    store["records"][lid] = rec
    store["open"].append(lid)
    _touch(store, lid)
    log(f"  [lessons] captured {lid}: {gate} at {phase} ({sig_text[:80] or 'no detail'})")


def _resolve(run, repo_root, harness_dir, store, lid, log):
    rec = store["records"].get(lid) or {}
    fp_now = fingerprint(run, repo_root, harness_dir)
    fp_then = rec.get("fingerprint") or {}
    tree_then = rec.get("_tree")
    if fp_then.get("run_id") != fp_now.get("run_id"):
        state, reason = "inconclusive", ("passed in a later run - a person may have "
                                         "changed the story, config, code or environment")
    else:
        changed = _input_changes(fp_then, fp_now)
        diff = None
        tree_now = tree_snapshot(repo_root)
        if tree_then and tree_now:
            diff = tree_diff(repo_root, tree_then, tree_now)
        if diff is not None:
            rec["files_changed"] = [{"path": f["path"], "added": f["added"],
                                     "removed": f["removed"]} for f in diff["files"][:40]]
            rec["fix_summary"] = fix_summary(diff)
        if changed:
            state, reason = "inconclusive", "inputs changed: " + ", ".join(changed)
        elif diff is None:
            state, reason = "inconclusive", "could not compare the code before and after"
        elif not diff["files"]:
            state, reason = "inconclusive", ("passed with no code change - flaky test or "
                                             "reviewer variance")
        elif diff["tests_weakened"]:
            state, reason = "inconclusive", "the change removed or weakened tests"
        else:
            state, reason = "validated", ""
    _set_state(rec, state, reason)
    store["open"].remove(lid)
    _touch(store, lid)
    log(f"  [lessons] {lid} {state}" + (f" ({reason})" if reason else ""))


def observe(snap: dict, run, repo_root: Path, harness_dir: Path, log=print) -> None:
    """Called just after a step with the before() snapshot. Never raises."""
    try:
        on, skip = _settings(harness_dir)
        if not on:
            return
        store = _store(run)
        phase = snap.get("phase")
        changed = False
        for oid in list(store["open"]):
            rec = store["records"].get(oid) or {}
            if rec.get("phase") and rec["phase"] != phase:
                if not rec.get("fix_phases") or rec["fix_phases"][-1] != phase:
                    rec.setdefault("fix_phases", []).append(phase)

        bumped = [k for k, v in snap["counters"].items()
                  if int(getattr(run, k, 0) or 0) > v]
        status = getattr(run, "status", None)
        halted = status in ("halted", "needs_input")

        # 1. Resolve open lessons this step got past.
        moved_on = getattr(run, "current_phase", None) != phase or status == "done"
        for oid in list(store["open"]):
            rec = store["records"].get(oid) or {}
            if status == "done":
                _resolve(run, repo_root, harness_dir, store, oid, log)
                changed = True
                continue
            if rec.get("phase") != phase or halted:
                continue
            k = rec.get("_counter")
            if k and k in bumped:
                continue
            if rec.get("terminal") or moved_on or (bumped and k not in bumped):
                _resolve(run, repo_root, harness_dir, store, oid, log)
                changed = True

        # 2. Capture new failures. A gate that ran out of retries bumps its
        # counter AND halts in the same step: that is one failure, recorded once,
        # as terminal.
        new_halt = halted and snap.get("status") == "running"
        captured_one = False
        for k in bumped:
            gate = COUNTERS[k]
            if gate in skip:
                continue
            _capture(run, repo_root, harness_dir, store, gate, phase,
                     int(getattr(run, k, 0) or 0), new_halt, log)
            captured_one = True
            changed = True
        if new_halt and not captured_one and not bumped:
            gate = getattr(run, "halt_gate", None) or "other"
            if gate not in skip:
                _capture(run, repo_root, harness_dir, store, gate, phase, None, True, log)
                changed = True

        if changed:
            write(run, repo_root, log)
            try:
                run.save(harness_dir)
            except Exception:
                pass
    except Exception as e:
        log(f"  [lessons] skipped ({type(e).__name__}: {e})")
