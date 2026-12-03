"""
stall_guard.py — notice a model request that never returns, and retry the phase
once (backlog B9).

WHY
OP014-39782 (2026-12-02), validation phase: the session sat until the 600 s
phase timeout after only 5 tool calls. The SDK counted model.call_start 6
against model.call_finished 5 — one request started and never came back. That
is a stall on the service side (throttling or a hung call), not slow work:
a longer timeout or a stronger model would not have helped, and the run halted
ARTIFACT_MISSING.

WHAT COUNTS AS STALLED (both, for stall_timeout seconds)
  - a model request is open: model.call_start > model.call_finished + call_failure
  - NO session event of any kind has arrived (no text, reasoning or tool
    deltas, no tool call, no usage). The session is created with streaming on
    while the guard is active, so a model that is thinking or writing keeps
    sending events; only a hung request goes silent.
Once both hold, the guard waits a short confirmation window (a quarter of
stall_timeout, at most 30 s) and checks again; any event in that window means
it was not stalled after all.

WHAT HAPPENS
  - the session is aborted, files the attempt changed are put back as they were
    when the phase started, and the phase runs ONCE more in a fresh session
  - all within the same phase_timeout: the retry gets the time that is left. If
    less than a third of the phase timeout is left, or the retry also stalls,
    the phase is reported as a timeout (SDK_ERROR, "model stalled"), as today
  - the retry is part of the same phase run: it is not counted against
    max_phase_runs, and it is recorded in the run (metrics: model_stalls)

CONFIG
  stall_timeout: 180      # seconds; 0 = off. Must be under half the phase's
                          # timeout, otherwise the guard is off for that phase.
"""
from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

POLL_SEC = 5.0
MAX_CONFIRM_SEC = 30.0
MIN_LEFT_FRACTION = 1 / 3          # retry only if this much of phase_timeout is left
STALL_KEY = "__stalls__:"           # run.iterations key prefix (persists with the run)


def effective_stall_timeout(stall_timeout, phase_timeout) -> int:
    """The stall timeout to use for a phase, or 0 when the guard is off.
    Off when not set, or when it is not under half the phase timeout (there
    would be no time left for a useful retry)."""
    try:
        s, p = int(stall_timeout or 0), int(phase_timeout or 0)
    except (TypeError, ValueError):
        return 0
    if s <= 0 or p <= 0 or s * 2 >= p:
        return 0
    return s


class Liveness:
    """Fed from the session's on_event callback."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.last_event = clock()
        self.started = 0
        self.finished = 0

    def on_event(self, event_type: str) -> None:
        self.last_event = self._clock()
        if event_type == "model.call_start":
            self.started += 1
        elif event_type in ("model.call_finished", "model.call_failure"):
            self.finished += 1

    @property
    def open_calls(self) -> int:
        return max(0, self.started - self.finished)

    def silent_for(self) -> float:
        return self._clock() - self.last_event

    def looks_stalled(self, stall_timeout: float) -> bool:
        return self.open_calls > 0 and self.silent_for() >= stall_timeout


async def wait(done: asyncio.Event, live: Liveness, deadline: float, stall_timeout: int,
               log=print, clock=time.monotonic, poll: float = POLL_SEC) -> str:
    """Wait for the session to finish. Returns 'done', 'stalled' or 'timeout'.
    deadline is a clock() value; stall_timeout 0 = only the deadline applies."""
    while True:
        left = deadline - clock()
        if left <= 0:
            return "timeout"
        try:
            await asyncio.wait_for(done.wait(), timeout=min(poll, left))
            return "done"
        except asyncio.TimeoutError:
            pass
        if stall_timeout and live.looks_stalled(stall_timeout):
            confirm = min(MAX_CONFIRM_SEC, stall_timeout / 4)
            seen = live.last_event
            log(f"  [diag] no event for {live.silent_for():.0f}s with "
                f"{live.open_calls} model request(s) open — confirming stall "
                f"({confirm:.0f}s)")
            try:
                await asyncio.wait_for(done.wait(), timeout=max(0.0, min(confirm,
                                                                         deadline - clock())))
                return "done"
            except asyncio.TimeoutError:
                pass
            if live.last_event == seen and live.open_calls > 0:
                return "stalled"
            log("  [diag] events resumed — not a stall")


def can_retry(deadline: float, phase_timeout: int, clock=time.monotonic) -> bool:
    return (deadline - clock()) >= phase_timeout * MIN_LEFT_FRACTION


# ------------------------------------------------------------------ files
def _git(repo_root: Path, *args, check=False) -> str:
    r = subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True,
                       text=True, timeout=120)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:200]}")
    return r.stdout if r.returncode == 0 else ""


def snapshot(repo_root, extra_paths=()) -> dict:
    """The working tree as the phase starts: a stash commit of tracked changes
    (nothing is stashed — the tree is untouched), the untracked files, and
    whether each extra path (e.g. the phase's required artifact) existed."""
    repo_root = Path(repo_root)
    try:
        stash = _git(repo_root, "stash", "create").strip()
        untracked = set(_git(repo_root, "ls-files", "--others", "--exclude-standard")
                        .splitlines())
        return {"ok": True, "stash": stash, "untracked": sorted(untracked),
                "extra": {p: (repo_root / p).exists() for p in extra_paths if p}}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def restore(repo_root, snap: dict, log=print) -> bool:
    """Put back the files an aborted attempt changed. Never raises."""
    repo_root = Path(repo_root)
    if not snap or not snap.get("ok"):
        log("  ! [stall] no file snapshot — the retry starts from the files as the "
            "stalled attempt left them")
        return False
    try:
        # .harness/ is the harness's own state (run-state.json is tracked on
        # harness-wip): never rolled back here; only the phase's own artifact is.
        _git(repo_root, "checkout", snap.get("stash") or "HEAD", "--", ".",
             ":(exclude).harness", check=True)
        before = set(snap.get("untracked") or [])
        for rel in _git(repo_root, "ls-files", "--others", "--exclude-standard").splitlines():
            if rel and rel not in before and not rel.startswith(".harness/"):
                try:
                    (repo_root / rel).unlink()
                except Exception:
                    pass
        for rel, existed in (snap.get("extra") or {}).items():
            if not existed:
                try:
                    (repo_root / rel).unlink()
                except FileNotFoundError:
                    pass
        log("  [stall] files put back as they were when the phase started")
        return True
    except Exception as e:
        log(f"  ! [stall] could not put files back ({type(e).__name__}: {e}) — the "
            f"retry starts from the files as the stalled attempt left them")
        return False


def merge_usage(a: dict | None, b: dict | None) -> dict:
    """Sum two usage / usage_metrics dicts so the stalled attempt's cost is
    not lost. Numbers add; nested dicts merge; other values from b win."""
    out = dict(a or {})
    for k, v in (b or {}).items():
        av = out.get(k)
        if isinstance(v, bool) or isinstance(av, bool):
            out[k] = v if v is not None else av
        elif isinstance(v, (int, float)) and isinstance(av, (int, float)):
            out[k] = av + v
        elif isinstance(v, dict) and isinstance(av, dict):
            out[k] = merge_usage(av, v)
        elif v is None:
            out[k] = av
        else:
            out[k] = v
    return out


def record(run, phase_id: str) -> None:
    try:
        k = STALL_KEY + phase_id
        run.iterations[k] = int(run.iterations.get(k, 0) or 0) + 1
    except Exception:
        pass


def total(run) -> int:
    try:
        return sum(int(v or 0) for k, v in (run.iterations or {}).items()
                   if str(k).startswith(STALL_KEY))
    except Exception:
        return 0
