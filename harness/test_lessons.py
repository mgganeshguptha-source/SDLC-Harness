"""
test_lessons.py — memory step 1: gate failures are captured and resolved,
with no SDK and no network.

  - a review failure cleared by a code change in the same run is VALIDATED,
    with a fix summary naming the files (no code stored)
  - cleared with no code change -> INCONCLUSIVE (flaky / reviewer variance)
  - cleared by deleting a test -> INCONCLUSIVE (tests weakened)
  - cleared after the story changed -> INCONCLUSIVE (inputs changed)
  - cleared in a later run -> INCONCLUSIVE (a person may have changed things)
  - a gate that runs out of retries is ONE terminal lesson; earlier attempts
    are superseded
  - lessons_capture: false writes nothing
  - signatures ignore paths, line numbers and numbers; excerpts are redacted

Run:  python -m pytest test_lessons.py -q
"""
import json
import subprocess
import tempfile
from pathlib import Path

import lessons as L
from test_state_machine import ScriptedExecutor, _drive, _hd, _new_run, _sm


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _repo(d):
    repo = Path(d)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "src/main/java").mkdir(parents=True)
    (repo / "src/test/java").mkdir(parents=True)
    (repo / "src/main/java/Member.java").write_text("class Member {}\n")
    (repo / "src/test/java/MemberTest.java").write_text(
        "class MemberTest {\n  @Test void a() {}\n}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


class ReviewLoopExecutor(ScriptedExecutor):
    """code_review requests changes `fails` times, then passes. Each coding run
    calls `on_coding(n)` so a test can decide what the 'fix' does."""

    def __init__(self, fails=1, on_coding=None, **kw):
        super().__init__(**kw)
        self.fails = fails
        self.reviews = 0
        self.codings = 0
        self.on_coding = on_coding or (lambda ex, n, run: None)

    def run_phase(self, phase, run):
        code = super().run_phase(phase, run)
        if phase.id == "coding":
            self.codings += 1
            self.on_coding(self, self.codings, run)
        if phase.id == "code_review":
            self.reviews += 1
            if self.reviews <= self.fails:
                (self.repo_root / ".harness" / "review.md").write_text(
                    "VERDICT: CHANGES_REQUESTED\n"
                    "[ISSUE]: (CORRECTNESS) EligibilityClient bean is not registered "
                    "at /home/runner/work/x/x/src/main/java/MemberConfig.java:42\n",
                    encoding="utf-8")
        return code


def _lessons(repo):
    files = sorted((repo / "metrics" / "lessons").rglob("*.jsonl"))
    out = {}
    for f in files:
        for line in f.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                old = out.get(r["id"])
                # Newest state wins (history length breaks a same-second tie).
                if old is None or (r["updated_at"], len(r["history"])) >= (
                        old["updated_at"], len(old["history"])):
                    out[r["id"]] = r
    return out


def _review(recs):
    return [r for r in recs.values() if r["gate"] == "code_review"]


def _write_fix(ex, n, run):
    (ex.repo_root / "src/main/java").mkdir(parents=True, exist_ok=True)
    (ex.repo_root / "src/main/java/MemberConfig.java").write_text(
        f"class MemberConfig {{ /* attempt {n} */ }}\n")


# ---- resolution rules ------------------------------------------------------

def test_review_fix_in_same_run_is_validated(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "100")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=_write_fix), _hd(d))
        run = _drive(sm, _new_run())
        assert run.status == "done"
        recs = _review(_lessons(repo))
        assert len(recs) == 1
        r = recs[0]
        assert r["state"] == "validated", r
        assert r["phase"] == "code_review" and r["loop_to"] == "coding"
        assert "MemberConfig.java" in r["fix_summary"]
        assert "coding" in r["fix_phases"]
        assert r["signature"].startswith("code_review:")
        # No code and no runner path stored.
        blob = json.dumps(r)
        assert "/* attempt" not in blob and "/home/runner" not in blob
        assert "_tree" not in r and "_counter" not in r


def test_pass_with_no_code_change_is_inconclusive(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "101")

    def first_only(ex, n, run):
        if n == 1:
            _write_fix(ex, n, run)

    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=first_only), _hd(d))
        run = _drive(sm, _new_run())
        r = _review(_lessons(repo))[0]
        assert r["state"] == "inconclusive"
        assert "no code change" in r["reason"]


def test_fix_that_deletes_a_test_is_inconclusive(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "102")

    def delete_test(ex, n, run):
        _write_fix(ex, n, run)
        if n == 2:
            (ex.repo_root / "src/test/java/MemberTest.java").unlink()

    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=delete_test), _hd(d))
        _drive(sm, _new_run())
        r = _review(_lessons(repo))[0]
        assert r["state"] == "inconclusive"
        assert "weakened" in r["reason"]


