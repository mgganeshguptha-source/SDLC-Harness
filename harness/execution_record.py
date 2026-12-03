"""
execution_record.py — appends a factual EXECUTION RECORD to the prompt-steps audit
file after the coding phase, and stamps human approval at the gate.

Design contract:
  - The approved plan (Impacted Files block + steps) is NEVER mutated.
  - The harness APPENDS an EXECUTION RECORD section capturing what coding actually
    did: files touched, and any SCOPE ADDITION (touched but not in the approved
    Impacted Files block). The model cannot forge this — it's harness-written from
    the permission-handler's attempted_writes.
  - End of coding => append the factual record (regardless of approve/reject).
  - On approval => stamp "reviewed & approved" onto the latest record.

This gives a true before/after audit: planned vs executed vs reviewed.
"""
from __future__ import annotations
import re
from datetime import datetime
from pathlib import Path

RECORD_HEADER = "## --- EXECUTION RECORD (appended by harness) ---"


def _approved_paths_from_plan(plan_text: str) -> set[str]:
    """Extract file paths from the Impacted Files markdown table.
    Rows look like: | F1 | src/main/java/.../Owner.java | role |
    """
    paths = set()
    in_table = False
    for line in plan_text.splitlines():
        if "Impacted Files" in line:
            in_table = True
            continue
        if in_table:
            # table rows start with |
            if line.strip().startswith("|"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                # need at least ID | path | role ; skip header/separator rows
                if len(cells) >= 2 and cells[1] and not set(cells[1]) <= {"-", " "} \
                        and cells[0].upper() not in ("ID",):
                    paths.add(_plan_cell_path(cells[1]))
            elif line.strip() and not line.strip().startswith(">"):
                # left the table block
                if line.startswith("#"):
                    in_table = False
    return {p for p in paths if p and "/" in p}


def _plan_cell_path(cell: str) -> str:
    """The file path in a plan table cell, without Markdown decoration.

    Planners write paths as `code` (backticks), sometimes bold, and sometimes
    with a note after them ("... VisitStatus.java (new)"). The raw cell kept the
    backticks, so no written file ever matched an approved one: every edit was
    an "unplanned" scope addition and every NEW file a SCOPE_VIOLATION, even
    when the plan listed it (petclinic-rest-api PC-101, 2026-11-01: VisitStatus.java
    was approved and still bounced, costing a whole coding run)."""
    c = cell.strip()
    m = re.search(r"`([^`]+)`", c)            # prefer the first `code` span
    if m:
        c = m.group(1)
    c = c.strip().strip("*_\"'").strip()
    # Drop a trailing note: keep the first whitespace-free token that looks
    # like a path (contains '/').
    for tok in c.split():
        tok = tok.strip("*_\"'`,;")
        if "/" in tok:
            return _norm(tok)
    return _norm(c)


# A planned path may stand for a file in every folder of one kind:
# properties/<env>/services.properties or properties/*/services.properties
# (backlog #26). Each <...> or * matches exactly one path segment.
_PLACEHOLDER_SEG = re.compile(r"<[^<>/]+>")


def wildcard(p: str) -> str:
    """The planned path with each <placeholder> turned into *."""
    return _PLACEHOLDER_SEG.sub("*", p or "")


def is_wild(p: str) -> bool:
    return "*" in (p or "") or bool(_PLACEHOLDER_SEG.search(p or ""))


def _seg_match(path: str, pattern: str) -> bool:
    from fnmatch import fnmatchcase
    ps, qs = _norm(path).split("/"), _norm(pattern).split("/")
    return len(ps) == len(qs) and all(fnmatchcase(a, b) for a, b in zip(ps, qs))


def path_approved(path: str, approved) -> bool:
    """True when the plan approves this repo-relative path: listed as written,
    or matched by a wildcard row (<env> or * standing for one folder)."""
    n = _norm(path)
    if n in approved:
        return True
    return any(is_wild(a) and _seg_match(n, wildcard(a)) for a in approved)


def wildcard_matches(repo_root, planned: str) -> list:
    """Existing files a wildcard planned path stands for (repo-relative)."""
    root = Path(repo_root)
    pat = _norm(wildcard(planned))
    if not pat or pat.startswith("..") or "/../" in pat:
        return []
    try:
        return sorted(_norm(str(p.relative_to(root))) for p in root.glob(pat) if p.is_file())
    except (ValueError, OSError, NotImplementedError):
        return []


def _norm(p: str) -> str:
    p = p.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _rel_to_repo(path: str, repo_root: Path) -> str:
    p = path.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    root = str(repo_root).replace("\\", "/").rstrip("/")
    if p.lower().startswith(root.lower() + "/"):
        return p[len(root) + 1:]
    return p.lstrip("/")


PLAN_SKIPS_FILE = ".harness/plan-skips.md"
_SKIP_LINE = re.compile(r"^\s*[-*]?\s*SKIPPED:\s*`?([^`\s]+)`?\s*(?:[-—–:]+\s*(.*))?$",
                        re.IGNORECASE)
_DELETE_ROW = re.compile(r"\b(delete|deleted|remove|removed|retire)\b", re.IGNORECASE)


def read_plan_skips(repo_root: Path) -> dict:
    """Planned files the coding phase chose not to create, with its reason.

    One line per file in .harness/plan-skips.md:
        SKIPPED: src/app/store/visits/visits.selectors.ts — selectors folded into the reducer
    A line with no reason does not count: the reason is what the reviewer reads."""
    f = Path(repo_root) / PLAN_SKIPS_FILE
    if not f.is_file():
        return {}
    out = {}
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _SKIP_LINE.match(line)
        if m and (m.group(2) or "").strip():
            out[_norm(m.group(1))] = m.group(2).strip()
    return out


def missing_planned_files(plan_text: str, repo_root: Path, writable) -> list[str]:
    """Files in the plan's Impacted Files that do not exist after coding.

    Only files the coding phase may write count (`writable(path) -> bool`), and
    rows the plan marks as a delete/remove are ignored. A planned edit to an
    existing file that was left unchanged is not reported here: the file exists,
    and whether the edit was needed is the reviewer's call."""
    root = Path(repo_root)
    rows = {}
    for line in plan_text.splitlines():
        if line.strip().startswith("|"):
            for p in _approved_paths_from_plan("Impacted Files\n" + line):
                rows.setdefault(p, line)
    missing = []
    for p in sorted(_approved_paths_from_plan(plan_text)):
        if is_wild(p):
            continue                      # every-folder path: judged by the placeholder check
        if (root / p).exists():
            continue
        if _DELETE_ROW.search(rows.get(p, "")):
            continue
        try:
            if not writable(p):
                continue
        except Exception:
            continue
        missing.append(p)
    return missing


def append_execution_record(plan_file: Path, repo_root: Path,
                            attempted_writes: list, phase_id: str) -> dict:
    """Append a factual execution record. Returns a summary dict (incl. scope_additions)."""
    plan_text = plan_file.read_text(encoding="utf-8") if plan_file.exists() else ""
    approved = _approved_paths_from_plan(plan_text)

    # actual files touched during coding, repo-relative, source files only
    actual = sorted({
        _rel_to_repo(w, repo_root) for w in attempted_writes
        if "/" in _norm(w) and not _norm(w).startswith(".harness")
    })
    actual_set = set(actual)

    # scope additions = touched but not in the approved plan
    additions = sorted(a for a in actual_set if not path_approved(a, approved))

    ts = datetime.now().isoformat(timespec="seconds")
    lines = [
        "",
        RECORD_HEADER,
        f"- timestamp: {ts}",
        f"- phase: {phase_id}",
        f"- approved impacted files: {sorted(approved) if approved else '(none parsed)'}",
        f"- actually touched: {actual if actual else '(none)'}",
    ]
    if additions:
        lines.append(f"- ⚠ SCOPE ADDITION (touched, not in approved plan): {additions}")
        lines.append("  -> review this scope change before approving the coding phase.")
    else:
        lines.append("- scope: matches approved plan (no additions)")
    lines.append("- review status: PENDING (awaiting coding-gate approval)")
    lines.append("")

    with plan_file.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return {"approved": sorted(approved), "actual": actual,
            "scope_additions": additions}


# --- SCOPE GATE ---------------------------------------------------------------
# Detection of scope additions already existed, but it was purely ADVISORY: the
# harness logged "⚠ SCOPE ADDITION recorded (review at gate)" and then carried on.
# In run 29182275947 the coding phase, told only "BUILD FAILURE", responded by
# INVENTING a parallel class hierarchy — creating
#     src/main/java/.../model/Owner.java   (a second Owner!)
#     src/main/java/.../model/Pet.java
# neither of which the story or plan ever asked for. Everything downstream then
# reasoned over two contradictory Owner classes: the reviewer flip-flopped, the
# coding agent reported "found BOTH Owner implementations", and the run halted in
# confusion. The warning fired and nothing stopped it.
#
# The gate below is deliberately NARROW. A scope addition is not automatically
# wrong — a real fix sometimes needs a helper the planner did not foresee, and
# halting on every unplanned edit would be brittle and infuriating. What is almost
# never legitimate is a coding phase CREATING A NEW PRODUCTION CLASS that the plan
# never approved. So we split them:
#
#   - MODIFIED an unplanned existing file  -> warn, allow (as before)
#   - CREATED  a new unplanned prod. file  -> SCOPE_VIOLATION, halt
#
# "Created" is decided against the filesystem state captured BEFORE the phase ran,
# so it is a fact, not a guess.

def classify_scope_additions(additions: list, pre_existing: set,
                             source_roots: tuple = ("src/main/",)) -> dict:
    """Split scope additions into created-new vs modified-existing.

    `additions`     : repo-relative paths touched but absent from the approved plan.
    `pre_existing`  : repo-relative paths that existed on disk BEFORE the phase ran.
    `source_roots`  : only paths under these prefixes count as production code.

    Returns {"created": [...], "modified": [...]}. Only `created` is a violation.
    """
    created, modified = [], []
    for a in additions:
        n = _norm(a)
        if not any(n.startswith(r) for r in source_roots):
            continue                      # not production source -> not our concern
        if n in pre_existing:
            modified.append(n)            # unplanned edit to an existing file: warn
        else:
            created.append(n)             # brand-new unplanned production file: HALT
    return {"created": sorted(created), "modified": sorted(modified)}


def snapshot_source_files(repo_root: Path,
                          source_roots: tuple = ("src/main/",)) -> set:
    """Repo-relative paths of production source files that exist RIGHT NOW.
    Captured before a phase runs so we can tell 'created' from 'modified'."""
    seen = set()
    for root in source_roots:
        base = repo_root / root
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                seen.add(_norm(str(p.relative_to(repo_root))))
    return seen


def source_files_on_ref(repo_root: Path, ref: str,
                        source_roots: tuple = ("src/main/",)) -> set | None:
    """Repo-relative production source paths as they are on git `ref` (the run's
    base branch), without touching the working tree. None when the ref cannot be
    read (not fetched, no git) — the caller then falls back to a local snapshot.

    The duplicate-class check needs THIS baseline, not the pre-phase snapshot:
    after a loop-back, the snapshot already holds a duplicate an earlier attempt
    created, and lacks an original file an earlier attempt deleted."""
    if not ref:
        return None
    import subprocess
    roots = [r.rstrip("/") + "/" for r in source_roots if r]
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", ref,
             "--", *(roots or ["."])],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    except Exception:
        return None
    if res.returncode != 0:
        return None
    return {_norm(l) for l in res.stdout.splitlines() if l.strip()}


