"""Backlog #15 (compile fixes not counted against max_phase_runs), the split of
max_validation_retries into max_build_test_fix_retries / max_compile_fix_retries,
B9 (stall guard) and #26 (placeholder paths that mean "every folder")."""
import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import halt_gates as HG
import stall_guard as SG
from config import HarnessConfig
from contracts import ExitCode
from execution_record import append_execution_record, path_approved, wildcard_matches
from plan_check import check_placeholders
from state import RunState
from state_machine import StateMachine

quiet = lambda *a, **k: None
STORY = "s\n**Requires a new or changed contract from:** None"
PLANNED = "src/main/java/p/Planned.java"


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _init(r):
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.test")
    _git(r, "config", "user.name", "t")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")


# ------------------------------------------------------------- config keys
def test_new_retry_keys_and_old_key_gone(tmp_path):
    hd = tmp_path / ".harness"
    hd.mkdir()
    (hd / "config.yaml").write_text("max_build_test_fix_retries: 4\nmax_compile_fix_retries: 1\n"
                                    "max_validation_retries: 9\n")
    cfg = HarnessConfig.load(hd)
    assert cfg.max_build_test_fix_retries == 4 and cfg.max_compile_fix_retries == 1
    assert not hasattr(cfg, "max_validation_retries")
    (hd / "config.yaml").write_text("x: 1\n")
    cfg = HarnessConfig.load(hd)
    assert cfg.max_build_test_fix_retries == 3 and cfg.max_compile_fix_retries == 3
    assert cfg.stall_timeout == 180


# ------------------------------------------------------------- #15
@pytest.fixture
def repo(tmp_path, monkeypatch):
    for v in ("HARNESS_RESUMED", "HARNESS_RUNS_BUILD", "MAVEN_OPTS", "MAVEN_ARGS"):
        monkeypatch.delenv(v, raising=False)
    r = tmp_path / "service"
    (r / "src/main/java/p").mkdir(parents=True)
    (r / ".harness").mkdir()
    (r / PLANNED).write_text("class Planned {}\n")
    (r / ".harness" / "prompt-steps.md").write_text(
        "# Plan\n\n## Impacted Files\n| ID | Path | Role |\n|---|---|---|\n"
        f"| F1 | {PLANNED} | change |\n\n## Steps\n1. do it\n")
    (r / ".gitignore").write_text(".harness/\nbuild-result.txt\n")
    _init(r)
    return r


def _compile_cfg(repo, tmp_path, extra):
    script = tmp_path / "fakecompile.py"
    script.write_text(
        "import sys\n"
        f"o = open(r'{repo}/build-result.txt').read().strip()\n"
        "if o == 'ok': print('[INFO] BUILD SUCCESS'); sys.exit(0)\n"
        "print('[ERROR] COMPILATION ERROR :')\n"
        f"print('[ERROR] /w/service/{PLANNED}:[3,9] error: cannot find symbol')\n"
        "print('[INFO] BUILD FAILURE'); sys.exit(1)\n")
    (repo / "build-result.txt").write_text("error")
    (repo / ".harness" / "config.yaml").write_text(
        f'test_command: "mvn test"\ncompile_command: "{sys.executable} {script}"\n'
        f'min_coverage: 0\npre_validation_command: ""\n{extra}')


class _Ok:
    def __init__(self, repo):
        self.repo_root = repo
        self.calls = 0

    def run_phase(self, phase, run):
        self.calls += 1
        return ExitCode.OK


def test_compile_fixes_do_not_spend_max_phase_runs(repo, tmp_path):
    _compile_cfg(repo, tmp_path, "max_phase_runs: 2\nmax_compile_fix_retries: 3\n")
    ex = _Ok(repo)
    sm = StateMachine(ex, repo / ".harness", repo_root=repo, log=quiet)
    run = RunState(feature_id="OP-1", story=STORY, current_phase="coding")
    run.completed_phases = ["context", "prompt_steps"]
    run.changed_main_files = [PLANNED]
    # first coding entry + 2 compile fixes = 3 runs of coding, cap 2
    for _ in range(3):
        run = sm.step(run)
        assert run.halt_gate != HG.PHASE_RUN_CAP, run.last_feedback
        run.approvals.pop("coding", None)
    assert run.compile_attempts == 3 and run.status == "running"
    assert run.iterations.get("__runs__:coding") == 1      # only the first entry counted
    run = sm.step(run)                                     # 4th failure: budget used up
    assert run.compile_attempts == 4
    assert run.status == "halted" and run.halt_gate == HG.TEST_BUILD


# ------------------------------------------------------------- B9 stall guard
def test_effective_stall_timeout():
    assert SG.effective_stall_timeout(180, 600) == 180
    assert SG.effective_stall_timeout(180, 300) == 0     # not under half: off
    assert SG.effective_stall_timeout(0, 600) == 0
    assert SG.effective_stall_timeout(149, 300) == 149


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_liveness_open_calls_and_silence():
    c = _Clock()
    lv = SG.Liveness(clock=c)
    lv.on_event("model.call_start")
    c.t = 200
    assert lv.open_calls == 1 and lv.looks_stalled(180)
    lv.on_event("model.call_finished")
    c.t = 500
    assert not lv.looks_stalled(180)                      # silent, but nothing open


