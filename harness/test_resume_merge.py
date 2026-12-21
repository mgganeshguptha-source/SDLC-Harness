"""
test_resume_merge.py — the code PR target and the resume merge of the base branch.

Proves, with real git repos in temp folders and no SDK:
  - resume.py stops a resume with discard_code_on_resume: false when the
    workflow reported a conflict between the base branch and the run's code,
    with a message naming both options; nothing in the state or tree changes;
  - with discard on (and a run past coding) the same conflict is ignored and
    the code is rebuilt from the base tip;
  - the workflow step "Merge story branch into working branch" (run from
    harness.yml itself) merges a developer's base fix into the working branch,
    settles conflicts in harness files on its own, and undoes the merge and
    lists the files when code conflicts;
  - the workflow step "Resolve code PR target" finds the feature branch the
    story branch was created from, refuses to guess on a tie, honours
    pr_target, and does nothing for analysis runs or without a pattern.

Run:  python -m pytest test_resume_merge.py -v
"""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

import resume
import resume_basis as RB
from state import RunState

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "harness.yml"
CONFIG = 'test_command: "npm test"\nmodel: "m1"\n'


def _git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check:
        assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo, rel, text):
    p = Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _commit(repo, msg):
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-q", "-m", msg)


def _ident(repo):
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")


# ------------------------------------------------------------ resume.py
def _run(phase="code_review", completed=None):
    run = RunState(feature_id="F-1", story="story", current_phase=phase)
    run.status = "halted"
    run.completed_phases = completed if completed is not None else [
        "repo_instructions", "context", "design", "prompt_steps", "coding"]
    run.story_path = "stories/F-1/F-1.md"
    run.base_branch = "story"
    return run


@pytest.fixture
def svc(tmp_path):
    r = tmp_path / "svc"
    r.mkdir()
    _git(r, "init", "-q", "-b", "story")
    _ident(r)
    _write(r, "src/a.ts", "a-base\n")
    _write(r, ".harness/config.yaml", CONFIG)
    _write(r, "stories/F-1/F-1.md", "story\n")
    _commit(r, "base")
    _git(r, "checkout", "-q", "-b", "wip")
    _write(r, "src/a.ts", "a-by-harness\n")
    _commit(r, "wip")
    return r


def _save(repo, run, extra_config=""):
    (repo / ".harness/config.yaml").write_text(CONFIG + extra_config, encoding="utf-8")
    run.config_snapshot = RB.read_config_dict(repo / ".harness/config.yaml")
    run.save(repo / ".harness")


def test_read_merge_conflict(tmp_path):
    assert RB.read_merge_conflict(None) == []
    assert RB.read_merge_conflict(tmp_path / "none.txt") == []
    f = tmp_path / "c.txt"
    f.write_text("pom.xml\n\nsrc/a.ts\n", encoding="utf-8")
    assert RB.read_merge_conflict(f) == ["pom.xml", "src/a.ts"]


def test_message_names_both_options_and_the_files():
    msg = RB.merge_conflict_message("bugfix/X", "F-1", ["pom.xml", "src/a.ts"])
    assert "Option A" in msg and "Option B" in msg
    assert "git merge origin/bugfix/X" in msg and "git push origin harness-wip/F-1" in msg
    assert "discard_code_on_resume: true" in msg
    assert "Every manual change you made on 'bugfix/X'" in msg
    assert "- pom.xml" in msg and "- src/a.ts" in msg
    assert "harness-wip-backup/F-1" in msg


def test_conflict_with_discard_off_stops_the_resume(svc, tmp_path, capsys):
    _save(svc, _run("unit_testing"), "discard_code_on_resume: false\n")
    mark = tmp_path / "conflict.txt"
    mark.write_text("pom.xml\n", encoding="utf-8")
    rc = resume.main(["--repo", str(svc), "--base-ref", "story",
                      "--base-merge-conflict", str(mark)])
    out = capsys.readouterr().out
    assert rc == 2
    assert "RESUME STOPPED" in out and "Option A" in out and "Option B" in out
    run = RunState.load(svc / ".harness")
    assert run.current_phase == "unit_testing" and run.status == "halted"   # not saved
    assert (svc / "src/a.ts").read_text() == "a-by-harness\n"


