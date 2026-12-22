"""The start-of-run check of .harness/repo_list.yaml (repo_list_check.py).
Real `git ls-remote` against local bare repos; no network, no SDK."""
import json
import subprocess
from pathlib import Path

import pytest

import reference_repos as RR
import repo_list_check as RC


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


@pytest.fixture
def server(tmp_path, monkeypatch):
    """acme/mpa with branches master, PM_Sep, feature/PM_Oct and tag v1."""
    src = tmp_path / "git" / "src"
    src.mkdir(parents=True)
    _git(src, "init", "-q", "-b", "master")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "x")
    for b in ("PM_Sep", "feature/PM_Oct"):
        _git(src, "branch", b)
    _git(src, "tag", "v1")
    bare = tmp_path / "git" / "acme" / "mpa.git"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    monkeypatch.setenv("GITHUB_SERVER_URL", f"file://{tmp_path / 'git'}")
    for v in ("GITHUB_STEP_SUMMARY", "GITHUB_ACTIONS", "HARNESS_BASE_BRANCH"):
        monkeypatch.delenv(v, raising=False)
    return tmp_path


def _repo(tmp_path, *branches, name="acme/mpa", text=None, mode=None) -> str:
    h = tmp_path / "service" / ".harness"
    h.mkdir(parents=True)
    if text is None:
        text = "repos:\n" + "".join(f"  - name: {name}\n    branch: {b}\n" for b in branches)
    if text:
        (h / "repo_list.yaml").write_text(text)
    if mode:
        (h / "run-state.json").write_text(json.dumps({"mode": mode}))
    return str(h.parent)


def _main(repo, mode="bug-analysis", *extra):
    return RC.main(["--repo", repo, "--mode", mode, *extra])


@pytest.mark.parametrize("branch", ["master", "feature/PM_Oct", "v1"])
def test_existing_branch_or_tag_passes(server, branch, capsys):
    assert _main(_repo(server, branch)) == 0
    assert "all 1 listed" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["bug-analysis", "story-analysis", "analysis"])
def test_misspelt_branch_halts_analysis_with_a_suggestion(server, mode, capsys):
    assert _main(_repo(server, "PM_Spe"), mode) == 1
    out = capsys.readouterr().out
    assert "branch 'PM_Spe' not found. Did you mean 'PM_Sep'?" in out
    assert "HALTED" in out and "start the run again" in out


def test_branch_case_matters(server, capsys):
    assert _main(_repo(server, "pm_sep")) == 1
    assert "Did you mean 'PM_Sep'?" in capsys.readouterr().out


def test_last_part_of_a_branch_name_is_not_a_match(server):
    assert _main(_repo(server, "PM_Oct")) == 1        # only feature/PM_Oct exists


def test_build_only_warns(server, capsys):
    assert _main(_repo(server, "PM_Spe"), "build") == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "PM_Spe" in out and "HALTED" not in out


def test_unit_test_mode_is_not_checked(server, monkeypatch):
    monkeypatch.setattr(RC, "check", lambda e: pytest.fail("checked"))
    assert _main(_repo(server, "PM_Spe"), "unit-test") == 0


def test_every_problem_is_reported_at_once(server, capsys):
    text = ("default_branch: mastr\nrepos:\n  - name: acme/mpa\n"
            "  - name: acme/nope\n    branch: master\n")
    assert _main(_repo(server, text=text)) == 1
    out = capsys.readouterr().out
    assert "'mastr' (from default_branch) not found. Did you mean 'master'?" in out
    assert "acme/nope: repo not found, or the token cannot read it" in out


def test_resume_takes_the_mode_from_the_run_state(server, capsys):
    repo = _repo(server, "PM_Spe", mode="analysis")
    assert _main(repo, "build", "--resume") == 1       # the form's mode is ignored
    assert "resume again" in capsys.readouterr().out
    (Path(repo) / ".harness" / "run-state.json").write_text('{"mode": "build"}')
    assert _main(repo, "bug-analysis", "--resume") == 0


def test_missing_and_empty_lists_pass_and_an_invalid_one_halts(server):
    repo = _repo(server, text="")
    f = Path(repo) / ".harness" / "repo_list.yaml"
    assert _main(repo) == 0                            # run.py init reports it
    f.write_text("repos: []\n")
    assert _main(repo) == 0
    f.write_text("repos: [\n")
    assert _main(repo) == 1
    assert _main(repo, "build") == 0


@pytest.mark.parametrize("err", ["fatal: unable to access 'x': Could not resolve host: g",
                                 "fatal: ... The requested URL returned error: 503"])