def _run_wait(events, deadline, stall, poll=0.01):
    """Drive SG.wait with a fake clock that advances 1 s per real poll."""
    c = _Clock()
    lv = SG.Liveness(clock=c)
    done = asyncio.Event()

    async def ticker():
        while True:
            await asyncio.sleep(poll / 2)
            c.t += 1
            for at, ev in list(events):
                if c.t >= at:
                    events.remove((at, ev))
                    if ev == "DONE":
                        done.set()
                    else:
                        lv.on_event(ev)

    async def main():
        t = asyncio.ensure_future(ticker())
        try:
            return await SG.wait(done, lv, deadline, stall, log=quiet, clock=c, poll=poll)
        finally:
            t.cancel()
    return asyncio.run(main())


def test_wait_reports_a_stall():
    assert _run_wait([(1, "model.call_start")], deadline=10_000, stall=20) == "stalled"


def test_wait_finishes_normally():
    assert _run_wait([(1, "model.call_start"), (5, "model.call_finished"), (6, "DONE")],
                     deadline=10_000, stall=20) == "done"


def test_streaming_events_mean_not_stalled():
    ev = [(1, "model.call_start")] + [(i, "assistant.reasoning_delta") for i in range(5, 400, 10)]
    ev.append((400, "DONE"))
    assert _run_wait(ev, deadline=10_000, stall=20) == "done"


def test_wait_times_out_at_the_deadline():
    assert _run_wait([], deadline=50, stall=0) == "timeout"


def test_can_retry_needs_a_third_of_the_timeout():
    c = _Clock()
    assert SG.can_retry(400, 600, clock=c)
    c.t = 250
    assert not SG.can_retry(400, 600, clock=c)


def test_restore_puts_files_back(tmp_path):
    (tmp_path / "a.txt").write_text("base\n")
    (tmp_path / ".gitignore").write_text(".harness/\n")
    (tmp_path / ".harness").mkdir()
    _init(tmp_path)
    (tmp_path / "a.txt").write_text("edited before the phase\n")
    snap = SG.snapshot(tmp_path, [".harness/review.md"])
    (tmp_path / "a.txt").write_text("half-done edit\n")
    (tmp_path / "new.txt").write_text("new\n")
    (tmp_path / ".harness" / "review.md").write_text("partial")
    (tmp_path / ".harness" / "run-state.json").write_text("{}")
    assert SG.restore(tmp_path, snap, log=quiet)
    assert (tmp_path / "a.txt").read_text() == "edited before the phase\n"
    assert not (tmp_path / "new.txt").exists()
    assert not (tmp_path / ".harness" / "review.md").exists()
    assert (tmp_path / ".harness" / "run-state.json").exists()    # harness state kept


def test_merge_usage_and_record():
    m = SG.merge_usage({"premium_cost": 1.0, "models": {"a": {"n": 1}}, "source": "x"},
                       {"premium_cost": 2.0, "models": {"a": {"n": 2}}, "source": "y"})
    assert m["premium_cost"] == 3.0 and m["models"]["a"]["n"] == 3 and m["source"] == "y"
    run = SimpleNamespace(iterations={})
    SG.record(run, "validation")
    SG.record(run, "coding")
    assert SG.total(run) == 2


# ------------------------------------------------------------- #26
def _plan(tmp_path, rows):
    (tmp_path / ".harness").mkdir(exist_ok=True)
    f = tmp_path / ".harness" / "prompt-steps.md"
    f.write_text("## Impacted Files\n| ID | Path | Role |\n|---|---|---|\n"
                 + "".join(f"| F{i} | {p} | x |\n" for i, p in enumerate(rows)) + "## Next\n")
    return f


PROPS = "mpa-config/src/main/resources/properties"


def test_every_folder_placeholder_is_accepted(tmp_path):
    for env in ("dev", "qa", "prod"):
        (tmp_path / PROPS / env).mkdir(parents=True)
        (tmp_path / PROPS / env / "services.properties").write_text("x=1\n")
    f = _plan(tmp_path, [f"{PROPS}/<env>/services.properties"])
    assert check_placeholders(f, log=quiet, repo_root=tmp_path) == []
    assert len(wildcard_matches(tmp_path, f"{PROPS}/<env>/services.properties")) == 3


def test_placeholder_matching_nothing_still_halts(tmp_path):
    (tmp_path / "src/main/java/webservice").mkdir(parents=True)
    p = "src/main/java/webservice/<MPA-totals-SOAP-interface>.java"
    f = _plan(tmp_path, [p])
    assert check_placeholders(f, log=quiet, repo_root=tmp_path) == [p]
    assert check_placeholders(f, log=quiet) == [p]          # no repo_root: as before


def test_scope_check_treats_placeholder_as_one_folder():
    approved = {f"{PROPS}/<env>/services.properties", "src/main/java/A.java"}
    assert path_approved(f"{PROPS}/qa/services.properties", approved)
    assert not path_approved(f"{PROPS}/qa/extra/services.properties", approved)
    assert not path_approved(f"{PROPS}/qa/other.properties", approved)
    assert path_approved("src/main/java/A.java", approved)
    assert path_approved(f"{PROPS}/dev/x.xml", {f"{PROPS}/*/x.xml"})


def test_execution_record_no_scope_addition_for_wildcard(tmp_path):
    f = _plan(tmp_path, [f"{PROPS}/<env>/services.properties"])
    rec = append_execution_record(f, tmp_path, [f"{PROPS}/dev/services.properties",
                                                f"{PROPS}/qa/services.properties"], "coding")
    assert rec["scope_additions"] == []
