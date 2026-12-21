"""
resume_basis.py — what a resume starts from, and the one rule for developers:

    Edit ONLY the story (base) branch. harness-wip/<feature> belongs to the harness.

Before this module a resume read .harness/config.yaml from the working branch,
so a config fix had to be made on harness-wip/<feature> AND on the base branch,
and a bad coding attempt left its edits on harness-wip for a developer to undo
by hand (OP014-40628, 2026-11-28: three coding attempts "fixed" errors that did
not exist; the developer had to revert the edits and fix the config on two
branches). Now:

  1. THE BASE IS RECORDED. `init` stores the base branch in run-state.json. A
     resume with a blank `base` uses it; a resume with a DIFFERENT base is
     refused (the workflow checks this before anything else runs), because the
     story, attachments and config would come from the wrong branch.

  2. DEVELOPER-OWNED FILES COME FROM BASE. The workflow copies
     .harness/config.yaml (and .harness/repo_list.yaml) from origin/<base> over
     the working branch's copy on every resume. This module checks the YAML and
     logs which keys changed since the last attempt, with a warning for keys that
     only affect phases this resume will not re-run.

  3. BAD CODE IS DISCARDED, NOT HAND-FIXED. With `discard_code_on_resume: true`
     (the default, set in config.yaml on the base branch) a resume of a run that
     reached coding re-enters at coding on a working tree rebuilt from the
     CURRENT tip of the base branch — so any code fix the developer pushed there
     is included — plus the harness's own files. Context, design and the
     approved plan are kept, so only the code is redone. The workflow pushes the
     working branch to harness-wip-backup/<feature> before the resume, so
     nothing is lost.

  4. A CODE FIX ON BASE IS NEVER LEFT OUT. With discard off (or before coding
     ran) the workflow merges the latest base into the working branch first;
     a conflict in a non-harness file stops the resume via
     merge_conflict_message() unless the code is being discarded.

Carried over a discard: the run workspace (.harness/) and the context files
(.github/story-context-files/). .github/copilot-instructions.md goes back to
what the repo_instructions phase wrote (its snapshot); everything else,
protected paths included, is exactly the base tip.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

try:
    import yaml  # PyYAML
except Exception:  # pragma: no cover
    yaml = None

# Files under .harness/ that a developer owns. Every other .harness/ file is
# written by the harness.
DEVELOPER_OWNED = (".harness/config.yaml", ".harness/repo_list.yaml")

# Copy of .github/copilot-instructions.md taken right after the repo_instructions
# phase wrote it. The documentation phase edits the same file later, so without
# this a discard could not give back what repo_instructions produced.
REPO_INSTRUCTIONS_FILE = ".github/copilot-instructions.md"
REPO_INSTRUCTIONS_SNAPSHOT = ".harness/repo-instructions-snapshot.md"

# Carried across a discard from the working branch: the harness's own files,
# and the toolkit skills/instructions the workflow copied in for this run.
_CARRY_DIRS = (".harness", ".github/story-context-files",
               ".github/skills", ".github/instructions")
_CARRY_PREFIXES = tuple(d + "/" for d in _CARRY_DIRS)
# Build wrappers the workflow adjusted on the runner (made executable, or
# replaced by a shim that calls the library store's Maven). Kept as they are.
_RUNNER_WRAPPERS = ("mvnw", "gradlew")

# Config keys whose value is a per-phase map: a change only matters for the
# phases that will run again.
_PHASE_MAP_KEYS = ("phase_models", "phase_skills", "phase_file_scope",
                   "phase_timeouts")

# Keys read only by the baseline build, which a resume never repeats.
_BASELINE_KEYS = ("test_command", "test_timeout")


# ---------------------------------------------------------------- config file
def config_yaml_problem(harness_dir: Path) -> str | None:
    """Why .harness/config.yaml cannot be used, or None when it can.

    HarnessConfig.load() treats an unreadable file as empty and runs on the
    built-in defaults. That is how a stray quote in compile_command made a run
    execute the engine's sample command (`mvnw.cmd test -Dtest=OwnerTest`) on an
    Angular repo (OP014-40628, 2026-11-28). Checked once at init and on resume,
    so a broken file stops the run with its line number instead."""
    p = Path(harness_dir) / "config.yaml"
    if not p.exists():
        return (f"{p.name} is missing from .harness/ — every run needs the "
                f"service's .harness/config.yaml")
    if yaml is None:
        return None  # nothing to check with; load() behaves the same way
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as e:
        # context_mark is where the broken value starts (e.g. the opening quote
        # of a string with a stray quote); problem_mark is where the parser
        # gave up, often the next line.
        where = ""
        mark = getattr(e, "context_mark", None) or getattr(e, "problem_mark", None)
        if mark is not None:
            where = f" (line {mark.line + 1}, column {mark.column + 1})"
        first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        return f".harness/config.yaml is not valid YAML{where}: {first}"
    if data is not None and not isinstance(data, dict):
        return (".harness/config.yaml must be a list of `key: value` settings "
                f"(it parsed as {type(data).__name__})")
    return None


def read_config_dict(path: Path) -> dict:
    """The parsed config, or {} when it is missing or unreadable."""
    p = Path(path)
    if yaml is None or not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def stamp(run, harness_dir: Path, base_branch: str | None) -> None:
    """Record what this run started from (called by `init`)."""
    run.base_branch = (base_branch or "").strip()
    run.config_snapshot = read_config_dict(Path(harness_dir) / "config.yaml")


# ---------------------------------------------------------- config changes
def _short(v, n: int = 90) -> str:
    s = repr(v)
    return s if len(s) <= n else s[: n - 3] + "..."


def config_changes(old: dict, new: dict) -> list:
    """[(key, old, new)] for every setting that differs. Per-phase maps are
    compared per phase, as `phase_models.coding`."""
    out = []
    for k in sorted(set(old) | set(new), key=str):
        a, b = old.get(k), new.get(k)
        if a == b:
            continue
        if k in _PHASE_MAP_KEYS and isinstance(a or {}, dict) and isinstance(b or {}, dict):
            a, b = a or {}, b or {}
            for p in sorted(set(a) | set(b), key=str):
                if a.get(p) != b.get(p):
                    out.append((f"{k}.{p}", a.get(p), b.get(p)))
            continue
        out.append((str(k), a, b))
    return out


def report_config_changes(run, harness_dir: Path, base_ref: str, kept_phases,
                          log=print, fallback_old: dict | None = None) -> list:
    """Log which settings changed since the last attempt and store the new
    snapshot. Warn about changes that will have no effect on this resume."""
    new = read_config_dict(Path(harness_dir) / "config.yaml")
    old = getattr(run, "config_snapshot", None) or {}
    if not old and fallback_old:
        old = fallback_old  # run-state from before snapshots were recorded
    changes = config_changes(old, new) if old else []
    kept = set(kept_phases or [])
    if not old:
        log(f"  [resume] config: .harness/config.yaml taken from {base_ref} "
            f"(no earlier copy recorded to compare with)")
    elif not changes:
        log(f"  [resume] config: .harness/config.yaml taken from {base_ref} — "
            f"no setting changed since the last attempt")
    else:
        log(f"  [resume] config: .harness/config.yaml taken from {base_ref} — "
            f"{len(changes)} setting(s) changed since the last attempt:")
        for key, a, b in changes:
            log(f"      {key}: {_short(a)} -> {_short(b)}")
        idle = []
        for key, _a, _b in changes:
            top, _, phase = key.partition(".")
            if top in _PHASE_MAP_KEYS and phase in kept:
                idle.append(f"{key} (phase '{phase}' already passed and is not re-run)")
            elif top in _BASELINE_KEYS:
                idle.append(f"{key} (the baseline build on the untouched base is not "
                            f"repeated on a resume)")
        if idle:
            log("    These changes have NO effect on this resume:")
            for i in idle:
                log(f"      - {i}")
            log("    To use them, resume from an earlier phase or start a fresh run.")
            print("::warning title=Config change not used::"
                  + "; ".join(i.split(" (")[0] for i in idle)
                  + " changed but only affect(s) work this resume does not redo.")
    run.config_snapshot = new
    return changes


# ------------------------------------------------------------------ discard
def _git(repo: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def discard_code(run, repo: Path, base_ref: str, cfg, log=print) -> dict:
    """Throw away the code this run wrote: the working tree becomes the CURRENT
    tip of the base branch, and only the harness's own files are carried over.

    Why the base TIP and not the commit the run started from: the developer
    makes every fix on the base branch, including a code change a blocker asked
    for. Rebuilding from the tip picks that up; restoring files to the old
    starting commit would silently drop it. The PR is cut against the
    merge-base, so moving the working branch onto the tip is safe.

    Carried over from the working branch: .harness/ (run state, the approved
    plan, design, snapshots), .github/story-context-files/, the toolkit copies
    under .github/skills|instructions, and the runner's build wrappers. The story and
    attachments come from the tip, which is where the developer edits them.
    .github/copilot-instructions.md goes back to the repo_instructions
    snapshot when there is one. .gitignore entries the harness adds are added
    again.

    Returns {"restored": [...], "deleted": [...], "base_commit": sha}; raises
    RuntimeError when it cannot be done cleanly (the resume must then stop)."""
    import shutil
    import tempfile

    repo = Path(repo).resolve()
    tip = _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    if tip.returncode != 0 or not tip.stdout.strip():
        raise RuntimeError(f"{base_ref} cannot be resolved ({tip.stderr.strip()[:200]})")
    base_sha = tip.stdout.strip()

    # What changes, for the log: files that differ between the working branch
    # and the base tip, outside the carried-over paths.
    diff = _git(repo, "diff", "--name-status", "--no-renames", "HEAD", base_sha)
    if diff.returncode != 0:
        raise RuntimeError(f"git diff failed: {diff.stderr.strip()[:200]}")
    restored, deleted = [], []
    for line in diff.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status, path = parts[0].strip(), parts[-1].strip().replace("\\", "/")
        if path.startswith(_CARRY_PREFIXES):
            continue
        (deleted if status.startswith("D") else restored).append(path)

    # Carry the harness's own files across the reset.
    tmp = Path(tempfile.mkdtemp(prefix="harness-carry-"))
    carried = []
    try:
        for rel in _CARRY_DIRS:
            src = repo / rel
            if src.is_dir():
                shutil.copytree(src, tmp / rel)
                carried.append(rel)
        wrappers = {}
        for w in _RUNNER_WRAPPERS:
            f = repo / w
            if f.is_file():
                flag = _git(repo, "ls-files", "-v", "--", w).stdout[:1]
                wrappers[w] = (f.read_bytes(), f.stat().st_mode, flag.islower())
        reset = _git(repo, "reset", "-q", "--hard", base_sha)
        if reset.returncode != 0:
            raise RuntimeError(f"git reset to {base_ref} failed: {reset.stderr.strip()[:200]}")
        for rel in carried:
            dst = repo / rel
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(tmp / rel, dst)
        for w, (data, mode, assumed) in wrappers.items():
            f = repo / w
            f.write_bytes(data)
            f.chmod(mode)
            if assumed:
                _git(repo, "update-index", "--assume-unchanged", w)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    snap = repo / REPO_INSTRUCTIONS_SNAPSHOT
    if snap.is_file():
        ri = repo / REPO_INSTRUCTIONS_FILE
        ri.parent.mkdir(parents=True, exist_ok=True)
        ri.write_bytes(snap.read_bytes())
        log(f"  [resume]   {REPO_INSTRUCTIONS_FILE} put back to what repo_instructions wrote")
    if getattr(cfg, "manage_gitignore", False):
        try:
            from gitignore import ensure as _ensure_gitignore
            _ensure_gitignore(repo)
        except Exception as e:
            log(f"  [resume]   .gitignore entries not re-added ({e!r})")

    # Run state that described the discarded code.
    run.changed_main_files = []
    run.denied_writes = []
    run.last_validation_loopback = ""
    run.contract_output = {}
    _strip_execution_records(repo / ".harness" / "prompt-steps.md")

    log(f"  [resume] discard_code_on_resume: the code this run wrote is discarded — "
        f"the working tree is now {base_ref} @ {base_sha[:12]} plus the harness's "
        f"own files (.harness/, story context)")
    log(f"  [resume]   {len(restored)} file(s) back to the base version, "
        f"{len(deleted)} file(s) the run added removed")
    for p in (restored + deleted)[:40]:
        log(f"      - {p}")
    if len(restored) + len(deleted) > 40:
        log(f"      ... and {len(restored) + len(deleted) - 40} more")
    from state import current_run_id
    entries = list(getattr(run, "code_discards", None) or [])
    entries.append({"run_id": current_run_id(), "base_commit": base_sha,
                    "restored": len(restored), "deleted": len(deleted)})
    run.code_discards = entries
    return {"restored": restored, "deleted": deleted, "base_commit": base_sha}


# ----------------------------------------------------- base merge conflict
# On every resume the workflow merges the latest base (story) branch into the
# working branch before anything else ("Merge story branch into working
# branch"). A conflict in a file the harness does not own is never settled
# automatically: the merge is undone and the files are written, one per line,
# to the file passed as --base-merge-conflict. resume.py then stops the resume
# with merge_conflict_message(), unless the code is being discarded, which
# rebuilds the tree from the base tip and makes the conflict irrelevant.

def read_merge_conflict(path) -> list:
    """Files the workflow could not merge from the base branch into the working
    branch on this resume. [] when there was no conflict (no file, or empty)."""
    if not path:
        return []
    p = Path(path)
    if not p.is_file():
        return []
    text = p.read_text(encoding="utf-8", errors="replace")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def merge_conflict_message(base: str, feature_id: str, files: list) -> str:
    """What the developer reads when the base branch and the run's code conflict
    on a resume with discard_code_on_resume: false."""
    wip = f"harness-wip/{feature_id}"
    shown = files[:40]
    listing = "\n".join(f"    - {f}" for f in shown)
    if len(files) > len(shown):
        listing += f"\n    ... and {len(files) - len(shown)} more"
    add_list = " ".join(shown) if len(files) <= 10 else "<the files above>"
    return (
        f"RESUME STOPPED: your changes on '{base}' conflict with the code this run wrote\n"
        f"\n"
        f"Why\n"
        f"  discard_code_on_resume is false, so the resume keeps the code the run\n"
        f"  wrote on {wip} and merges the latest '{base}' into it. Your changes on\n"
        f"  '{base}' and the run's code change the same lines in:\n"
        f"{listing}\n"
        f"  The harness does not guess which version is right.\n"
        f"\n"
        f"What to do (choose one)\n"
        f"\n"
        f"  Option A: resolve the conflict yourself and keep the run's code\n"
        f"    git fetch origin\n"
        f"    git checkout {wip}\n"
        f"    git merge origin/{base}\n"
        f"    # edit the files above and keep the lines you want, then:\n"
        f"    git add {add_list}\n"
        f"    git commit\n"
        f"    git push origin {wip}\n"
        f"    Then re-run with resume=true. The resume sees the merge is done and\n"
        f"    continues where the run halted. This is the one case where a commit\n"
        f"    on {wip} is expected.\n"
        f"\n"
        f"  Option B: clean run from your changes\n"
        f"    Set  discard_code_on_resume: true  in .harness/config.yaml on\n"
        f"    '{base}', push, and re-run with resume=true. The code this run wrote\n"
        f"    is thrown away and coding is redone from the approved plan, starting\n"
        f"    from the latest '{base}'. Every manual change you made on '{base}'\n"
        f"    (for example a pom.xml dependency) is kept: the new code is built on\n"
        f"    top of it, and it goes into the build PR with that code. Context,\n"
        f"    design and the approved plan are kept; only coding and the phases\n"
        f"    after it run again.\n"
        f"\n"
        f"Nothing was changed: {wip} is as it was before this resume (its copy is\n"
        f"also saved as harness-wip-backup/{feature_id})."
    )


def _strip_execution_records(plan: Path) -> None:
    """Drop EXECUTION RECORD sections appended by earlier coding attempts. The
    scope gate reads only the plan's Impacted Files table, so they are harmless
    to it, but they describe code that no longer exists."""
    try:
        from execution_record import RECORD_HEADER
    except Exception:
        return
    if not plan.is_file():
        return
    text = plan.read_text(encoding="utf-8")
    i = text.find(RECORD_HEADER)
    if i < 0:
        return
    plan.write_text(text[:i].rstrip() + "\n", encoding="utf-8")


def snapshot_repo_instructions(repo_root: Path) -> bool:
    """Called when repo_instructions completes: keep a copy of what it wrote."""
    src = Path(repo_root) / REPO_INSTRUCTIONS_FILE
    if not src.is_file():
        return False
    dst = Path(repo_root) / REPO_INSTRUCTIONS_SNAPSHOT
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    return True
