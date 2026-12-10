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
    r"^#{1,6}\s*(AC-?[0-9]+(?:\.[0-9]+)?)\s*(?:\[\s*repo\s*:[^\]]*\]\s*)?[\u2014\u2013:\-]+\s*"
    r"(MET|NOT[_\- ]?MET|UNVERIFIABLE)\b",
    re.IGNORECASE | re.MULTILINE,
)

# AC ids as they appear in context.md: "- AC-3: ..." or "AC-2.1 —", optionally
# tagged with the repository that delivers them: "- AC-1 [repo: dx_x]: ...".
_AC_IN_CONTEXT = re.compile(
    r"^[\s\-\*>\u2022]*\**\s*(AC-?[0-9]+(?:\.[0-9]+)?)\**\s*"
    r"(?:\[\s*repo\s*:\s*([^\]]+?)\s*\]\s*)?\**\s*:\s*"
    r"(?:\[\s*repo\s*:\s*([^\]]+?)\s*\]\s*)?",
    re.MULTILINE | re.IGNORECASE)
_WITHDRAWN = re.compile(r"(AC-?[0-9]+(?:\.[0-9]+)?)\s*:?\s*\[WITHDRAWN\]", re.IGNORECASE)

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
    # UNVERIFIABLE split by its "Resolve by" line (missing -> manual).
    unverifiable_test: list = field(default_factory=list)
    unverifiable_manual: list = field(default_factory=list)
    # MET on code-read evidence only (no test asserts it).
    code_read: list = field(default_factory=list)
    # AC id -> {"criterion", "would_resolve", "resolve_by"} for UNVERIFIABLE ones.
    details: dict = field(default_factory=dict)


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


def split_by_repo(acs: list, this_repo: str) -> tuple:
    """(this repo's AC ids, {AC id: other repo}) from _context_acs output. An
    untagged AC, or any AC when the current repo is unknown, is this repo's."""
    here, elsewhere = [], {}
    key = _repo_key(this_repo)
    for ac, tag in acs:
        if tag and key and _repo_key(tag) != key:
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
            unvalidated=declared, other_repo=elsewhere)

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
        code_read=code_read, details=details, other_repo=elsewhere)
