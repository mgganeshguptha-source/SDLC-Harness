"""Backlog B8 (run only this run's spec files), #21 (Angular plan paths and
paths in another repo) and #7 (unit_testing writes no test). No SDK, no npm."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

import baseline
import tests_written as TW
import validation
from config import HarnessConfig
from plan_check import check_plan, halt_message

FRONT = ('repo_stacks: ["angular-frontend"]\npre_validation_command: ""\ntest_filter: ""\n'
         'test_scope: "changed"\n')


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)


def _repo(tmp_path, cfg_text):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".harness").mkdir()
    (tmp_path / ".harness" / "config.yaml").write_text(cfg_text, encoding="utf-8")
    (tmp_path / ".gitignore").write_text(".harness/\nout.txt\n", encoding="utf-8")
    app = tmp_path / "src" / "app"
    app.mkdir(parents=True)
    (app / "old.component.ts").write_text("export class Old {}\n")
    (app / "old.component.spec.ts").write_text("stale\n")
    (app / "keep.component.spec.ts").write_text("stale too\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def _cfg(tmp_path):
    return HarnessConfig.load(tmp_path / ".harness", repo_root=tmp_path)


# ------------------------------------------------------------------ B8
def test_scoped_only_for_frontend(tmp_path):
    (tmp_path / ".harness").mkdir()
    (tmp_path / ".harness" / "config.yaml").write_text(FRONT)
    assert _cfg(tmp_path).scoped_tests()
    (tmp_path / ".harness" / "config.yaml").write_text('test_scope: "changed"\n')
    assert not _cfg(tmp_path).scoped_tests()          # backend: ignored
    (tmp_path / ".harness" / "config.yaml").write_text('test_scope: "bogus"\n')
    assert _cfg(tmp_path).test_scope == "all"


def test_scoped_command_shapes():
    c = SimpleNamespace(test_command="npm i && npx ng test --watch=false", target_module="")
    assert validation.scoped_test_command(c, ["src/app/a.spec.ts"]) == \
        "npm i && npx ng test --watch=false --include=src/app/a.spec.ts"
    c.test_command = "npm i && npm test"
    assert validation.scoped_test_command(c, ["src/app/a.spec.ts"]).endswith(
        "npm test -- --include=src/app/a.spec.ts")
    c.test_command = "npm run test -- --watch=false"
    assert validation.scoped_test_command(c, ["x.spec.ts"]).endswith(
        "--watch=false --include=x.spec.ts")
    c.test_command = "ng test {spec_files} --watch=false"
    assert validation.scoped_test_command(c, ["a.spec.ts", "b.spec.ts"]) == \
        "ng test --include=a.spec.ts --include=b.spec.ts --watch=false"
    c.test_command, c.target_module = "cd web && npx ng test", "web"
    assert validation.scoped_test_command(c, ["web/src/app/a.spec.ts"]).endswith(
        "--include=src/app/a.spec.ts")


def test_placeholder_removed_when_not_scoped(tmp_path):
    (tmp_path / ".harness").mkdir()
    (tmp_path / ".harness" / "config.yaml").write_text(
        'test_command: "ng test {spec_files} --watch=false"\ntest_filter: ""\n')
    assert _cfg(tmp_path).resolved_test_command() == "ng test  --watch=false"


def test_run_spec_files_new_and_changed_only(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    r = _repo(tmp_path, FRONT)
    (r / "src/app/new.component.spec.ts").write_text("new\n")
    (r / "src/app/old.component.spec.ts").write_text("updated\n")
    assert validation.run_spec_files(r) == ["src/app/new.component.spec.ts",
                                            "src/app/old.component.spec.ts"]


def test_gate_runs_only_this_runs_specs(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    r = _repo(tmp_path, FRONT + 'test_command: "echo {spec_files} > out.txt"\n'
                        'min_coverage: 0\n')
    (r / "src/app/new.component.spec.ts").write_text("new\n")
    vr = validation.run_validation(r, r / ".harness", log=lambda *_: None,
                                   changed_files=["src/app/old.component.ts"])
    assert vr.passed
    ran = (r / "out.txt").read_text()
    assert "--include=src/app/new.component.spec.ts" in ran
    assert "keep.component.spec.ts" not in ran


def test_no_spec_with_coverage_bar_fails_as_coverage(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    r = _repo(tmp_path, FRONT + 'test_command: "exit 9"\nmin_coverage: 0.8\n')
    vr = validation.run_validation(r, r / ".harness", log=lambda *_: None,
                                   changed_files=["src/app/old.component.ts"])
    assert not vr.passed and vr.failure_kind == "coverage"
    assert vr.summary == "NO TESTS FOR THE CHANGE"


def test_no_spec_without_bar_builds_only(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    r = _repo(tmp_path, FRONT + 'test_command: "exit 9"\nmin_coverage: 0\n'
                        'compile_command: "echo built > out.txt"\n')
    vr = validation.run_validation(r, r / ".harness", log=lambda *_: None,
                                   changed_files=["src/app/old.component.html"])
    assert vr.passed and (r / "out.txt").read_text().strip() == "built"


def test_baseline_runs_build_not_suite(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    monkeypatch.setenv("HARNESS_RESUMED", "true")       # no saved-result lookup
    r = _repo(tmp_path, FRONT + 'test_command: "exit 9"\n'
                        'compile_command: "echo built > out.txt"\nruns_build: true\n')
    run = SimpleNamespace(mode="build", baseline={}, completed_phases=[],
                          save=lambda d: None)
    assert baseline.ensure(run, r, r / ".harness", log=lambda *_: None)
    assert run.baseline["status"] == "pass"
    assert (r / "out.txt").read_text().strip() == "built"


def test_baseline_skipped_without_compile_command(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_BASE_BRANCH", raising=False)
    r = _repo(tmp_path, FRONT + 'test_command: "exit 9"\nruns_build: true\n')
    run = SimpleNamespace(mode="build", baseline={}, completed_phases=[])
    logs = []
    assert baseline.ensure(run, r, r / ".harness", log=logs.append)
    assert not run.baseline and any("check skipped" in l for l in logs)


# ------------------------------------------------------------------ #21
def _plan(tmp_path, rows):
    (tmp_path / ".harness").mkdir(exist_ok=True)
    body = "## Impacted Files\n| ID | Path | Role |\n|----|------|------|\n"
    body += "".join(f"| F{i} | {p} | x |\n" for i, p in enumerate(rows))
    f = tmp_path / ".harness" / "prompt-steps.md"
    f.write_text(body + "## Next\n")
    return f


def test_angular_paths_checked(tmp_path):
    (tmp_path / "src/app/claims").mkdir(parents=True)
    f = _plan(tmp_path, ["src/app/claims/c.service.ts", "src/app/newfolder/n.component.ts"])
    r = check_plan(tmp_path, f, "", log=lambda *_: None)
    assert r.checked == 2 and not r.halts


def test_angular_root_missing_flagged(tmp_path):
    f = _plan(tmp_path, ["src/app/x.ts"])
    r = check_plan(tmp_path, f, "", log=lambda *_: None)
    assert r.missing_dirs and r.halts


def test_path_in_another_repo_flagged(tmp_path):
    (tmp_path / "src/app").mkdir(parents=True)
    f = _plan(tmp_path, ["mpa-web/src/app/reimb/form.component.ts",
                         "dx_mpa_responsive:src/app/x.ts", "../other/src/app/y.ts"])
    r = check_plan(tmp_path, f, "", log=lambda *_: None)
    assert [o.planned_path for o in r.outside] == [
        "mpa-web/src/app/reimb/form.component.ts", "dx_mpa_responsive:src/app/x.ts",
        "../other/src/app/y.ts"]
    assert r.checked == 0
    assert "run the story" in halt_message(r, f)


def test_module_folder_that_exists_is_fine(tmp_path):
    (tmp_path / "web/src/app").mkdir(parents=True)
    f = _plan(tmp_path, ["web/src/app/a.ts"])
    r = check_plan(tmp_path, f, "", log=lambda *_: None)
    assert r.checked == 1 and not r.halts


def test_src_application_is_not_src_app(tmp_path):
    f = _plan(tmp_path, ["src/application/a.ts"])
    r = check_plan(tmp_path, f, "", log=lambda *_: None)
    assert not r.halts and r.checked == 0


# ------------------------------------------------------------------ #7
class _SM:
    def __init__(self, repo):
        self.repo_root, self.harness_dir, self.logs = repo, repo / ".harness", []
        self._validator = None

    def log(self, m):
        self.logs.append(m)


def _run(**kw):
    saved = []
    base = dict(feature_id="F-1", mode="build", iterations={}, approvals={},
                changed_main_files=["src/app/old.component.ts"],
                no_tests_reason="", status="running", current_phase="unit_testing",
                last_feedback="", halt_gate=None, halt_detail="")
    base.update(kw)
    r = SimpleNamespace(**base)
    r.save = lambda d: saved.append(1)
    return r


PH_UT = SimpleNamespace(id="unit_testing")


def test_test_written_carries_on(tmp_path):
    r = _repo(tmp_path, FRONT)
    sm, run = _SM(r), _run()
    before = TW.snapshot(r, _cfg(r))
    (r / "src/app/old.component.spec.ts").write_text("real test\n")
    assert not TW.after_phase(sm, run, PH_UT, before)


def test_no_test_loops_back_once_then_halts(tmp_path):
    r = _repo(tmp_path, FRONT)
    sm, run = _SM(r), _run()
    before = TW.snapshot(r, _cfg(r))
    assert TW.after_phase(sm, run, PH_UT, before) and run.status == "running"
    assert "NO TESTS WRITTEN" in run.last_feedback
    assert TW.after_phase(sm, run, PH_UT, before) and run.status == "halted"
    assert run.halt_gate == "no_tests"


def test_reason_accepted_in_build_mode_and_goes_to_pr(tmp_path):
    r = _repo(tmp_path, FRONT)
    sm, run = _SM(r), _run()
    before = TW.snapshot(r, _cfg(r))
    (r / TW.NO_TESTS_FILE).write_text("Template-only change: a label text, no logic.")
    assert not TW.after_phase(sm, run, PH_UT, before)
    (r / ".harness/pr-body.md").write_text("# PR\n")
    assert TW.add_to_pr_body(r, run)
    assert "Template-only change" in (r / ".harness/pr-body.md").read_text()


def test_reason_not_accepted_in_unit_test_mode(tmp_path):
    r = _repo(tmp_path, FRONT)
    sm, run = _SM(r), _run(mode="unit-test")
    before = TW.snapshot(r, _cfg(r))
    (r / TW.NO_TESTS_FILE).write_text("Template-only change: a label text, no logic.")
    assert TW.after_phase(sm, run, PH_UT, before)


def test_nothing_to_test_when_no_production_change(tmp_path):
    r = _repo(tmp_path, FRONT)
    sm, run = _SM(r), _run()
    run.changed_main_files = []
    assert not TW.after_phase(sm, run, PH_UT, TW.snapshot(r, _cfg(r)))