def test_fix_that_disables_a_test_is_inconclusive(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "103")

    def disable_test(ex, n, run):
        _write_fix(ex, n, run)
        if n == 2:
            (ex.repo_root / "src/test/java/MemberTest.java").write_text(
                "class MemberTest {\n  @Disabled @Test void a() {}\n}\n")

    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=disable_test), _hd(d))
        _drive(sm, _new_run())
        r = _review(_lessons(repo))[0]
        assert r["state"] == "inconclusive" and "weakened" in r["reason"]


def test_story_change_between_attempts_is_inconclusive(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "104")

    def change_story(ex, n, run):
        _write_fix(ex, n, run)
        run.story_sha256 = f"story-{n}"

    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=change_story), _hd(d))
        _drive(sm, _new_run())
        r = _review(_lessons(repo))[0]
        assert r["state"] == "inconclusive"
        assert "story_sha256" in r["reason"]


def test_retries_exhausted_is_one_terminal_lesson(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "105")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=99, on_coding=_write_fix), _hd(d))
        run = _drive(sm, _new_run())
        assert run.status == "halted"
        recs = _review(_lessons(repo))
        states = sorted(r["state"] for r in recs)
        terminal = [r for r in recs if r["terminal"]]
        assert len(terminal) == 1 and terminal[0]["state"] == "captured"
        assert terminal[0]["halt_gate"] == "code_review"
        assert all(s in ("captured", "superseded") for s in states)
        assert states.count("captured") == 1
        sup = [r for r in recs if r["state"] == "superseded"]
        assert sup and all("same way" in r["reason"] for r in sup)


def test_halt_resolved_in_a_later_run_is_inconclusive(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "106")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        ex = ReviewLoopExecutor(fails=99, on_coding=_write_fix)
        sm = _sm(ex, _hd(d))
        run = _drive(sm, _new_run())
        assert run.status == "halted"
        tid = [r for r in _review(_lessons(repo)) if r["terminal"]][0]["id"]

        # A resume in a new Actions run: the reviewer now passes.
        monkeypatch.setenv("GITHUB_RUN_ID", "107")
        ex.fails = 0
        run.status = "running"
        run.halt_gate = None
        run.review_attempts = 0
        run.iterations = {}
        run.current_phase = "code_review"
        run = _drive(sm, run)
        assert run.status == "done"
        r = _lessons(repo)[tid]
        assert r["state"] == "inconclusive" and "later run" in r["reason"]
        # The resumed run wrote its own file.
        assert len(list((repo / "metrics" / "lessons").rglob("*.jsonl"))) == 2


def test_capture_off_writes_nothing(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "108")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        hd = _hd(d)
        (hd / "config.yaml").write_text("lessons_capture: false\n")
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=_write_fix), hd)
        _drive(sm, _new_run())
        assert not (repo / "metrics" / "lessons").exists()


def test_skip_list_leaves_a_gate_out(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "109")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        hd = _hd(d)
        (hd / "config.yaml").write_text("lessons_capture_skip: [code_review]\n")
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=_write_fix), hd)
        _drive(sm, _new_run())
        assert _review(_lessons(repo)) == []


def test_no_git_repo_still_captures(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "110")
    with tempfile.TemporaryDirectory() as d:
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=_write_fix), _hd(d))
        run = _drive(sm, _new_run())
        assert run.status == "done"
        r = _review(_lessons(Path(d)))[0]
        assert r["state"] == "inconclusive"
        assert "could not compare" in r["reason"]


# ---- text helpers ----------------------------------------------------------

def test_signature_ignores_paths_and_numbers():
    a = ["[ERROR] /home/runner/work/a/a/src/main/java/X.java:[12,5] cannot find symbol 'Foo'"]
    b = ["[ERROR] /tmp/build/src/main/java/X.java:[88,9] cannot find symbol 'Foo'"]
    c = ["[ERROR] /tmp/build/src/main/java/X.java:[88,9] cannot find symbol 'Bar'"]
    assert L.signature("compile", a)[0] == L.signature("compile", b)[0]
    assert L.signature("compile", a)[0] != L.signature("compile", c)[0]
    assert L.signature("compile", a)[0] != L.signature("test_build", a)[0]


def test_excerpt_is_redacted():
    text = ("[ERROR] member 123-45-6789 jane.doe@acme.org failed\n"
            "token: ghp_abcdefghijklmnopqrstuvwxyz0123\n"
            "Caused by: java.lang.IllegalStateException at /home/runner/work/r/r/src/A.java:3\n")
    out = "\n".join(L.excerpt(text))
    assert "123-45-6789" not in out and "jane.doe@acme.org" not in out
    assert "ghp_" not in out and "/home/runner" not in out
    assert "IllegalStateException" in out


# ---- baseline report (memory step 0) ---------------------------------------

