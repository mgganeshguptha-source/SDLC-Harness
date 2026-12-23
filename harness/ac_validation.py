"""
ac_validation.py — the AC CONFORMANCE gate.

Reads .harness/validation.md, written by the build-validation skill, and decides
whether the delivered code satisfies the acceptance criteria.

WHY THIS IS NOT THE CODE-REVIEW GATE
review.py asks whether the code that EXISTS is correct and safe; it reads a diff
and blocks on five defect classes. None of those classes can catch a criterion
that was never implemented, because nothing in the diff is wrong — the problem is
code that is absent. A well-written change can pass review with AC-4 silently
missing. This gate starts from the criteria instead and requires a verdict for
each one.

WHY THE COUNT IS CHECKED, NOT JUST THE VERDICT
The failure mode here is not a wrong verdict, it is a MISSING one: a validator
that rules on six of seven criteria and reports PASS looks identical in the log
to one that checked all seven. So the gate cross-checks the criteria found in
validation.md against the AC ids in context.md, and treats a criterion with no
verdict as unvalidated rather than satisfied. That is the same reasoning as the
prompt-steps coverage matrix — a blank cell must never read as a pass.

NO VERDICT IS NOT NOT_MET
A criterion with no verdict was never checked; nothing says the code is wrong. It
used to go to coding with the NOT_MET ones: on OP014-39827 (2026-12-17) two such
loops rewrote working code, cost 58% of the run, and came back with the same
criteria missing, because coding cannot write a verdict. Now the harness runs
validation once more for exactly the missing ids (merge_recheck); what is still
missing goes to the PR as an unticked reviewer check. It is never counted as MET.

ONE LIST OF CRITERIA
The context phase may split the story's criteria, so story and context.md can both
hold an AC-4 that mean different things. On OP014-39827 validation ruled on the
story's six while the gate counted the context file's eleven. From the context
phase on, context.md is the only list: prompt_block() hands every later phase the
exact ids and text, and strip_story_criteria() takes the story's own list out of
those prompts. missing_story_acs() checks, right after context, that no story
criterion was dropped on the way.

INCONCLUSIVE IS NOT PASS
A criterion nobody could verify is unknown, not satisfied, and it is the one most
likely to be broken precisely because nothing has ever exercised it. How an
INCONCLUSIVE result is handled is configurable (unverifiable_handling), because on
a first rollout most UNVERIFIABLE findings will be gaps in the test fixture
rather than in the code.

UNVERIFIABLE IS NOT NOT_MET EITHER (backlog 27)
It means "no evidence", not "wrong code", so it is not sent to coding (unless
unverifiable_handling: loopback). Each one carries a "Resolve by" line: TEST
goes to unit_testing to add a test, MANUAL to the PR's reviewer checklist.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path

# Canonical verdict line: **VERDICT: CHANGES_REQUESTED**
_VERDICT = re.compile(
    r"^[\s\-\*>\u2022_#]*(?:\*\*|__)?\s*VERDICT\s*(?:\*\*|__)?\s*:\s*(?:\*\*|__)?\s*"
    r"(PASS|CHANGES[_\- ]?REQUESTED|INCONCLUSIVE|FAIL)\b",
    re.IGNORECASE | re.MULTILINE,
)

# Per-criterion heading: "### AC-4 — NOT_MET"  /  "### AC-2.1 - MET" / "### AC4 — MET".
# The hyphen is optional: when validation works from a story numbered AC1, AC2
# (no context file), it writes "### AC1 — MET", and those verdicts were not
# counted at all (PC-102, 2026-11-02: 6 met / 1 unverifiable read as 0 / 0 / 0).
# Ids are normalised to "AC-n" (see _ac_id) so both spellings compare equal.
_AC_VERDICT = re.compile(
    r"^#{1,6}\s*(AC-?[0-9]+(?:\.[0-9]+)*)\s*(?:\[\s*repo\s*:[^\]]*\]\s*)?[\u2014\u2013:\-]+\s*"
    r"(MET|NOT[_\- ]?MET|UNVERIFIABLE)\b",
    re.IGNORECASE | re.MULTILINE,
)

# AC ids as they appear in context.md: "- AC-3: ..." or "AC-2.1 —", optionally
# tagged with the repository that delivers them: "- AC-1 [repo: dx_x]: ...".
_AC_IN_CONTEXT = re.compile(
    r"^[\s\-\*>\u2022]*\**\s*(AC-?[0-9]+(?:\.[0-9]+)*)\**\s*"
    r"(?:\[\s*repo\s*:\s*([^\]]+?)\s*\]\s*)?\**\s*:\s*"
    r"(?:\[\s*repo\s*:\s*([^\]]+?)\s*\]\s*)?",
    re.MULTILINE | re.IGNORECASE)
_WITHDRAWN = re.compile(r"(AC-?[0-9]+(?:\.[0-9]+)*)\s*:?\s*\[WITHDRAWN\]", re.IGNORECASE)

# Per-criterion detail lines written by the build-validation skill (backlog 27).
#   **Resolve by:** TEST | MANUAL         on an UNVERIFIABLE criterion
#   **Evidence type:** TEST | CODE-READ   on a MET criterion
#   **Would resolve it:** <text>          on an UNVERIFIABLE criterion
# The harness routes UNVERIFIABLE on "Resolve by": TEST -> unit_testing adds a
# test; MANUAL -> the PR reviewer checklist. A missing line reads as MANUAL, the
# choice that changes no code.
_MD = r"(?:\*\*|__)?"
_RESOLVE_BY = re.compile(r"Resolve\s*by\s*" + _MD + r"\s*:\s*" + _MD + r"\s*`?\s*(TEST|MANUAL)\b",
                         re.IGNORECASE)
_EVIDENCE_TYPE = re.compile(r"Evidence\s*type\s*" + _MD + r"\s*:\s*" + _MD
                            + r"\s*`?\s*(TEST|CODE[_\- ]?READ)\b", re.IGNORECASE)
_WOULD_RESOLVE = re.compile(r"Would\s+resolve\s+it\s*" + _MD + r"\s*:\s*" + _MD + r"\s*(.+?)"
                            r"(?=\n\s*\n|\n\s*(?:\*\*|__)[A-Za-z]|\n#|\Z)",
                            re.IGNORECASE | re.DOTALL)
_GAP = re.compile(r"^\s*" + _MD + r"(?:Gap|Why)\s*" + _MD + r"\s*:\s*" + _MD + r"\s*(.+?)"
                  r"(?=\n\s*\n|\n\s*(?:\*\*|__)[A-Za-z]|\n#|\Z)",
                  re.IGNORECASE | re.DOTALL | re.MULTILINE)
_WHERE = re.compile(r"^\s*" + _MD + r"Where\s*" + _MD + r"\s*:\s*" + _MD + r"\s*(.+?)"
                    r"(?=\n\s*\n|\n\s*(?:\*\*|__)[A-Za-z]|\n#|\Z)",
                    re.IGNORECASE | re.DOTALL | re.MULTILINE)
_ANY_HEADING = re.compile(r"^#{1,6}\s", re.MULTILINE)
_DETAIL_CAP = 400


def _one_line(text: str) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= _DETAIL_CAP else t[:_DETAIL_CAP - 3].rstrip() + "..."


def _criterion_text(block: str) -> str:
    """The criterion as quoted under its heading: the lines before the first
    bold label (**Evidence:**, **Why:**, ...)."""
    out = []
    for ln in block.strip().splitlines():
        if re.match(r"^\s*(?:\*\*|__)[A-Za-z]", ln):
            break
        if ln.strip():
            out.append(ln.strip())
    return _one_line(" ".join(out))


def _ac_id(raw: str) -> str:
    """'AC4' / 'ac-4' / 'AC-4' -> 'AC-4'."""
    u = raw.upper()
    return u if u.startswith("AC-") else "AC-" + u[2:]


@dataclass
class ValidationResult:
    passed: bool
    verdict: str                                    # PASS | CHANGES_REQUESTED | INCONCLUSIVE | MISSING
    scanned_file: str
    not_met: list = field(default_factory=list)     # AC ids failing
    unverifiable: list = field(default_factory=list)
    met: list = field(default_factory=list)
    unvalidated: list = field(default_factory=list)  # in context.md, no verdict here
    parse_ok: bool = True
    # AC id -> repository, for criteria context.md tags for another repository.
    # Left out of the gate (that repository's build run checks them).
    other_repo: dict = field(default_factory=dict)
    # Criteria declared for this repository in context.md (0 = no context list).
    declared: int = 0
    # UNVERIFIABLE split by its "Resolve by" line (missing -> manual).
    unverifiable_test: list = field(default_factory=list)
    unverifiable_manual: list = field(default_factory=list)
    # MET on code-read evidence only (no test asserts it).
    code_read: list = field(default_factory=list)
    # AC id -> {"criterion", "would_resolve", "resolve_by"} for UNVERIFIABLE ones,
    # {"criterion", "gap", "where"} for NOT_MET, {"criterion"} for no verdict.
    details: dict = field(default_factory=dict)

    @property
    def nothing_checked(self) -> bool:
        """Criteria exist and not one of them got a verdict: validation itself
        did not work."""
        return self.declared > 0 and len(self.unvalidated) == self.declared


def _norm(v: str) -> str:
    return v.upper().replace("-", "_").replace(" ", "_")


def _newest_context(repo_root: Path, search_dir: str) -> Path | None:
    d = repo_root / search_dir
    if not d.is_dir():
        return None
    files = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def _repo_key(name: str) -> str:
    """Comparable repository name: owner dropped, case ignored, a leading 'dx_'
    or 'dx-' dropped, '_' and '-' treated alike, '.git' dropped.
    'BCBSM/dx_mbp-membership-service' and 'mbp-membership-service' compare equal."""
    n = (name or "").strip().strip("`'\"").lower()
    if n.endswith(".git"):
        n = n[:-4]
    n = n.rsplit("/", 1)[-1]
    n = n.replace("_", "-")
    if n.startswith("dx-"):
        n = n[3:]
    return n


def _is_other(tag: str, key: str) -> bool:
    """True when an AC's [repo: ...] tag names a repository other than `key`.
    'this repo' names none: it is this repository's own criterion."""
    from release_scope import is_self
    return bool(tag and key) and not is_self(tag) and _repo_key(tag) != key


