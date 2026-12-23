"""
release_scope.py — analysis mode: flag fix changes outside the release's pull
requests, in every repo the fix touches, and record where the fix belongs.

WHY
A bug found while a release is being tested should, as a rule, be fixed inside
the code that release changed. A fix that reaches into code the release did not
touch widens the release: more to retest, more to explain at sign-off. The
analysis may still be right to propose it (the defect can sit in older code the
release only started calling), but a person must decide that before the fix is
built — not discover it in the build run's pull request.

BCBSM services are one repo per layer, so a bug seen in one repo can have its
cause, and its fix, in another. The analysis run may read other repos
(reference_repos.py), and the fix's files table names the repo of every file.

INPUT (the bug report, one line)
    **Release PRs:** #412, #418, BCBSM/dx_coverage-service#77
Accepted forms: #412, 412 (this repo), a pull-request URL, owner/repo#412.
"None" (or no line at all) means the bug is not tied to a release: the check is
not run, and the document and the PR say so.

WHAT THE HARNESS DOES — deterministic, no AI
  resolve()      before the bug_analysis phase: reads the line and fetches the
                 files every listed pull request changed (GitHub REST API), in
                 whichever repo it is. A pull request that cannot be read HALTS
                 the run: a partial scope would flag changes that are in fact
                 inside the release.
  prompt_block() tells the model which files the release changed, per repo.
  check()        at the analysis gate: reads the document's "Files the
                 recommended option changes" table (Repository + File) and
                 compares every row with the release files of ITS repo. A row in
                 a repo with no release PRs is outside the release. The model's
                 opinion of what is in scope is not used.
  block()        the "Release scope check" section the harness writes into the
                 published document: the repos the fix changes (also as a
                 machine-readable tag), and a reviewer decision per flagged file.

Test files (config test globs) are listed separately and not flagged: the
regression test a fix adds is part of the fix, not a widening of the release.

THE BUILD RUN (after the lead merged the document)
  fix_repos()    the repos the fix changes. A build run in a repo the fix does
                 not change halts: the developer runs the build in the repo the
                 document names, with the document as its story.
  decisions()    the reviewer's Approve / Reject per flagged file. The state
                 machine halts the build run before context when a flagged file
                 IN ITS REPO has no decision, and after coding when the run
                 changed a file in its repo that was rejected.
  build_scope()  before context: this repo's rows of the analysis's files table
                 and the files the release's PRs changed in this repo (the
                 document records the PRs and the analysed repo in harness tags).
  evidence_lines() in the build PR body: application files the run changed
                 that are in neither, "Outside the release, not in the approved
                 analysis", for the reviewer. Never stops the run.
The build prompts also tell the run to make only its own repo's rows.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

LINE_LABEL = "Release PRs"
FILES_HEADING = "Files the recommended option changes"

BLOCK_BEGIN = "<!-- harness:release-scope:begin -->"
BLOCK_END = "<!-- harness:release-scope:end -->"
_BLOCK_RE = re.compile(re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n*",
                       re.DOTALL)
FIX_REPOS_TAG = "<!-- harness:fix-repos: {} -->"
_FIX_REPOS_RE = re.compile(r"<!-- harness:fix-repos:\s*(.*?)\s*-->")
# The release's pull requests, as full owner/name#n, for the build run.
RELEASE_PRS_TAG = "<!-- harness:release-prs: {} -->"
# The repo the analysis ran in: what "this repo" in its files table means.
ANALYSED_REPO_TAG = "<!-- harness:analysed-repo: {} -->"
_ANALYSED_REPO_RE = re.compile(r"<!-- harness:analysed-repo:\s*(.*?)\s*-->")
_RELEASE_PRS_RE = re.compile(r"<!-- harness:release-prs:\s*(.*?)\s*-->")

# status values stored on run.release_scope["status"]
NOT_GIVEN = "not_given"      # no Release PRs line
NONE = "none"                # the line says None
RESOLVED = "resolved"        # PR files fetched

_LINE_RE = re.compile(r"^\s*[-*>]*\s*\**\s*" + re.escape(LINE_LABEL) + r"\s*\**\s*:\s*\**\s*(.*)$",
                      re.IGNORECASE | re.MULTILINE)
_URL_RE = re.compile(r"https?://[^\s/]+/([\w.-]+)/([\w.-]+)/pull/(\d+)", re.IGNORECASE)
_SLUG_RE = re.compile(r"\b([\w.-]+)/([\w.-]+)#(\d+)\b")
_NUM_RE = re.compile(r"(?<![\w/#])#?(\d+)\b")
_THIS = ("", "this repo", "this", "this repository", "-", "same")

_API_VERSION = "2022-11-28"
_TIMEOUT = 30
_MAX_PAGES = 30          # the API returns at most 3000 files per pull request


# ---------------------------------------------------------------- repo names

def short(repo: str | None) -> str:
    """owner/name -> name, lower-case: the key repos are matched on, since a
    table row may give a repo with or without its owner."""
    return (repo or "").strip().strip("`").strip().rstrip("/").rsplit("/", 1)[-1].lower()


def norm_repo(cell: str, this_repo: str | None) -> str:
    """A Repository cell as a full name where one is known: blank or 'this repo'
    means the repo the analysis ran in."""
    c = re.sub(r"[`*]", "", cell or "").strip()
    if c.lower() in _THIS:
        return this_repo or "this repo"
    if this_repo and short(c) == short(this_repo):
        return this_repo
    return c


_SELF = r"([`*]*)this\s+repo(?:sitory)?\1"
_SELF_AC_TAG = re.compile(r"(\[\s*repo\s*:\s*)" + r"[`*]*this(?:\s+repo(?:sitory)?)?[`*]*"
                          + r"(\s*\])", re.IGNORECASE)
_SELF_CELL = re.compile(r"(?<=\|)(\s*)" + _SELF.replace(r"\1", r"\2") + r"(\s*)(?=\|)",
                        re.IGNORECASE)
_SELF_HEADING = re.compile(r"^(\s*#{1,6}\s+(?:.*\()?)" + _SELF.replace(r"\1", r"\2")
                           + r"(\)?\s*)$", re.IGNORECASE)


def is_self(name: str | None) -> bool:
    """True for 'this repo' / 'this repository' / 'this' in place of a name."""
    return re.sub(r"[`*]", "", name or "").strip().lower() in (
        "this repo", "this repository", "this")


def name_this_repo(text: str, repo: str | None) -> str:
    """`text` with 'this repo' replaced by the repository's name wherever a
    repository is NAMED: a [repo: ...] tag, a whole table cell, a heading. The
    document is copied to other repositories, where 'this repo' would mean the
    wrong one. Prose and code blocks are left alone. Unknown repo: unchanged."""
    if not text or not repo:
        return text
    out, fence = [], False
    for ln in text.split("\n"):
        if ln.lstrip().startswith(("```", "~~~")):
            fence = not fence
        elif not fence:
            ln = _SELF_AC_TAG.sub(lambda m: m.group(1) + repo + m.group(2), ln)
            if ln.lstrip().startswith("|"):
                ln = _SELF_CELL.sub(
                    lambda m: m.group(1) + m.group(2) + repo + m.group(2) + m.group(3), ln)
            else:
                ln = _SELF_HEADING.sub(
                    lambda m: m.group(1) + m.group(2) + repo + m.group(2) + m.group(3), ln)
        out.append(ln)
    return "\n".join(out)


def analysed_repo(text: str) -> str | None:
    """The repo a published analysis was made in: what its 'this repo' means."""
    m = _ANALYSED_REPO_RE.search(text or "")
    return m.group(1).strip() if m else None


def repo_name_rule(repo: str | None) -> str:
    """Prompt text: the name the model must write for the repo it runs in."""
    who = (f"This repository is `{repo}`: write that name"
           if repo else "Write this repository's own owner/name")
    return (f"NAME EVERY REPOSITORY. {who} wherever a repository is named (Repository "
            f"columns, [repo: ...] tags, headings), never 'this repo'. The document is "
            f"copied to other repositories, where 'this repo' would mean another one.\n")


# ---------------------------------------------------------------- parsing

def parse_line(story: str):
    """The Release PRs line of the bug report.
    Returns None (no line), [] (None), or a list of refs
    {"repo": "owner/name" | None, "number": int}; repo None means this repository."""
    m = _LINE_RE.search(story or "")
    if not m:
        return None
    value = m.group(1).strip().strip("*").strip()
    if not value or value.lower().rstrip(".") in ("none", "n/a", "na", "-"):
        return []
    refs, seen = [], set()

    def add(repo, num):
        key = ((repo or "").lower(), int(num))
        if key not in seen:
            seen.add(key)
            refs.append({"repo": repo, "number": int(num)})

    rest = value
    for m2 in _URL_RE.finditer(value):
        add(f"{m2.group(1)}/{m2.group(2)}", m2.group(3))
    rest = _URL_RE.sub(" ", rest)
    for m2 in _SLUG_RE.finditer(rest):
        add(f"{m2.group(1)}/{m2.group(2)}", m2.group(3))
    rest = _SLUG_RE.sub(" ", rest)
    for m2 in _NUM_RE.finditer(rest):
        add(None, m2.group(1))
    return refs


def pr_label(p: dict, this_repo: str | None) -> str:
    """#412 for this repo, owner/name#77 for another."""
    if not p.get("repo") or (this_repo and short(p["repo"]) == short(this_repo)):
        return f"#{p['number']}"
    return f"{p['repo']}#{p['number']}"


