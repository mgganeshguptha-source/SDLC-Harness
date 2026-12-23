"""
analysis_slice.py — THIS REPO'S PART of an approved analysis, for a build run.

A bug or story analysis that spans several repos is reviewed and approved as
ONE document, and the same unedited file is the story of every repo's build
run. Each build run makes only its own repo's rows and checks only its own
acceptance criteria — but until now every phase still READ the other repos'
parts (their files, their implementation, their criteria): tokens spent, and
room for the model to plan another repo's work.

for_repo() cuts the document down to this repo's part before any model sees
it. Plain text processing, no model, deterministic:

  REMOVED (other repos only)
    - rows of every table with a Repository column whose repo is another one
      (files table, regression scope, files relied on, ...);
    - acceptance criteria tagged [repo: <another repo>];
    - '### <another repo>' subsections of the Suggested implementation /
      Suggested code fix section;
    - the harness's Build order block (it is for the developer).
  KEPT (shared context)
    - Contract dependencies and 'Repositories that change' tables, whole:
      this repo must know what it provides and to whom;
    - the harness blocks (analysed-source stamp, story lines, release scope);
    - every untagged acceptance criterion and every other section.

The harness's own checks (fix location, release scope, contract row, AC
placeholders) still read the FULL document (run.story): only the text the
model is given is sliced. The full document stays in the story folder.

'this repo' in a repository tag, table cell or heading is first replaced by the
name of the repo the analysis was made in (documents published before the
harness did this at publish time).

Safe by default: the full document is returned when the repo is
unknown, the analysis names only one repo, no acceptance criterion would be
left for this repo, or anything fails.
"""
from __future__ import annotations

import re

import release_scope as RS
from ac_validation import _repo_key

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_AC_TAG = re.compile(r"^\s*[-*]\s*\**\s*AC-\d+\**\s*\[\s*repo\s*:\s*([^\]]+?)\s*\]",
                     re.IGNORECASE)
_HARNESS_BLOCK = re.compile(r"<!-- harness:([\w-]+):begin -->.*?<!-- harness:\1:end -->",
                            re.DOTALL)
# Tables kept whole: shared context every repo needs.
_KEEP_TABLE_UNDER = ("contract dependencies", "repositories that change")
_IMPL_SECTIONS = ("suggested implementation", "suggested code fix")
_AC_SECTION = "acceptance criteria"


def _same(a: str, b: str) -> bool:
    ka, kb = _repo_key(a or ""), _repo_key(b or "")
    return bool(ka) and ka == kb


def for_repo(doc: str, this_repo: str | None) -> tuple[str, dict]:
    """(text the model gets, summary). summary["sliced"] is False — and the
    text is the whole document — when no slicing was done; "reason" says
    why. Never raises."""
    try:
        doc = RS.name_this_repo(doc or "", RS.analysed_repo(doc) or this_repo)
        return _for_repo(doc, this_repo)
    except Exception as e:                              # never block a run
        return doc, {"sliced": False, "reason": f"could not slice ({e})"}


def _for_repo(doc: str, this_repo: str | None) -> tuple[str, dict]:
    if not this_repo:
        return doc, {"sliced": False, "reason": "this repository is not known"}
    repos = RS.fix_repos(doc)
    m = RS._ANALYSED_REPO_RE.search(doc)
    analysed = m.group(1).strip() if m else this_repo
    others = [r for r in repos if not _same(r, this_repo)]
    if not others:
        return doc, {"sliced": False, "reason": "the analysis names no other repository"}

    def mine(cell: str) -> bool:
        c = re.sub(r"[`*]", "", cell or "").strip()
        if not c or "<" in c:
            return True                                 # blank / placeholder: keep
        return _same(RS.norm_repo(c, analysed), this_repo)

    def other_repo(text: str) -> bool:
        """A heading that names another repo of this analysis."""
        t = re.sub(r"[`*]", "", text or "").strip()
        t = re.sub(r"^\d+(\.\d+)*\.?\s*", "", t)
        if t.lower() in ("this repo", "this repository"):
            t = analysed
        return any(_same(t, r) for r in others)

    # Harness blocks are protected; the build order block goes.
    protected, out_doc = [], doc
    import analysis as AN
    out_doc = AN._ORDER_RE.sub("", out_doc)

    def _protect(mt):
        protected.append(mt.group(0))
        return f"\x00HB{len(protected) - 1}\x00"
    out_doc = _HARNESS_BLOCK.sub(_protect, out_doc)

    lines = out_doc.split("\n")
    out: list[str] = []
    stats = {"rows_removed": 0, "acs_removed": 0, "acs_kept": 0,
             "subsections_removed": 0}
    h2 = ""                       # current level-1/2 section title (lower)
    under = ""                    # nearest heading title (lower)
    skip_level = None             # dropping an other-repo subsection at this level
    i = 0
    while i < len(lines):
        ln = lines[i]
        hm = _HEADING.match(ln)
        if hm:
            level, title = len(hm.group(1)), hm.group(2)
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None:
                if level <= 2:
                    h2 = title.lower()
                under = title.lower()
                if level >= 3 and any(s in h2 for s in _IMPL_SECTIONS) and other_repo(title):
                    skip_level = level
                    stats["subsections_removed"] += 1
                    i += 1
                    continue
        if skip_level is not None:
            i += 1
            continue
        # A table: header, separator, rows.
        if ln.lstrip().startswith("|") and i + 1 < len(lines) and \
                re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            header = RS._cells(ln.strip())
            col = next((k for k, h in enumerate(header)
                        if h.strip().lower().startswith("repo")), None)
            keep_whole = col is None or any(k in under for k in _KEEP_TABLE_UNDER)
            out += [ln, lines[i + 1]]
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                row = lines[i]
                cells = RS._cells(row.strip())
                if keep_whole or col >= len(cells) or mine(cells[col]):
                    out.append(row)
                else:
                    stats["rows_removed"] += 1
                i += 1
            continue
        if _AC_SECTION in h2:
            am = _AC_TAG.match(ln)
            if am:
                if mine(am.group(1)):
                    stats["acs_kept"] += 1
                else:
                    stats["acs_removed"] += 1
                    i += 1
                    continue
        out.append(ln)
        i += 1

    if stats["acs_removed"] and not stats["acs_kept"]:
        return doc, {"sliced": False,
                     "reason": "no acceptance criterion is tagged for this repository"}
    text = "\n".join(out)
    text = re.sub(r"\x00HB(\d+)\x00", lambda mt: protected[int(mt.group(1))], text)
    note = (f"> **{this_repo}'s part of the approved analysis.** The harness removed "
            f"the other repositories' file rows, implementation and acceptance "
            f"criteria ({', '.join(others)}); their build runs use them. The "
            f"Contract dependencies table is kept whole.\n\n")
    first_nl = text.find("\n")
    if text.startswith("#") and first_nl > 0:
        text = text[:first_nl + 1] + "\n" + note + text[first_nl + 1:].lstrip("\n")
    else:
        text = note + text
    stats.update({"sliced": True, "other_repos": others})
    return text, stats


def summary_line(stats: dict) -> str:
    """One log line."""
    if not stats.get("sliced"):
        return f"full document ({stats.get('reason', 'not sliced')})"
    return (f"this repo's part only — removed {stats['rows_removed']} table row(s), "
            f"{stats['acs_removed']} AC(s), {stats['subsections_removed']} "
            f"implementation subsection(s) for {', '.join(stats['other_repos'])}; "
            f"{stats['acs_kept']} tagged AC(s) kept")
