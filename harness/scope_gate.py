"""
scope_gate.py — a story that belongs to another repository stops after context
(backlog #20).

WHY
OP014-39782 (dx_mpar_claims-ui-harness, 2026-12-01): the context phase wrote
[BLOCKER] (SCOPE_MISMATCH) — the reimbursement form lives in dx_mpa_responsive.
blocker_gate was `advisory`, so the run went on through prompt_steps and coding,
which then halted MANUAL_CHANGE_REQUIRED. Two phases spent on a story that could
not be done in this repo.

RULE
A (SCOPE_MISMATCH) blocker halts the run right after context in EVERY
blocker_gate mode — blocking, advisory and off. The other blocker classes still
follow blocker_gate.

OVERRIDE (per story, when context is wrong)
A line in the story file, on the base branch:
    **Scope confirmed:** this repository
lets the run continue past a SCOPE_MISMATCH. The override is logged and stated
in the PR body so the reviewer sees it.
"""
from __future__ import annotations

import re
from pathlib import Path

PR_MARKER = "<!-- harness:scope-override -->"
_OVERRIDE = re.compile(r"^[\s>*_\-]*(?:\*\*|__)?\s*scope\s+confirmed\s*:?\s*(?:\*\*|__)?\s*:?\s*(.+)$",
                       re.IGNORECASE | re.MULTILINE)


def override(run, repo_root=None) -> str:
    """The story's 'Scope confirmed:' text, or '' when the story has none."""
    text = getattr(run, "story", "") or ""
    sp = getattr(run, "story_path", None)
    if repo_root is not None and sp:
        try:
            f = Path(repo_root) / sp
            if f.is_file():
                text = f.read_text(encoding="utf-8", errors="replace") + "\n" + text
        except Exception:
            pass
    m = _OVERRIDE.search(text)
    if not m:
        return ""
    val = m.group(1).strip().strip("*_ ").strip()
    return val[:120] if val else ""


def halt_message(blockers: list, scanned_file: str, story_path: str | None) -> str:
    sp = story_path or "the story file"
    m = "\n  ======== STORY BELONGS TO ANOTHER REPOSITORY: HALTED ========\n"
    m += "  The context phase found that this change is not in this repository:\n"
    for b in blockers:
        m += f"    • {b}\n"
    m += f"  (from {scanned_file})\n\n"
    m += "  This stops the run whatever blocker_gate is set to.\n\n"
    m += "  What to do:\n"
    m += "    - run this story on the repository that owns the change (a fresh\n"
    m += "      run there); if only part of it belongs there, split the story\n"
    m += "    - if context is wrong and the change IS in this repository, add this\n"
    m += f"      line to {sp} on the base branch, then re-run with resume=true:\n"
    m += "          **Scope confirmed:** this repository\n"
    m += "  =============================================================\n"
    return m


def add_to_pr_body(repo_root, run) -> bool:
    """Tell the reviewer that the story overrode a SCOPE_MISMATCH blocker."""
    note = (getattr(run, "scope_override", "") or "").strip()
    f = Path(repo_root) / ".harness" / "pr-body.md"
    if not note or not f.is_file():
        return False
    text = f.read_text(encoding="utf-8")
    if PR_MARKER in text:
        return False
    f.write_text(text.rstrip() + "\n\n" + PR_MARKER + "\n## Scope override\n\n"
                 "The context phase said this change belongs to another repository. "
                 "The story says it belongs here (\"Scope confirmed\"), so the run "
                 "went on. Check before approving:\n\n> " + note + "\n", encoding="utf-8")
    return True