def test_conflict_is_ignored_when_the_code_is_discarded(svc, tmp_path, capsys):
    _save(svc, _run("code_review"))                       # discard on by default
    mark = tmp_path / "conflict.txt"
    mark.write_text("src/a.ts\n", encoding="utf-8")
    rc = resume.main(["--repo", str(svc), "--base-ref", "story",
                      "--base-merge-conflict", str(mark)])
    assert rc == 0
    assert "no action needed" in capsys.readouterr().out
    assert (svc / "src/a.ts").read_text() == "a-base\n"
    assert RunState.load(svc / ".harness").current_phase == "coding"


def test_conflict_stops_a_run_that_never_reached_coding(svc, tmp_path):
    # discard on, but nothing to discard yet: the conflict still matters
    _save(svc, _run("context", completed=["repo_instructions"]))
    mark = tmp_path / "conflict.txt"
    mark.write_text("src/a.ts\n", encoding="utf-8")
    assert resume.main(["--repo", str(svc), "--base-ref", "story",
                        "--base-merge-conflict", str(mark)]) == 2


def test_no_conflict_file_resumes_normally(svc, tmp_path):
    _save(svc, _run("unit_testing"), "discard_code_on_resume: false\n")
    assert resume.main(["--repo", str(svc), "--base-ref", "story",
                        "--base-merge-conflict", str(tmp_path / "absent.txt")]) == 0


# --------------------------------------------- workflow steps, run for real
def _step_script(name: str) -> str:
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in wf["jobs"]["harness"]["steps"]:
        if step.get("name") == name:
            return step["run"]
    raise AssertionError(f"step not found: {name}")


def _run_step(name, cwd, env, exprs):
    script = _step_script(name)
    for k, v in exprs.items():
        script = script.replace("${{ " + k + " }}", v)
    left = re.findall(r"\$\{\{[^}]*\}\}", script)
    assert not left, left
    full_env = {**os.environ, **env}
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                          cwd=cwd, env=full_env, capture_output=True, text=True)