def test_story_stats_sum_all_runs_of_a_story():
    import harness_report as HR
    recs = [
        {"feature_id": "A", "repo": "r", "status": "halted", "phase_seq": "context",
         "nano_aiu_total": 10, "tokens_total": 100, "nano_aiu_context": 10},
        {"feature_id": "A", "repo": "r", "status": "done",
         "phase_seq": "context,coding,code_review,coding,code_review",
         "nano_aiu_total": 30, "tokens_total": 300, "nano_aiu_context": 5,
         "loopback_review": 1},
        {"feature_id": "B", "repo": "r", "status": "halted", "phase_seq": "context",
         "nano_aiu_total": 7, "tokens_total": 70},
        {"schema_version": 1, "status": "pass"},          # a baseline record: ignored
    ]
    st = HR.story_stats(recs)
    assert st["stories"] == 2 and st["completed"] == 1
    assert st["runs_per_completed_story"] == 2
    assert st["nano_aiu_per_completed_story"] == 40
    assert st["tokens_per_completed_story"] == 400
    assert st["context_nano_aiu_per_completed_story"] == 15
    assert st["phase_reruns_per_completed_story"] == 2
    assert st["loopbacks_per_completed_story"] == 1


def test_repeat_failure_rate_counts_other_runs_not_retries():
    import harness_report as HR

    def l(i, run, sig, state="validated", t="2026-12-01T00:00:0"):
        return {"id": i, "repo": "r", "signature": sig, "state": state, "gate": "compile",
                "captured_at": f"{t}{i[-1]}Z", "updated_at": f"{t}{i[-1]}Z", "history": [1],
                "fingerprint": {"run_id": run}, "signature_text": sig}
    lessons = [l("L1", "1", "s1", "superseded"), l("L2", "1", "s1"),
               l("L3", "2", "s1"), l("L4", "3", "s2")]
    st = HR.lesson_stats(lessons)
    assert st["failures"] == 3 and st["repeat_failures"] == 1
    assert st["repeat_failure_rate"] == round(1 / 3, 3)
    assert st["top_signatures"][0]["count"] == 2


def test_report_reads_lessons_written_by_a_run(monkeypatch):
    import harness_report as HR
    monkeypatch.setenv("GITHUB_RUN_ID", "200")
    with tempfile.TemporaryDirectory() as d:
        repo = _repo(d)
        sm = _sm(ReviewLoopExecutor(fails=1, on_coding=_write_fix), _hd(d))
        _drive(sm, _new_run())
        lessons = HR.load_lessons(repo / "metrics")
        assert [x["state"] for x in lessons if x["gate"] == "code_review"] == ["validated"]
        # Lesson files are .jsonl: never mistaken for per-run metrics records.
        assert HR.load(repo / "metrics") == []
        s = HR.summary([], lessons)
        assert s["lessons"]["by_state"]["validated"] >= 1


# ---- what text a halt records ----------------------------------------------

def _halted_run(**kw):
    from state import RunState
    r = RunState(feature_id="OP014-38525", story="s", current_phase="bug_analysis",
                 status="running", mode="analysis")
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def test_clarification_halt_records_the_questions_not_stale_feedback(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "300")
    with tempfile.TemporaryDirectory() as d:
        hd = _hd(d)
        run = _halted_run(last_feedback="You asked for other repos and they are now "
                                        "checked out; see REFERENCE REPOS below.")
        snap = L.before(run)
        # What the analysis gate does at a clarification halt.
        run.clarification_log = [
            {"run_id": "299", "questions": ["an older run's question"]},
            {"run_id": "300", "questions": [
                "[NEEDS CLARIFICATION]: The Optum DeepLink value needs to land on "
                "the prior-auth page. Which SSO endpoint and relay state?"]},
        ]
        run.status, run.halt_gate = "needs_input", "clarification"
        run.halt_detail = "analysis: 1 open question(s)"
        L.observe(snap, run, Path(d), hd, log=lambda *_: None)
        r = list(_lessons(Path(d)).values())[0]
        assert r["gate"] == "clarification" and r["terminal"] is True
        assert "Optum DeepLink" in r["error_excerpt"][0]
        assert "REFERENCE REPOS" not in json.dumps(r)
        assert "older run" not in json.dumps(r)
        assert "Optum DeepLink" in r["signature_text"]


def test_clarification_halt_without_log_falls_back_to_halt_detail(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "301")
    with tempfile.TemporaryDirectory() as d:
        run = _halted_run(last_feedback="stale instruction from an earlier step")
        snap = L.before(run)
        run.status, run.halt_gate = "needs_input", "clarification"
        run.halt_detail = "context: 2 open question(s)"
        L.observe(snap, run, Path(d), _hd(d), log=lambda *_: None)
        r = list(_lessons(Path(d)).values())[0]
        assert r["error_excerpt"] == ["context: 2 open question(s)"]


def test_plain_halt_prefers_halt_detail(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "302")
    with tempfile.TemporaryDirectory() as d:
        run = _halted_run(last_feedback="stale instruction from an earlier step")
        snap = L.before(run)
        run.status, run.halt_gate = "halted", "config_error"
        run.halt_detail = "mvnw exited 126: permission denied"
        L.observe(snap, run, Path(d), _hd(d), log=lambda *_: None)
        r = list(_lessons(Path(d)).values())[0]
        assert "126" in r["error_excerpt"][0]
        assert "stale" not in json.dumps(r)
