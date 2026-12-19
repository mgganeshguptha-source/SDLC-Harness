"""
analysis.py — the harness side of ANALYSIS MODE (bug analysis and story analysis).

TWO KINDS OF ANALYSIS, ONE MACHINERY
  bug    (default) the input is a bug report; skill analyze-bug finds the root
         cause and the impact of a fix.
  story  the input is a feature story; the workflow's mode is story-analysis
         (bug-analysis, or the original "analysis", is a bug analysis). Kept on
         RunState.analysis_kind. Skill analyze-story works out which repositories the story changes,
         in what order, what each one changes and the acceptance criteria of
         each — so ONE story becomes the build story of every repo it touches
         (frontend, backend, several backend layers).
Both write the same kind of document and go through the same gates; the
document is the story of each repo's later build run, which builds only its
own repo's rows. Differences, all here or in the phase prompt: the skill and
template, the wording of the PR and the halts, a contract row is required for
every repo (not only when there are two or more), and the analysis run does
not need the story's contract line (finding the contracts is its job).

BUILD ORDER (both kinds, written by the harness)
When the change spans more than one repo — or always, for a story analysis —
the harness writes a "Build order" block under the stamp: the repos in the
order they must be built (from the Contract dependencies rows: a provider
before the repos that need its contract) and the exact steps for each. The
model is not asked for the order: the harness derives it from the rows the
reviewer can see and edit.

In analysis mode the model writes ONE file, .harness/bug-analysis.md, following
the toolkit's analyze-bug (or analyze-story) template. Everything else is done
here, in code:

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

# ---- kind of analysis ---------------------------------------------------------
KIND_BUG = "bug"
KIND_STORY = "story"
SKILL_FOR_KIND = {KIND_BUG: "analyze-bug", KIND_STORY: "analyze-story"}
_DOC_KIND_RX = re.compile(r"^>\s*-\s*Analysis type:\s*`?(bug|story)`?", re.IGNORECASE | re.MULTILINE)


def run_kind(run) -> str:
    """The kind of analysis a run does: 'story' when the workflow's mode was
    story-analysis (RunState.analysis_kind), else 'bug' — so plain 'analysis'
    and run-state files written before story analysis existed stay bug."""
    k = str(getattr(run, "analysis_kind", "") or "").strip().lower()
    return KIND_STORY if k == KIND_STORY else KIND_BUG


def doc_kind(doc_text: str) -> str:
    """The kind of a PUBLISHED analysis document: from the harness stamp, else
    its title, else 'bug'."""
    m = _DOC_KIND_RX.search(doc_text or "")
    if m:
        return m.group(1).lower()
    first = next((ln for ln in (doc_text or "").splitlines() if ln.strip()), "")
    if re.match(r"^#\s*story analysis", first.strip(), re.IGNORECASE):
        return KIND_STORY
    return KIND_BUG


def input_name(kind: str) -> str:
    """What the developer calls the analysis input, for messages."""
    return "story" if kind == KIND_STORY else "bug report"

# The engine-written block at the top of the published document. Replaced, not
# appended, when a document that already has one is published again.
STAMP_BEGIN = "<!-- harness:analysed-source:begin -->"
STAMP_END = "<!-- harness:analysed-source:end -->"
_STAMP_RE = re.compile(re.escape(STAMP_BEGIN) + r".*?" + re.escape(STAMP_END) + r"\n*",
                       re.DOTALL)

DOC_SUFFIX = "-analysis.md"        # the name publish() writes; never how a document is recognised


def is_published(text: str | None) -> bool:
    """True when `text` is an analysis document this harness published. Decided by
    the stamp the harness writes into it, never by the file's name: a developer may
    rename <id>-analysis.md to <id>.md, and the build run then skipped every check
    that belongs to an approved analysis (OP014-39827, 2026-12-17)."""
    return STAMP_BEGIN in (text or "")


def is_analysis_build(run) -> bool:
    """A BUILD run whose story is a published analysis."""
    return ((getattr(run, "mode", None) or "build") == "build"
            and is_published(getattr(run, "story", None)))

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
        "kind": run_kind(run),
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
        f"> - Analysis type: {src.get('kind') or KIND_BUG}\n"
        f"> - {'Story' if src.get('kind') == KIND_STORY else 'Bug report'}: "
        f"`{src['story_path']}` @ `{src['story_sha256']}`\n"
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


def contract_problems(rows, fix_repos: list, always: bool = False) -> list:
    """Every repo the fix changes needs a filled row when the fix spans more
    than one repo. [] when fine (a single-repo fix uses the bug report's line
    when the table is missing). always=True (story analysis): a row is needed
    for every repo, even one — the story has no contract line of its own."""
    import release_scope as _RS
    if len(fix_repos or []) < (1 if always else 2):
        return []
    have = {_RS.short(r): v for r, v in (rows or {}).items()}
    missing = [r for r in fix_repos if not have.get(_RS.short(r))]
    if missing:
        why = ("the change" if always and len(fix_repos) < 2
               else "the fix changes more than one repo, and the")
        return [f"{why} '{CONTRACT_HEADING}' "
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
# A story analysis calls the same section "Suggested implementation".
FIX_HEADINGS = (FIX_HEADING, "Suggested implementation")
AC_HEADING = "Acceptance criteria"
# A template placeholder: <lower-case words>. "Mono<Owner>" or "List<String>"
# in a criterion is code, not a placeholder.
_PLACEHOLDER_RE = re.compile(r"<[a-z][a-z0-9 /,.'()-]*>")


def _section(text: str, heading: str):
    from release_scope import _section as _s
    return _s(text, heading)


def _first_section(text: str, headings):
    """Body of the first of `headings` the document has, else None."""
    for h in headings:
        body = _section(text, h)
        if body is not None:
            return body
    return None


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
# A story analysis calls the same section "Implementation options".
OPTIONS_HEADINGS = (OPTIONS_HEADING, "Implementation options")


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
    if _meaningful(_first_section(text, FIX_HEADINGS)):
        return "suggested"
    opts = _first_section(text, OPTIONS_HEADINGS)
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


# ---- verdict (bug analysis) -------------------------------------------------------
# Every bug analysis states one of three verdicts in its "## Verdict" section:
#   Defect           the code is wrong; the document carries a fix and criteria
#                    and becomes the build run's story.
#   Not a defect     the code is correct and evidence proves the cause is
#                    elsewhere (data, environment, config, downstream service)
#                    or the behaviour is what the spec asks for (as designed).
#                    No fix, no build run.
#   Not established  the evidence cannot decide. Normally the run halts on the
#                    [NEEDS CLARIFICATION] lines. In its FINAL form (the bug
#                    report declares the evidence unavailable, or the
#                    clarification-round limit is reached) the document is
#                    published for the lead with the causes still open and the
#                    evidence that would settle each one. No build run.
# A document without a Verdict line (an older toolkit, or a story analysis) is
# treated as before: as a Defect.
VERDICT_HEADING = "Verdict"
VERDICT_DEFECT = "Defect"
VERDICT_NOT_DEFECT = "Not a defect"
VERDICT_NOT_ESTABLISHED = "Not established"
VERDICTS = (VERDICT_DEFECT, VERDICT_NOT_DEFECT, VERDICT_NOT_ESTABLISHED)
NOT_DEFECT_REASONS = ("data", "environment", "config", "downstream service", "as designed")
SETTLE_HEADING = "Evidence that would settle it"
_VERDICT_LINE_RE = re.compile(r"^\s*[-*]?\s*\*\*\s*Verdict\s*:?\s*\*\*\s*:?\s*(.+)$",
                              re.IGNORECASE | re.MULTILINE)
_REASON_LINE_RE = re.compile(r"^\s*[-*]?\s*\*\*\s*Reason\s*:?\s*\*\*\s*:?\s*(.+)$",
                             re.IGNORECASE | re.MULTILINE)
# A line in the BUG REPORT by which the developer declares that the evidence
# asked for cannot be supplied: "Evidence unavailable: <what, and why>".
_EVIDENCE_UNAVAILABLE_RE = re.compile(r"^\s*[-*>]?\s*\**\s*Evidence unavailable\s*\**\s*:\s*\S",
                                      re.IGNORECASE | re.MULTILINE)


def _verdict_body(text: str) -> str:
    body = _section(text or "", VERDICT_HEADING)
    return re.sub(r"<!--.*?-->", "", body or "", flags=re.DOTALL)


def verdict(text: str) -> str | None:
    """The document's verdict (one of VERDICTS), or None when it states none
    (or only the template placeholder). Read from the '## Verdict' section,
    else from the first 'Verdict:' line anywhere."""
    for src in (_verdict_body(text), re.sub(r"<!--.*?-->", "", text or "", flags=re.DOTALL)):
        m = _VERDICT_LINE_RE.search(src)
        if not m:
            continue
        val = _PLACEHOLDER_RE.sub("", m.group(1)).strip().strip("`*_ .").lower()
        # Longest first: "not a defect" must not read as "defect".
        for v in sorted(VERDICTS, key=len, reverse=True):
            if val.startswith(v.lower()):
                return v
        return None
    return None


def verdict_reason(text: str) -> str | None:
    """The Reason of a 'Not a defect' verdict (one of NOT_DEFECT_REASONS), or None."""
    m = _REASON_LINE_RE.search(_verdict_body(text))
    if not m:
        return None
    val = _PLACEHOLDER_RE.sub("", m.group(1)).strip().strip("`*_ .").lower()
    for r in NOT_DEFECT_REASONS:
        if val.startswith(r):
            return r
    return None


def evidence_unavailable(bug_report: str) -> bool:
    """True when the bug report declares the requested evidence unavailable."""
    return bool(_EVIDENCE_UNAVAILABLE_RE.search(bug_report or ""))


def clarification_rounds(run) -> int:
    """How many times this run has already halted on open questions."""
    return len(getattr(run, "clarification_log", None) or [])


def final_form(run, max_rounds: int) -> tuple[bool, str]:
    """Whether a bug analysis must now be published even if it cannot decide
    (the final form of 'Not established'), and why. max_rounds <= 0 turns the
    round limit off; the declaration in the bug report still counts."""
    if run_kind(run) != KIND_BUG:
        return False, ""
    if evidence_unavailable(getattr(run, "story", "") or ""):
        return True, "the bug report declares the evidence unavailable"
    n = clarification_rounds(run)
    if max_rounds and max_rounds > 0 and n >= max_rounds:
        return True, (f"{n} clarification round(s) already asked "
                      f"(limit analysis_max_clarification_rounds={max_rounds})")
    return False, ""


def verdict_problems(text: str, final: bool = False) -> list:
    """What is wrong with the document's verdict at publish time. [] when fine.
    Only for bug analyses; a document with no Verdict line is a legacy Defect
    and gets no complaint here."""
    import release_scope as _RS
    v = verdict(text)
    if v is None:
        if _VERDICT_LINE_RE.search(_verdict_body(text)):
            return [f"the Verdict line is not one of: {', '.join(VERDICTS)}"]
        return []
    problems = []
    files = _RS.fix_files(text)
    if v == VERDICT_NOT_DEFECT:
        if verdict_reason(text) is None:
            problems.append("verdict is 'Not a defect' but the Verdict section has no "
                            "'Reason:' line naming one of: " + ", ".join(NOT_DEFECT_REASONS))
        if files:
            problems.append("verdict is 'Not a defect' but the files table lists files "
                            "to change (write 'None.')")
    elif v == VERDICT_NOT_ESTABLISHED:
        if not settle_rows(text):
            problems.append(f"verdict is 'Not established' but the '{SETTLE_HEADING}' "
                            f"table is missing, empty or still holds template text")
        if files:
            problems.append("verdict is 'Not established' but the files table lists "
                            "files to change (write 'None.')")
        if not final and not scan_text(text):
            problems.append("verdict is 'Not established' but there is no "
                            "[NEEDS CLARIFICATION] line, and the bug report has no "
                            "'Evidence unavailable:' line (nor is the clarification-"
                            "round limit reached)")
    return problems


def settle_rows(text: str) -> list:
    """The filled rows of the 'Evidence that would settle it' table: header,
    separator and rows that still hold template placeholders left out."""
    body = re.sub(r"<!--.*?-->", "", _section(text or "", SETTLE_HEADING) or "",
                  flags=re.DOTALL)
    rows, header_seen = [], False
    for ln in body.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue
        if not header_seen:
            header_seen = True
            continue
        if _PLACEHOLDER_RE.search(s) or not re.search(r"[A-Za-z]{3,}", cells[0]):
            continue
        rows.append(cells)
    return rows


def scan_text(text: str) -> list:
    """scan() on a string."""
    return [ln.strip().lstrip("-*> \t").strip() for ln in (text or "").splitlines()
            if _is_real_marker_line(ln)]


def content_problems(text: str, for_build: bool = False) -> list:
    """What makes the document unusable as the build run's story. [] when it is
    usable.

    At publish time (for_build False) the model must have written the
    Suggested code fix and the Acceptance criteria — unless the verdict is
    'Not a defect' or 'Not established': those documents are no build story,
    and verdict_problems() checks them instead.

    For a BUILD run (for_build True) the reviewer may have trimmed it: the
    Suggested code fix may be empty when the Fix options section still shows
    the approved option (its Change line, and a Recommendation line or a
    single option left). Acceptance criteria stay required: the acceptance
    gate checks the code against them. A document whose verdict is not
    'Defect' is never built."""
    v = verdict(text)
    if v in (VERDICT_NOT_DEFECT, VERDICT_NOT_ESTABLISHED):
        if for_build:
            return [f"its verdict is '{v}' — there is no code fix to build. Close the "
                    f"bug or route it as the document says; if new evidence shows a "
                    f"defect, run the bug analysis again"]
        return []
    problems = []
    if for_build:
        if approved_fix(text) is None:
            problems.append(f"no approved fix: the '{FIX_HEADING}' (or 'Suggested "
                            f"implementation') section is empty and "
                            f"'{OPTIONS_HEADING}' (or 'Implementation options') shows "
                            f"no option with a 'Change:' line "
                            f"(with a 'Recommendation:' line, or only one option left)")
    else:
        fix = _first_section(text, FIX_HEADINGS)
        if not _meaningful(fix):
            problems.append(f"no '{FIX_HEADING}' (or 'Suggested implementation') "
                            f"section, or it is empty")
    acs = acceptance_criteria(text)
    if not acs:
        problems.append(f"no '{AC_HEADING}' section, or it lists no criterion")
    else:
        left = [a for a in acs if _PLACEHOLDER_RE.search(a)]
        if left:
            problems.append(f"{len(left)} acceptance criterion/criteria still hold "
                            f"template text: " + "; ".join(a[:80] for a in left[:3]))
    return problems


# ---- build order ----------------------------------------------------------------
ORDER_BEGIN = "<!-- harness:build-order:begin -->"
ORDER_END = "<!-- harness:build-order:end -->"
_ORDER_RE = re.compile(re.escape(ORDER_BEGIN) + r".*?" + re.escape(ORDER_END) + r"\n*",
                       re.DOTALL)


def build_order(fix_repos: list, per_repo: dict | None) -> tuple[list, list]:
    """The repos in the order they must be built, from the Contract
    dependencies rows: a repo whose row names another repo of this change
    comes after it. Ties keep the files table's order (the model was asked to
    put providers first). Returns (steps, warnings); each step is
    {"repo", "after": [repos of this change it waits for],
     "external": [providers it needs that this change does not touch]}."""
    import release_scope as _RS
    repos = list(dict.fromkeys(fix_repos or []))
    by_short = {_RS.short(r): r for r in repos}
    needs, external = {}, {}
    for r in repos:
        val = ""
        for k, v in (per_repo or {}).items():
            if _RS.short(k) == _RS.short(r):
                val = v or ""
                break
        deps, ext = [], []
        if val and val != "None":
            for part in re.split(r"[,;]", val):
                part = part.strip().strip("`").strip()
                if not part:
                    continue
                hit = by_short.get(_RS.short(part))
                if hit and hit != r:
                    deps.append(hit)
                elif not hit:
                    ext.append(part)
        needs[r], external[r] = deps, ext
    order, warnings, done = [], [], set()
    pending = list(repos)
    while pending:
        ready = [r for r in pending if all(d in done for d in needs[r])]
        if not ready:
            warnings.append("the Contract dependencies rows form a cycle between "
                            + ", ".join(pending) + " — they are listed in the files "
                            "table's order; decide the order before building")
            ready = list(pending)
        for r in ready:
            order.append(r)
            done.add(r)
            pending.remove(r)
    steps = [{"repo": r, "after": needs[r], "external": external[r]} for r in order]
    return steps, warnings


def build_order_block(feature_id: str, steps: list, warnings: list, doc_path: str) -> str:
    """The harness-written 'Build order' block of the published document."""
    if not steps:
        return ""
    n = {s["repo"]: i + 1 for i, s in enumerate(steps)}
    out = [ORDER_BEGIN, "## Build order (written by the harness)", "",
           "Each repository is built by its own `mode: build` run, in that repository, "
           "with this document as its story. The order comes from the Contract "
           "dependencies table: edit that table, not this block.", "",
           "| Step | Repository | Build after | Needs a contract from |",
           "|---|---|---|---|"]
    for i, s in enumerate(steps, 1):
        after = ", ".join(f"step {n[a]} (`{a}`)" for a in s["after"]) or "—"
        ext = ", ".join(f"`{e}` (not changed here)" for e in s["external"])
        need = ", ".join([f"`{a}`" for a in s["after"]] + ([ext] if ext else [])) or "None"
        out.append(f"| {i} | `{s['repo']}` | {after} | {need} |")
    out += ["", "For each step, in order:", "",
            f"1. Copy this document, unchanged, to `{doc_path}` on that repository's "
            f"base branch.",
            "2. When the step needs a contract from an earlier step: wait until that "
            "step's pull request is merged, then put the provider's contract files in "
            f"the same folder (`stories/{feature_id}/`) — its OpenAPI file for a backend "
            "provider, its NgRx `store/` folder for an Angular one. The build run's "
            "dependency check halts without them.",
            f"3. Run the harness in that repository with `mode: build` and feature id "
            f"`{feature_id}`. It builds only that repository's rows and checks only "
            "the acceptance criteria tagged with it."]
    for w in warnings or []:
        out += ["", f"> **Check:** {w}."]
    out += [ORDER_END, ""]
    return "\n".join(out) + "\n"


def publish(repo_root: Path, cfg, run, scope_block: str | None = None,
            per_repo_contracts: dict | None = None,
            order_block: str | None = None) -> str:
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
    final = _ORDER_RE.sub("", final)
    if order_block:
        from release_scope import insert_block
        final = insert_block(final, order_block,
                             LINES_END if LINES_END in final else STAMP_END)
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
    if run_kind(run) == KIND_STORY:
        body = _story_pr_body(fid, rel, scope_lines)
        p = Path(repo_root) / ".harness" / "pr-body.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        return p
    try:
        _v = verdict(Path(repo_root, rel).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        _v = None
    if _v in (VERDICT_NOT_DEFECT, VERDICT_NOT_ESTABLISHED):
        body = _no_fix_pr_body(fid, rel, _v)
        p = Path(repo_root) / ".harness" / "pr-body.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        return p
    body = (
        f"## Bug analysis for {fid} — for review\n\n"
        "**Verdict: Defect.**\n\n"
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


def _no_fix_pr_body(fid: str, rel: str, v: str) -> str:
    """PR text for a bug analysis that proposes no code fix."""
    if v == VERDICT_NOT_DEFECT:
        what = ("The analysis found **no defect in the code**: the cited code is "
                "correct, and the evidence points to a cause outside it (see the "
                "document's Verdict section for the reason and who owns the next step).")
        checks = (
            "- [ ] Verdict and reason: does the evidence cited (log lines, payload, "
            "configuration, or the requirement for 'as designed') really prove the "
            "cause is outside the code?\n"
            "- [ ] Code checked: do the cited files and lines really handle the "
            "reported input correctly?\n"
            "- [ ] Alternatives: is a code cause really ruled out?\n"
            "- [ ] Next step: is the owner right (data team, operations, the other "
            "service's team, or a change request for 'as designed')?\n")
        nxt = ("No build run follows. Merging records the verdict: close the bug, or "
               "route it to the owner named in the document. If the behaviour should "
               "change although the code meets its requirement, raise a new story.")
    else:
        what = ("The analysis **could not decide** whether the code is at fault, and "
                "the evidence that would settle it is not available. It is published "
                "so the open causes and the evidence that would settle each one are on "
                "record. **This is not a finding that the code is correct**: only the "
                "paths listed were checked, and a code cause is not ruled out.")
        checks = (
            "- [ ] Paths checked: is the list right, and is anything important "
            "missing from it?\n"
            "- [ ] Open causes: is every plausible cause listed, code causes included?\n"
            "- [ ] Evidence that would settle it: is each item specific (what, where "
            "to get it, what verdict it would produce)?\n"
            "- [ ] Next time it happens: is what to capture (log lines, fields, extra "
            "logging) enough to decide?\n")
        nxt = ("No build run follows. Decide in this pull request: close the bug, "
               "raise a story for the extra logging the document suggests, or keep "
               "it open. When new evidence arrives, add it to the bug report and run "
               "the bug analysis again.")
    return (
        f"## Bug analysis for {fid} — for review\n\n"
        f"**Verdict: {v}.**\n\n"
        f"This pull request adds one file: `{rel}`. **No code was changed, and no "
        f"code fix is proposed.**\n\n{what}\n\n"
        "### What to review\n\n"
        f"{checks}\n"
        "Correct the document in this pull request where it is wrong, and fill "
        "its **Lead approval** section. Merging this pull request is the approval.\n\n"
        "### What happens next\n\n"
        f"{nxt} A build run started from this document halts: its verdict is not "
        "Defect. To build a fix after all, change the verdict to Defect and fill the "
        "fix and acceptance criteria sections first.\n\n"
        "### Limits of this analysis\n\n"
        "- It was made by reading the code. Nothing was compiled or run.\n"
        "- Other repositories were read only where the analysis asked for them.\n"
        "- File and line references are valid for the commit recorded at the top "
        "of the document.\n"
    )


def _story_pr_body(fid: str, rel: str, scope_lines: str = "") -> str:
    return (
        f"## Story analysis for {fid} — for review\n\n"
        f"This pull request adds one file: `{rel}`. It holds the harness's "
        "analysis of the story: which repositories it changes, in what order, what "
        "each one changes and the acceptance criteria of each. **No code was "
        "changed.**\n\n"
        "### What to review\n\n"
        "- [ ] Repositories: is every repository the story needs listed, and none "
        "it does not?\n"
        "- [ ] Current behaviour: do the cited files and lines show how it works today?\n"
        "- [ ] Implementation option: is the recommended option the one you want built?\n"
        "- [ ] Files: does each repository's list hold every file it must change?\n"
        "- [ ] Contract dependencies and build order: does each repository name the "
        "provider whose contract it needs? The harness's Build order block follows "
        "that table.\n"
        "- [ ] Impact and regression scope: is anything missing — a caller, a "
        "consumer, shared data or configuration?\n"
        f"{scope_lines}\n"
        "- [ ] Suggested implementation: is it the change you want made in each "
        "repository?\n"
        "- [ ] Acceptance criteria: is each one tagged with the right repository "
        "(`[repo: <name>]`), and are they the ones each build must meet? Edit, add "
        "or remove criteria here.\n\n"
        "Correct the document in this pull request where it is wrong, and fill "
        "its **Lead approval** section. Merging this pull request is the approval.\n\n"
        "### What happens next\n\n"
        f"Follow the document's **Build order** block: for each repository, in "
        f"order, copy `{rel}` unchanged to that repository's story folder on its "
        f"base branch and run the harness there with `mode: build` and feature id "
        f"`{fid}`. Each run builds only its own repository's rows and checks only "
        "its own acceptance criteria. A repository that needs another one's "
        "contract waits for that pull request to merge, and gets the provider's "
        "contract files in its story folder.\n\n"
        "### Limits of this analysis\n\n"
        "- It was made by reading the code. Nothing was compiled or run.\n"
        "- Other repositories were read only where the analysis asked for them "
        "(listed at the top of the document) and only those in "
        "`.harness/repo_list.yaml`. A repository not in that list cannot be found.\n"
        "- File and line references are valid for the commits recorded at the top "
        "of the document.\n"
    )
