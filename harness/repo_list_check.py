"""
repo_list_check.py — before any model call, check that every repo and branch in
.harness/repo_list.yaml exists on the server.

THE PROBLEM
A misspelt branch used to be found only when the analysis asked for that repo
and the clone failed: after a full model pass, and never if it did not ask.

THE CHECK
One `git ls-remote` per listed repo (no clone, no model call, no credits), with
the same credential the clone uses. All problems are reported together, with
the closest existing branch name.

    mode                        branch / repo not found    server not reachable
    bug-analysis, story-analysis    HALT (exit 1)              warning
    build                           warning                    warning
    unit-test                       not checked: it reads no other repo

Build only warns because most build runs never open another repo; one that
does still halts at the clone, as before.

A name that is a tag is accepted, because the clone accepts it too.

CONFIG: `repo_list_check: false` in .harness/config.yaml turns the check off
(default true). The run then halts only when it needs a listed repo and cannot
clone it (state_machine._reference_halt).

Run:  python repo_list_check.py --repo ../../service --mode bug-analysis
      python repo_list_check.py --repo ../../service --resume   (mode from run-state.json)
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import reference_repos as RR
from phases import MODE_ANALYSIS, MODE_UNIT_TEST, normalize_mode

LS_REMOTE_TIMEOUT_SECONDS = 30
ATTEMPTS = 2               # one retry, for a passing network fault
PARALLEL = 8

OK, MISSING_BRANCH, NO_REPO, UNREACHABLE = "ok", "missing-branch", "no-repo", "unreachable"

# What git prints when the server answered and refused: a wrong repo name or a
# token without access. GitHub answers both the same way for a private repo.
# Any other failure (DNS, timeout, 5xx, 429) says nothing about the list.
_REFUSED = ("repository not found", "could not read username", "authentication failed",
            "returned error: 401", "returned error: 403", "returned error: 404",
            "does not appear to be a git repository", "access denied",
            "permission denied", "invalid username or")


@dataclass
class Result:
    repo: str
    branch: str
    source: str            # "default" (default_branch) or "override"
    status: str
    message: str = ""


def _ls_remote(url: str, server: str, *refs: str) -> Tuple[Optional[List[str]], str]:
    """(ref names, '') when the server answered, else (None, git's error)."""
    env = dict(RR._clone_env(server), LC_ALL="C")
    err = ""
    for _ in range(ATTEMPTS):
        try:
            r = subprocess.run(["git", "ls-remote", "--", url, *refs],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, timeout=LS_REMOTE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            err = f"no answer in {LS_REMOTE_TIMEOUT_SECONDS} seconds"
            continue
        if r.returncode == 0:
            return [ln.split("\t", 1)[1] for ln in r.stdout.splitlines() if "\t" in ln], ""
        err = r.stderr.strip()[-300:]
        if _refused(err):
            break
    return None, err


def _refused(err: str) -> bool:
    low = err.lower()
    return any(p in low for p in _REFUSED)


def closest(branch: str, names: List[str]) -> List[str]:
    """Up to three existing names like `branch`; a case-only difference first."""
    low = {}
    for n in names:
        low.setdefault(n.lower(), []).append(n)
    if branch.lower() in low:
        return low[branch.lower()][:3]
    hits = difflib.get_close_matches(branch.lower(), list(low), n=3, cutoff=0.6)
    return [n for h in hits for n in low[h]][:3]


def check_entry(e: RR.RepoEntry) -> Result:
    server = RR.server_url()
    try:
        full = RR.full_name(e)
    except RuntimeError as ex:
        return Result(e.name, e.branch, e.source, NO_REPO, str(ex))
    url = f"{server}/{full}.git"
    head, tag = f"refs/heads/{e.branch}", f"refs/tags/{e.branch}"
    refs, err = _ls_remote(url, server, head, tag)
    if refs is None:
        if _refused(err):
            return Result(e.name, e.branch, e.source, NO_REPO,
                          f"{full}: repo not found, or the token cannot read it")
        return Result(e.name, e.branch, e.source, UNREACHABLE,
                      f"{full}: could not be checked ({err or 'no reason given'})")
    if head in refs or tag in refs:
        return Result(e.name, e.branch, e.source, OK)
    where = " (from default_branch)" if e.source == "default" else ""
    msg = f"{full}: branch '{e.branch}'{where} not found"
    heads, _ = _ls_remote(url, server, "refs/heads/*")
    near = closest(e.branch, [h[len("refs/heads/"):] for h in heads or []])
    if near:
        msg += ". Did you mean " + " or ".join(f"'{n}'" for n in near) + "?"
    return Result(e.name, e.branch, e.source, MISSING_BRANCH, msg)


def check(entries: List[RR.RepoEntry]) -> List[Result]:
    if not entries:
        return []
    with ThreadPoolExecutor(max_workers=min(PARALLEL, len(entries))) as pool:
        return list(pool.map(check_entry, entries))


def run_mode(repo_root: Path) -> str:
    """The mode a resumed run was started in."""
    f = repo_root / ".harness" / "run-state.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("mode") or "build"
    except (OSError, ValueError, AttributeError):
        return "build"


def _annotate(level: str, title: str, msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        esc = msg.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::{level} title={title}::{esc}")


def _summary(title: str, problems: List[str], action: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join([f"### {title}", "", *[f"- {p}" for p in problems], "",
                           action, ""]) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check the repos and branches in repo_list.yaml")
    ap.add_argument("--repo", required=True, help="service repo root")
    ap.add_argument("--mode", default="build")
    ap.add_argument("--resume", action="store_true",
                    help="take the mode from the run's own state, not from --mode")
    a = ap.parse_args(argv)
    root = Path(a.repo).resolve()
    mode = normalize_mode(run_mode(root) if a.resume else a.mode)

    if mode == MODE_UNIT_TEST:
        print("[repo-list] unit-test mode reads no other repo — not checked.")
        return 0
    from config import HarnessConfig
    if not HarnessConfig.load(root / ".harness").repo_list_check:
        print("[repo-list] repo_list_check: false in .harness/config.yaml — not checked. "
              "The run halts later if a listed repo it needs cannot be cloned.")
        return 0
    halts = mode == MODE_ANALYSIS
    try:
        entries = RR.load(root)
    except ValueError as e:
        results, invalid = [], [str(e)]
    else:
        if entries is None:
            # Fresh run: `run.py init` halts on this next. Resume: allowed.
            print(f"[repo-list] no {RR.REPO_LIST_FILE} — nothing to check.")
            return 0
        if not entries:
            print("[repo-list] repos: [] — nothing to check.")
            return 0
        results, invalid = check(entries), []

    for r in results:
        mark = {OK: "ok", UNREACHABLE: "?"}.get(r.status, "NOT FOUND")
        print(f"  {mark:<10} {r.repo}  branch={r.branch}  ({r.source})")
    wrong = invalid + [r.message for r in results if r.status in (MISSING_BRANCH, NO_REPO)]
    unknown = [r.message for r in results if r.status == UNREACHABLE]

    if unknown:
        for m in unknown:
            print(f"  WARNING: {m}")
        _annotate("warning", "Repo list not fully checked", "\n".join(unknown))
    if not wrong:
        if not unknown:
            print(f"[repo-list] all {len(results)} listed repo(s) and branch(es) exist.")
        return 0

    base = os.environ.get("HARNESS_BASE_BRANCH", "").strip()
    on = f"on branch '{base}'" if base else "on the base (story) branch"
    if halts:
        action = (f"Fix {RR.REPO_LIST_FILE} {on} (or remove a repo that is not needed), "
                  f"commit, and "
                  + ("resume again." if a.resume else "start the run again.")
                  + " If the names are right, check that COPILOT_GITHUB_TOKEN can read "
                    "the repo. No model call was made.")
        title = "Repo list - run stopped"
        print("\n  ================ REPO LIST: HALTED ================")
    else:
        action = (f"The build continues. If it needs one of these repos it will halt when "
                  f"it tries to read it. To fix: correct {RR.REPO_LIST_FILE} {on}.")
        title = "Repo list has wrong entries"
        print("\n  WARNING: wrong entries in the repo list")
    for m in wrong:
        print(f"  - {m}")
    print(f"\n  {action}")
    _annotate("error" if halts else "warning", title, "\n".join(wrong + [action]))
    _summary(title, wrong, action)
    return 1 if halts else 0


if __name__ == "__main__":
    sys.exit(main())
