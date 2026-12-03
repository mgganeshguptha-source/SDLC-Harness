"""
release_scope.py — analysis mode: flag fix changes outside the release's pull requests.

WHY
A bug found while a release is being tested should, as a rule, be fixed inside
the code that release changed. A fix that reaches into code the release did not
touch widens the release: more to retest, more to explain at sign-off. The
analysis may still be right to propose it (the defect can sit in older code the
release only started calling), but a person must decide that before the fix is
built — not discover it in the build run's pull request.

INPUT (the bug report, one line)
    **Release PRs:** #412, #418
Accepted forms: #412, 412, a pull-request URL, owner/repo#412. "None" (or no
line at all) means the bug is not tied to a release: the check is not run, and
the document and the PR say so.

WHAT THE HARNESS DOES — deterministic, no AI
  resolve()      before the bug_analysis phase: reads the line, fetches the
                 files each pull request in THIS repository changed (GitHub
                 REST API), and stores the result on the run. A pull request
                 that cannot be read HALTS the run: a partial scope would flag
                 changes that are in fact inside the release.
  prompt_block() tells the model which files the release changed, so it can
                 say why a fix must go outside them.
  check()        at the analysis gate: reads the document's "Files the
                 recommended option changes" table and compares every path with
                 the release's files. The model's opinion of what is in scope is
                 not used; the comparison is the harness's.
  block()        the "Release scope check" section the harness writes into the
                 published document, with a reviewer decision per flagged file.

Pull requests in OTHER repositories are listed as "not checked from this
repository": their files cannot be part of this repository's fix.

Test files (config test globs) are listed separately and not flagged: the
regression test a fix adds is part of the fix, not a widening of the release.

THE BUILD RUN (after the lead merged the document)
  decisions()    reads the reviewer's Approve / Reject per flagged file.
  The state machine halts the build run before its context phase when a
  flagged file has no decision, and after coding when the run changed a file
  that was rejected. The phases are also told (prompt) not to touch them.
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

# status values stored on run.release_scope["status"]
NOT_GIVEN = "not_given"      # no Release PRs line
NONE = "none"                # the line says None
RESOLVED = "resolved"        # PR files fetched

_LINE_RE = re.compile(r"^\s*[-*>]*\s*\**\s*" + re.escape(LINE_LABEL) + r"\s*\**\s*:\s*\**\s*(.*)$",
                      re.IGNORECASE | re.MULTILINE)
_URL_RE = re.compile(r"https?://[^\s/]+/([\w.-]+)/([\w.-]+)/pull/(\d+)", re.IGNORECASE)
_SLUG_RE = re.compile(r"\b([\w.-]+)/([\w.-]+)#(\d+)\b")
_NUM_RE = re.compile(r"(?<![\w/#])#?(\d+)\b")

_API_VERSION = "2022-11-28"
_TIMEOUT = 30
_MAX_PAGES = 30          # the API returns at most 3000 files per pull request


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


def ref_label(ref: dict, this_repo: str | None) -> str:
    repo = ref.get("repo")
    if repo and (not this_repo or repo.lower() != this_repo.lower()):
        return f"{repo}#{ref['number']}"
    return f"#{ref['number']}"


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
    """The release scope of this run. Raises RuntimeError when a pull request
    in this repository cannot be read."""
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
    prs, other, files, problems = [], [], set(), []
    for ref in refs:
        if ref["repo"] and ref["repo"].lower() != repo.lower():
            other.append(ref_label(ref, repo))
            continue
        try:
            got = _to_repo_relative(fetch(repo, ref["number"]), prefix)
        except RuntimeError as e:
            problems.append(str(e))
            continue
        prs.append({"number": ref["number"], "files": len(got)})
        files.update(got)
    if problems:
        raise RuntimeError("; ".join(problems))
    return {"status": RESOLVED, "repo": repo, "prs": prs, "other_repos": other,
            "files": sorted(files)}


# ---------------------------------------------------------------- prompt

def prompt_block(scope: dict | None, max_files: int = 200) -> str:
    """Model-facing text about the release scope ('' when none was given)."""
    scope = scope or {}
    if scope.get("status") != RESOLVED:
        return ""
    prs = ", ".join(f"#{p['number']}" for p in scope.get("prs", [])) or "(none in this repository)"
    files = scope.get("files", [])
    shown = "\n".join(f"    {f}" for f in files[:max_files])
    more = (f"\n    ... and {len(files) - max_files} more" if len(files) > max_files else "")
    return (
        f"RELEASE SCOPE. This bug was found in a release made of these pull "
        f"requests: {prs}. They changed these files (repository-relative):\n"
        f"{shown or '    (no files in this folder)'}{more}\n"
        f"Prefer a fix inside these files. Under section 6, after the "
        f"recommendation, write the subsection '### {FILES_HEADING}' as a table "
        f"| File | Change | Why this file must change |, one row per file the "
        f"recommended option creates or edits (tests included), each path in "
        f"backticks, repository-relative. For a file outside the list above, the "
        f"'Why' cell must say why the fix cannot be made inside the release's "
        f"files. If the fix changes no file, write the single line 'None.' under "
        f"the heading. The harness compares this table with the release's files "
        f"itself and flags every file outside them for the reviewer.\n"
    )


# ---------------------------------------------------------------- the check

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


def fix_files(doc_text: str):
    """The rows of the 'Files the recommended option changes' table:
    [{"file", "why"}]. None when the subsection is missing; [] when it says
    None."""
    body = _section(doc_text, FILES_HEADING)
    if body is None:
        return None
    rows = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or set(cells[0]) <= set("-: "):
            continue
        m = re.search(r"`([^`]+)`", cells[0])
        if not m:
            continue                                  # header row or prose
        path = _clean_path(m.group(1))
        if not path or "<" in path:
            continue                                  # template placeholder
        why = cells[2] if len(cells) > 2 else ""
        rows.append({"file": path, "change": cells[1] if len(cells) > 1 else "",
                     "why": why})
    if rows:
        return rows
    plain = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip().lower()
    if plain.startswith("none"):
        return []
    return None


def check(doc_text: str, scope: dict, repo_root: Path, is_test=None) -> dict:
    """Compare the fix's files with the release's files. Returns
    {"ok": bool, "problem": str|None, "flagged": [...], "inside": [...], "tests": [...]}.
    ok False only when the scope was given and the document has no file list."""
    is_test = is_test or (lambda rel: False)
    result = {"ok": True, "problem": None, "flagged": [], "inside": [], "tests": []}
    if (scope or {}).get("status") != RESOLVED:
        return result
    rows = fix_files(doc_text)
    if rows is None:
        result["ok"] = False
        result["problem"] = (f"the document has no '{FILES_HEADING}' list under "
                             f"section 6, so its fix cannot be checked against the "
                             f"release's pull requests")
        return result
    release = set(scope.get("files", []))
    seen = set()
    for r in rows:
        f = r["file"]
        if f in seen:
            continue
        seen.add(f)
        entry = dict(r, exists=(Path(repo_root) / f).is_file())
        if f in release:
            result["inside"].append(entry)
        elif is_test(f):
            result["tests"].append(entry)
        else:
            result["flagged"].append(entry)
    return result


# ---------------------------------------------------------------- output

def _cell(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ").strip() or "(not given)"


def block(scope: dict | None, res: dict | None) -> str:
    """The harness-written section for the published document."""
    scope = scope or {}
    st = scope.get("status")
    head = f"{BLOCK_BEGIN}\n## Release scope check (recorded by the harness, not by the model)\n\n"
    if st != RESOLVED:
        why = ("The bug report has no **Release PRs:** line"
               if st != NONE else "The bug report says **Release PRs:** None")
        return (head + f"{why}, so the fix was not checked against a release. "
                "Every file the fix changes is treated as new scope.\n" + f"{BLOCK_END}\n\n")
    prs = ", ".join(f"#{p['number']} ({p['files']} files)" for p in scope.get("prs", [])) or "none in this repository"
    out = [head, f"Release pull requests: {prs}.\n"]
    if scope.get("other_repos"):
        out.append(f"Pull requests in other repositories (not checked from this "
                   f"repository): {', '.join(scope['other_repos'])}.\n")
    flagged = (res or {}).get("flagged", [])
    if flagged:
        out.append(f"\n**{len(flagged)} file(s) the fix would change are outside "
                   f"these pull requests.** Decide each one before the fix is built: "
                   f"replace `Approve / Reject` with your decision. The build run "
                   f"must not change a rejected file.\n\n")
        out.append("| # | File | New or existing | Why the analysis says it must change | Reviewer decision |\n")
        out.append("|---|---|---|---|---|\n")
        for i, f in enumerate(flagged, 1):
            out.append(f"| {i} | `{f['file']}` | {'existing' if f['exists'] else 'new'} "
                       f"| {_cell(f['why'])} | Approve / Reject |\n")
    else:
        out.append("\nEvery application file the fix would change is inside these pull "
                   "requests. Nothing to decide here.\n")
    inside = (res or {}).get("inside", [])
    tests = (res or {}).get("tests", [])
    if inside:
        out.append("\nInside the release: " + ", ".join(f"`{f['file']}`" for f in inside) + ".\n")
    if tests:
        out.append("\nTest files (part of the fix, not checked against the release): "
                   + ", ".join(f"`{f['file']}`" for f in tests) + ".\n")
    out.append(f"{BLOCK_END}\n\n")
    return "".join(out)


def insert_block(text: str, blk: str, after_marker: str) -> str:
    """Put `blk` directly after `after_marker`'s line (the analysed-source
    stamp), replacing an earlier release-scope block."""
    body = _BLOCK_RE.sub("", text)
    i = body.find(after_marker)
    if i < 0:
        return blk + body
    j = i + len(after_marker)
    rest = body[j:].lstrip("\n")
    return body[:j] + "\n\n" + blk + rest


def pr_body_lines(scope: dict | None, res: dict | None) -> str:
    """Release-scope lines for the document-only PR body."""
    scope = scope or {}
    if scope.get("status") != RESOLVED:
        return ("- [ ] Release scope: the bug report named no release pull requests, "
                "so the fix was not checked against a release. Confirm that is right.\n")
    flagged = (res or {}).get("flagged", [])
    if flagged:
        return (f"- [ ] **Release scope: {len(flagged)} file(s) outside the release "
                f"pull requests.** Set Approve or Reject for each in the document's "
                f"*Release scope check* table.\n")
    return "- [ ] Release scope: every application file the fix changes is inside the release pull requests.\n"


def decisions(doc_text: str) -> dict:
    """The reviewer's decision per flagged file in the published document's
    release-scope table: {file: "approve" | "reject" | "undecided"}. {} when the
    document has no table (no files flagged, or no release scope)."""
    i, j = doc_text.find(BLOCK_BEGIN), doc_text.find(BLOCK_END)
    if i < 0 or j < i:
        return {}
    out = {}
    for ln in doc_text[i:j].splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 5:
            continue
        m = re.search(r"`([^`]+)`", cells[1])
        if not m:
            continue
        d = cells[-1].lower()
        has_a, has_r = "approve" in d, "reject" in d
        out[_clean_path(m.group(1))] = ("approve" if has_a and not has_r else
                                        "reject" if has_r and not has_a else "undecided")
    return out


def approved_doc_decisions(repo_root: Path, cfg, feature_id: str):
    """(document path, decisions) for the build run, or (None, {}) when there
    is no approved analysis in the story folder."""
    try:
        import analysis as _AN
        rel = _AN.doc_rel(cfg, feature_id)
    except Exception:
        return None, {}
    p = Path(repo_root) / rel
    if not p.is_file():
        return None, {}
    return rel, decisions(p.read_text(encoding="utf-8", errors="replace"))


def metrics_fields(run) -> dict:
    s = getattr(run, "release_scope", None) or {}
    return {
        "release_scope_status": s.get("status"),
        "release_scope_prs": [p["number"] for p in s.get("prs", [])] if s.get("prs") else None,
        "release_scope_flagged": s.get("flagged"),
    }