# ---------------------------------------------------------------- fetching

def _git(repo_root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def this_repository(repo_root: Path) -> str | None:
    """owner/name of the service repository: GITHUB_REPOSITORY in CI, else the
    origin remote."""
    env = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if env:
        return env
    url = _git(repo_root, "remote", "get-url", "origin")
    m = re.search(r"[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _token() -> str | None:
    for var in ("HARNESS_REPO_TOKEN", "COPILOT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(var)
        if val:
            return val
    return None


def _api_base() -> str:
    return (os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")


def fetch_pr_files(repo: str, number: int) -> list:
    """Every path the pull request changed (renames: both names). Raises
    RuntimeError with a readable reason when it cannot be read."""
    token = _token()
    if not token:
        raise RuntimeError("no GitHub token in the environment (COPILOT_GITHUB_TOKEN)")
    paths = []
    for page in range(1, _MAX_PAGES + 1):
        url = f"{_api_base()}/repos/{repo}/pulls/{number}/files?per_page=100&page={page}"
        req = urllib.request.Request(url)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-GitHub-Api-Version", _API_VERSION)
        req.add_header("User-Agent", "harness-engine")
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
                items = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            reason = {404: "not found, or the token cannot read it",
                      401: "the token was rejected",
                      403: "access denied or rate limited"}.get(e.code, f"HTTP {e.code}")
            raise RuntimeError(f"{repo}#{number}: {reason}") from None
        except Exception as e:
            raise RuntimeError(f"{repo}#{number}: {type(e).__name__}: {str(e)[:120]}") from None
        if not items:
            break
        for it in items:
            for k in ("filename", "previous_filename"):
                if it.get(k):
                    paths.append(it[k])
        if len(items) < 100:
            break
    return paths


def _to_repo_relative(paths, prefix: str) -> list:
    """PR paths are relative to the git root; the analysis cites paths relative
    to the service folder. Keep (and strip) only those under the folder."""
    prefix = (prefix or "").strip("/")
    out = []
    for p in paths:
        p = p.replace("\\", "/").lstrip("/")
        if prefix:
            if not p.startswith(prefix + "/"):
                continue
            p = p[len(prefix) + 1:]
        out.append(p)
    return out


def resolve(repo_root: Path, story: str, fetch=None) -> dict:
    """The release scope of this run. Raises RuntimeError when a listed pull
    request cannot be read."""
    fetch = fetch or fetch_pr_files
    refs = parse_line(story)
    if refs is None:
        return {"status": NOT_GIVEN}
    if not refs:
        return {"status": NONE}
    repo = this_repository(repo_root)
    if not repo:
        raise RuntimeError("cannot tell which GitHub repository this is "
                           "(no GITHUB_REPOSITORY and no origin remote)")
    prefix = _git(repo_root, "rev-parse", "--show-prefix")
    prs, by_repo, problems = [], {}, []
    for ref in refs:
        here = not ref["repo"] or short(ref["repo"]) == short(repo)
        r = repo if here else ref["repo"]
        try:
            got = fetch(r, ref["number"])
        except RuntimeError as e:
            problems.append(str(e))
            continue
        if here:
            got = _to_repo_relative(got, prefix)
        prs.append({"repo": r, "number": ref["number"], "files": len(got)})
        by_repo.setdefault(r, set()).update(got)
    if problems:
        raise RuntimeError("; ".join(problems))
    files_by_repo = {k: sorted(v) for k, v in by_repo.items()}
    return {"status": RESOLVED, "repo": repo, "prs": prs,
            "files_by_repo": files_by_repo, "files": files_by_repo.get(repo, [])}


# ---------------------------------------------------------------- prompt

def prompt_block(scope: dict | None, max_files: int = 200) -> str:
    """Model-facing text about the release scope ('' when none was given)."""
    scope = scope or {}
    if scope.get("status") != RESOLVED:
        return ""
    this = scope.get("repo")
    prs = ", ".join(pr_label(p, this) for p in scope.get("prs", []))
    parts = []
    for r, files in (scope.get("files_by_repo") or {}).items():
        shown = "\n".join(f"      {f}" for f in files[:max_files])
        more = (f"\n      ... and {len(files) - max_files} more" if len(files) > max_files else "")
        label = f"{r} (this repo)" if short(r) == short(this) else r
        parts.append(f"    {label}:\n{shown or '      (no files)'}{more}")
    return (
        f"RELEASE SCOPE. This bug was found in a release made of these pull "
        f"requests: {prs}. They changed these files (repository-relative):\n"
        + "\n".join(parts) + "\n"
        f"Prefer a fix inside these files. A repo not listed here was not changed "
        f"by the release. For a file outside the release's files, the 'Why' cell "
        f"of the files table must say why the fix cannot be made inside them. The "
        f"harness compares the table with the release's files itself and flags "
        f"every file outside them for the reviewer.\n"
    )


FILES_TABLE_RULE = (
    f"Under section 6, after the recommendation, write the subsection "
    f"'### {FILES_HEADING}' as a table "
    f"| Repository | File | Change | Why this file must change |, one row per file "
    f"the recommended option creates or edits (tests included): the repository as "
    f"owner/name (never 'this repo'), the path in backticks, repository-relative. If the "
    f"fix changes no file, write the single line 'None.' under the heading.\n"
)


# ---------------------------------------------------------------- the table

def _section(text: str, heading: str) -> str | None:
    """Body of the first markdown heading containing `heading` (any level),
    up to the next heading of the same or a higher level."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*)$", ln.strip())
        if m and heading.lower() in m.group(2).lower():
            level = len(m.group(1))
            body = []
            for ln2 in lines[i + 1:]:
                m2 = re.match(r"^(#{1,6})\s+", ln2.strip())
                if m2 and len(m2.group(1)) <= level:
                    break
                body.append(ln2)
            return "\n".join(body)
    return None


def _clean_path(p: str) -> str:
    p = p.strip().strip("`").strip()
    p = re.sub(r":\d+(?:-\d+)?$", "", p)          # drop a :LINE citation
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _cells(line: str) -> list:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def fix_files(doc_text: str, this_repo: str | None = None):
    """The rows of the 'Files the recommended option changes' table:
    [{"repo", "file", "change", "why"}]. None when the subsection is missing or
    holds no usable row; [] when it says None.
    Columns are found by header name (Repository / File / Change / Why); a
    table without a Repository column is all in this repo."""
    body = _section(doc_text, FILES_HEADING)
    if body is None:
        return None
    rows, cols = [], None
    for ln in body.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = _cells(s)
        if not cells or all(set(c) <= set("-: ") for c in cells):
            continue
        if cols is None and not any("`" in c for c in cells):
            names = [c.lower() for c in cells]

            def col(prefix):
                return next((i for i, n in enumerate(names) if n.startswith(prefix)), None)
            cols = {"repo": col("repo"), "file": col("file"),
                    "change": col("change"), "why": col("why")}
            continue
        c = cols or {"repo": None, "file": 0, "change": 1, "why": 2}
        fi = c["file"] if c["file"] is not None else 0
        if fi >= len(cells):
            continue
        m = re.search(r"`([^`]+)`", cells[fi])
        if not m:
            continue
        path = _clean_path(m.group(1))
        if not path or "<" in path:
            continue                                  # template placeholder

        def get(k):
            i = c.get(k)
            return cells[i] if i is not None and i < len(cells) else ""
        repo_cell = get("repo")
        if "<" in repo_cell:
            repo_cell = ""
        rows.append({"repo": norm_repo(repo_cell, this_repo), "file": path,
                     "change": get("change"), "why": get("why")})
    if rows:
        return rows
    plain = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip().lower()
    if plain.startswith("none"):
        return []
    return None


# ---------------------------------------------------------------- the check

def check(doc_text: str, scope: dict, repo_root: Path, is_test=None,
          this_repo: str | None = None, clone_root=None) -> dict:
    """Compare the fix's files with the release's files, repo by repo.
    Returns {"ok", "problem", "rows", "flagged", "inside", "tests", "repos"}.
    ok False when the document has no usable file list. `repos` lists the
    repos the fix changes, in table order. Nothing is flagged when no release
    PRs were given. `clone_root(repo)` gives a read-only clone of another repo,
    when one is checked out, to tell new files from existing ones."""
    is_test = is_test or (lambda rel: False)
    scope = scope or {}
    this_repo = this_repo or scope.get("repo")
    res = {"ok": True, "problem": None, "rows": [], "flagged": [], "inside": [],
           "tests": [], "repos": [], "this_repo": this_repo}
    rows = fix_files(doc_text, this_repo)
    if rows is None:
        res["ok"] = False
        res["problem"] = (f"the document has no '{FILES_HEADING}' table under section 6 "
                          f"(or no row in it names a file in backticks)")
        return res
    resolved = scope.get("status") == RESOLVED
    by_repo = {short(r): set(f) for r, f in (scope.get("files_by_repo") or {}).items()}
    # One name per repo: a row may write "mobile-app" where another row, or the
    # Release PRs line, wrote "other-org/mobile-app".
    canon = {}
    for full in [this_repo, *(scope.get("files_by_repo") or {}), *(r["repo"] for r in rows)]:
        if full and "/" in full:
            canon.setdefault(short(full), full)
    for r in rows:
        r["repo"] = canon.get(short(r["repo"]), r["repo"])
    seen = set()
    for r in rows:
        key = (short(r["repo"]), r["file"])
        if key in seen:
            continue
        seen.add(key)
        if short(r["repo"]) not in [short(x) for x in res["repos"]]:
            res["repos"].append(r["repo"])
        here = bool(this_repo) and short(r["repo"]) == short(this_repo)
        base = Path(repo_root) if here else (clone_root(r["repo"]) if clone_root else None)
        exists = (Path(base, r["file"]).is_file()
                  if base is not None and Path(base).is_dir() else None)
        entry = dict(r, exists=exists, release_prs=short(r["repo"]) in by_repo)
        res["rows"].append(entry)
        if not resolved:
            continue
        if r["file"] in by_repo.get(short(r["repo"]), set()):
            res["inside"].append(entry)
        elif is_test(r["file"]):
            res["tests"].append(entry)
        else:
            res["flagged"].append(entry)
    return res


# ---------------------------------------------------------------- output

def _cell(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ").strip() or "(not given)"


def _kind(e: dict) -> str:
    return {True: "existing", False: "new", None: "not checked"}[e.get("exists")]


def _fq(e: dict) -> str:
    return f"`{e['file']}` ({e['repo']})"


def block(scope: dict | None, res: dict | None) -> str:
    """The harness-written section for the published document."""
    scope = scope or {}
    res = res or {}
    st = scope.get("status")
    repos = res.get("repos") or []
    prs_tag = (", ".join(f"{p.get('repo') or scope.get('repo')}#{p['number']}"
                         for p in scope.get("prs", []))
               if st == RESOLVED else "none")
    out = [f"{BLOCK_BEGIN}\n## Release scope check (recorded by the harness, not by the model)\n\n",
           FIX_REPOS_TAG.format(", ".join(repos)) + "\n",
           RELEASE_PRS_TAG.format(prs_tag) + "\n"
           + (ANALYSED_REPO_TAG.format(res.get("this_repo")) + "\n" if res.get("this_repo") else "")
           + "\n"]
    if repos:
        out.append("The fix changes files in: " + ", ".join(f"`{r}`" for r in repos)
                   + (". Each repo is built by its own build run, in the order the "
                      "document gives.\n\n" if len(repos) > 1 else ".\n\n"))
    if st != RESOLVED:
        why = ("The bug report or story has no **Release PRs:** line"
               if st != NONE else "The bug report or story says **Release PRs:** None")
        out.append(f"{why}, so the fix was not checked against a release. Every file "
                   "the fix changes is treated as new scope.\n")
        out.append(f"{BLOCK_END}\n\n")
        return "".join(out)
    this = scope.get("repo")
    prs = ", ".join(f"{pr_label(p, this)} ({p['files']} files)" for p in scope.get("prs", []))
    out.append(f"Release pull requests: {prs}.\n")
    flagged = res.get("flagged", [])
    if flagged:
        out.append(f"\n**{len(flagged)} file(s) the fix would change are outside "
                   f"these pull requests.** Decide each one before the fix is built: "
                   f"replace `Approve / Reject` with your decision. A build run must "
                   f"not change a rejected file.\n\n")
        out.append("| # | Repository | File | New or existing | Why the analysis says it must change | Reviewer decision |\n")
        out.append("|---|---|---|---|---|---|\n")
        for i, f in enumerate(flagged, 1):
            note = "" if f.get("release_prs") else " (no release PRs in this repo)"
            out.append(f"| {i} | {f['repo']}{note} | `{f['file']}` | {_kind(f)} "
                       f"| {_cell(f['why'])} | Approve / Reject |\n")
    else:
        out.append("\nEvery application file the fix would change is inside these pull "
                   "requests. Nothing to decide here.\n")
    if res.get("inside"):
        out.append("\nInside the release: " + ", ".join(_fq(f) for f in res["inside"]) + ".\n")
    if res.get("tests"):
        out.append("\nTest files (part of the fix, not checked against the release): "
                   + ", ".join(_fq(f) for f in res["tests"]) + ".\n")
    out.append(f"{BLOCK_END}\n\n")
    return "".join(out)


def insert_block(text: str, blk: str, after_marker: str) -> str:
    """Put `blk` directly after `after_marker`'s line, replacing an earlier
    release-scope block."""
    body = _BLOCK_RE.sub("", text)
    i = body.find(after_marker)
    if i < 0:
        return blk + body
    j = i + len(after_marker)
    rest = body[j:].lstrip("\n")
    return body[:j] + "\n\n" + blk + rest


def pr_body_lines(scope: dict | None, res: dict | None) -> str:
    """Fix-location and release-scope lines for the document-only PR body."""
    scope = scope or {}
    res = res or {}
    lines = ""
    repos = res.get("repos") or []
    if repos:
        lines += ("- [ ] Fix location: the fix changes " + ", ".join(f"`{r}`" for r in repos)
                  + ". Is that where it belongs?\n")
    if scope.get("status") != RESOLVED:
        return lines + ("- [ ] Release scope: the bug report named no release pull "
                        "requests, so the fix was not checked against a release. "
                        "Confirm that is right.\n")
    flagged = res.get("flagged", [])
    if flagged:
        return lines + (f"- [ ] **Release scope: {len(flagged)} file(s) outside the "
                        f"release pull requests.** Set Approve or Reject for each in the "
                        f"document's *Release scope check* table.\n")
    return lines + ("- [ ] Release scope: every application file the fix changes is "
                    "inside the release pull requests.\n")


# ---------------------------------------------------------------- build run

def fix_repos(doc_text: str) -> list:
    """The repos the published analysis says the fix changes (the harness-
    written tag). [] when the document has none."""
    m = _FIX_REPOS_RE.search(doc_text or "")
    if not m:
        return []
    return [r.strip() for r in m.group(1).split(",") if r.strip()]


def release_prs(doc_text: str):
    """The release's pull requests recorded in a published analysis:
    None when the document predates the tag, [] when none were given, else
    [{"repo", "number"}]."""
    m = _RELEASE_PRS_RE.search(doc_text or "")
    if not m:
        return None
    v = m.group(1).strip()
    if not v or v.lower() == "none":
        return []
    out = []
    for part in v.split(","):
        mm = re.match(r"\s*([\w.-]+/[\w.-]+)#(\d+)\s*$", part)
        if mm:
            out.append({"repo": mm.group(1), "number": int(mm.group(2))})
    return out


def build_scope(repo_root: Path, doc_text: str, fetch=None) -> dict:
    """What a BUILD run from an approved analysis needs to flag its own extra
    files: the analysis's files for THIS repo and the files the release's pull
    requests changed in THIS repo. Never raises: a PR that cannot be read gives
    status "unreadable" (the build is not stopped; the PR body says so).
    status: resolved | none (no release PRs) | unknown (older document) |
    unreadable."""
    fetch = fetch or fetch_pr_files
    me = this_repository(Path(repo_root))
    m = _ANALYSED_REPO_RE.search(doc_text or "")
    analysed = m.group(1).strip() if m else me       # older document: assume here
    rows = fix_files(doc_text, analysed) or []
    mine = sorted({r["file"] for r in rows if me and short(r["repo"]) == short(me)})
    out = {"mode": "build", "repo": me, "analysis_files": mine, "files": []}
    prs = release_prs(doc_text)
    if prs is None:
        out["status"] = "unknown"
        return out
    mine_prs = [p for p in prs if me and short(p["repo"]) == short(me)]
    out["prs"] = [f"#{p['number']}" for p in mine_prs]
    if not prs:
        out["status"] = NONE
        return out
    prefix = _git(Path(repo_root), "rev-parse", "--show-prefix")
    files = set()
    try:
        for p in mine_prs:
            files.update(_to_repo_relative(fetch(me, p["number"]), prefix))
    except RuntimeError as e:
        out["status"] = "unreadable"
        out["error"] = str(e)[:200]
        return out
    out["status"] = RESOLVED
    out["files"] = sorted(files)
    return out


def extra_files(changed: list, scope: dict, is_test=None) -> list:
    """Application files a build run changed that are neither in the approved
    analysis's file table for this repo nor (when the release is known) in the
    release's pull requests: no reviewer has approved them."""
    is_test = is_test or (lambda rel: False)
    scope = scope or {}
    listed = set(scope.get("analysis_files") or [])
    release = set(scope.get("files") or []) if scope.get("status") == RESOLVED else set()
    return [f for f in changed if f not in listed and f not in release and not is_test(f)]


def evidence_lines(changed: list, scope: dict, is_test=None) -> list:
    """The PR-body lines for a build run from an approved analysis."""
    scope = scope or {}
    if scope.get("mode") != "build":
        return []
    extra = extra_files(changed, scope, is_test)
    st = scope.get("status")
    basis = {RESOLVED: "outside the release PRs ("
                       + (", ".join(scope.get("prs") or []) or "none in this repo") + ")",
             NONE: "with no release PRs given in the analysis",
             "unknown": "(the analysis predates the release-PR record, so the release "
                        "files were not compared)",
             "unreadable": "(the release PRs could not be read: "
                           + str(scope.get("error", "")) + ")"}.get(st, "")
    out = []
    if extra:
        out.append(f"**Outside the release, not in the approved analysis ({len(extra)}):** "
                   f"this run changed these application files, which the approved "
                   f"analysis does not list for this repo, {basis}. No reviewer has "
                   f"approved them yet: check each before merging.")
        out += [f"- `{f}`" for f in extra[:60]]
        if len(extra) > 60:
            out.append(f"- ... and {len(extra) - 60} more")
    else:
        out.append(f"**Release scope:** every application file this run changed is in "
                   f"the approved analysis or inside the release PRs "
                   f"{'' if st == RESOLVED else basis}".rstrip() + ".")
    out.append("")
    return out


def decisions(doc_text: str) -> list:
    """The reviewer's decision per flagged file in the published document's
    release-scope table: [{"repo", "file", "decision"}], decision one of
    approve | reject | undecided."""
    i, j = doc_text.find(BLOCK_BEGIN), doc_text.find(BLOCK_END)
    if i < 0 or j < i:
        return []
    out = []
    for ln in doc_text[i:j].splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = _cells(s)
        if len(cells) < 6:
            continue
        m = re.search(r"`([^`]+)`", cells[2])
        if not m:
            continue
        repo = re.sub(r"\s*\(no release PRs in this repo\)\s*$", "", cells[1]).strip()
        d = cells[-1].lower()
        has_a, has_r = "approve" in d, "reject" in d
        out.append({"repo": repo, "file": _clean_path(m.group(1)),
                    "decision": ("approve" if has_a and not has_r else
                                 "reject" if has_r and not has_a else "undecided")})
    return out


def decisions_for(doc_text: str, repo: str | None) -> dict:
    """{file: decision} for the rows of `repo` (every row when repo is unknown)."""
    return {d["file"]: d["decision"] for d in decisions(doc_text)
            if not repo or short(d["repo"]) == short(repo)}


def approved_doc_decisions(repo_root: Path, cfg, feature_id: str, run=None):
    """(document path, {file: decision} for THIS repo) for the build run, or
    (None, {}) when there is no approved analysis in the story folder. The run's
    own story file comes first when it is a published analysis, whatever its name."""
    try:
        import analysis as _AN
        rel = _AN.doc_rel(cfg, feature_id)
        own = getattr(run, "story_path", None)
        if own and _AN.is_analysis_build(run) and (Path(repo_root) / own).is_file():
            rel = str(own).replace("\\", "/")
    except Exception:
        return None, {}
    p = Path(repo_root) / rel
    if not p.is_file():
        return None, {}
    return rel, decisions_for(p.read_text(encoding="utf-8", errors="replace"),
                              this_repository(Path(repo_root)))


def metrics_fields(run) -> dict:
    s = getattr(run, "release_scope", None) or {}
    return {
        "release_scope_status": s.get("status"),
        "release_scope_prs": ([pr_label(p, s.get("repo")) for p in s.get("prs", [])]
                              if s.get("prs") else None),
        "release_scope_flagged": s.get("flagged"),
        "fix_repos": s.get("fix_repos"),
    }