@pytest.fixture
def remote(tmp_path):
    """origin with master -> feature/S190 -> story; a clone checked out on
    harness-wip/F-1 holding the run's code and harness files."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _ident(seed)
    _write(seed, "src/a.ts", "a0\n")
    _write(seed, "pom.xml", "<deps/>\n")
    _commit(seed, "master")
    _git(seed, "push", "-q", "origin", "HEAD:master")
    _git(seed, "checkout", "-q", "-b", "feature/S190")
    _write(seed, "src/f.ts", "feature work\n")
    _commit(seed, "feature")
    _git(seed, "push", "-q", "origin", "feature/S190")
    _git(seed, "checkout", "-q", "-b", "feature/S191", "master")
    _write(seed, "src/g.ts", "other sprint\n")
    _commit(seed, "other feature")
    _git(seed, "push", "-q", "origin", "feature/S191")
    _git(seed, "checkout", "-q", "-b", "story", "feature/S190")
    _write(seed, ".harness/config.yaml", CONFIG)
    _write(seed, "stories/F-1/F-1.md", "story v1\n")
    _commit(seed, "story inputs")
    _git(seed, "push", "-q", "origin", "story")
    _git(seed, "checkout", "-q", "-b", "harness-wip/F-1")
    _write(seed, "src/a.ts", "a-by-harness\n")
    _write(seed, ".harness/run-state.json", '{"mode": "build", "current_phase": "coding"}\n')
    _commit(seed, "Harness WIP")
    _git(seed, "push", "-q", "origin", "harness-wip/F-1")
    svc = tmp_path / "service"
    _git(tmp_path, "clone", "-q", "-b", "harness-wip/F-1", str(origin), str(svc))
    _ident(svc)
    return {"origin": origin, "seed": seed, "svc": svc, "tmp": tmp_path}


def _dev_push(remote, path, text, msg="dev fix"):
    seed = remote["seed"]
    _git(seed, "checkout", "-q", "story")
    _write(seed, path, text)
    _commit(seed, msg)
    _git(seed, "push", "-q", "origin", "story")


def _merge(remote):
    env = {"HARNESS_RUN_BASE": "story", "RUNNER_TEMP": str(remote["tmp"])}
    return _run_step("Merge story branch into working branch (resume only)",
                     remote["svc"], env, {})


def test_merge_brings_a_base_fix_into_the_working_branch(remote):
    _dev_push(remote, "pom.xml", "<deps><dep/></deps>\n")
    r = _merge(remote)
    assert r.returncode == 0, r.stdout + r.stderr
    svc = remote["svc"]
    assert (svc / "pom.xml").read_text() == "<deps><dep/></deps>\n"     # dev fix in
    assert (svc / "src/a.ts").read_text() == "a-by-harness\n"           # run's code kept
    assert not (remote["tmp"] / "base-merge-conflict.txt").exists()
    assert "Merged 'story'" in r.stdout


def test_merge_is_a_no_op_when_nothing_is_new(remote):
    r = _merge(remote)
    assert r.returncode == 0 and "nothing to merge" in r.stdout


def test_story_conflict_is_settled_automatically(remote):
    svc = remote["svc"]
    _write(svc, "stories/F-1/F-1.md", "story as refreshed on wip\n")
    _commit(svc, "wip story copy")
    _dev_push(remote, "stories/F-1/F-1.md", "story v2 with answers\n")
    r = _merge(remote)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (svc / "stories/F-1/F-1.md").read_text() == "story v2 with answers\n"
    assert "settled automatically" in r.stdout
    assert not (remote["tmp"] / "base-merge-conflict.txt").exists()


def test_code_conflict_is_undone_and_listed(remote):
    _dev_push(remote, "src/a.ts", "a-by-developer\n")
    svc = remote["svc"]
    head = _git(svc, "rev-parse", "HEAD")
    r = _merge(remote)
    assert r.returncode == 0, r.stdout + r.stderr
    mark = remote["tmp"] / "base-merge-conflict.txt"
    assert RB.read_merge_conflict(mark) == ["src/a.ts"]
    assert _git(svc, "rev-parse", "HEAD") == head                       # merge undone
    assert _git(svc, "status", "--porcelain", "--untracked-files=no") == ""
    assert (svc / "src/a.ts").read_text() == "a-by-harness\n"


def _target(remote, base="story", mode="build", pattern="feature/*", override="",
            resume="false"):
    env_file = remote["tmp"] / "github_env"
    env_file.write_text("", encoding="utf-8")
    env = {"HARNESS_RUN_BASE": base, "GITHUB_ENV": str(env_file),
           "INPUT_PR_TARGET": override, "PR_TARGET_PATTERN": pattern}
    exprs = {"inputs.mode": mode, "inputs.resume": resume,
             "github.repository": "org/svc"}
    r = _run_step("Resolve code PR target", remote["svc"], env, exprs)
    return r, env_file.read_text(encoding="utf-8")


def test_target_is_the_feature_branch_the_story_came_from(remote):
    r, env = _target(remote)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "HARNESS_PR_TARGET=feature/S190" in env


def test_no_pattern_keeps_the_story_branch(remote):
    r, env = _target(remote, pattern="")
    assert r.returncode == 0 and env == ""


def test_analysis_runs_keep_the_story_branch(remote):
    r, env = _target(remote, mode="bug-analysis")
    assert r.returncode == 0 and env == "" and "Analysis run" in r.stdout


def test_override_is_used_and_checked(remote):
    r, env = _target(remote, override="feature/S191")
    assert r.returncode == 0 and "HARNESS_PR_TARGET=feature/S191" in env
    r, _ = _target(remote, override="feature/nope")
    assert r.returncode == 1 and "PR target not found" in r.stdout


def test_tie_is_refused(remote):
    # a second feature branch at the same commit as feature/S190
    seed = remote["seed"]
    _git(seed, "push", "-q", "origin", "feature/S190:refs/heads/feature/S190-copy")
    r, env = _target(remote)
    assert r.returncode == 1 and "PR target unclear" in r.stdout and env == ""


def test_no_match_is_refused(remote):
    r, env = _target(remote, pattern="release/*")
    assert r.returncode == 1 and "No PR target found" in r.stdout and env == ""


# ------------------------------------------ the code PR, run from harness.yml
def _raise_pr(remote, target):
    svc, tmp = remote["svc"], remote["tmp"]
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    gh = bindir / "gh"
    gh.write_text('#!/bin/bash\necho "$@" >> "$GH_LOG"\n'
                  'prev=""; for a in "$@"; do [ "$prev" = "--body-file" ] && cat "$a" >> "$GH_LOG"; '
                  'prev="$a"; done\n', encoding="utf-8")
    gh.chmod(0o755)
    ws = tmp / "ws"
    (ws / "engine").mkdir(parents=True, exist_ok=True)
    link = ws / "engine" / "harness"
    if not link.exists():
        link.symlink_to(Path(__file__).resolve().parent)
    out = tmp / "gh_output"
    out.write_text("", encoding="utf-8")
    env = {"HARNESS_RUN_BASE": "story", "GITHUB_OUTPUT": str(out),
           "GITHUB_WORKSPACE": str(ws), "GH_LOG": str(tmp / "gh.log"),
           "PATH": f"{bindir}:{os.environ['PATH']}", "GH_TOKEN": "x"}
    if target:
        env["HARNESS_PR_TARGET"] = target
    exprs = {"inputs.feature_id": "F-1", "github.actor": "dev", "github.run_id": "42",
             "env.HARNESS_RUN_BASE || inputs.base || github.ref_name": "story"}
    return _run_step("Open pull request with the change (success only)", svc, env, exprs)


def _wip_after_run(remote):
    """Developer fixed pom.xml on story; the working branch has it merged,
    plus the run's code and harness files (as the WIP commit holds them)."""
    _dev_push(remote, "pom.xml", "<deps><dep/></deps>\n")
    assert _merge(remote).returncode == 0
    svc = remote["svc"]
    _write(svc, ".harness/pr-body.md", "# PR\n")
    _write(svc, "src/b.ts", "new by harness\n")
    _commit(svc, "Harness WIP done")


def test_code_pr_to_feature_carries_code_and_developer_fix_only(remote):
    _wip_after_run(remote)
    r = _raise_pr(remote, "feature/S190")
    assert r.returncode == 0, r.stdout + r.stderr
    gh = (remote["tmp"] / "gh.log").read_text()
    assert "--base feature/S190" in gh
    origin = remote["origin"]
    br = _git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/harness/")
    files = _git(origin, "diff", "--name-only", "feature/S190", br).split()
    assert sorted(files) == ["pom.xml", "src/a.ts", "src/b.ts"]          # no stories/, no .harness/
    assert "Story branch: `story`" in gh and "This PR goes to `feature/S190`" in gh


def test_code_pr_without_target_goes_to_the_story_branch(remote):
    _wip_after_run(remote)
    r = _raise_pr(remote, "")
    assert r.returncode == 0, r.stdout + r.stderr
    gh = (remote["tmp"] / "gh.log").read_text()
    assert "--base story" in gh and "Story branch:" not in gh
    origin = remote["origin"]
    br = _git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/harness/")
    files = _git(origin, "diff", "--name-only", "story", br).split()
    assert sorted(files) == ["src/a.ts", "src/b.ts"]                     # pom fix already on story