def current_repo_name(repo_root: Path | None = None) -> str:
    """The repository this run builds: GITHUB_REPOSITORY in CI, else the origin
    remote's name, else the folder name. '' when none is known."""
    import os
    import subprocess
    env = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env:
        return env
    if repo_root is not None:
        try:
            url = subprocess.run(["git", "-C", str(repo_root), "remote", "get-url", "origin"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            if url:
                return url
        except Exception:
            pass
        return Path(repo_root).resolve().name
    return ""


def _context_acs(repo_root: Path, search_dir: str) -> list:
    """[(AC id, repo tag or '')] declared in context.md, withdrawn ones left out."""
    f = _newest_context(repo_root, search_dir)
    if f is None:
        return []
    text = f.read_text(encoding="utf-8", errors="replace")
    withdrawn = {_ac_id(m) for m in _WITHDRAWN.findall(text)}
    seen, out = set(), []
    for m in _AC_IN_CONTEXT.finditer(text):
        u = _ac_id(m.group(1))
        if u in withdrawn or u in seen:
            continue
        seen.add(u)
        out.append((u, (m.group(2) or m.group(3) or "").strip()))
    return out


def _blocks(text: str) -> list:
    """[(AC id, repo tag or '', start, end)] for every 'AC-n: ...' item in `text`.
    An item runs to the next item, the next heading, a blank line, or the next
    unindented list item, whichever comes first (wrapped lines belong to it)."""
    ms = list(_AC_IN_CONTEXT.finditer(text or ""))
    out = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        stop = re.search(r"\n[ \t]*\n|\n#|\n[-*+] |\n\|", text[m.end():end])
        if stop:
            end = m.end() + stop.start()
        out.append((_ac_id(m.group(1)), (m.group(2) or m.group(3) or "").strip(),
                    m.start(), end, m.end()))
    return out


def criteria_in(text: str, this_repo: str = "") -> list:
    """[(AC id, criterion text)] for this repository, withdrawn ones left out,
    first mention of an id wins."""
    withdrawn = {_ac_id(x) for x in _WITHDRAWN.findall(text or "")}
    key = _repo_key(this_repo)
    seen, out = set(), []
    for ac, tag, _s, end, body in _blocks(text or ""):
        if ac in withdrawn or ac in seen:
            continue
        seen.add(ac)
        if _is_other(tag, key):
            continue
        out.append((ac, _one_line(text[body:end])))
    return out


def context_criteria(repo_root: Path,
                     search_dir: str = ".github/story-context-files") -> tuple:
    """(context file name or '', [(AC id, text)]) — the one list of criteria every
    phase after context works from."""
    f = _newest_context(Path(repo_root), search_dir)
    if f is None:
        return "", []
    return f.name, criteria_in(f.read_text(encoding="utf-8", errors="replace"),
                               current_repo_name(Path(repo_root)))


# The story's own acceptance-criteria section.
_AC_HEADING = re.compile(r"^#{1,6}[ \t].*acceptance criteria.*$", re.IGNORECASE | re.MULTILINE)


def _ac_section(text: str) -> tuple | None:
    """(start, end) of the body of the first 'Acceptance criteria' section that
    holds at least one AC item; None when there is none."""
    for h in _AC_HEADING.finditer(text or ""):
        level = len(h.group(0)) - len(h.group(0).lstrip("#"))
        nxt = re.compile(r"^#{1,%d}[ \t]" % level, re.MULTILINE).search(text, h.end())
        end = nxt.start() if nxt else len(text)
        if _blocks(text[h.end():end]):
            return h.end(), end
    return None


def story_criteria(story: str, this_repo: str = "") -> list:
    """[(AC id, text)] of the story's Acceptance criteria section, this repo's only."""
    from release_scope import analysed_repo, name_this_repo
    # An analysis copied here from another repo: its 'this repo' is that repo.
    story = name_this_repo(story or "", analysed_repo(story))
    sec = _ac_section(story)
    return criteria_in(story[sec[0]:sec[1]], this_repo) if sec else []


def strip_story_criteria(story: str) -> str:
    """The story without its own numbered criteria, for phases after context. Only
    'AC-n:' items inside an Acceptance criteria section go; everything else stays."""
    sec = _ac_section(story or "")
    if not sec:
        return story
    body = story[sec[0]:sec[1]]
    keep, pos = [], 0
    for _ac, _tag, start, end, _b in _blocks(body):
        keep.append(body[pos:start])
        pos = end
    keep.append(body[pos:])
    rest = re.sub(r"\n{3,}", "\n\n", "".join(keep)).strip("\n")
    note = "(Listed once, under ACCEPTANCE CRITERIA below.)"
    return (story[:sec[0]] + "\n\n" + note + ("\n\n" + rest if rest.strip() else "")
            + "\n\n" + story[sec[1]:])


def missing_story_acs(story: str, repo_root: Path,
                      search_dir: str = ".github/story-context-files") -> list:
    """[(AC id, text)] of story criteria the context file no longer carries. A
    criterion is carried as itself (AC-3) or as parts of it (AC-3.1, AC-3.2); one
    the context marks [WITHDRAWN] is not carried. [] when the story numbers none."""
    this = current_repo_name(Path(repo_root))
    wanted = story_criteria(story, this)
    if not wanted:
        return []
    have = [a for a, _t in context_criteria(repo_root, search_dir)[1]]
    return [(a, t) for a, t in wanted
            if not any(h == a or h.startswith(a + ".") for h in have)]


# Values a criterion names: `code` spans and quoted text. Class and method names
# are left out: a context file describes behaviour and never names them.
_VALUE = re.compile(r"`([^`\n]{2,60})`|\"([^\"\n]{2,60})\"")


def story_values_not_carried(story: str, repo_root: Path,
                             search_dir: str = ".github/story-context-files") -> dict:
    """{story AC id: [values]} for values a story criterion names that appear in NO
    context criterion. A hint for the log and the PR, never a halt: renumbering
    cannot be seen from the ids alone (OP014-39827 reused AC-4 for something else)."""
    this = current_repo_name(Path(repo_root))
    _n, ctx = context_criteria(repo_root, search_dir)
    if not ctx:
        return {}
    hay = " ".join(t for _a, t in ctx).lower()
    out = {}
    for ac, t in story_criteria(story, this):
        lost = []
        for m in _VALUE.finditer(t):
            v = (m.group(1) or m.group(2)).strip()
            if re.search(r"[()]|\w\.\w|[a-z][A-Z].*[a-z][A-Z]|^[A-Z]\w+(?:Impl|Service|Controller|Test)$", v):
                continue
            if v.lower() not in hay and v not in lost:
                lost.append(v)
        if lost:
            out[ac] = lost
    return out


def prompt_block(phase_id: str, repo_root: Path, run=None,
                 search_dir: str = ".github/story-context-files") -> str:
    """The one list of criteria, for every phase after context. '' without one."""
    name, acs = context_criteria(repo_root, search_dir)
    if not acs:
        return ""
    again = list(getattr(run, "ac_recheck", None) or []) if phase_id == "validation" else []
    shown = [(a, t) for a, t in acs if a in again] or acs
    body = "\n".join(f"  - {a}: {t}" for a, t in shown)
    head = (f"\n\nACCEPTANCE CRITERIA — the only list for this run, read by the harness "
            f"from {name}. The story may number its criteria differently; those numbers "
            f"do not apply. Use these ids and no others.\n")
    if phase_id != "validation":
        return head + body + "\n"
    ids = ", ".join(a for a, _t in shown)
    if again and shown is not acs:
        head = (f"\n\nRE-CHECK — your previous pass gave no verdict for the criteria below. "
                f"Rule on these {len(shown)} ONLY; the other verdicts are kept by the harness. "
                f"They are from {name}; a different numbering in the story does not apply.\n")
    return (head + body + f"\nREQUIRED VERDICTS ({len(shown)}): {ids}. Write one '### <id> — "
            f"<verdict>' heading for EACH of them, with the id exactly as listed. Before you "
            f"finish, count the headings: there must be {len(shown)}.\n")


# The first validation.md, kept by the harness while the missing ids are re-checked.
FIRST_PASS = "validation-pass1.md"
RECHECK_HEADING = "## Re-check of criteria the first pass gave no verdict (added by the harness)"


def keep_first_pass(harness_dir: Path) -> bool:
    """Set validation.md aside before a re-check (the phase clears it). False when
    there is nothing to keep."""
    src = Path(harness_dir) / "validation.md"
    if not src.is_file():
        return False
    (Path(harness_dir) / FIRST_PASS).write_text(
        src.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    return True


def merge_recheck(harness_dir: Path, asked: list) -> list:
    """Put the first pass back as validation.md with the re-check's sections for the
    ids asked for appended. A ruling on any other id is ignored: the first pass
    already has one. Returns the ids the re-check ruled on."""
    hd = Path(harness_dir)
    first, now = hd / FIRST_PASS, hd / "validation.md"
    if not first.is_file():
        return []
    second = now.read_text(encoding="utf-8", errors="replace") if now.is_file() else ""
    parts, ruled = [], []
    for m in _AC_VERDICT.finditer(second):
        ac = _ac_id(m.group(1))
        if ac not in asked or ac in ruled:
            continue
        nxt = _ANY_HEADING.search(second, m.end())
        parts.append(second[m.start(): nxt.start() if nxt else len(second)].rstrip())
        ruled.append(ac)
    text = first.read_text(encoding="utf-8", errors="replace").rstrip()
    if parts:
        text += "\n\n" + RECHECK_HEADING + "\n\n" + "\n\n".join(parts)
    now.write_text(text + "\n", encoding="utf-8")
    first.unlink()
    return ruled


def restate_verdict(harness_dir: Path, vr) -> None:
    """Make the file's verdict line say what the merged verdicts add up to."""
    f = Path(harness_dir) / "validation.md"
    if not f.is_file() or vr.verdict == "MISSING":
        return
    text = f.read_text(encoding="utf-8", errors="replace")
    m = _VERDICT.search(text)
    if m and _norm(m.group(1)) != vr.verdict:
        f.write_text(text[:m.start(1)] + vr.verdict + text[m.end(1):], encoding="utf-8")


def split_by_repo(acs: list, this_repo: str) -> tuple:
    """(this repo's AC ids, {AC id: other repo}) from _context_acs output. An
    untagged AC, or any AC when the current repo is unknown, is this repo's."""
    here, elsewhere = [], {}
    key = _repo_key(this_repo)
    for ac, tag in acs:
        if _is_other(tag, key):
            elsewhere[ac] = tag
        else:
            here.append(ac)
    return here, elsewhere


def other_repo_acs(repo_root: Path, search_dir: str = ".github/story-context-files",
                   this_repo: str | None = None) -> dict:
    """{AC id: repository} for criteria context.md tags for ANOTHER repository.
    They are delivered and checked by that repository's own build run."""
    name = this_repo if this_repo is not None else current_repo_name(repo_root)
    return split_by_repo(_context_acs(repo_root, search_dir), name)[1]


def _context_ac_ids(repo_root: Path, search_dir: str, this_repo: str | None = None) -> list:
    """AC ids declared in context.md for THIS repository, excluding withdrawn
    ones and ones tagged [repo: <another repository>]."""
    name = this_repo if this_repo is not None else current_repo_name(repo_root)
    return split_by_repo(_context_acs(repo_root, search_dir), name)[0]


def scan_validation(repo_root: Path,
                    harness_dir: Path | None = None,
                    context_dir: str = ".github/story-context-files"
                    ) -> ValidationResult:
    """Read .harness/validation.md and rule on AC conformance."""
    hd = harness_dir or (repo_root / ".harness")
    f = hd / "validation.md"
    _this = current_repo_name(repo_root)
    declared, elsewhere = split_by_repo(_context_acs(repo_root, context_dir), _this)
    if not f.is_file():
        return ValidationResult(
            passed=False, verdict="MISSING", parse_ok=False,
            scanned_file=str(f),
            unvalidated=declared, other_repo=elsewhere, declared=len(declared),
            details={a: {"criterion": t}
                     for a, t in context_criteria(repo_root, context_dir)[1]})

    text = f.read_text(encoding="utf-8", errors="replace")

    met, not_met, unver = [], [], []
    unver_test, unver_manual, code_read, details = [], [], [], {}
    for m_ac in _AC_VERDICT.finditer(text):
        ac, v = m_ac.group(1), m_ac.group(2)
        acu, vn = _ac_id(ac), _norm(v)
        if acu in elsewhere:
            continue      # another repository's criterion: not this run's to rule on
        nxt = _ANY_HEADING.search(text, m_ac.end())
        block = text[m_ac.end(): nxt.start() if nxt else len(text)]
        if vn == "MET":
            met.append(acu)
            et = _EVIDENCE_TYPE.search(block)
            if et and _norm(et.group(1)).startswith("CODE"):
                code_read.append(acu)
        elif vn == "NOT_MET":
            not_met.append(acu)
            gap, where = _GAP.search(block), _WHERE.search(block)
            details[acu] = {"criterion": _criterion_text(block),
                            "gap": _one_line(gap.group(1)) if gap else "",
                            "where": _one_line(where.group(1)) if where else ""}
        else:
            unver.append(acu)
            rb = _RESOLVE_BY.search(block)
            how = _norm(rb.group(1)) if rb else "MANUAL"
            (unver_test if how == "TEST" else unver_manual).append(acu)
            wr = _WOULD_RESOLVE.search(block)
            details[acu] = {
                "criterion": _criterion_text(block),
                "would_resolve": _one_line(wr.group(1)) if wr else "",
                "resolve_by": how if rb else "MANUAL (no Resolve by line)",
            }

    ruled = set(met) | set(not_met) | set(unver)
    # A criterion declared in context.md with no verdict here was not validated.
    # It must never be silently counted as satisfied.
    unvalidated = [a for a in declared if a not in ruled]
    if unvalidated:
        _text = dict(context_criteria(repo_root, context_dir)[1])
        for a in unvalidated:
            details[a] = {"criterion": _text.get(a, "")}

    m = _VERDICT.search(text)
    stated = _norm(m.group(1)) if m else None

    # The per-criterion verdicts are authoritative: a stated PASS alongside a
    # NOT_MET criterion is a contradiction, and it resolves toward caution — the
    # same deny-wins rule the feasibility and write-boundary gates use.
    if not_met:
        verdict = "CHANGES_REQUESTED"
    elif unvalidated:
        verdict = "INCONCLUSIVE"
    elif unver:
        verdict = "INCONCLUSIVE"
    elif met:
        verdict = "PASS"
    else:
        verdict = stated or "MISSING"

    return ValidationResult(
        passed=(verdict == "PASS"),
        verdict=verdict,
        scanned_file=str(f),
        not_met=not_met, unverifiable=unver, met=met, unvalidated=unvalidated,
        parse_ok=(m is not None),
        unverifiable_test=unver_test, unverifiable_manual=unver_manual,
        code_read=code_read, details=details, other_repo=elsewhere,
        declared=len(declared))