def find_duplicate_classes(repo_root: Path, of_interest: list,
                           source_roots: tuple = ("src/main/",),
                           baseline: set | None = None) -> dict:
    """Detect the SAME class name existing at more than one path.

    The scope gate above only catches coding writing files the PLAN did not
    authorise. It is blind to the other half of the failure: a bad PLAN that
    authorises the wrong path in the first place. Both produce the same poisonous
    symptom — two classes with the same name (e.g. `owner/Owner.java` AND
    `model/Owner.java`) — after which the reviewer and the test author reason over
    contradictory versions of the same type and the run dissolves into confusion.

    So we check the symptom directly, not just one of its causes.

    `of_interest`: repo-relative paths the phase touched. We only flag duplicates
    involving a class this phase actually wrote — pre-existing duplicates in a repo
    are the repo's business, not ours.

    `baseline`: repo-relative paths that existed before the run (the base branch;
    see source_files_on_ref). When given, a duplicated name is flagged only if at
    least one of its paths is NOT in the baseline — i.e. the run added a new path
    for that name. Without it, a repo that already has same-named classes by
    design (one FirstNameAttrBuilder per SSO vendor package) was flagged as soon
    as the phase edited or deleted one of them (OP014-22228, 2026-11-30), and the
    feedback then pushed the model to delete an existing production class.

    Returns {class_name: [path, path, ...]} for duplicated names only.
    """
    by_name: dict = {}
    for root in source_roots:
        base = repo_root / root
        if not base.is_dir():
            continue
        for p in base.rglob("*.java"):
            if p.is_file():
                by_name.setdefault(p.stem, []).append(
                    _norm(str(p.relative_to(repo_root))))
        # Angular: a component/service class lives in <name>.<kind>.ts; two
        # files with the same name in different folders are the same symptom.
        for p in base.rglob("*.ts"):
            # barrel/entry files legitimately repeat in every folder
            if (p.is_file() and not p.name.endswith(".spec.ts")
                    and p.name not in ("index.ts", "public-api.ts", "main.ts",
                                       "polyfills.ts", "test.ts")
                    and "node_modules" not in p.parts):
                by_name.setdefault(p.name[:-3], []).append(
                    _norm(str(p.relative_to(repo_root))))

    touched_names = {(Path(_norm(t)).name[:-3] if _norm(t).endswith(".ts")
                      else Path(_norm(t)).stem) for t in of_interest}
    out = {}
    for name, paths in by_name.items():
        paths = sorted(set(paths))
        if len(paths) < 2 or name not in touched_names:
            continue
        if baseline is not None and all(p in baseline for p in paths):
            continue  # every copy pre-dates the run: the repo's design, not ours
        out[name] = paths
    return out


def stamp_approval(plan_file: Path, approved: bool, feedback: str = "") -> None:
    """Update the latest EXECUTION RECORD's review status with the human decision."""
    if not plan_file.exists():
        return
    text = plan_file.read_text(encoding="utf-8")
    ts = datetime.now().isoformat(timespec="seconds")
    verdict = "APPROVED" if approved else "REJECTED"
    stamp = f"- review status: {verdict} by human at {ts}"
    if feedback:
        stamp += f" — feedback: {feedback}"
    # replace the LAST 'review status: PENDING' line
    pending = "- review status: PENDING (awaiting coding-gate approval)"
    idx = text.rfind(pending)
    if idx != -1:
        text = text[:idx] + stamp + text[idx + len(pending):]
        plan_file.write_text(text, encoding="utf-8")
