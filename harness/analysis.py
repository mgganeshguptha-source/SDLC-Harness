"""
analysis.py — the harness side of ANALYSIS MODE (bug-fix analysis).

In analysis mode the model writes ONE file, .harness/bug-analysis.md, following
the toolkit's analyze-bug template. Everything else is done here, in code:

  scan()       the ANALYSIS GATE. An open [NEEDS CLARIFICATION] line means the
               evidence was not enough to name a root cause; the run halts for
               the reporter instead of publishing a guess.
  publish()    stamps the document with the source it was analysed against
               (commit, branch, story hash), copies the bug report's contract
               line into it, and writes it to the story folder as
               <attachments_dir>/<feature_id>-analysis.md.
  write_pr_body()  the pull-request text, with the reviewer's checklist.

RELEASE SCOPE (release_scope.py)
When the bug report names the release's pull requests, the harness compares
the files the recommended fix changes with the files those pull requests
changed, and writes a "Release scope check" section under the stamp: one row
per file outside the release, with a reviewer decision (Approve / Reject). The
build run reads the merged document, decisions included.

THE DOCUMENT IS THE BUILD RUN'S STORY
A lead reviews the document in a document-only pull request — the suggested
code fix and the acceptance criteria included — edits it where needed, and
merges it into the story branch. A later BUILD run of the same feature id reads
stories/<id>/<id>-analysis.md AS ITS STORY (story_source.py gives it first place
in build mode; analysis and unit-test runs never read it, and it is never sent
as an attachment). The bug report stays as the developer wrote it. The two runs
share nothing else — no state, no working branch — so the repo may change
between them.

The build run's dependency gate needs the contract line in its story, so the
harness copies it from the bug report rather than asking the model for it.

WHY THE HARNESS STAMPS THE SOURCE
The build run needs to know which commit the analysis read, to tell whether the
code it cites has changed since. A model asked to write a commit id invents one.

NOT HERE YET (later steps of the approach): engine-side evidence collection
(callers of the touched symbols), the evidence gates beyond open questions, and
the build run's drift check against the analysed commit.
"""
from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from clarification import _is_real_marker_line
from phases import ANALYSIS_DOC

# The engine-written block at the top of the published document. Replaced, not
# appended, when a document that already has one is published again.
STAMP_BEGIN = "<!-- harness:analysed-source:begin -->"
STAMP_END = "<!-- harness:analysed-source:end -->"
_STAMP_RE = re.compile(re.escape(STAMP_BEGIN) + r".*?" + re.escape(STAMP_END) + r"\n*",
                       re.DOTALL)

DOC_SUFFIX = "-analysis.md"

# The bug report's lines the build run needs in its story, copied by the harness.
LINES_BEGIN = "<!-- harness:story-lines:begin -->"
LINES_END = "<!-- harness:story-lines:end -->"
_LINES_RE = re.compile(re.escape(LINES_BEGIN) + r".*?" + re.escape(LINES_END) + r"\n*",
                       re.DOTALL)


def workspace_doc(repo_root: Path) -> Path:
    """Where the model writes the document during the run."""
    return Path(repo_root) / ANALYSIS_DOC


def doc_rel(cfg, feature_id: str) -> str:
    """Repo-relative path of the published document: the story's own folder
    (config attachments_dir, default stories/<feature_id>/)."""
    folder = (getattr(cfg, "attachments_dir", "") or "stories/{feature_id}")
    folder = folder.replace("{feature_id}", feature_id).strip().strip("/")
    return f"{folder}/{feature_id}{DOC_SUFFIX}"


def scan(doc: Path) -> list:
    """Open questions in the analysis document: every genuine
    [NEEDS CLARIFICATION] line (same marker and same filtering as the context
    gate, so 'None.' / 'No [NEEDS CLARIFICATION] items' lines do not count)."""
    try:
        text = Path(doc).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    items = []
    for line in text.splitlines():
        if _is_real_marker_line(line):
            items.append(line.strip().lstrip("-*> \t").strip())
    return items