def test_network_fault_is_retried_once_then_only_warns(server, monkeypatch, capsys, err):
    calls = []

    def fake(*a, **k):
        calls.append(a)
        return subprocess.CompletedProcess(a, 128, "", err)
    monkeypatch.setattr(RC.subprocess, "run", fake)
    assert _main(_repo(server, "master")) == 0
    assert len(calls) == 2 and "could not be checked" in capsys.readouterr().out


def test_timeout_only_warns(server, monkeypatch):
    def fake(*a, **k):
        raise subprocess.TimeoutExpired("git", 1)
    monkeypatch.setattr(RC.subprocess, "run", fake)
    assert _main(_repo(server, "master")) == 0


@pytest.mark.parametrize("err", [
    "remote: Repository not found.\nfatal: repository 'https://g/x.git/' not found",
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    "fatal: unable to access 'x': The requested URL returned error: 403"])
def test_refused_by_the_server_halts_without_a_retry(server, monkeypatch, err):
    calls = []

    def fake(*a, **k):
        calls.append(a)
        return subprocess.CompletedProcess(a, 128, "", err)
    monkeypatch.setattr(RC.subprocess, "run", fake)
    assert _main(_repo(server, "master")) == 1 and len(calls) == 1


def test_one_annotation_and_a_job_summary(server, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(server / "sum.md"))
    monkeypatch.setenv("HARNESS_BASE_BRANCH", "bugfix/X")
    assert _main(_repo(server, "PM_Spe")) == 1
    out = capsys.readouterr().out
    assert out.count("::error title=Repo list - run stopped::") == 1 and "on branch 'bugfix/X'" in out
    assert "PM_Sep" in (server / "sum.md").read_text()


def test_owner_comes_from_the_run_when_the_name_has_none(server, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "acme")
    assert RC.check_entry(RR.RepoEntry("mpa", "master", "default")).status == RC.OK
    monkeypatch.delenv("GITHUB_REPOSITORY_OWNER")
    assert RC.check_entry(RR.RepoEntry("mpa", "master", "default")).status == RC.NO_REPO


def test_workflow_runs_the_check_first_and_keeps_the_working_branch():
    import yaml
    wf = Path(__file__).resolve().parent.parent / ".github/workflows/harness.yml"
    data = yaml.safe_load(wf.read_text(encoding="utf-8"))
    steps = next(j["steps"] for j in data["jobs"].values()
                 if any(s.get("id") == "repo_list_check" for s in j.get("steps", [])))
    names = [s.get("name", "") for s in steps]
    at = next(i for i, s in enumerate(steps) if s.get("id") == "repo_list_check")
    for later in ("List available models", "Initialize run (fresh runs only)",
                  "Rewind state (resume only)", "Autorun (all phases)"):
        assert at < names.index(later)
    assert "COPILOT_GITHUB_TOKEN" in steps[at]["env"]
    assert not steps[at].get("continue-on-error")
    push = steps[names.index("Push working branch (always)")]
    assert "steps.repo_list_check.outcome != 'failure'" in push["if"]


@pytest.mark.parametrize("value,checked", [
    ("true", True), ("", True), ("false", False), ('"false"', False), ("off", False)])
def test_config_switch(server, capsys, value, checked):
    repo = _repo(server, "PM_Spe")
    (Path(repo) / ".harness" / "config.yaml").write_text(f"repo_list_check: {value}\n")
    assert _main(repo) == (1 if checked else 0)
    assert ("not checked" in capsys.readouterr().out) is (not checked)


def test_with_the_check_off_a_repo_that_cannot_be_cloned_still_halts(server):
    """repo_list_check: false only moves the halt to the clone."""
    import halt_gates as HG
    from phases import phase_by_id
    from test_analysis_mode import CLEAN_DOC, ScriptedExecutor, _run, _sm
    repo = Path(_repo(server, "PM_Spe"))
    hd = repo / ".harness"
    (hd / "config.yaml").write_text("repo_list_check: false\n")
    (hd / "bug-analysis.md").write_text(
        CLEAN_DOC + "\nREFERENCE REPO NEEDED: acme/mpa — SOAP client\n")
    run = _run()
    assert _main(str(repo)) == 0
    sm = _sm(ScriptedExecutor(doc=CLEAN_DOC), hd)
    assert sm._reference_request(run, phase_by_id("bug_analysis"), 0) is True
    assert run.status == "halted" and run.halt_gate == HG.REFERENCE_REPO
    assert "PM_Spe" in run.halt_detail