def _git(repo_root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def analysed_source(repo_root: Path, run) -> dict:
    """What the analysis read, as facts the harness can vouch for: this repo
    and every other repo it cloned for the analysis (reference_repos.py)."""
    try:
        from release_scope import this_repository
        repo = this_repository(Path(repo_root)) or "unknown"
    except Exception:
        repo = "unknown"
    others = [{"repo": r.get("repo", "?"), "branch": r.get("branch", "?"),
               "commit": r.get("commit", "?")}
              for r in (getattr(run, "reference_repos", None) or []) if isinstance(r, dict)]
    return {
        "repository": repo,
        "other_repos": others,
        "commit": _git(repo_root, "rev-parse", "HEAD") or "unknown",
        "branch": ((os.environ.get("HARNESS_BASE_BRANCH") or "").strip()
                   or _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD") or "unknown"),
        "analysed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "story_path": getattr(run, "story_path", None) or "unknown",
        "story_sha256": (getattr(run, "story_sha256", None) or "")[:12] or "unknown",
        "run_id": os.environ.get("GITHUB_RUN_ID") or "local",
        "actor": os.environ.get("GITHUB_ACTOR") or getattr(run, "actor", None) or "local",
    }


def stamp_block(src: dict) -> str:
    return (
        f"{STAMP_BEGIN}\n"
        "> **Analysed source (recorded by the harness, not by the model)**\n"
        f"> - Repository: `{src.get('repository') or 'unknown'}`\n"
        f"> - Commit: `{src['commit']}`\n"
        f"> - Branch: `{src['branch']}`\n"
        + "".join(f"> - Also read: `{o['repo']}` on `{o['branch']}` @ `{o['commit']}`\n"
                  for o in (src.get("other_repos") or []))
        + f"> - Analysed at (UTC): {src['analysed_at']}\n"
        f"> - Bug report: `{src['story_path']}` @ `{src['story_sha256']}`\n"
        f"> - Harness run: {src['run_id']} by {src['actor']}\n"
        ">\n"
        "> File and line references below are valid for these commits. The code may\n"
        "> have changed since; check before relying on them.\n"
        f"{STAMP_END}\n\n"
    )


def stamped(text: str, src: dict) -> str:
    """`text` with the analysed-source block placed directly under its first
    heading (or at the top when it has none). An existing block is replaced."""
    body = _STAMP_RE.sub("", text).lstrip("\n")
    block = stamp_block(src)
    lines = body.split("\n")
    if lines and lines[0].startswith("#"):
        rest = "\n".join(lines[1:]).lstrip("\n")
        return f"{lines[0]}\n\n{block}{rest}".rstrip("\n") + "\n"
    return (block + body).rstrip("\n") + "\n"


CONTRACT_HEADING = "Contract dependencies"
CONTRACT_TAG = "<!-- harness:contract-from: {} -->"
_CONTRACT_TAG_RE = re.compile(r"<!-- harness:contract-from:\s*(.*?)\s*-->")


def contract_rows(text: str, this_repo: str | None):
    """The analysis's 'Contract dependencies' table:
    {repo (full name where known): value}, value "None" or "owner/a, owner/b".
    None when the table is missing. A row whose value is a placeholder or
    blank keeps the value "" (reported by contract_problems)."""
    import release_scope as _RS
    body = _section(text, CONTRACT_HEADING)
    if body is None:
        return None
    rows = {}
    for ln in body.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 2 or all(set(c) <= set("-: ") for c in cells):
            continue
        if cells[0].lower().startswith("repo"):
            continue                                   # header
        repo = _RS.norm_repo(cells[0], this_repo)
        if not repo or "<" in repo:
            continue
        val = re.sub(r"[`*]", "", cells[1]).strip()
        if "<" in val or not val:
            val = ""
        elif val.lower().rstrip(".") in ("none", "n/a", "na", "-"):
            val = "None"
        rows[repo] = val
    return rows


def contract_problems(rows, fix_repos: list) -> list:
    """Every repo the fix changes needs a filled row when the fix spans more
    than one repo. [] when fine (a single-repo fix uses the bug report's line
    when the table is missing)."""
    import release_scope as _RS
    if len(fix_repos or []) < 2:
        return []
    have = {_RS.short(r): v for r, v in (rows or {}).items()}
    missing = [r for r in fix_repos if not have.get(_RS.short(r))]
    if missing:
        return [f"the fix changes more than one repo, and the '{CONTRACT_HEADING}' "
                f"table has no filled row for: " + ", ".join(missing)
                + " (write None, or the owner/name of the repo whose changed "
                  "contract it needs)"]
    return []


def contract_for(doc_text: str, repo: str | None):
    """The build run's contract requirement for `repo` from a published
    analysis: "None" / "owner/x, ..." when the document records one per repo,
    "" when it records rows but none for this repo, None when it records
    none (single-repo document: its plain contract line applies)."""
    import release_scope as _RS
    m = _CONTRACT_TAG_RE.search(doc_text or "")
    if not m:
        return None
    for part in m.group(1).split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if repo and _RS.short(k) == _RS.short(repo):
            return v.strip()
    return ""


def story_lines(text: str, bug_report: str, per_repo: dict | None = None) -> str:
    """`text` with the contract requirement placed directly under the
    analysed-source stamp, in a harness block (replaced on a re-publish).
    Single-repo fix: the bug report's line. Fix in several repos (per_repo):
    one line per repo, plus a tag the build run reads for its own repo."""
    import handoff as _HO
    body = _LINES_RE.sub("", text)
    if per_repo:
        tag = CONTRACT_TAG.format("; ".join(f"{r}={v}" for r, v in per_repo.items()))
        lines = "\n".join(f"- `{r}` requires a new or changed contract from: **{v}**"
                           for r, v in per_repo.items())
        blk = (f"{LINES_BEGIN}\n{tag}\n**Contract dependencies (per repo; each build run "
               f"uses its own row):**\n\n{lines}\n{LINES_END}\n\n")
    else:
        m = _HO._LINE_RX.search(bug_report or "")
        if not m:
            return body
        line = m.group(0).strip()
        blk = f"{LINES_BEGIN}\n{line}\n{LINES_END}\n\n"
    i = body.find(STAMP_END)
    if i < 0:
        return blk + body
    j = i + len(STAMP_END)
    return body[:j] + "\n\n" + blk + body[j:].lstrip("\n")


FIX_HEADING = "Suggested code fix"
AC_HEADING = "Acceptance criteria"
# A template placeholder: <lower-case words>. "Mono<Owner>" or "List<String>"
# in a criterion is code, not a placeholder.
_PLACEHOLDER_RE = re.compile(r"<[a-z][a-z0-9 /,.'()-]*>")


def _section(text: str, heading: str):
    from release_scope import _section as _s
    return _s(text, heading)


def acceptance_criteria(text: str):
    """The criteria lines of the document's Acceptance criteria section (list
    items, comments removed). None when the section is missing."""
    body = _section(text, AC_HEADING)
    if body is None:
        return None
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    return [ln.strip() for ln in body.splitlines()
            if re.match(r"^\s*(?:[-*]|\d+[.)])\s+\S", ln)]


OPTIONS_HEADING = "Fix options"


def _meaningful(body: str | None) -> bool:
    """True when `body` says something: comments, template placeholders,
    markdown punctuation and bare labels removed, words remain."""
    if body is None:
        return False
    t = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    t = _PLACEHOLDER_RE.sub("", t)
    t = re.sub(r"\*\*\s*(Change|Code|Symbols touched|Trade-off)\s*:?\s*\*\*\s*:?", "", t,
               flags=re.IGNORECASE)
    t = re.sub(r"(?im)^\s*#+.*$", "", t)                   # sub-headings alone
    t = re.sub(r"[`*_>#|\-:]+", " ", t)
    return bool(re.search(r"[A-Za-z]{3,}", t))


def approved_fix(text: str) -> str | None:
    """Where the build run finds the approved fix: "suggested" (the Suggested
    code fix section says something), "options" (the Fix options section has
    an option with a Change line, and either a Recommendation line or only one
    option left), or None."""
    if _meaningful(_section(text, FIX_HEADING)):
        return "suggested"
    opts = _section(text, OPTIONS_HEADING)
    if opts is None:
        return None
    opts_main = opts.split(f"### {_FILES_HEADING_PREFIX}")[0]
    changes = [m.group(1) for m in re.finditer(
        r"\*\*\s*Change\s*:?\s*\*\*\s*:?(.*)", opts_main, flags=re.IGNORECASE)]
    if not any(_meaningful(c) for c in changes):
        return None
    n_options = len(re.findall(r"(?im)^###\s+Option\b", opts_main))
    rec = re.search(r"\*\*\s*Recommendation\s*:?\s*\*\*\s*:?(.*)", opts_main, re.IGNORECASE)
    rec_given = bool(rec) and bool(re.search(r"[A-Za-z0-9]",
                                             _PLACEHOLDER_RE.sub("", rec.group(1))))
    if n_options <= 1 or rec_given:
        return "options"
    return None


_FILES_HEADING_PREFIX = "Files the recommended option changes"


def content_problems(text: str, for_build: bool = False) -> list:
    """What makes the document unusable as the build run's story. [] when it is
    usable.

    At publish time (for_build False) the model must have written the
    Suggested code fix and the Acceptance criteria.

    For a BUILD run (for_build True) the reviewer may have trimmed it: the
    Suggested code fix may be empty when the Fix options section still shows
    the approved option (its Change line, and a Recommendation line or a
    single option left). Acceptance criteria stay required: the acceptance
    gate checks the code against them."""
    problems = []
    if for_build:
        if approved_fix(text) is None:
            problems.append(f"no approved fix: the '{FIX_HEADING}' section is empty and "
                            f"'{OPTIONS_HEADING}' shows no option with a 'Change:' line "
                            f"(with a 'Recommendation:' line, or only one option left)")
    else:
        fix = _section(text, FIX_HEADING)
        if not _meaningful(fix):
            problems.append(f"no '{FIX_HEADING}' section, or it is empty")
    acs = acceptance_criteria(text)
    if not acs:
        problems.append(f"no '{AC_HEADING}' section, or it lists no criterion")
    else:
        left = [a for a in acs if _PLACEHOLDER_RE.search(a)]
        if left:
            problems.append(f"{len(left)} acceptance criterion/criteria still hold "
                            f"template text: " + "; ".join(a[:80] for a in left[:3]))
    return problems


def publish(repo_root: Path, cfg, run, scope_block: str | None = None,
            per_repo_contracts: dict | None = None) -> str:
    """Stamp the workspace document and copy it to the story folder. Returns the
    repo-relative path written. Raises FileNotFoundError when the model wrote
    no document (the executor's required-artifact check normally catches that
    first)."""
    repo_root = Path(repo_root)
    src_doc = workspace_doc(repo_root)
    text = src_doc.read_text(encoding="utf-8", errors="replace")
    rel = doc_rel(cfg, run.feature_id)
    out = repo_root / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    final = stamped(text, analysed_source(repo_root, run))
    final = story_lines(final, getattr(run, "story", "") or "", per_repo_contracts)
    if scope_block:
        from release_scope import insert_block
        final = insert_block(final, scope_block,
                             LINES_END if LINES_END in final else STAMP_END)
    out.write_text(final, encoding="utf-8")
    # Keep the workspace copy identical, so the audit folder holds what was
    # published rather than the unstamped draft.
    src_doc.write_text(final, encoding="utf-8")
    return rel


def write_pr_body(repo_root: Path, run, rel: str, scope_lines: str = "") -> Path:
    """The document-only pull request's text. Written by the harness: the PR
    holds one file, so a model summary of it would add cost and nothing else."""
    fid = run.feature_id
    body = (
        f"## Bug analysis for {fid} — for review\n\n"
        f"This pull request adds one file: `{rel}`. It holds the harness's "
        "root-cause and impact analysis of the bug. **No code was changed.**\n\n"
        "### What to review\n\n"
        "- [ ] Root cause: do the cited files and lines really produce the symptom?\n"
        "- [ ] Alternatives: are the causes it ruled out really ruled out?\n"
        "- [ ] Fix option: is the recommended option the one you want built?\n"
        "- [ ] Impact: is anything missing — a caller, a consumer in another "
        "repo, shared data or configuration?\n"
        "- [ ] Regression scope: is it enough to release the fix?\n"
        f"{scope_lines}\n"
        "- [ ] Suggested code fix: is it the change you want made?\n"
        "- [ ] Acceptance criteria: are they the ones the fix must meet? Edit, "
        "add or remove criteria here.\n\n"
        "Correct the document in this pull request where it is wrong, and fill "
        "its **Lead approval** section. Merging this pull request is the approval.\n\n"
        "### What happens next\n\n"
        f"After the merge, run the harness for `{fid}` again with `mode: build` "
        f"and the same base branch. That run reads `{rel}` **as its story** — "
        "the suggested fix and acceptance criteria as you left them — together "
        "with the code as it is then, and makes the fix. It follows the release-"
        "scope decisions recorded here: a file marked Reject must not be changed. "
        "It halts before planning if an acceptance criterion still holds "
        "template text or a release-scope row has no decision.\n\n"
        "### Limits of this analysis\n\n"
        "- It was made by reading the code. Nothing was compiled or run.\n"
        "- Callers and consumers were found by the model reading and searching "
        "this repository. Other repositories were not read.\n"
        "- File and line references are valid for the commit recorded at the top "
        "of the document.\n"
    )
    p = Path(repo_root) / ".harness" / "pr-body.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p
