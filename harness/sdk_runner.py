"""
sdk_runner.py — the REAL AgentRunner, backed by the Copilot SDK.

This is the only file that talks to Copilot. It satisfies the same AgentRunner
protocol as FakeAgentRunner, so the state machine / executor / boundaries are
unchanged. Swapping fake -> real is a one-line change in run.py.

TWO LAYERS OF THE HARNESS MEET HERE:
  * CAPABILITY (probabilistic): the prompt is built from the user story + your
    .github/skills + .github/instructions. This is the "Markdown gives capability".
  * GUARANTEE (deterministic): on_permission_request enforces the phase write
    boundary in REAL TIME. Every file write the model attempts is checked against
    is_write_allowed() for the current phase; out-of-bounds => denied at the SDK,
    before it touches disk. This is the "code gives a guarantee".

Requires: pip install github-copilot-sdk ; Copilot CLI authed (Pro license).
Python 3.11+.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from phases import Phase
from state import RunState
from executor import AgentResult
from boundaries import is_write_allowed, deny_reason
from config import harness_runs_build

# SDK imports are done lazily inside run() so the rest of the harness (and all the
# zero-credit tests) import cleanly on machines without the SDK installed.


# Default model for the PoC. "cheapest" — override via HarnessConfig later.
# NOTE: verify the exact string with client.list_models() on your tenant; model
# availability differs by org/subscription.
DEFAULT_MODEL = "gpt-4.1"

# session.error texts that mean a service limit cut the session off: the phase
# did not finish, whatever it had written so far (see the FATAL SESSION ERROR
# block in _run_async). Lower-case substrings.
# (No bare "429": a request id such as "C80A:11E6D5:...:6AE754E5" can contain it.)
# Files the harness itself puts in the service repo at run time (toolkit copies
# and story context). Never part of the story's change; see _run_changes_block.
_HARNESS_COPY_PREFIXES = (".github/skills/", ".github/instructions/",
                          ".github/story-context-files/")
_INTERRUPTING_ERRORS = ("exceeded your monthly quota", "quota", "rate limit",
                        "rate-limit", "ratelimit", "too many requests")


# GitHub credential prefixes, and whether Copilot accepts that kind for MODEL
# calls. Repo access and model access are different questions: a classic PAT is
# a fine repo token and is rejected outright by the Copilot model endpoint, so
# an install can have a working checkout and a dead model call. Naming the kind
# in the log is what makes that five-second obvious instead of a 400 to decode.
_TOKEN_KINDS = {
    "gho_":        ("OAuth login token (gho_)", True),
    "ghu_":        ("GitHub App user token (ghu_)", True),
    "ghs_":        ("GitHub Actions / App installation token (ghs_)", True),
    "github_pat_": ("fine-grained PAT (github_pat_)", True),
    "ghp_":        ("CLASSIC PAT (ghp_) — NOT supported by Copilot", False),
    "ghr_":        ("refresh token (ghr_) — not a usable credential", False),
}


def ensure_planned_dirs(repo_root: Path, phase_id: str, allowed, exclude,
                        log=print) -> list[str]:
    """Create the missing parent folders of the files in the approved plan.

    Every shell command is denied, and the SDK's create tool fails when the
    parent folder is missing, so the model cannot add a file under a NEW folder.
    petclinic-angular-demo PC-103 (2026-11-02): the plan put five new files under
    src/app/store/visits/; coding could not create them, and the run burned all
    review retries on "store files missing".

    Only folders the phase may write into are made. unit_testing also gets the
    src/test/... mirror of each planned src/main/... folder (Java packages).
    Returns the folders created (repo-relative)."""
    from execution_record import _approved_paths_from_plan
    plan = Path(repo_root) / ".harness" / "prompt-steps.md"
    if not plan.is_file():
        return []
    try:
        paths = sorted(_approved_paths_from_plan(plan.read_text(encoding="utf-8")))
    except Exception as e:
        log(f"  [dirs] could not read the plan ({e!r}) — no folders made")
        return []
    if phase_id == "unit_testing":
        paths += [p.replace("/src/main/", "/src/test/", 1) if "/src/main/" in p
                  else p.replace("src/main/", "src/test/", 1)
                  for p in paths if "src/main/" in p]
    root = Path(repo_root).resolve()
    made: list[str] = []
    for rel in paths:
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            continue
        if "*" in rel or "<" in rel:
            continue                      # every-folder path (#26): no folder to make
        target = (root / rel).resolve()
        if root not in target.parents:
            continue
        parent = target.parent
        if parent.exists() or parent == root:
            continue
        if not is_write_allowed(rel, allowed, repo_root=str(root), exclude_globs=exclude):
            continue
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log(f"  [dirs] could not create {parent.relative_to(root)}: {e}")
            continue
        made.append(str(parent.relative_to(root)))
    if made:
        log(f"  [dirs] created folder(s) for planned files: {', '.join(sorted(set(made)))}")
    return sorted(set(made))


def preserve_repo_token() -> None:
    """Save the repo-access token as HARNESS_REPO_TOKEN before COPILOT_GITHUB_TOKEN
    is pointed at the model credential. Only the first call saves anything: by the
    second phase, COPILOT_GITHUB_TOKEN already holds the model token."""
    import os
    repo = os.environ.get("COPILOT_GITHUB_TOKEN", "").strip()
    if repo and not os.environ.get("HARNESS_REPO_TOKEN", "").strip():
        os.environ["HARNESS_REPO_TOKEN"] = repo


def _describe_token(token: str | None) -> tuple[str, bool]:
    """Name the KIND of credential, and say whether Copilot accepts it.

    Never returns, logs or echoes the credential itself — only its prefix class.
    An unrecognised prefix is reported as unknown and treated as supported, so a
    token type newer than this table is not blocked by a stale assumption; the
    real endpoint stays the authority.
    """
    if not token:
        return "none (will fall back to a logged-in Copilot CLI)", True
    for prefix, (label, supported) in _TOKEN_KINDS.items():
        if token.startswith(prefix):
            return label, supported
    return "unrecognised token type", True


# ---------------------------------------------------------------------------
# SDK-REPORTED USAGE AND COST
# ---------------------------------------------------------------------------
# The Copilot SDK reports what each session consumed, directly:
#   * session.usage.getMetrics  -> accumulated totals for the session
#     (premium-request cost, nano-AI units, per-model tokens/requests/cost)
#   * the assistant.usage event -> the same figures per model API call
# Both belong to THIS session only, so they are correct under concurrency and
# on org-billed seats — unlike the account-level billing counter, which every
# concurrent run shares and which org-billed seats cannot read at all.
#
# Both are marked EXPERIMENTAL in github-copilot-sdk 1.0.4 ("may change or be
# removed"). requirements.txt pins the version, so they cannot change under a
# run; re-check them whenever the pin moves. getMetrics is the primary source;
# the per-call event sum is kept as a fallback and as a cross-check.
#
# UNITS: the SDK reports premium-request cost and nano-AI units. GitHub bills in
# AI credits. The SDK documents no conversion between them, so both raw figures
# are recorded as-is and nothing here converts to credits or dollars.

def _usage_metrics_from_session(res) -> dict:
    """Flatten a session.usage.getMetrics result into a JSON-safe dict.

    Pure (no I/O, no SDK import) so it can be tested with a parsed payload.
    Every field is read defensively: a missing field becomes None rather than an
    exception — cost reporting must never be the reason a phase fails.
    """
    models: dict = {}
    for mid, mm in (getattr(res, "model_metrics", None) or {}).items():
        req = getattr(mm, "requests", None)
        use = getattr(mm, "usage", None)
        models[str(mid)] = {
            "requests": getattr(req, "count", None),
            "premium_cost": getattr(req, "cost", None),
            "nano_aiu": getattr(mm, "total_nano_aiu", None),
            "input": getattr(use, "input_tokens", None),
            "output": getattr(use, "output_tokens", None),
            "cache_read": getattr(use, "cache_read_tokens", None),
            "cache_write": getattr(use, "cache_write_tokens", None),
            "reasoning": getattr(use, "reasoning_tokens", None),
        }
    return {
        "source": "session_metrics",
        # "user-initiated" premium-request cost, multipliers applied.
        "premium_cost": getattr(res, "total_premium_request_cost", None),
        # Token-priced cost across the whole session. May be None on some plans.
        "nano_aiu": getattr(res, "total_nano_aiu", None),
        "user_requests": getattr(res, "total_user_requests", None),
        "api_duration_ms": getattr(res, "total_api_duration_ms", None),
        "models": models,
    }


def _usage_metrics_from_events(acc: dict, per_model: dict) -> dict:
    """The fallback: totals summed from the per-call assistant.usage events."""
    return {
        "source": "event_sum" if per_model else "none",
        "premium_cost": acc["premium_cost"] if acc["premium_seen"] else None,
        "nano_aiu": acc["nano_aiu"] if acc["nano_seen"] else None,
        "user_requests": None,
        "api_duration_ms": None,
        "models": per_model,
    }


def _format_cost_line(phase_id: str, um: dict) -> str:
    """One log line summarising a phase's SDK-reported usage."""
    pc = um.get("premium_cost")
    na = um.get("nano_aiu")
    models = ",".join(sorted((um.get("models") or {}).keys())) or "(none reported)"
    pc_s = f"{pc:.4f}" if isinstance(pc, (int, float)) else "n/a"
    na_s = f"{na:,.0f}" if isinstance(na, (int, float)) else "n/a"
    return (f"  [cost] phase '{phase_id}': premium_cost={pc_s} nano_aiu={na_s} "
            f"models={models} (source: {um.get('source', 'none')})")


def _parse_frontmatter_applyto(text: str) -> str | None:
    """Extract the applyTo value from an instruction file's YAML frontmatter.
    Returns the raw glob string (may be comma-separated), or None if absent."""
    if not text.startswith("---"):
        return None
    end = text.find("---", 3)
    if end == -1:
        return None
    fm = text[3:end]
    for line in fm.splitlines():
        line = line.strip()
        if line.startswith("applyTo:"):
            val = line.split(":", 1)[1].strip().strip('"').strip("'")
            return val
    return None


def _glob_to_regex(glob: str) -> str:
    """Translate a path glob into a regex.

      **/   matches zero or more leading directories
      **    matches anything, including path separators
      *     matches within a single path segment (no '/')
      ?     matches a single non-separator character

    Used only for the coarse scope-intersection test below; not a full
    gitignore-grade implementation, but correct for the applyTo / phase-scope
    globs the harness uses. Stdlib only — the engine stays dependency-free.
    """
    i, n, out = 0, len(glob), ["^"]
    while i < n:
        if glob[i:i + 3] == "**/":
            out.append("(?:[^/]+/)*"); i += 3
        elif glob[i:i + 2] == "**":
            out.append(".*"); i += 2
        elif glob[i] == "*":
            out.append("[^/]*"); i += 1
        elif glob[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(glob[i])); i += 1
    out.append("$")
    return "".join(out)


def _samples_from_glob(g: str) -> list:
    """A few concrete sample paths the glob could match, so intersection can be
    tested against a phase scope. The fillers cover both shallow nesting and the
    common src/main/java, src/test/java layouts, so a '**/'-leading applyTo
    (e.g. '**/controller/**/*.java') can still be recognised as living under a
    'src/main/**' scope."""
    outs = set()
    for lead, bare in (("a/", "a"),
                       ("a/b/", "a/b"),
                       ("src/main/java/", "src/main/java"),
                       ("src/test/java/", "src/test/java")):
        s = (g.replace("**/", lead).replace("**", bare)
              .replace("*", "x").replace("?", "x"))
        outs.add(s)
    return list(outs)


def _glob_intersects_scope(apply_to: str, scope_globs: list) -> bool:
    """Does an instruction's applyTo intersect the phase's file scope?

    True when some file matching applyTo could lie within one of the phase's
    scope directories. An applyTo of '**' (or no frontmatter, handled by the
    caller) is an always-on guardrail and matches every phase.

    This replaces the earlier literal-prefix test, which discarded any glob
    whose prefix began with '**' — silently dropping '**/controller/**/*.java'
    and the other reactive instruction files from every phase.
    """
    patterns = [p.strip() for p in apply_to.split(",") if p.strip()]
    scope_res = [(sc, re.compile(_glob_to_regex(sc))) for sc in scope_globs]
    for pat in patterns:
        if pat == "**":
            return True
        pat_re = re.compile(_glob_to_regex(pat))
        for sample in _samples_from_glob(pat):
            if not pat_re.match(sample):
                continue
            for sc, sc_re in scope_res:
                if sc == "**" or sc_re.match(sample):
                    return True
    return False


def _extract_names(data, *attr_candidates) -> list[str]:
    """Defensively pull human-readable name(s) out of an SDK event payload.

    The SDK's event schema (github-copilot-sdk 1.0.x) isn't documented for the
    skills_loaded / tool.execution_* payloads, and the shape differs by event.
    Rather than hard-code one attribute, we try several shapes in order:
      1. a list attribute (e.g. data.skills) of objects/dicts each having a name
      2. a scalar name attribute (e.g. data.name / data.tool_name) on data itself
      3. a pydantic .model_dump() fallback, scanning common keys
    Returns a de-duplicated, order-preserving list of strings (possibly empty).
    """
    out: list[str] = []

    def _name_of(obj) -> str | None:
        for k in ("name", "id", "tool_name", "skill_name", "title"):
            v = getattr(obj, k, None)
            if v is None and isinstance(obj, dict):
                v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        if isinstance(obj, str) and obj.strip():
            return obj.strip()
        return None

    # 1) list-shaped attributes (skills, tools, ...)
    for attr in attr_candidates:
        seq = getattr(data, attr, None)
        if seq is None and isinstance(data, dict):
            seq = data.get(attr)
        if isinstance(seq, (list, tuple)):
            for item in seq:
                n = _name_of(item)
                if n:
                    out.append(n)

    # 2) scalar name directly on data (tool.execution_start is usually one tool)
    if not out:
        n = _name_of(data)
        if n:
            out.append(n)

    # 3) pydantic dump fallback — last resort, scan likely keys
    if not out:
        dump = None
        try:
            dump = data.model_dump()  # pydantic v2
        except Exception:
            try:
                dump = dict(vars(data))
            except Exception:
                dump = None
        if isinstance(dump, dict):
            for attr in attr_candidates:
                seq = dump.get(attr)
                if isinstance(seq, (list, tuple)):
                    for item in seq:
                        n = _name_of(item)
                        if n:
                            out.append(n)
            for k in ("name", "tool_name", "skill_name"):
                v = dump.get(k)
                if isinstance(v, str) and v.strip():
                    out.append(v.strip())

    # de-dupe, preserve order
    seen = set()
    deduped = []
    for n in out:
        if n not in seen:
            seen.add(n)
            deduped.append(n)
    return deduped


# Reference patterns a SKILL.md might use to point at a companion template/asset .md.
# We inline the CONTENT of any referenced .md so the model actually receives the
# template — non-interactive SDK runs do NOT auto-resolve a skill's file refs the
# way the interactive Copilot skill engine does.
_MD_REF = re.compile(r"[`'\"(]?([A-Za-z0-9_./-]+\.md)[`'\")]?")
# Names that are almost certainly companion assets worth inlining even if the ref
# is loose. We also inline ANY .md the SKILL.md names that resolves on disk.
_TEMPLATE_HINT = re.compile(r"template|analysis|schema|format|skeleton|scaffold", re.IGNORECASE)


def _resolve_skill_assets(skill_md: Path, gh: Path) -> list:
    """Find companion files to inline for a skill, returning (label, content) pairs.

    Two sources, de-duplicated against each other:
      1) TEMPLATES REFERENCED by name in the SKILL.md text (resolved across the
         skill folder, .github/skills/, and .github/).
      2) ASSET SWEEP: every .md directly under THIS skill's own assets/ folder,
         whether or not the SKILL.md names it. This matches the repo convention
         (templates live in <skill>/assets/) and removes the fragile dependency on
         the SKILL.md spelling out the exact filename.

    Never inlines the SKILL.md itself; caps total to avoid runaway prompt growth.
    """
    try:
        text = skill_md.read_text(encoding="utf-8")
    except Exception:
        text = ""
    skill_dir = skill_md.parent
    search_roots = [skill_dir, gh / "skills", gh]
    found = []
    seen_paths = set()

    def _add(cand: Path):
        """Inline a resolved .md candidate once. Returns True if added."""
        cand = cand.resolve()
        if cand in seen_paths:
            return False
        if not cand.is_file() or cand.suffix.lower() != ".md" or cand.name.lower() == "skill.md":
            return False
        # Skills often MENTION copilot-instructions.md; it is the repo's own
        # instructions (inlined separately), never a template to copy. Resolving
        # it here inlined it a second time under "REQUIRED template".
        if cand.name.lower() == "copilot-instructions.md":
            return False
        try:
            content = cand.read_text(encoding="utf-8")
        except Exception:
            return False
        seen_paths.add(cand)
        found.append((cand.name, content, cand))
        return True

    # 1) templates the SKILL.md references by name
    for m in _MD_REF.finditer(text):
        ref = m.group(1).strip()
        base = ref.split("/")[-1]
        if base.lower() == "skill.md":
            continue
        candidates = [(skill_dir / ref)]
        for root in search_roots:
            if root.is_dir():
                candidates.extend(root.rglob(base))
        for cand in candidates:
            if _add(cand):
                break  # first resolving candidate wins for this ref
        if len(found) >= 8:
            break

    # 2) sweep THIS skill's own assets/ folder — inline any .md not already added.
    # Scoped to the skill's assets/ (not a global sweep), so we only pick up the
    # skill's own companion files.
    assets_dir = skill_dir / "assets"
    if assets_dir.is_dir():
        for asset in sorted(assets_dir.rglob("*.md")):
            _add(asset)
            if len(found) >= 8:
                break

    return found


def _load_knowledge(repo_root: Path, cfg, manifest: dict) -> list:
    """Read the service's approved decision files (config.knowledge_paths),
    newest first, up to config.knowledge_max_chars in total. Each file is
    recorded in the manifest; files dropped by the cap are logged there too."""
    files = {}
    for pattern in (getattr(cfg, "knowledge_paths", None) or []):
        try:
            for f in repo_root.glob(str(pattern).lstrip("/")):
                if f.is_file() and f.suffix.lower() == ".md":
                    files[f.resolve()] = f
        except Exception:
            continue
    ordered = sorted(files.values(), key=lambda f: f.stat().st_mtime, reverse=True)
    budget = int(getattr(cfg, "knowledge_max_chars", 40_000) or 0)
    out, used = [], 0
    for f in ordered:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        if used + len(text) > budget:
            manifest["knowledge"].append({"name": f.name, "skipped": "knowledge_max_chars"})
            continue
        used += len(text)
        rel = str(f.relative_to(repo_root)).replace("\\", "/")
        out.append(f"\n--- decision file: {rel} ---\n{text}")
        raw = text.encode("utf-8")
        manifest["knowledge"].append({"name": f.name, "path": rel, "bytes": len(raw),
                                      "sha256": hashlib.sha256(raw).hexdigest()})
    return out


def _load_capability_layer(repo_root: Path, phase: Phase,
                           skip_skills: tuple = (), add_skills: tuple = ()) -> tuple:
    """Load the capability layer for THIS phase.

    Config-driven (HarnessConfig):
      - selective_capability=False -> load everything (legacy behaviour).
      - always-on guardrails: instruction files with applyTo "**".
      - phase-scoped instructions: applyTo glob intersects phase_file_scope[phase].
      - phase skills: the named skills in phase_skills[phase].

    This keeps cross-cutting guardrails (HIPAA, prompt-injection, logging,
    output-naming) in EVERY phase, while stack/phase-specific rules and skills
    load only where relevant — cutting tokens without dropping safety rules.

    skip_skills: skill names NOT to load for this call even when configured —
    e.g. pr-description in unit-test mode, whose raise_pr prompt sets its own
    PR body format.
    add_skills: skill names to load for this call even when not configured —
    e.g. analyze-story in place of analyze-bug for a story analysis.
    """
    from config import HarnessConfig
    cfg = HarnessConfig.load(repo_root / ".harness")
    gh = repo_root / ".github"
    chunks = []
    # CAPABILITY MANIFEST: an auditable record of exactly which approved capability
    # content (instructions, skills, templates) was delivered to the model for this
    # phase — name, repo-relative path, size, sha256. This is the harness-side PROOF
    # of deterministic skill delivery (the SDK's own 'loaded' telemetry only reports
    # its internal agent skill and can never show repo skills).
    manifest = {"instructions": [], "skills": [], "assets": [], "knowledge": []}

    def _entry(p: Path, text: str, **extra):
        try:
            rel = str(p.resolve().relative_to(repo_root.resolve()))
        except Exception:
            rel = str(p)
        raw = text.encode("utf-8")
        return {"name": p.name, "path": rel, "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(), **extra}

    # ---- instructions ----
    instr_dir = gh / "instructions"
    if instr_dir.is_dir():
        scope = cfg.file_scope_for_phase(phase.id) if cfg.selective_capability else None
        stacks = cfg.repo_stacks or []
        include_all_stacks = (not stacks) or ("*" in stacks)
        for md in sorted(instr_dir.rglob("*.md")):
            # REPO-LEVEL STACK FILTER: if this file sits in a stack subfolder
            # (backend/, angular-frontend/, mobile-frontend/) that this repo does
            # not contain, skip it entirely — before any phase logic. Files
            # directly under instructions/ have no stack subfolder => always kept.
            rel_parent = md.parent.relative_to(instr_dir)
            stack_folder = rel_parent.parts[0] if rel_parent.parts else None
            if (cfg.selective_capability and not include_all_stacks
                    and stack_folder is not None and stack_folder not in stacks):
                continue
            try:
                text = md.read_text(encoding="utf-8")
            except Exception:
                continue
            if cfg.selective_capability:
                apply_to = _parse_frontmatter_applyto(text)
                # no applyTo -> treat as always-on (safe default)
                if apply_to is None or apply_to == "**":
                    pass  # always-on guardrail
                elif _glob_intersects_scope(apply_to, scope):
                    pass  # relevant to this phase
                else:
                    continue  # skip — not relevant to this phase
            chunks.append(f"\n--- instructions/{md.name} ---\n{text}")
            manifest["instructions"].append(_entry(md, text))

    # ---- repository-wide instructions (the service repo's own) ----
    # GitHub treats .github/copilot-instructions.md as always-on guidance for the
    # repo. Inlined explicitly so delivery is proven by the manifest rather than
    # assumed of the CLI.
    repo_instr = gh / "copilot-instructions.md"
    if getattr(cfg, "load_copilot_instructions", True) and repo_instr.is_file():
        try:
            text = repo_instr.read_text(encoding="utf-8")
            chunks.append(f"\n--- repository instructions: copilot-instructions.md ---\n{text}")
            manifest["instructions"].append(_entry(repo_instr, text, repo_wide=True))
        except Exception:
            pass

    # ---- service knowledge: approved decisions from earlier stories ----
    if phase.id in (getattr(cfg, "knowledge_phases", None) or []):
        kchunks = _load_knowledge(repo_root, cfg, manifest)
        if kchunks:
            chunks.append(
                "\n--- SERVICE KNOWLEDGE: approved decisions from earlier stories ---\n"
                "Each decision below was answered by a person for an earlier story "
                "in THIS service and approved in a merged pull request. Treat them "
                "as established facts: do NOT raise a clarification that one of "
                "them answers — cite its id (e.g. 'per D-OP018-6418-1') instead. "
                "If the story contradicts a decision, raise ONE clarification "
                "quoting both.\n" + "\n".join(kchunks))

    # ---- skills ----
    skills_dir = gh / "skills"
    if skills_dir.is_dir():
        if cfg.selective_capability:
            # Stack-filtered: an Angular review skill must not load on a
            # backend repo (see config.skill_stacks).
            wanted = set(cfg.skills_for_phase(phase.id)) | set(add_skills)
        else:
            wanted = None  # all
        for skill_md in sorted(skills_dir.rglob("SKILL.md")):
            skill_name = skill_md.parent.name
            if wanted is not None and skill_name not in wanted:
                continue
            if skill_name in skip_skills:
                continue
            try:
                skill_text = skill_md.read_text(encoding="utf-8")
                chunks.append(f"\n--- skill: {skill_name} ---\n" + skill_text)
                manifest["skills"].append(_entry(skill_md, skill_text, skill=skill_name))
            except Exception:
                pass
            # Inline any template/companion .md files this skill references, so the
            # model actually RECEIVES the template content. In non-interactive SDK
            # mode the skill engine does not auto-resolve these file references, so
            # without this the model sees a dangling "follow template.md" pointer and
            # improvises — breaking output standardization.
            for asset_name, asset_text, asset_path in _resolve_skill_assets(skill_md, gh):
                chunks.append(
                    f"\n--- skill '{skill_name}' REQUIRED template: {asset_name} ---\n"
                    f"You MUST produce output that follows this template's EXACT structure, "
                    f"section order, and headings. Do not add, rename, drop, or reorder "
                    f"sections. Fill each section per its instructions; omit a section only "
                    f"when the template explicitly says it is optional/skippable.\n\n"
                    f"{asset_text}"
                )
                manifest["assets"].append(_entry(asset_path, asset_text, for_skill=skill_name))

    return "\n".join(chunks), manifest


# ---------------------------------------------------------------------------
# PUSH-MODE CODE REVIEW (diff-scoping)
#
# Instead of telling the reviewer "go read the repo" (pull mode — many tool
# calls and unbounded, token-heavy exploration),
# the harness gathers the review material DETERMINISTICALLY (zero LLM tokens)
# and inlines it into the prompt:
#   1. git diff HEAD -- src/main          (the exact production change)
#   2. full content of every changed/new production source file
#   3. the implementation plan (.harness/prompt-steps.md)
# The reviewer then needs ~1-2 turns: reason once, write review.md. Read
# permission is DENIED for this phase (see on_permission_request), so the
# review is reproducible — the reviewer cannot wander into unrelated code.
# If the dossier cannot be built (git unavailable, no changed files), the
# harness FALLS BACK to the legacy pull-mode prompt and read access.
# ---------------------------------------------------------------------------

_DOSSIER_FILE_CAP = 40_000    # chars per inlined file

# Paths unit_testing may never read even inside the repository.
_SECRET_NAME = re.compile(
    r"(^|/)(\.env(\..*)?|.*\.(pem|key|p12|pfx|jks|keystore)|id_rsa.*|"
    r"credentials(\.\w+)?|secrets?(\.\w+)?)$", re.IGNORECASE)


def _other_repo_acs_block(repo_root, ctx_dir) -> str:
    """Validation prompt lines naming the criteria context.md tags for ANOTHER
    repository. Those are checked by that repository's own build run; ruling on
    them here can only give UNVERIFIABLE (or no verdict), which is noise in the
    PR and, under a blocking AC gate, a pointless loop. '' when there are none."""
    try:
        import ac_validation as _ACV
        rel = ".github/story-context-files"
        try:
            rel = Path(ctx_dir).resolve().relative_to(Path(repo_root).resolve()).as_posix()
        except Exception:
            pass
        other = _ACV.other_repo_acs(Path(repo_root), rel)
    except Exception:
        return ""
    if not other:
        return ""
    lines = ", ".join(f"{a} ({r})" for a, r in other.items())
    return (f"CRITERIA FOR OTHER REPOSITORIES — do NOT rule on these and write no "
            f"heading for them; their own build runs check them: {lines}. Rule on "
            f"every other criterion.\n")


def _source_readable_for_tests(target: str, repo_root) -> bool:
    """True when unit_testing may read `target`: a file inside the repository,
    not under .git or node_modules, and not a secrets/key file."""
    try:
        root = Path(repo_root).resolve()
        p = Path(target)
        p = (p if p.is_absolute() else root / p).resolve()
        rel = p.relative_to(root).as_posix()
    except Exception:
        return False
    parts = set(rel.split("/"))
    if parts & {".git", "node_modules"}:
        return False
    return not _SECRET_NAME.search(rel)

_DOSSIER_TOTAL_CAP = 200_000  # chars for the whole dossier (~50K tokens)


def _run_git(repo_root: Path, *args: str) -> str:
    """Run a git command in repo_root; return stdout, or '' on any failure."""
    try:
        r = subprocess.run(
            ["git", *args], cwd=str(repo_root),
            capture_output=True, text=True, timeout=60,
        )
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _module_prefix(repo_root: Path) -> str:
    """Return the application module dir (with trailing slash) for a multi-module
    repo, or '' for a single-module repo (petclinic).

    The dossier builders and phase-prompt paths were hardcoded to 'src/main' /
    'src/test', which resolve to the REPO ROOT. In a BCBSM aggregator repo the
    real code lives under <app-module>/src/main, so those git-scoped paths matched
    NOTHING and the review/unit-test push-mode dossiers silently fell back to
    expensive, non-deterministic pull mode. Resolve the module the same way the
    write-boundary interlock does, so every source path agrees.
    """
    try:
        from config import HarnessConfig
        cfg = HarnessConfig.load(repo_root / ".harness", repo_root=repo_root)
        return f"{cfg.target_module}/" if cfg.target_module else ""
    except Exception:
        return ""


def _src_main(repo_root: Path) -> str:
    return f"{_module_prefix(repo_root)}src/main"


def _src_test(repo_root: Path) -> str:
    return f"{_module_prefix(repo_root)}src/test"


def _layout(repo_root: Path):
    """The repo's config (source/test globs), or None if it cannot load."""
    try:
        from config import HarnessConfig
        return HarnessConfig.load(repo_root / ".harness", repo_root=repo_root)
    except Exception:
        return None


def _source_pathspecs(repo_root: Path) -> list:
    """git pathspecs for production source (config source globs). Backend:
    ['<module>/src/main'] as before; Angular: [':(glob)src/app/**']."""
    cfg = _layout(repo_root)
    if cfg is None:
        return [_src_main(repo_root)]
    out = []
    for g in cfg.source_paths():
        if g.endswith("/**") and "*" not in g[:-3]:
            out.append(g[:-3])                 # plain directory: same as before
        else:
            out.append(f":(glob){g}")
    return out or [_src_main(repo_root)]


def _only_source(repo_root: Path, paths: list) -> list:
    """Keep production files only (drops tests that sit inside the source tree,
    e.g. Angular *.spec.ts under src/app)."""
    cfg = _layout(repo_root)
    if cfg is None:
        return paths
    return [p for p in paths if cfg.is_source_file(p)]


def _test_files(repo_root: Path) -> list:
    """Repo-relative test files (tracked + untracked) matching the test globs."""
    cfg = _layout(repo_root)
    if cfg is None:
        return []
    listed = _run_git(repo_root, "ls-files", "--cached", "--others",
                      "--exclude-standard").splitlines()
    return sorted({p.strip() for p in listed if p.strip() and cfg.is_test_file(p.strip())})


def _committed_changes(repo_root: Path, changed_hint: list | None, log=print,
                       already: list | None = None) -> list:
    """Production files this run changed that are ALREADY COMMITTED.

    The dossiers find changed files with `git diff HEAD` + untracked files, which
    is right on a fresh run (the coding phase's edits are uncommitted). On a
    RESUME the run continues from harness-wip/<feature>, where earlier edits are
    committed, so `git diff` misses them. Add the run's recorded
    changed_main_files that exist and are not already listed.

    This used to apply only when the working tree had NO changes. A resume whose
    coding pass added new files then showed the reviewer only the new files:
    petclinic-angular-demo PC-103 (2026-11-02) halted on "visits.module.ts and
    app.component.ts are not wired up" while both were committed and correct.
    """
    seen = set(already or [])
    out = []
    for rel in changed_hint or []:
        rel = str(rel).replace("\\", "/")
        if (repo_root / rel).is_file() and rel not in out and rel not in seen:
            out.append(rel)
    if out:
        log(f"  [dossier] adding {len(out)} committed production file(s) this run "
            f"changed earlier: {', '.join(out)}")
    return out


def _build_review_dossier(repo_root: Path, log=print,
                          changed_hint: list | None = None) -> str | None:
    """Assemble the inline review material. Returns None if nothing changed
    (or git failed) — caller falls back to legacy pull-mode review."""
    specs = _source_pathspecs(repo_root)  # <module>/src/main, or src/app/** etc.
    tracked = _only_source(repo_root, [ln.strip() for ln in _run_git(
        repo_root, "diff", "HEAD", "--name-only", "--", *specs
    ).splitlines() if ln.strip()])
    untracked = _only_source(repo_root, [ln.strip() for ln in _run_git(
        repo_root, "ls-files", "--others", "--exclude-standard", "--", *specs
    ).splitlines() if ln.strip()])
    diff = _run_git(repo_root, "diff", "HEAD", "--", *tracked) if tracked else ""
    changed = list(dict.fromkeys(tracked + untracked))  # de-dupe, keep order
    changed += _committed_changes(repo_root, changed_hint, log, already=changed)
    if not changed:
        return None

    parts: list[str] = []
    if diff.strip():
        parts.append(
            "--- GIT DIFF (production source: HEAD vs working tree) ---\n" + diff
        )
    for rel in changed:
        p = repo_root / rel
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        if len(text) > _DOSSIER_FILE_CAP:
            text = text[:_DOSSIER_FILE_CAP] + "\n... [TRUNCATED by harness — file cap reached]"
        parts.append(f"--- FULL FILE (current content): {rel} ---\n{text}")

    plan = repo_root / ".harness" / "prompt-steps.md"
    if plan.is_file():
        try:
            parts.append(
                "--- IMPLEMENTATION PLAN: .harness/prompt-steps.md ---\n"
                + plan.read_text(encoding="utf-8")
            )
        except Exception:
            pass

    if not parts:
        return None
    dossier = "\n\n".join(parts)
    if len(dossier) > _DOSSIER_TOTAL_CAP:
        dossier = dossier[:_DOSSIER_TOTAL_CAP] + "\n... [TRUNCATED by harness — dossier cap reached]"
    log(f"  [review] push-mode dossier: {len(changed)} changed file(s), "
        f"{len(dossier)} chars inlined")
    return dossier


_TEST_NAME_FORMS = ("{0}Test", "{0}Tests", "{0}IT", "{0}ITCase", "{0}TestCase", "Test{0}")


def _existing_tests_for(repo_root: Path, test_root: Path, changed: list) -> list:
    """Existing test files for the changed production classes, anywhere under
    the test tree: files named after a changed class (FooTest, FooTests, FooIT,
    TestFoo ...) and test files the plan names that already exist."""
    names = set()
    for rel in changed:
        stem = Path(rel).stem
        if str(rel).endswith(".java") and stem:
            names.update(form.format(stem) for form in _TEST_NAME_FORMS)
    found: list[Path] = []
    try:
        for f in sorted(test_root.rglob("*.java")):
            if f.stem in names and f not in found:
                found.append(f)
    except Exception:
        pass
    try:
        plan = (repo_root / ".harness" / "prompt-steps.md").read_text(encoding="utf-8")
        test_rel = test_root.relative_to(repo_root).as_posix()
        for m in re.finditer(r"[\w./\-]*" + re.escape(test_rel) + r"/[\w./\-]+\.java", plan):
            f = repo_root / m.group(0).lstrip("./")
            if f.is_file() and f not in found:
                found.append(f)
    except Exception:
        pass
    return found


def _build_unittest_dossier(repo_root: Path, log=print,
                            changed_hint: list | None = None) -> str | None:
    """Inline EVERYTHING the test author needs, so it never explores the repo.

    Backlog #6: unit_testing was token-heavy because, given only the story, the
    agent hunted for the class under test AND for existing test conventions.
    First attempt at this inlined only the changed production source and left
    reads enabled with a 'you MAY still read test files' note — the agent took
    the invitation (still reading and grepping) and token use barely moved.

    So we now push the three things it was actually looking for:
      1. the changed production source (full current content),
      2. the implementation plan,
      3. EXISTING TEST FILES for the same class/package (conventions, fixtures,
         base classes) + a listing of the test tree so it knows what exists.
    With all of that inline there is no legitimate reason to read, and the
    caller denies reads for this phase (see on_permission_request).
    """
    specs = _source_pathspecs(repo_root)  # <module>/src/main, or src/app/** etc.
    tracked = _only_source(repo_root, [ln.strip() for ln in _run_git(
        repo_root, "diff", "HEAD", "--name-only", "--", *specs
    ).splitlines() if ln.strip()])
    untracked = _only_source(repo_root, [ln.strip() for ln in _run_git(
        repo_root, "ls-files", "--others", "--exclude-standard", "--", *specs
    ).splitlines() if ln.strip()])
    changed = list(dict.fromkeys(tracked + untracked))
    changed += _committed_changes(repo_root, changed_hint, log, already=changed)
    if not changed:
        return None

    parts: list[str] = []
    for rel in changed:
        p = repo_root / rel
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        if len(text) > _DOSSIER_FILE_CAP:
            text = text[:_DOSSIER_FILE_CAP] + "\n... [TRUNCATED by harness — file cap reached. Read the file itself for the rest.]"
        parts.append(f"--- PRODUCTION CODE UNDER TEST (full current content): {rel} ---\n{text}")

    # The test classpath, read from the build files (test_deps.py). The agent
    # cannot run the build, and a module with no tests yet shows it nothing to
    # copy: without this it guessed AssertJ / MockitoExtension and lost its
    # retries to compile errors (BCBSM Unit_Test, 2026-12-09).
    try:
        import test_deps as _TD
        _deps_block = _TD.prompt_block(repo_root, changed, log=log)
        if _deps_block:
            parts.append(_deps_block)
    except Exception as _e:
        log(f"  [unit_testing] test dependencies not read ({type(_e).__name__}: {_e})")

    plan = repo_root / ".harness" / "prompt-steps.md"
    if plan.is_file():
        try:
            parts.append(
                "--- IMPLEMENTATION PLAN: .harness/prompt-steps.md ---\n"
                + plan.read_text(encoding="utf-8")
            )
        except Exception:
            pass

    # --- existing tests for the SAME package: conventions + fixtures + base classes.
    # This is what the agent was grepping/reading for. Push it instead.
    # Anchor on the module's own src/test (multi-module) or repo-root src/test.
    test_root = ((repo_root / _module_prefix(repo_root).rstrip("/") / "src" / "test")
                 if _module_prefix(repo_root) else (repo_root / "src" / "test"))
    _java_layout = test_root.is_dir()
    if not _java_layout:
        # Non-Java layout (Angular / Ionic): tests are *.spec.ts files next to the
        # code they test. Push the specs in the changed files' folders (the
        # conventions to follow) and a listing of every spec in the repo.
        all_specs = _test_files(repo_root)
        dirs = {str(Path(r).parent).replace("\\", "/") for r in changed}
        near = [t for t in all_specs if str(Path(t).parent).replace("\\", "/") in dirs]
        for rel_f in near[:6]:
            try:
                text = (repo_root / rel_f).read_text(encoding="utf-8")
            except Exception:
                continue
            if len(text) > _DOSSIER_FILE_CAP:
                text = text[:_DOSSIER_FILE_CAP] + "\n... [TRUNCATED by harness — file cap reached. Read the file itself for the rest.]"
            parts.append(
                f"--- EXISTING TEST IN THE SAME FOLDER (follow these conventions): {rel_f} ---\n{text}"
            )
        if all_specs:
            shown = all_specs[:200]
            listing = "\n".join(shown)
            if len(all_specs) > len(shown):
                listing += f"\n... (+{len(all_specs) - len(shown)} more)"
            parts.append("--- EXISTING TEST FILES (full listing) ---\n" + listing)
    if test_root.is_dir():
        # packages touched by the change, e.g. .../petclinic/owner. Derive the
        # package path by finding 'src/main/java' positionally rather than
        # assuming a fixed depth — the module prefix shifts every index.
        pkg_dirs: list[Path] = []
        for rel in changed:
            pkg = Path(rel).parent
            seg = pkg.parts
            try:
                i = seg.index("java")
                # require it to be the src/main/java segment
                if i >= 2 and seg[i - 2:i] == ("src", "main"):
                    rest = seg[i + 1:]
                else:
                    rest = ()
            except ValueError:
                rest = ()
            cand = test_root / "java" / Path(*rest) if rest else None
            if cand and cand.is_dir() and cand not in pkg_dirs:
                pkg_dirs.append(cand)

        # The test class(es) that ALREADY exist for a changed class, wherever
        # they live. They are often NOT in the same package folder: in
        # petclinic-rest-api the controller is in rest/controller/v1/ and its
        # test in rest/controller/. Without the file inline (and reads denied)
        # the agent could not extend it and wrote a parallel test class instead
        # (PC-203, 2026-11-16). These come first and do not count against the
        # sibling budget.
        own_tests = _existing_tests_for(repo_root, test_root, changed)
        for f in own_tests[:4]:
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            if len(text) > _DOSSIER_FILE_CAP:
                text = text[:_DOSSIER_FILE_CAP] + "\n... [TRUNCATED by harness — file cap reached. Read the file itself for the rest.]"
            rel_f = f.relative_to(repo_root).as_posix()
            parts.append(
                f"--- EXISTING TEST CLASS FOR THE CODE UNDER TEST (add your tests to THIS "
                f"file; full current content): {rel_f} ---\n{text}"
            )
        if own_tests:
            log("  [unit_testing] existing test class(es) for the changed code inlined: "
                + ", ".join(f.relative_to(repo_root).as_posix() for f in own_tests[:4]))

        sibling_tests: list[Path] = []
        for d in pkg_dirs:
            for f in sorted(d.glob("*.java")):
                if f not in sibling_tests and f not in own_tests:
                    sibling_tests.append(f)

        budget = 6  # cap: enough to convey conventions, not the whole suite
        for f in sibling_tests[:budget]:
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            if len(text) > _DOSSIER_FILE_CAP:
                text = text[:_DOSSIER_FILE_CAP] + "\n... [TRUNCATED by harness — file cap reached. Read the file itself for the rest.]"
            rel_f = f.relative_to(repo_root).as_posix()
            parts.append(
                f"--- EXISTING TEST IN THE SAME PACKAGE (follow these conventions): {rel_f} ---\n{text}"
            )

        # full listing of the test tree so the agent knows what already exists
        all_tests = sorted(
            p.relative_to(repo_root).as_posix()
            for p in test_root.rglob("*.java")
        )
        if all_tests:
            shown = all_tests[:200]
            listing = "\n".join(shown)
            if len(all_tests) > len(shown):
                listing += f"\n... (+{len(all_tests) - len(shown)} more)"
            parts.append(
                "--- EXISTING TEST FILES (full listing of src/test) ---\n" + listing
            )

    if not parts:
        return None
    dossier = "\n\n".join(parts)
    if len(dossier) > _DOSSIER_TOTAL_CAP:
        dossier = dossier[:_DOSSIER_TOTAL_CAP] + "\n... [TRUNCATED by harness — dossier cap reached. Read the files themselves for the rest.]"
    log(f"  [unit_testing] context dossier: {len(changed)} file(s) under test, "
        f"{len(dossier)} chars inlined (incl. sibling tests + test-tree listing)")
    return dossier


def _generated_naming_block(repo_root: Path) -> str:
    """Naming rules of the openapi-generator configured in the repo's pom(s), as
    a prompt block. '' when the repo does not generate code from a spec."""
    import re as _re
    try:
        poms = [p for p in Path(repo_root).rglob("pom.xml")
                if "target" not in p.parts and "node_modules" not in p.parts][:10]
    except Exception:
        return ""
    lines = []
    for pom in poms:
        try:
            t = pom.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if "openapi-generator" not in t and "swagger-codegen" not in t:
            continue

        def _tag(name):
            m = _re.search(rf"<{name}>\s*([^<]*?)\s*</{name}>", t)
            return m.group(1) if m else ""

        spec = _tag("inputSpec").replace("${project.basedir}/", "")
        prefix, suffix = _tag("modelNamePrefix"), _tag("modelNameSuffix")
        model_pkg, api_pkg = _tag("modelPackage"), _tag("apiPackage")
        if not (prefix or suffix or model_pkg or api_pkg):
            continue
        ex = f"{prefix}Owner{suffix}" if (prefix or suffix) else "Owner"
        lines.append(
            f"  - {spec or 'the OpenAPI file'} -> model classes named "
            f"<{prefix}SchemaName{suffix}> in package {model_pkg or '(generator default)'}"
            + (f"; API interfaces in {api_pkg}" if api_pkg else "")
            + f". Example: schema `Owner` -> class `{ex}`."
        )
    if not lines:
        return ""
    return ("\n\nGENERATED CODE (contract-first): this repo generates Java classes from "
            "its OpenAPI file at build time. They are NOT in the source tree, so do not "
            "look for them there and do not guess their names:\n" + "\n".join(lines) +
            "\nA new schema you add to the OpenAPI file produces a new class with the "
            "same naming rule. Reference generated classes only by these names, and "
            "never hand-write a class that the generator produces.")


def _run_changes_block(repo_root: Path, run) -> str:
    """The files this run changed or added, listed by the harness from git, for
    the AC check. Without it the validator looked only in the test class it
    expected, found it unchanged and ruled a "tests exist" criterion NOT_MET
    while the tests sat in a NEW test class (PC-203, 2026-11-16). '' when the
    list cannot be worked out.

    The harness's own run-time copies (toolkit skills/instructions, story
    context) are untracked, so git lists them as new files. They are left out:
    sorted first ('.github/' < 'mpa-app/') they filled the 60-file cap, the
    production files were cut silently, and the validator ruled all 19
    criteria NOT_MET on a run whose PR held the full change (OP014-22228,
    2026-12-01). Production files are listed first, and any cut is stated."""
    try:
        import handoff as _HO
        files = _HO.changed_files(repo_root, _HO.base_ref_from_env())
        if not files:
            out = _run_git(repo_root, "status", "--porcelain", "--untracked-files=all")
            files = sorted({ln[3:].strip().split(" -> ")[-1] for ln in out.splitlines()
                            if ln[3:].strip() and not ln[3:].strip().startswith(".harness/")})
        files = [f for f in files
                 if not f.startswith((".harness/", "audit/", "metrics/") + _HARNESS_COPY_PREFIXES)]
        if not files:
            return ""
        tests = [f for f in files if "/test/" in f"/{f}" or f.endswith((".spec.ts", ".test.ts"))]
        other = [f for f in files if f not in tests]
        cap = 80
        lines = ["FILES THIS RUN CHANGED OR ADDED (listed by the harness from git):"]
        lines += [f"  production / other: {f}" for f in other[:cap]]
        if len(other) > cap:
            lines.append(f"  ... and {len(other) - cap} more production / other file(s) "
                         f"not listed - read the working tree before ruling code absent")
        lines += [f"  test: {f}" for f in tests[:cap]]
        if len(tests) > cap:
            lines.append(f"  ... and {len(tests) - cap} more test file(s) not listed")
        lines.append(
            "Tests for a criterion may be in ANY test file on this list, including a "
            "new test class. Read every test file listed before ruling that a test "
            "is missing; do not look only in the test class you expect.")
        return "\n".join(lines) + "\n"
    except Exception:
        return ""


def _analysis_skill_lists(repo_root: Path, kind: str) -> tuple:
    """(skills for this analysis kind, skills for the other kind), from
    .harness/config.yaml with the engine's fallback (config.analysis_skills).
    Never raises: an unreadable config gives the engine defaults."""
    from config import HarnessConfig, ANALYSIS_SKILL_DEFAULTS
    other = "bug" if kind == "story" else "story"
    try:
        cfg = HarnessConfig.load(Path(repo_root) / ".harness")
        return list(cfg.analysis_skills(kind)), list(cfg.analysis_skills(other))
    except Exception:
        return (list(ANALYSIS_SKILL_DEFAULTS["story" if kind == "story" else "bug"]),
                list(ANALYSIS_SKILL_DEFAULTS[other]))


def _story_analysis_prompt(story, analysis_file, src_main, src_test, followup,
                           release_scope_block, reference_block,
                           skill: str = "analyze-story") -> str:
    """bug_analysis task prompt for a STORY analysis (analysis.KIND_STORY): one
    feature story -> which repos it changes, in what order, and each repo's
    share — the build story of every repo it touches."""
    return (
        f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
        f"and do NOT wait for input. Use the {skill} skill in CI mode.\n"
        f"THIS IS AN ANALYSIS-ONLY RUN FOR A FEATURE STORY. Work out which "
        f"repositories the story must change, what each one changes, in what order "
        f"they must be built, and the acceptance criteria of each. You MUST NOT "
        f"create or edit any source, test, build or configuration file: each "
        f"repository is changed by its own build run, after a person has reviewed "
        f"this analysis. Any write other than the one file named below is denied "
        f"by the harness.\n"
        f"  STORY: {story}\n"
        f"Designs, prototypes and contract files are in the attached files, when "
        f"there are any. Read the code (read-only): find where the story's "
        f"screens, endpoints and data live today, follow each one to the "
        f"repository that owns it, and find what else uses the code the change "
        f"would touch. Application code is under {src_main}; tests are under "
        f"{src_test}.\n"
        f"EVIDENCE RULES:\n"
        f"  - Every statement about the code cites a file and line you actually "
        f"read, as `repo/relative/path.ext:LINE` (another repo: "
        f"`<owner/name>:path:LINE`). Never cite from memory.\n"
        f"  - For every class, method, field, endpoint, DTO, store or configuration "
        f"key the change would touch, SEARCH for its uses and list each one found. "
        f"Write 'none found' only after searching, and say what you searched for.\n"
        f"  - Say plainly what you could not establish (repositories not read, "
        f"data, environment).\n"
        f"WHEN THE STORY LEAVES A DECISION OPEN, DO NOT GUESS. If the story does "
        f"not say where data comes from (which API, which field), what a rule is, "
        f"or which of two designs applies, and the code does not settle it, write "
        f"one line per missing item in the template's open questions section, in "
        f"this exact form:\n"
        f"  [NEEDS CLARIFICATION]: <the specific answer needed, and what it decides>\n"
        f"The harness halts on those lines and asks the story's owner. When nothing "
        f"blocks, write 'None.' there and do not use the marker anywhere.\n"
        f"{followup}"
        f"THIS DOCUMENT BECOMES THE STORY of every repository's build run, after a "
        f"person reviews it. Fill the template's 'Suggested implementation' "
        f"section: the APPROACH for the recommended option, in words, per "
        f"repository, then per file — what changes, where and why. Add code only "
        f"for a small piece whose exact logic matters (at most about 15 lines per "
        f"snippet). Then fill its 'Acceptance criteria' section: one '- AC-n "
        f"[repo: <owner/name>]:' line per observable, testable result, every "
        f"criterion tagged with the ONE repository that delivers it (split a "
        f"criterion that needs two repositories into one per repository); every "
        f"repository gets at least one. Cover every acceptance criterion of the "
        f"story. Do not leave template text in either section; the harness does "
        f"not publish a document without them.\n"
        f"{release_scope_block}"
        f"{reference_block}"
        f"CONTRACT DEPENDENCIES. After the files table, write the subsection "
        f"'### Contract dependencies' as a table | Repository | Requires a new or "
        f"changed contract from |, one row per repository in the files table — "
        f"REQUIRED even when only one repository changes: None, or the owner/name "
        f"of the repository whose new or changed contract (API, DTO, OpenAPI file, "
        f"NgRx store) that repository's change needs. A consumer names its "
        f"provider. The harness derives the build order from these rows.\n"
        f"WHERE EACH CHANGE BELONGS. Give every row of the files table its "
        f"Repository. Order the rows by repository, provider before consumer, and "
        f"say why in the recommendation. Do not put a change in this repository "
        f"to stand in for one that belongs in another.\n"
        f"Leave the template's lead approval section unfilled; the reviewer "
        f"fills it. Do not write a commit id, branch name or build order: the "
        f"harness records the analysed source and writes the build order itself.\n"
        f"BUDGET YOUR TURNS. The run FAILS if the file does not exist when your "
        f"turns run out. Read what the story needs, not the whole repository, then "
        f"write the document in ONE pass, complete.\n"
        f"Write the analysis, following the skill's template exactly, to this "
        f"EXACT file (its parent .harness ALREADY EXISTS, do not mkdir, shell is "
        f"disallowed): {analysis_file}\n"
        f"Write ONLY {analysis_file}."
    )


def _phase_instruction(phase: Phase, run: RunState, repo_root: Path,
                       review_dossier: str | None = None,
                       unittest_dossier: str | None = None) -> str:
    """The per-phase task prompt. Phase-specific, story-aware, feedback-aware.

    All output paths are given as ABSOLUTE paths derived from repo_root. In a
    monorepo the agent may otherwise resolve a relative '.github/...' against the
    git root (one level up) instead of the service folder; absolute paths remove
    that ambiguity. We also tell the agent the directory already exists and that
    shell is disallowed, so it writes the file directly without attempting mkdir.
    """
    story = run.story
    # BUILD run from an approved multi-repo analysis: the model gets only this
    # repo's part (analysis_slice.py). The harness's checks keep the full text.
    import analysis as _ANp
    if _ANp.is_analysis_build(run):
        try:
            import analysis_slice as _SL
            from release_scope import this_repository as _this_sl
            story, _sl_stats = _SL.for_repo(story or "", _this_sl(Path(repo_root)))
            print(f"  [analysis-slice] {phase.id}: {_SL.summary_line(_sl_stats)}")
        except Exception as _e:
            story = run.story
            print(f"  [analysis-slice] full document (slicing failed: {_e})")
    # After context there is ONE list of acceptance criteria: the context file's.
    # The story's own numbered list comes out of the prompt (it may number them
    # differently), and the harness appends the exact list at the end.
    _criteria_block = ""
    if (getattr(run, "mode", None) or "build") == "build" and \
            phase.id not in ("repo_instructions", "context"):
        try:
            import ac_validation as _ACp
            from config import HarnessConfig as _HCac
            _criteria_block = _ACp.prompt_block(
                phase.id, Path(repo_root), run,
                _HCac.load(Path(repo_root) / ".harness").context_output_dir)
            if _criteria_block:
                story = _ACp.strip_story_criteria(story or "")
        except Exception as _e:
            _criteria_block = ""
            print(f"  [criteria] list not added to the prompt ({type(_e).__name__}: {_e})")
    rr = str(repo_root).replace("\\", "/").rstrip("/")
    # In a multi-module repo the hand-written code lives under <app-module>/src/...,
    # not repo-root/src/... Tell the agent the ACTUAL module-relative paths so its
    # own-file reads/writes and the "do not touch src/test" guidance all line up
    # with the write-boundary interlock.
    _mod = _module_prefix(repo_root)  # '<module>/' or ''
    ctx_dir = f"{rr}/.github/story-context-files"
    plan_file = f"{rr}/.harness/prompt-steps.md"
    src_main = f"{rr}/{_mod}src/main/"
    src_test = f"{rr}/{_mod}src/test/"
    # Frontend layouts (backlog B4): name the real source/test scopes in the
    # prompts. Backend repos keep the exact wording above.
    _cfgp = _layout(repo_root)
    if _cfgp is not None and list(_cfgp.source_paths()) != [f"{_mod}src/main/**"]:
        src_main = (", ".join(f"{rr}/" + (g[:-2] if g.endswith("/**") else g)
                              for g in _cfgp.source_paths())
                    + " (application code; files matching "
                    + ", ".join(_cfgp.test_paths()) + " are tests, not application code)")
        src_test = (", ".join(f"{rr}/{g}" for g in _cfgp.test_paths())
                    + " (test files, next to the code they test)")
    docs_dir = f"{rr}/docs"
    pr_body = f"{rr}/.harness/pr-body.md"
    design_file = f"{rr}/.harness/design.md"
    validation_file = f"{rr}/.harness/validation.md"

    # code_review prompt: PUSH MODE (dossier inlined, reads disabled) when the
    # harness could build the dossier; legacy PULL MODE (agent reads the repo)
    # only as a fallback.
    _review_rules = (
        f"Judge the PRODUCTION CODE on: correctness against the story and "
        f"plan, edge-case handling in the code itself (null/empty/boundary logic), "
        f"security, error handling, readability, and adherence to project standards. "
        f"Use the review skills loaded for this phase (security review, and the "
        f"code-review skill for this stack when one is loaded).\n"
        f"SCOPE — WHAT YOU MUST NOT DO:\n"
        f"  - Do NOT review, run, inspect, or comment on unit tests or TEST COVERAGE. "
        f"Test existence and coverage are enforced by a SEPARATE automated gate later "
        f"in the pipeline — they are OUT OF SCOPE for this review.\n"
        f"  - Do NOT request changes on the grounds that tests are missing, insufficient, "
        f"or that coverage is low. A verdict of CHANGES_REQUESTED must be justified by a "
        f"problem in the PRODUCTION CODE itself, never by anything test-related.\n"
        f"  - Do NOT run the build or tests. Do NOT edit, create, or fix any source or "
        f"test file — reviewing is not fixing.\n"
        f"The ONLY file you may write is the verdict at this EXACT path (parent .harness "
        f"ALREADY EXISTS, shell disallowed): {rr}/.harness/review.md\n"
        f"Write {rr}/.harness/review.md in EXACTLY this structure:\n"
        f"  - First line MUST be:  VERDICT: PASS   (if the production code is correct and ready)\n"
        f"    or:                  VERDICT: CHANGES_REQUESTED   (only if the production code has a problem)\n"
        f"  - If CHANGES_REQUESTED, list each problem on its own line as:\n"
        f"      [ISSUE]: <specific, actionable description of the CODE problem and where>\n"
        f"  - Non-blocking observations go on their own lines as:\n"
        f"      [NOTE]: <observation>\n"
        f"    [NOTE] lines NEVER affect the verdict. They are recorded for the author "
        f"and the run continues.\n"
        f"SEVERITY — WHAT MAY AND MAY NOT BLOCK:\n"
        f"  A verdict of CHANGES_REQUESTED is reserved for problems in one of these "
        f"BLOCKING classes:\n"
        f"    (a) CORRECTNESS — the code does not do what the story/plan requires, or "
        f"is wrong for some input (null/empty/boundary), or the logic is broken;\n"
        f"    (b) CONTRACT — wrong endpoint/signature/status code/response shape, or it "
        f"violates the API interface it implements; ALSO: it changes the signature of an "
        f"EXISTING public or interface method (return type, parameter types, name) that "
        f"the plan's Signature changes block does not list, or it widens a type to get "
        f"past a type mismatch (Object, a raw type, or a wildcard such as Mono<?> in "
        f"place of the concrete type) — even when the rest of the code was adjusted to "
        f"match. Changing the contract to fit the code is still a contract break. "
        f"ALSO CONTRACT, for data that crosses a repo boundary (an API response, a "
        f"shared/NgRx store, a host-bridge stream, an event): code that accepts two "
        f"alternative shapes of the same data (e.g. `x?.body ?? x`, try-one-then-the-"
        f"other parsing) when the plan's Contract usage block or the story does not "
        f"ask for backward compatibility; an upstream payload reshaped inside a "
        f"component when a store, effect, service or mapper receives it first; and "
        f"reading a field that the attached upstream contract does not define; and an "
        f"endpoint's request or response type changed while the repo's OpenAPI file "
        f"(it is in the plan's Impacted Files when one exists) was not updated to match; "
        f"ALSO CONTRACT: an OpenAPI schema LOOSENED or restructured beyond what the story "
        f"asks for — an enum replaced by a free string or `type: object`, a typed "
        f"property made untyped, a schema rewritten (e.g. an allOf flattened into a copy) "
        f"with no story need — even when tests pass with it;\n"
        f"    (c) REACTIVE/CONCURRENCY SAFETY — blocking calls in a reactive chain "
        f"(.block(), .collectList()), signal loss, resource leaks, thread-safety bugs;\n"
        f"    (d) SECURITY — injection, secret exposure, missing authz where required, "
        f"unsafe deserialization;\n"
        f"    (e) ERROR HANDLING — errors swallowed, or surfaced as the wrong status; "
        f"ALSO: a new exception handler that maps a BROAD exception type (Exception, "
        f"RuntimeException, IllegalArgumentException, IllegalStateException, "
        f"HttpMessageNotReadableException) to a status for the WHOLE API when the story "
        f"asks for that status in one case only — it changes the response of every "
        f"endpoint that throws it;\n"
        f"    (f) REUSE — evidence must be in the review material: a new method that "
        f"duplicates the job of an existing method you can see (same class, or a changed "
        f"class shown in full); a new method added to a shared/common class (common "
        f"request/client classes, base classes, shared utils) when the plan's Pre-flight "
        f"does not name the existing methods considered and why none fits; or new code "
        f"in a class that does a job the class already does a set way (calls downstream "
        f"through a given method, wraps or null-checks the response, maps errors) "
        f"without that way, so an existing safeguard is skipped. Name the existing "
        f"method or pattern to use. Two correct styles of the same logic, where nothing "
        f"is skipped, are NOT reuse — that is a [NOTE].\n"
        f"    (g) SCOPE — a change to production BEHAVIOUR that the plan does not "
        f"describe and no acceptance criterion needs: above all an existing guard, "
        f"null-check, validation or filter removed or relaxed (e.g. a `x != null` "
        f"condition deleted), or logic changed in a method the plan does not name. "
        f"Blocking even when it looks harmless or makes tests pass: name the change "
        f"and ask for it to be reverted or added to the plan by a person. A change the "
        f"plan describes, and a pure refactor with identical behaviour, are NOT "
        f"SCOPE.\n"
        f"  Everything else is a [NOTE] and MUST NOT trigger CHANGES_REQUESTED. In "
        f"particular these are NON-BLOCKING, no matter how strongly you feel:\n"
        f"    - style, formatting, naming, or import order;\n"
        f"    - consistency or symmetry with how a sibling method is written "
        f"(e.g. fluent chaining vs intermediate local variables) when both are correct;\n"
        f"    - readability, verbosity, or a refactor you would personally prefer;\n"
        f"    - comments, javadoc, or logging preferences;\n"
        f"    - anything test- or coverage-related (already out of scope above).\n"
        f"  Report these as [NOTE] so the human reviewer sees them: a branch that can "
        f"never run (e.g. an instanceof check on a type the signature already "
        f"guarantees), and a field set twice (once by a mapper, again by hand).\n"
        f"  The question is NOT 'would I have written it this way' but 'is this code "
        f"WRONG'. If the code is correct and safe, the verdict is PASS even if you can "
        f"see a tidier form. Blocking a change on cosmetics costs a full re-run of the "
        f"pipeline and can halt the story entirely at the retry cap — the cost of a "
        f"wrong CHANGES_REQUESTED is far higher than the cost of a [NOTE].\n"
        f"  Each [ISSUE] line MUST begin with its blocking class in parentheses, e.g.\n"
        f"      [ISSUE]: (CORRECTNESS) blank author is not rejected before the "
        f"downstream call, so a blank path segment reaches the catalog service.\n"
        f"  If you cannot name a blocking class for a finding, it is a [NOTE].\n"
        f"Be strict about production-code correctness, safety, and standards — but if the "
        f"only thing you could fault is test coverage, the verdict is PASS. "
        f"Write ONLY {rr}/.harness/review.md.\n"
        f"MANDATORY: you MUST write review.md on THIS attempt, as a full overwrite, "
        f"even if a review file already exists and even if you agree with it. A "
        f"pre-existing verdict is from an EARLIER attempt against DIFFERENT code and "
        f"is treated as stale — the run HALTS if you do not write the file now. "
        f"Never skip the write on the grounds that the existing review looks correct "
        f"or complete; re-state your verdict in full."
    )
    if review_dossier is not None:
        code_review_task = (
            f"You are an INDEPENDENT code reviewer. You did NOT write this code. "
            f"Review ONLY the production source implementation of the change for:\n"
            f"  STORY: {story}\n"
            f"ALL review material is provided INLINE below — the git diff, the full "
            f"current content of every changed production file, and the implementation "
            f"plan. Review ONLY this material. Do NOT read, open, list, glob, or search "
            f"any file in the repository — file-read access is DISABLED for this phase "
            f"and any read attempt will be denied. Do NOT ask for more files; everything "
            f"in scope is below. After reasoning, write your verdict file immediately.\n"
            f"{_review_rules}\n\n"
            f"================ REVIEW MATERIAL (inlined by harness) ================\n\n"
            f"{review_dossier}\n\n"
            f"================ END REVIEW MATERIAL ================\n"
        )
    else:
        code_review_task = (
            f"You are an INDEPENDENT code reviewer. You did NOT write this code. "
            f"Review ONLY the production source implementation of the change for:\n  STORY: {story}\n"
            f"Read (read-only) the plan at {plan_file} and the application source under "
            f"{src_main}. Do NOT open or read files under {src_test}.\n"
            f"{_review_rules}"
        )

    if unittest_dossier is not None:
        unit_testing_task = (
            f"Write unit tests under {src_test} that verify:\n  STORY: {story}\n"
            f"Do NOT modify application code under {src_main}. Tests only.\n"
            f"EVERYTHING you need is provided INLINE below: the production code under "
            f"test, the implementation plan, the existing test class for that code when "
            f"one exists, existing tests in the same package (follow their conventions, "
            f"imports, and fixtures), and a listing of the whole test tree.\n"
            f"WHERE THE TESTS GO: when a section below is headed 'EXISTING TEST CLASS "
            f"FOR THE CODE UNDER TEST', add your tests to THAT file and keep everything "
            f"already in it; do not create a second test class for the same code. "
            f"Create a new test class only when no such section is present, or the "
            f"plan names a new one.\n"
            f"Start from the material below. You MAY also open (read-only) any file in "
            f"the repository you need in order to test correctly: the rest of a class "
            f"whose inlined copy is marked TRUNCATED, and the classes you mock or build "
            f"(domain objects, generated/XML-binding classes, DTOs) — check their real "
            f"constructors, setters and return types instead of guessing. Do not browse "
            f"beyond that. You cannot compile or run anything, so a mock or a setter you "
            f"have not seen in the source is the most common reason new tests fail.\n\n"
            f"================ TEST CONTEXT (inlined by harness) ================\n\n"
            f"{unittest_dossier}\n\n"
            f"================ END TEST CONTEXT ================\n"
        )
    else:
        unit_testing_task = (
            f"Write unit tests under {src_test} that verify:\n  STORY: {story}\n"
            f"Do NOT modify application code under {src_main}. Tests only."
        )

    # Unit-test mode (unit_test_mode.py): tests for EXISTING code, judged as
    # tests. The build-mode prompts talk about a story and a change, and the
    # build-mode reviewer is told never to look at tests — neither fits.
    import unit_test_mode as _UTp
    import pr_evidence as _PRE
    _ut_mode = _UTp.is_unit_test(run)
    if _ut_mode:
        unit_testing_task = _UTp.unit_testing_task(run, rr, src_main, src_test,
                                                   unittest_dossier)

    # The review of the unit TESTS this run wrote (unit_test_review.py): build
    # mode after unit_testing, and unit-test mode's second phase (task() picks
    # that mode's framing). review_dossier carries the phase's own material.
    import unit_test_review as _UTRp
    unit_test_review_task = _UTRp.task(run, rr, review_dossier, src_main, src_test,
                                       story=story)

    # Build mode: the coverage target and where coverage starts (coverage_start.py).
    if not _ut_mode:
        try:
            import coverage_start as _CSp
            unit_testing_task += _CSp.prompt_block(run)
        except Exception as _e:
            print(f"  [coverage-start] prompt note skipped ({type(_e).__name__})")

    # Test resources for API payloads: mocked only (handoff / Swagger standard).
    if not _ut_mode:
        unit_testing_task += (
            "\nIf this change adds or changes an API request or response, create or update "
            "the JSON request/response test resources the tests need under the test "
            "resources folder (e.g. src/test/resources). Build their values from the "
            "OpenAPI schema / DTO types with invented values ('sample-<field>', 1, false, "
            "'2026-01-01'); NEVER copy values from existing test resource files — they may "
            "hold real member data.\n")

    # Write a test, or say why none is needed (tests_written.py, backlog #7).
    try:
        import tests_written as _TWn
        unit_testing_task += _TWn.prompt_note(rr, _ut_mode)
    except Exception:
        pass
    # Only this run's spec files are run (test_scope: changed, backlog B8).
    try:
        from validation import scoped_tests_note as _stn
        unit_testing_task += _stn(_cfgp)
    except Exception:
        pass

    # coding prompt: state the APPROVED file list explicitly. The scope gate will
    # halt the phase if it creates production files the plan never listed, so it is
    # only fair (and far cheaper) to tell it the boundary up front rather than catch
    # it afterwards. A coding phase given only "BUILD FAILURE" can otherwise invent
    # a whole second copy of a domain class hierarchy to route around the error.
    _approved_block = ""
    try:
        from execution_record import _approved_paths_from_plan
        _pf = repo_root / ".harness" / "prompt-steps.md"
        if _pf.is_file():
            _ap = sorted(_approved_paths_from_plan(_pf.read_text(encoding="utf-8")))
            if _ap:
                _approved_block = (
                    "\nThe approved plan lists these files:\n"
                    + "\n".join(f"  - {p}" for p in _ap)
                    + "\nDo NOT create new production classes that are not on this list. "
                      "If the build fails, fix the files on this list — do NOT invent new "
                      "classes to route around the failure. You MAY edit an EXISTING "
                      "application source file that is not on the list when the change "
                      "or a reviewer's finding genuinely needs it (e.g. a query in a "
                      "sibling repository class): it is recorded as a scope addition for "
                      "the human reviewer, and it is NOT a reason to declare "
                      "MANUAL_CHANGE_REQUIRED. That declaration is only for files you "
                      "cannot write at all (pom.xml, build or plugin configuration, "
                      "anything outside the application source).\n"
                      "Create every file on this list; the folders already exist. If a "
                      "listed file turns out not to be needed (for example a reviewer's "
                      "finding removes the need), do not create it: add one line to "
                      ".harness/plan-skips.md as `SKIPPED: <path> — <why>`. A listed "
                      "file that is neither created nor explained there sends this "
                      "phase back.\n"
                )
    except Exception:
        pass

    # Build/test gate off (runs_build: false in .harness/config.yaml): nothing was compiled or
    # run, so validation judges by reading code and the PR must not claim green.
    # On (default): the harness gate already built and tested — add nothing.
    if harness_runs_build(repo_root / ".harness"):
        # Validation runs AFTER the harness's build/test gate, so reaching it
        # means that gate passed on this exact code. Say so: without it the
        # validator (which may not run shell commands) marked "the build passes"
        # criteria UNVERIFIABLE (PC-102, 2026-11-02).
        build_status_validation = (
            "BUILD STATUS: the harness itself built this code and ran its test "
            "command at the build gate just before this phase, and it PASSED on "
            "the current tree (the gate stops the run otherwise; its output is in "
            ".harness/validation-report.txt). A criterion that only requires the "
            "build or the existing test command to pass is MET on that evidence. "
            "Do not try to run it yourself.\n")
        # Documentation and the PR body said "build not run, run it before
        # merging" because those phases cannot run shell (PC-103, 2026-11-02),
        # while the harness gate had built the code and passed.
        build_status_pr = (
            "BUILD STATUS: the harness built this code and ran the repo's test "
            "command at its build gate, and it PASSED on this exact tree (the run "
            "stops otherwise; output in .harness/validation-report.txt). Say so. "
            "Do NOT write that the build or tests were not run, and do not try to "
            "run them yourself; shell being unavailable to you does not mean the "
            "harness skipped them.\n")
    else:
        build_status_validation = (
            "BUILD STATUS: the harness has NOT compiled this code or run any test "
            "— the developer does that locally before approving the PR. Judge each "
            "criterion by READING the production code and the test source. A test "
            "that exists and asserts the criterion is evidence that the criterion "
            "is covered, not proof that it passes. Do not mark a criterion "
            "UNVERIFIABLE merely because tests were not run; use UNVERIFIABLE only "
            "when reading the code cannot determine whether it holds.\n")
        build_status_pr = (
            "The harness did NOT compile the code or run the tests. Do NOT state or "
            "imply that the build succeeded or that tests passed. Include a short "
            "'How to verify' section telling the reviewer to build the project and "
            "run the tests listed in the change locally before approving.\n")

    # LEARNING FROM ANSWERS (documentation phase). By the time documentation
    # runs, the story passed every gate, so its answered clarifications are
    # proven usable. They are written down here so the NEXT story does not ask
    # them again: service rules as a decision file that ships in the PR (the
    # reviewer's approval is the promotion; config.knowledge_paths loads it
    # into later stories), and skill/instruction defects as a proposal the
    # workflow raises as a pull request on the toolkit repo.
    try:
        from config import HarnessConfig as _HCdoc
        _decisions_dir = _HCdoc.load(repo_root / ".harness").decisions_dir
    except Exception:
        _decisions_dir = "docs/decisions"
    _fid = run.feature_id
    # Questions asked in earlier rounds of THIS story. Developers answer under
    # a heading of their own choosing ("Response to clarification", ...),
    # sometimes with the question repeated, sometimes only the answer — these
    # let the model tell which answer belongs to which question.
    _asked = []
    for _i, _round in enumerate(getattr(run, "clarification_log", None) or [], 1):
        for _q in _round.get("questions") or []:
            _asked.append(f"  round {_i}: {_q}")
    _asked_block = (
        "QUESTIONS ASKED IN EARLIER ROUNDS OF THIS STORY (oldest first):\n"
        + "\n".join(_asked) + "\n"
        "Developers answer these in the story under a heading of their own "
        "choosing (e.g. 'Response to clarification', 'Clarifications', "
        "'Answers'), usually at the end. An answer may repeat the question or "
        "give only the response — match answer-only responses to the questions "
        "above by number, CL-id or order.\n"
    ) if _asked else ""
    _context_followup = (
        "\n" + _asked_block + "Treat those answers as binding: encode each as a "
        "traced AC. Do NOT ask again a question an answer settles; ask again only "
        "if the answer leaves it open, quoting what is still missing.\n"
    ) if _asked_block else ""
    from reference_repos import prompt_block as _reference_prompt
    _reference_block = ""
    if phase.id in ("context", "bug_analysis"):
        try:
            from config import HarnessConfig as _HCref
            _ref_limit = _HCref.load(Path(repo_root) / ".harness").reference_repo_limit(
                getattr(run, "mode", None))
        except Exception:
            _ref_limit = 3
        import analysis as _ANkind
        _reference_block = _reference_prompt(
            repo_root, getattr(run, "reference_repos", None) or [], limit=_ref_limit,
            analysis=(phase.id == "bug_analysis"),
            kind=_ANkind.run_kind(run))
    _story_ref = (f"{run.story_path or 'story'} @ {(run.story_sha256 or '')[:12]}"
                  .strip(" @"))
    _proposal_dir = f"{rr}/.harness/toolkit-proposal"
    # Developers are not expected to tag answers: the phase sorts each answer
    # itself, and a tag only overrides that. Wrong calls are cheap to undo —
    # the decision file is reviewed in the service PR, a toolkit proposal by
    # the toolkit owner. Toolkit proposals are asked for only when the caller
    # turned them on (toolkit_proposals), so they cost nothing otherwise.
    import os
    _proposals_on = os.environ.get("HARNESS_TOOLKIT_PROPOSALS", "").strip().lower() == "true"
    _toolkit_kinds = (
        f"  TOOLKIT-SKILL   — the question should never have been asked: the "
        f"answer was already in the story, its ACs or the code, or it was about "
        f"HOW to implement rather than what the service must do.\n"
        f"  TOOLKIT-INSTRUCTION — the answer states a rule for EVERY service "
        f"(a company, security or regulatory policy), not just this one.\n"
        if _proposals_on else "")
    _toolkit_block = (
        f"TOOLKIT PROPOSALS (TOOLKIT-SKILL / TOOLKIT-INSTRUCTION answers only): "
        f"the toolkit files are at {rr}/.github/skills/ and "
        f"{rr}/.github/instructions/. For each file that must change, write the "
        f"COMPLETE updated file to {_proposal_dir}/files/<skills|instructions>/"
        f"<same relative path> — copy the original exactly and change only the "
        f"lines needed. Then write {_proposal_dir}/PROPOSAL.md: the question that "
        f"was asked, the answer, why the toolkit should change, the exact "
        f"change, and 'Story: {_fid}'. Never create a new skill and never write "
        f"anywhere under {rr}/.github/. When unsure, choose SERVICE instead.\n"
        if _proposals_on else "")
    _learning_block = (
        f"\nTHEN RECORD WHAT THIS STORY TAUGHT. Look in the story for answers to "
        f"clarification questions: any section whose heading mentions "
        f"clarification, response or answer (there is no standard name — e.g. "
        f"'Response to clarification'), answers quoting a CL-<n> id, or answers "
        f"a person added as acceptance criteria. If there are none, skip this "
        f"entirely.\n{_asked_block}"
        f"Pair every answer with its question; an answer you cannot pair with a "
        f"question confidently is NOT recorded. Sort each answer into ONE kind:\n"
        f"  SERVICE (the default) — a rule about how THIS service behaves that a "
        f"later story could need.\n"
        f"  STORY-ONLY — a one-off detail of this story (a specific date, value "
        f"or wording that no later story would reuse), or anything that is not a "
        f"rule (a thank-you, a status note, 'will check with BA'). Record nothing.\n"
        f"{_toolkit_kinds}"
        f"If the person tagged an answer [service], [story-only], "
        f"[toolkit-skill] or [toolkit-instruction], the tag decides.\n"
        f"SERVICE DECISIONS: write {rr}/{_decisions_dir}/{_fid}.md (create the "
        f"folder by writing the file). Title '# Decisions — {_fid}', then a line "
        f"'Source: {_story_ref}', then one section per answer headed "
        f"'## D-{_fid}-<n>: <short rule>' with bullets: Question, Answer (as a "
        f"testable rule, in the person's words where possible), Applies to "
        f"(classes, endpoints or fields), Scope: service. The file holds SERVICE "
        f"rules ONLY — never story-only answers, open questions or this story's "
        f"own requirements. Record only what the story states — never infer a "
        f"rule the person did not give. If no answer is a SERVICE rule, write no "
        f"file.\n"
        f"COPILOT INSTRUCTIONS: when you wrote SERVICE decisions, also add each "
        f"rule as ONE line to {rr}/.github/copilot-instructions.md, so developers "
        f"who work stories outside this harness get it too. Put the lines under "
        f"a section '## Service rules (from answered clarifications)' at the end "
        f"of the file (create the section if missing), each as '- <rule> "
        f"(D-{_fid}-<n>)'. Skip a rule the file already states. ONLY ADD — never "
        f"remove, reorder or reword existing content; a rewrite that loses "
        f"content is rejected. If the file does not exist, do not create it.\n"
        f"{_toolkit_block}"
    )

    # ANALYSIS MODE (bug-fix analysis). One read-only phase that writes one
    # document; the harness publishes it and a person reviews it in a PR.
    analysis_file = f"{rr}/.harness/bug-analysis.md"
    _analysis_followup = (
        "\n" + _asked_block + "Treat those answers as evidence. Do NOT ask again a "
        "question an answer settles; ask again only if the answer leaves it open, "
        "quoting what is still missing.\n"
    ) if _asked_block else ""
    # Bug-analysis verdict and the final form of 'Not established' (analysis.py).
    _verdict_block = ""
    if phase.id == "bug_analysis":
        try:
            import analysis as _ANv
            from config import HarnessConfig as _HCv
            try:
                _maxr = int(getattr(_HCv.load(repo_root / ".harness"),
                                    "analysis_max_clarification_rounds", 2) or 0)
            except Exception:
                _maxr = 2
            if _ANv.run_kind(run) == _ANv.KIND_BUG:
                _fin, _fin_why = _ANv.final_form(run, _maxr)
                _verdict_block = (
                    "VERDICT. Start the document with the template's '## Verdict' "
                    "section: one line '- **Verdict:** Defect' or '- **Verdict:** Not a "
                    "defect' or '- **Verdict:** Not established', then '- **Reason:**', "
                    "'- **Basis:**' and '- **Next step owner:**'.\n"
                    "  Defect: the code is wrong for valid input in a correct "
                    "environment, shown by a cited chain symptom -> path -> defective "
                    "line. Fill the fix, files table and acceptance criteria.\n"
                    "  Not a defect: the code is correct (cite the lines that handle the "
                    "reported input) AND supplied evidence proves the cause is outside "
                    "it. Reason is exactly one of: data, environment, config, downstream "
                    "service, as designed (for 'as designed', cite the requirement or "
                    "AC). Code that reads as correct is NOT enough on its own. Write "
                    "'None.' under the files table and 'Not applicable — verdict is Not "
                    "a defect.' in the fix-option, impact, regression, suggested-fix and "
                    "acceptance-criteria sections. Do not invent a defensive change to "
                    "fill them.\n"
                    "  Not established: anything short of proof either way. It is NOT a "
                    "finding that the code is correct. In the Root cause section list "
                    "the paths checked (cited), 'No defect found in the paths above', "
                    "every cause still open (code causes included) and why the evidence "
                    "cannot decide. Fill the '" + _ANv.SETTLE_HEADING + "' table: per "
                    "open cause, the evidence to supply, where to get it, what verdict "
                    "it would produce, and what to capture next time if it is not "
                    "available. Files table 'None.', no fix, no acceptance criteria.\n"
                    "  A chosen candidate is never a Defect: if two causes fit, the "
                    "verdict is Not established.\n")
                if _fin:
                    _verdict_block += (
                        "FINAL FORM — " + _fin_why + ". Do NOT write any "
                        "[NEEDS CLARIFICATION] line: if the evidence still cannot "
                        "decide, the verdict is 'Not established' and the document is "
                        "published for the lead as it stands. Write 'None.' under "
                        "blocking questions and put every open item in the '"
                        + _ANv.SETTLE_HEADING + "' table instead. A Defect or Not a "
                        "defect verdict still needs its full proof.\n")
                else:
                    _verdict_block += (
                        "With verdict Not established, also write one "
                        "[NEEDS CLARIFICATION] line per open item (the harness halts "
                        "and asks the reporter).\n")
        except Exception:
            _verdict_block = ""

    from release_scope import prompt_block as _release_scope_prompt, FILES_TABLE_RULE
    _release_scope_block = ((_release_scope_prompt(getattr(run, "release_scope", None))
                             + FILES_TABLE_RULE) if phase.id == "bug_analysis" else "")
    if phase.id == "bug_analysis":
        from release_scope import repo_name_rule, this_repository as _this_nm
        _release_scope_block += repo_name_rule(_this_nm(Path(repo_root)))
    if phase.id == "bug_analysis":
        # unit_tests: none in this repo or a cloned repo -> manual checks there.
        try:
            import unit_tests_none as _UTNa
            from release_scope import this_repository as _thisr
            _release_scope_block += _UTNa.analysis_prompt_block(_UTNa.repos_without_tests(
                Path(repo_root), _thisr(Path(repo_root)),
                getattr(run, "reference_repos", None) or []))
        except Exception:
            pass
    # BUILD run after an approved analysis: the merged document is in the story
    # folder (and attached). Make its decisions binding on the phases that plan
    # and write the fix.
    _approved_analysis_block = ""
    if phase.id in ("context", "prompt_steps", "coding") and _ANp.is_analysis_build(run):
        _acs_from = (
            "use them as the story's acceptance criteria, as written"
            if phase.id == "context" or not _criteria_block else
            "the context phase has carried them over, so work from the ACCEPTANCE CRITERIA "
            "list at the end of this prompt")
        try:
            from release_scope import this_repository as _this_repo
            _this_repo_name = _this_repo(Path(repo_root)) or "this repository"
        except Exception:
            _this_repo_name = "this repository"
        _approved_analysis_block = (
            f"THIS STORY IS AN APPROVED ANALYSIS ({run.story_path}) — of a bug or of "
            f"a feature story — reviewed and merged by a lead. Build the change it "
            f"describes: its 'Suggested code fix' / 'Suggested implementation' "
            f"section (or, where that section is empty, the recommended option in "
            f"its 'Fix options' / 'Implementation options' section — build only "
            f"that option; any other option there is background) is the reviewed "
            f"APPROACH to follow — keep to it, but "
            f"design the exact edits against the code as it is now, and do not copy "
            f"code from the document as is (it was written during analysis and may "
            f"be out of date); its 'Acceptance "
            f"criteria' section holds the acceptance criteria — {_acs_from}. "
            f"In its 'Release scope "
            f"check' table, a file whose reviewer decision is Reject (or still "
            f"'Approve / Reject') must NOT be created or changed; plan the fix "
            f"without it, and if that is not possible, say so as a blocker instead "
            f"of changing the file. Where the code differs from the analysis's file "
            f"and line references (it was written against the commit recorded at "
            f"its top), follow the code and say what differed. "
            f"THIS RUN IS IN {_this_repo_name}: make only the rows of its 'Files the "
            f"recommended option changes' table whose Repository is this repo (or "
            f"'this repo' when it was analysed here). Rows for other repositories "
            f"are made by their own build runs: do not plan them, do not read them "
            f"as blockers, and do not change this repo to stand in for them. If "
            f"this repo's part cannot work until another repo's part is merged, "
            f"say so in the plan. Its 'Build order' block is for the developer; "
            f"ignore it when planning. When the story above starts with this "
            f"repository's name and 'part of the approved analysis', the harness has "
            f"already removed the other repositories' rows, implementation and "
            f"acceptance criteria: work from it, and do not open the full document "
            f"in the story folder to look for them.\n"
        )

    _repo_instr = f"{rr}/.github/copilot-instructions.md"
    base = {
        "bug_analysis": (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. Use the {_analysis_skill_lists(repo_root, 'bug')[0][0]} "
            f"skill in CI mode.\n"
            f"THIS IS AN ANALYSIS-ONLY RUN FOR A BUG REPORT. Find the root cause and "
            f"work out what a fix would affect. You MUST NOT create or edit any "
            f"source, test, build or configuration file: the fix is made by a "
            f"separate run, after a person has reviewed this analysis. Any write "
            f"other than the one file named below is denied by the harness.\n"
            f"  BUG REPORT: {story}\n"
            f"The reporter's evidence (stack trace, log lines, reproduction steps, "
            f"screenshots) is in the report above and in the attached files, when "
            f"there are any. Start from that evidence, then read the code "
            f"(read-only): follow the failing path from its entry point to the "
            f"defect, then find what else uses the code a fix would change. "
            f"Application code is under {src_main}; tests are under {src_test}.\n"
            f"EVIDENCE RULES:\n"
            f"  - Every statement about the code cites a file and line you actually "
            f"read, as `repo/relative/path.ext:LINE`. Never cite from memory.\n"
            f"  - For every class, method, field, endpoint, DTO or configuration key "
            f"a fix would change, SEARCH the repository for its uses and list each "
            f"one found. Write 'none found' only after searching, and say what you "
            f"searched for.\n"
            f"  - Say plainly what you could not establish from this repository "
            f"(other repositories, data, environment, timing).\n"
            f"WHEN THE EVIDENCE IS NOT ENOUGH, DO NOT GUESS. If the report has no "
            f"stack trace, log lines or reproduction steps and the code alone does "
            f"not show the defect, or the bug depends on data, environment or "
            f"timing you cannot see, or two causes fit and the evidence cannot "
            f"separate them, write one line per missing item in the template's open "
            f"questions section, in this exact form:\n"
            f"  [NEEDS CLARIFICATION]: <the specific evidence or answer needed>\n"
            f"The harness halts on those lines and asks the reporter. A plausible "
            f"root cause that is wrong costs far more than a question. When nothing "
            f"blocks, write 'None.' there and do not use the marker anywhere.\n"
            f"{_analysis_followup}"
            f"{_verdict_block}"
            f"WHEN THE VERDICT IS DEFECT, THIS DOCUMENT BECOMES THE STORY of the later build run that makes the "
            f"fix, after a person reviews it. Fill the template's 'Suggested code "
            f"fix' section: the APPROACH for the recommended option, in words — per "
            f"file, what changes, where (method or line) and why. Add code only for "
            f"a small piece whose exact logic matters (at most about 15 lines per "
            f"snippet); never whole methods or classes, because the build run "
            f"writes the code against the code as it is then. When the fix touches "
            f"more than 8 files, describe it per repo and component instead of per "
            f"file; the files table stays complete. Then fill its 'Acceptance "
            f"criteria' section (one '- AC-n:' line per observable, testable "
            f"result, or '- AC-n [repo: <owner/name>]:' when the fix changes more "
            f"than one repository; AC-1 is the bug itself no longer happening; then one per "
            f"regression item that must hold). Do not leave template text in "
            f"either section; the harness does not publish a document without them.\n"
            f"{_release_scope_block}"
            f"{_reference_block}"
            f"CONTRACT DEPENDENCIES. After the files table, write the subsection "
            f"'### Contract dependencies' as a table | Repository | Requires a new or "
            f"changed contract from |, one row per repository in the files table: "
            f"None, or the owner/name of the repo whose new or changed contract "
            f"(API, DTO, OpenAPI file, NgRx store) that repository's change needs — "
            f"for example a consumer needs its provider. Required when the fix "
            f"changes more than one repository.\n"
            f"WHERE THE FIX BELONGS. The cause, and so the fix, may be in another "
            f"repo than this one. Give every row of the files table its Repository. "
            f"When more than one repo must change, order the table's rows by repo "
            f"in the order the repos must be built (provider before consumer) and "
            f"say why in the recommendation.\n"
            f"Leave the template's lead approval section unfilled; the reviewer "
            f"fills it. Do not write a commit id or branch name: the harness "
            f"records the analysed source itself.\n"
            f"BUDGET YOUR TURNS. The run FAILS if the file does not exist when your "
            f"turns run out. Read what the failing path and its callers need, not "
            f"the whole repository, then write the document in ONE pass, complete.\n"
            f"Write the analysis, following the skill's template exactly, to this "
            f"EXACT file (its parent .harness ALREADY EXISTS, do not mkdir, shell is "
            f"disallowed): {analysis_file}\n"
            f"Write ONLY {analysis_file}."
        ),
        "repo_instructions": (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. This repository has no repo-wide Copilot "
            f"instructions file. Create it using the build-copilot-instructions "
            f"skill provided above, following its template exactly.\n"
            f"Read READ-ONLY what the skill tells you to discover (build file, "
            f"package structure, a representative controller/service/repository "
            f"and test). Where the skill would ask the developer, do NOT ask: write "
            f"the skill's [TODO — MUST COMPLETE] marker instead, so the reviewer "
            f"fills it in the pull request. Never guess.\n"
            f"BUDGET YOUR TURNS: read no more than about ten files, then write the "
            f"file in ONE pass, complete.\n"
            f"Write ONLY this EXACT file (its parent ALREADY EXISTS, do not mkdir, "
            f"shell is disallowed): {_repo_instr}\n"
            f"Do NOT create path-specific instruction files, and do NOT touch any "
            f"source, test or build file."
        ),
        "context": (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. Use the build-context skill in CI mode.\n"
            f"Explore the repository (read-only) and write a context document as a new "
            f"timestamped .md file in this EXACT directory (it ALREADY EXISTS, do not "
            f"mkdir, shell is disallowed): {ctx_dir}\n"
            f"  STORY: {story}\n"
            f"Fill every section you can from the story. For any genuine ambiguity, write a "
            f"precise '[NEEDS CLARIFICATION]: <missing dimension>' line in Section 8 — do NOT "
            f"guess and do NOT use vague language. Do NOT modify any source files. "
            f"KEEP THE STORY'S CRITERIA NUMBERS: when the story numbers its acceptance "
            f"criteria, every one of them appears in your Acceptance Criteria section under "
            f"the same number and with the same meaning. To split AC-3, write AC-3.1, AC-3.2 "
            f"(never AC-3 and a new AC-4). A criterion you add takes the next number after "
            f"the story's highest. Later phases see only your list, and the harness checks "
            f"that none of the story's is missing. "
            f"{_context_followup}"
            f"{_reference_block}"
            f"{_approved_analysis_block}"
            f"Write ONLY the single context .md file in {ctx_dir}."
        ),
        "prompt_steps": (
            f"You are running in NON-INTERACTIVE / CI mode. Use the build-prompt-steps "
            f"skill in CI mode: read the newest context .md file from this directory on "
            f"disk (there is no chat attachment): {ctx_dir}\n"
            f"Do not stop for human checkpoints. Write a numbered implementation plan, "
            f"including an 'Impacted Files' section, to this EXACT file (its parent "
            f".harness ALREADY EXISTS, do not mkdir, shell is disallowed): {plan_file}\n"
            f"  STORY: {story}\n"
            f"{_approved_analysis_block}"
            f"Add an '## External Classes' section to the plan. List each class the "
            f"planned code needs from outside this repo, when this plan is the first "
            f"use of it here or you cannot confirm where it comes from. Leave out the "
            f"JDK and libraries the code being changed already imports. Search the repo "
            f"first, including pom.xml or package.json files, wsdl and xsd files, and "
            f"code that already calls the same backend. A Maven module inherits every "
            f"dependency its parent POM declares, so check the module's own pom.xml, "
            f"this repo's root (aggregator) pom.xml AND any parent POM you can read, "
            f"not the module's pom.xml alone. Use this table:\n"
            f"  | Class or import | Source | Evidence |\n"
            f"Source must be one of: DEPENDENCY (declared in ANY build file of this "
            f"repo, including the root pom.xml, or inherited from a parent POM, or "
            f"pulled in by a dependency that is already declared), "
            f"GENERATED (built from a file in this repo), STORY (the story or an "
            f"attachment says where it comes from), COPY_FROM_REFERENCE (the context "
            f"file's 'Reference repo findings' shows it as code in another repo, such as "
            f"committed generated classes, to be copied in unchanged; Evidence is "
            f"<repo>@<branch>:<folder or file to copy>, one row per package folder), "
            f"NEW_DEPENDENCY (needs a build file change), UNKNOWN. Evidence is the file "
            f"you checked. Do not guess a source; use UNKNOWN. UNKNOWN and "
            f"NEW_DEPENDENCY stop the run for a person, so use them only when the "
            f"class is genuinely not reachable: do not mark a class UNKNOWN merely "
            f"because the module's own pom.xml does not name its artifact. Never write a placeholder "
            f"name such as <MyClient> anywhere in the plan. If there are no such classes, "
            f"write 'None.' under the heading.\n"
            f"When the story adds a call to a system this repo does not call yet, follow "
            f"this repo's existing integration of the same kind (its client classes, "
            f"configuration class, builder and mapper) and name it in Pre-flight; port "
            f"the behaviour from the Reference repo findings, not the other repo's wiring.\n"
            f"THIS IS A PLANNING PHASE ONLY. You MUST NOT create, edit, or write any "
            f".java file or any source or test file. Do NOT implement the change in this "
            f"phase — implementation happens in a later phase. The ONLY file you are "
            f"permitted to write is {plan_file}. Any attempt to write under src/main or "
            f"src/test will be denied by the harness and will FAIL the run. Describe the "
            f"intended code changes as TEXT inside the plan file instead: list the target "
            f"file paths, method signatures, and (optionally) before/after snippets as "
            f"fenced code blocks within {plan_file}. Do not call any file-write tool for "
            f"anything other than {plan_file}.\n"
            f"Write ONLY {plan_file}."
        ),
        # The design phase only RUNS when the context phase judged one necessary
        # (DESIGN REQUIRED: YES) — the state machine skips it otherwise. So this
        # prompt assumes a design is wanted and does not re-litigate that.
        "design": (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. Use the build-design skill.\n"
            f"Read the newest context .md file from this directory on disk (there is "
            f"no chat attachment): {ctx_dir}\n"
            f"  STORY: {story}\n"
            f"BUDGET YOUR TURNS. You have a limited number of turns and the run "
            f"FAILS if {design_file} does not exist when they run out — a phase that "
            f"explored thoroughly and wrote nothing has produced nothing. Read no "
            f"more than about ten files, then write. If you are unsure whether to "
            f"read one more file or write the design, WRITE THE DESIGN: an "
            f"incomplete design that exists can be improved, one that was never "
            f"written cannot.\n"
            f"Read READ-ONLY, and only what you need: the classes and interfaces "
            f"this change touches, the closest existing precedent, and anything the "
            f"change must not break. Do NOT trace the full downstream call graph or "
            f"survey the whole repository — a design written from the story alone is "
            f"a guess, but an exhaustive survey is not the job either.\n"
            f"Then write the technical design to this EXACT file (its parent "
            f".harness ALREADY EXISTS, do not mkdir, shell is disallowed): "
            f"{design_file}\n"
            f"Write the file in ONE pass, complete, rather than creating it empty "
            f"and refining it across several turns.\n"
            f"Every decision must cite the acceptance criteria it serves by id "
            f"(AC-1, AC-2.1), name at least one rejected alternative and why, and "
            f"state its trade-off. A decision with no alternative is an assertion — "
            f"a reader cannot tell whether options were weighed or the first idea "
            f"was taken.\n"
            f"THIS IS A DESIGN PHASE ONLY. You MUST NOT create, edit or write any "
            f".java file, any source file, or any test file. Do NOT implement "
            f"anything. Do NOT restate or alter the acceptance criteria — cite them "
            f"by id. Method signatures and interface changes are in scope; "
            f"implementation bodies are not.\n"
            f"Write ONLY {design_file}."
        ),
        "coding": (
            f"Implement the change described in {plan_file} for:\n  STORY: {story}\n"
            f"{_approved_analysis_block}"
            f"Edit ONLY application source under {src_main}. Do NOT create or edit any test files.\n"
            f"IF THIS CHANGE NEEDS SOMETHING YOU ARE NOT ALLOWED TO WRITE — a new "
            f"dependency in pom.xml or package.json, a build or plugin configuration change, "
            f"anything outside {src_main} — STOP and DECLARE it instead of "
            f"working around it. Before you declare a class as missing, search the "
            f"repo for it, including pom.xml files, wsdl and xsd files, and code that "
            f"already calls the same backend. Write {rr}/.harness/blocked.md containing "
            f"exactly:\n"
            f"  **BLOCKED: MANUAL_CHANGE_REQUIRED**\n"
            f"  NEEDS: <one line — what is required>\n"
            f"  MISSING: <the exact class names or imports you could not find, comma separated>\n"
            f"  SEARCHED: <where you looked for them>\n"
            f"  FILE: <the file a human must change>\n"
            f"  WHY: <why you cannot make this change yourself>\n"
            f"  SUGGESTED: <the exact change, e.g. the dependency coordinates. Copy "
            f"coordinates only from a file you read; if you do not know them, write UNKNOWN>\n"
            f"then write nothing else and finish. A human will make the change and "
            f"resume this run from this phase.\n"
            f"Do NOT substitute a hand-rolled version of a library to avoid asking, "
            f"and do NOT write code against a library that is not on the classpath — "
            f"that produces a build failure this harness will loop on and never "
            f"resolve, because no phase here is permitted to add the dependency. "
            f"Asking costs one phase; working around it costs the whole run."
            f"{_approved_block}"
        ),
        "code_review": code_review_task,
        "unit_testing": unit_testing_task,
        "unit_test_review": unit_test_review_task,
        # Validation is NOT a code review. It starts from the acceptance criteria
        # and rules on each one; code review starts from the diff. A reviewer can
        # honestly pass a clean diff while a criterion is silently unimplemented,
        # because nothing in the diff is wrong — the problem is code that is absent.
        "validation": (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. Use the build-validation skill.\n"
            f"Read the newest context .md file from this directory on disk (there is "
            f"no chat attachment): {ctx_dir}\n"
            f"  STORY: {story}\n"
            f"Rule on EVERY acceptance criterion in the harness's list at the end of this "
            f"prompt (when there is none: every one in the context file), by its identifier "
            f"and its exact wording, "
            f"each one independently against the code as it now stands. Work "
            f"criterion by criterion, NOT file by file: reading the code first and "
            f"matching criteria to it afterwards is how an unimplemented criterion "
            f"gets overlooked, because nothing on screen is missing.\n"
            f"Each criterion gets exactly ONE verdict — MET, NOT_MET or UNVERIFIABLE "
            f"— with specific evidence: a named class, method or test, never a "
            f"restatement of the criterion. A criterion with no verdict is a failure "
            f"of this check, not an omission; the harness cross-checks the count "
            f"against the context file.\n"
            f"Read each criterion LITERALLY. If it says 400, a 422 is NOT_MET. If it "
            f"says case-insensitive, a case-sensitive match is NOT_MET even though "
            f"the happy path passes. A passing test is evidence only if it asserts "
            f"what the criterion actually requires — check that before citing it.\n"
            f"Do NOT round UNVERIFIABLE up to MET: an unverified criterion is "
            f"unknown, not satisfied, and is the one most likely to be broken "
            f"because nothing has ever exercised it.\n"
            f"A missing test is NOT by itself a reason for UNVERIFIABLE: when the "
            f"code alone settles the criterion (a literal value, a condition, a "
            f"binding, a mapping), rule MET and add '**Evidence type:** CODE-READ' "
            f"citing the exact place; a MET backed by a test that asserts it gets "
            f"'**Evidence type:** TEST'. Use UNVERIFIABLE only when reading the code "
            f"cannot settle it, and end each UNVERIFIABLE with exactly one line, "
            f"'**Resolve by:** TEST' (a unit test in this repo could settle it) or "
            f"'**Resolve by:** MANUAL' (only a person or an environment can: visual "
            f"layout, a live system, real data). The harness routes on that line: "
            f"TEST adds a test, MANUAL goes to the reviewer checklist, and neither "
            f"changes production code — if you believe the code is wrong, the "
            f"verdict is NOT_MET.\n"
            f"{_other_repo_acs_block(repo_root, ctx_dir)}"
            f"{build_status_validation}"
            f"{_run_changes_block(repo_root, run)}"
            f"Write the result to this EXACT file (its parent .harness ALREADY "
            f"EXISTS, do not mkdir, shell is disallowed): {validation_file}\n"
            f"The verdict line is machine-read and its form is fixed — emit exactly "
            f"one of:\n"
            f"  **VERDICT: PASS**                 (every criterion MET)\n"
            f"  **VERDICT: CHANGES_REQUESTED**    (one or more NOT_MET)\n"
            f"  **VERDICT: INCONCLUSIVE**         (no NOT_MET, but one or more UNVERIFIABLE)\n"
            f"and head each criterion with '### AC-<n> — MET|NOT_MET|UNVERIFIABLE'.\n"
            f"VALIDATION OBSERVES, IT DOES NOT FIX. You MUST NOT create or edit any "
            f"source file or test file. A validator that edits the thing it is "
            f"judging has no standing. Do NOT comment on code quality — that is the "
            f"code review phase's job.\n"
            f"Write ONLY {validation_file}."
        ),
        "documentation": (
            f"Document the change as a markdown file under {docs_dir}/ (the directory "
            f"ALREADY EXISTS, do not mkdir, shell is disallowed) for:\n  STORY: {story}\n"
            f"{_learning_block}"
            f"{build_status_pr}"
            f"Write ONLY under {docs_dir}/, {rr}/.harness/ and (for the service rules "
            f"above) {_repo_instr}."
        ),
        # Build mode: the pr-description skill writes the reviewer-facing part
        # (why, visuals, reviewer notes, merge risk). The engine appends the
        # Evidence section from the gate outputs afterwards (pr_evidence.py), so
        # the model is told NOT to write build, test or AC results at all —
        # including the "How to verify" note when the harness did not build.
        "raise_pr": (_UTp.raise_pr_task(run, pr_body, build_status_pr) if _ut_mode else (
            f"You are running in NON-INTERACTIVE / CI mode. Do NOT ask any questions "
            f"and do NOT wait for input. Use the pr-description skill and follow its "
            f"template exactly.\n"
            f"Write the pull request body to this EXACT file (parent .harness "
            f"ALREADY EXISTS, shell disallowed): {pr_body}\n"
            f"  STORY: {story}\n"
            f"For intent, read the newest context .md file in {ctx_dir}, the plan "
            f"{plan_file}, and {design_file} if it exists. Draw the visuals from the "
            f"changed files and diff below; do not survey the repository.\n"
            f"Do NOT write build status, test results, coverage figures or "
            f"acceptance-criteria verdicts, and do NOT add a 'How to verify' "
            f"section: the harness appends an Evidence section from its own gate "
            f"outputs after you finish.\n"
            # Only computed for raise_pr: this dict is built for every phase.
            f"{_PRE.prompt_block(repo_root, run) if phase.id == 'raise_pr' else ''}"
            f"Write ONLY {pr_body}."
        )),
    }

    # A phase added to phases.py but not here previously died with a bare
    # KeyError deep inside asyncio, reported as SDK_ERROR — which reads like a
    # Copilot or network failure rather than a missing prompt. Fail with the
    # actual cause instead.
    if phase.id not in base:
        raise KeyError(
            f"No task prompt defined for phase '{phase.id}'. Every phase in "
            f"phases.py needs an entry in _phase_instruction. Defined: "
            f"{sorted(base)}"
        )
    if phase.id == "bug_analysis":
        import analysis as _ANsp
        if _ANsp.run_kind(run) == _ANsp.KIND_STORY:
            base["bug_analysis"] = _story_analysis_prompt(
                story=story, analysis_file=analysis_file, src_main=src_main,
                src_test=src_test, followup=_analysis_followup,
                release_scope_block=_release_scope_block,
                reference_block=_reference_block,
                skill=_analysis_skill_lists(repo_root, "story")[0][0])
    base = base[phase.id]

    # unit_tests: none (unit_tests_none.py): the repo has no unit-test set-up;
    # this outranks the toolkit's default test constraint.
    try:
        import unit_tests_none as _UTNp
        from config import HarnessConfig as _HCutn
        if _UTNp.is_none(_HCutn.load(Path(repo_root) / ".harness", repo_root=Path(repo_root))):
            base += _UTNp.prompt_block(phase.id)
    except Exception:
        pass

    # Baseline check (baseline.py): tests that already failed on the base branch
    # before this run changed anything. Empty unless there are some.
    try:
        import baseline as _BLb
        base += _BLb.prompt_block(run, phase.id)
    except Exception:
        pass
    # Build-fix loop (fix_scope.py): which files coding may edit in this pass.
    try:
        import fix_scope as _FSb
        base += _FSb.prompt_block(run, phase.id)
    except Exception:
        pass

    # Contract hand-off (handoff.py): when this change touches files that form
    # a contract other repos rely on, the documentation phase may add a short
    # summary; the contract files themselves are published by the engine.
    if phase.id == "documentation":
        try:
            import handoff as _HO
            from config import HarnessConfig as _HCho
            _cfgho = _HCho.load(repo_root / ".harness", repo_root=repo_root)
            if getattr(_cfgho, "contract_handoff", True):
                _chg = (_HO.changed_files(repo_root, _HO.base_ref_from_env())
                        or list(getattr(run, "changed_main_files", None) or []))
                _bnd = _HO.boundary_files(_chg, _cfgho, _HO.api_specs(repo_root, _cfgho))
                base += _HO.prompt_block(repo_root, _bnd)
        except Exception:
            pass
    # OpenAPI kept in step with the code (code-first): the PR body says so when
    # API files changed without the OpenAPI file.
    if phase.id == "raise_pr":
        _gap = (getattr(run, "contract_output", None) or {}).get("swagger_not_updated")
        if _gap:
            base += ("\n\nAdd this line, unchanged, to the PR body under a heading "
                     "'Contract': \"WARNING: API files changed ("
                     + ", ".join(_gap[:5]) + ") but the OpenAPI file was not updated.\"")

    # Contract-first repos: classes generated from the OpenAPI file at build time
    # are not in the source tree, so the model guesses their names. It guessed
    # `rest.dto.VisitStatus` for a generator configured with modelNameSuffix=Dto
    # (petclinic-rest-api PC-101, 2026-11-01) and the build failed on it.
    if phase.id in ("prompt_steps", "coding", "unit_testing"):
        base += _generated_naming_block(repo_root)

    out = base + _criteria_block
    if run.last_feedback and run.approvals.get(phase.id) == "rejected":
        out += f"\n\nThe previous attempt was REJECTED. Address this feedback:\n{run.last_feedback}\n"
    return out


class SdkAgentRunner:
    def __init__(self, model: str = DEFAULT_MODEL, log=print):
        self.model = model
        self.log = log

    def run(self, phase: Phase, prompt: str, run: RunState, repo_root: Path) -> AgentResult:
        """Synchronous wrapper the executor calls; drives the async SDK underneath."""
        try:
            return asyncio.run(self._run_async(phase, run, repo_root))
        except Exception as e:  # surface as SDK_ERROR via the executor
            import traceback
            tb = traceback.format_exc()
            self.log("  ! SDK exception:\n" + tb)
            msg = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__} (no message)"
            # Carry the cause onto the run so the state machine's SDK_ERROR halt
            # message can name it instead of "(no message captured)".
            try:
                run.halt_detail = f"sdk: {msg}"[:300]
            except Exception:
                pass
            # A phase that fails after its session reported usage still cost
            # something — carry whatever was captured rather than dropping it.
            return AgentResult(errored=True, error_msg=msg,
                               usage_metrics=getattr(self, "_last_usage_metrics", {}) or {})

    async def _run_async(self, phase: Phase, run: RunState, repo_root: Path) -> AgentResult:
        import os
        from copilot import CopilotClient
        from copilot.rpc import (
            PermissionDecisionApproveOnce,
            PermissionDecisionReject,
        )

        attempted_writes: list[str] = []

        # ---- RESOLVE THE WRITE BOUNDARY ONCE (multi-module, backlog #10) ----
        # The LIVE interlock below must enforce the SAME boundary the executor
        # checks post-hoc: module-prefixed allow globs + the always-deny exclude
        # set (generated code). Previously the callback used the RAW
        # phase.allowed_writes (un-prefixed, no exclude), so in a multi-module repo
        # every write to the real application module (e.g.
        # sample-book-service-application/src/main/**) was denied live — the agent
        # thrashed and aborted before the executor's correct check ever ran.
        # Resolve here, close over (eff_allowed, eff_exclude) in the callback.
        _cfgb = None
        try:
            from config import HarnessConfig as _HCb
            _cfgb = _HCb.load(repo_root / ".harness", repo_root=repo_root)
            eff_allowed = _cfgb.phase_writes(phase)
            eff_exclude = _cfgb.phase_exclude(phase)
            self.log(f"  [module] target_module={_cfgb.target_module!r} "
                     f"allowed_writes={list(eff_allowed)} "
                     f"exclude={list(eff_exclude or [])}")
        except Exception as _e:
            import traceback
            self.log(f"  [module] detection FAILED ({_e!r}) — live interlock "
                     f"falling back to un-prefixed scope")
            self.log("  [module] " + traceback.format_exc().replace(chr(10), " | "))
            eff_allowed = phase.allowed_writes
            eff_exclude = None

        # Shell is denied in every phase, and the SDK's create tool fails when the
        # parent folder is missing, so a NEW folder can never be made by the model.
        # Make the folders the approved plan needs before the session starts.
        if phase.id in ("coding", "unit_testing"):
            ensure_planned_dirs(repo_root, phase.id, eff_allowed, eff_exclude, log=self.log)
        import unit_test_mode as _UT
        _ut_mode = _UT.is_unit_test(run)
        _cfg_ut = _cfgb
        if _ut_mode and phase.id == "unit_testing" and _cfg_ut is not None:
            # No plan in this mode: make the test-package folders of the batch.
            _UT.ensure_test_dirs(repo_root, _cfg_ut, run, log=self.log)

        # PUSH-MODE REVIEW: build the dossier deterministically BEFORE the SDK
        # call (zero LLM tokens). If it builds, the reviewer gets everything
        # inline and read access is disabled below; if not, legacy pull mode.
        review_dossier: str | None = None
        if phase.id == "unit_test_review" and _ut_mode and _cfg_ut is not None:
            # Unit-test mode: the TESTS this run wrote and the batch's classes.
            review_dossier = _UT.review_dossier(repo_root, run, _cfg_ut, log=self.log)
            if review_dossier is None:
                self.log("  [unit_test_review] no test files found for the unit-test "
                         "review — falling back to pull-mode review (reads allowed)")
        elif phase.id == "code_review":
            review_dossier = _build_review_dossier(
                repo_root, log=self.log,
                changed_hint=getattr(run, "changed_main_files", None))
            if review_dossier is None:
                self.log("  [review] dossier unavailable — falling back to "
                         "legacy pull-mode review (reads allowed)")
        elif phase.id == "unit_test_review" and _cfgb is not None:
            # Build mode: the TESTS this run wrote, pushed inline (reads denied).
            import unit_test_review as _UTRd
            review_dossier = _UTRd.dossier(repo_root, run, _cfgb, log=self.log)
            if review_dossier is None:
                self.log("  [unit_test_review] no test files found for the review — "
                         "falling back to pull-mode review (reads allowed)")
        review_push_mode = review_dossier is not None

        # #6: unit_testing context dossier — inline the changed production code +
        # plan so the test author doesn't burn tokens rediscovering the class
        # under test. Reads stay enabled (tests need fixtures).
        unittest_dossier: str | None = None
        if phase.id == "unit_testing":
            unittest_dossier = _build_unittest_dossier(
                repo_root, log=self.log,
                changed_hint=_UT.coverage_targets(run))
            if unittest_dossier is None:
                self.log("  [unit_testing] dossier unavailable — falling back to "
                         "story-only prompt (reads allowed)")
        # Unit-test mode writes tests for code nobody just changed: the test
        # author needs the collaborators, DTOs and interfaces of the classes
        # under test, which the dossier cannot know in advance. Reads stay on.
        unittest_push_mode = unittest_dossier is not None and not _ut_mode
        # Reads are denied whenever a phase runs in push mode: everything in scope
        # is already inline, so a read is exploration we are paying for twice.
        push_mode = review_push_mode or unittest_push_mode

        # ---- THE INTERLOCK (real-time, at the SDK) ----
        def on_permission_request(request, invocation):
            # NOTE: request.kind is a plain string (ClassVar), NOT an enum.
            # Using request.kind.value here would raise AttributeError, which the
            # SDK silently turns into a denial.
            kind = request.kind
            if kind == "write":
                path = getattr(request, "file_name", "") or ""
                attempted_writes.append(path)
                self.log(f"  . write request: {path}")
                if not is_write_allowed(path, eff_allowed, repo_root=str(repo_root),
                                        exclude_globs=eff_exclude):
                    msg = deny_reason(path, phase.id, eff_allowed, repo_root=str(repo_root),
                                      exclude_globs=eff_exclude)
                    self.log("  ! " + msg)
                    try:
                        if path not in run.denied_writes:
                            run.denied_writes.append(path)
                    except Exception:
                        pass
                    return PermissionDecisionReject(feedback=msg)
                return PermissionDecisionApproveOnce()
            if kind == "shell":
                cmd = getattr(request, "full_command_text", "") or str(getattr(request, "commands", ""))
                self.log(f"  ! shell denied: {cmd}")
                return PermissionDecisionReject(
                    feedback="Shell commands are not permitted in this phase."
                )
            if kind == "read" and push_mode:
                # PUSH MODE (code_review / unit_test_review / unit_testing): everything in scope is
                # already inline in the prompt, so exploratory reads are denied.
                #
                # CRITICAL EXEMPTION: the phase's OWN OUTPUT FILE must stay
                # readable. The SDK's create/edit tools READ the target before
                # writing it — so a blanket read-deny silently makes the phase
                # unable to write its own artifact. For example: a reviewer PASSES
                # the code on later attempts, cannot write review.md, falls back to
                # shell (denied), and emits the verdict to chat instead. The
                # harness then re-parses the STALE review.md from an earlier attempt
                # and loops until the retry cap blows.
                #
                # Rule: if the phase is allowed to WRITE a path, it may READ it.
                target = (getattr(request, "file_name", "")
                          or getattr(request, "path", "")
                          or getattr(request, "file_path", "")
                          or "")
                if target and is_write_allowed(target, eff_allowed,
                                               repo_root=str(repo_root),
                                               exclude_globs=eff_exclude):
                    self.log(f"  . read approved (own output file): {target}")
                    return PermissionDecisionApproveOnce()
                # Unknown/blank path: approve rather than risk strangling the write.
                # Fail OPEN here — a stray read costs tokens; a blocked write costs
                # the whole phase.
                if not target:
                    self.log("  . read approved (path not reported by SDK — failing open)")
                    return PermissionDecisionApproveOnce()
                # unit_testing writes tests for code it must be able to SEE. The
                # inlined copy of a large class is cut at _DOSSIER_FILE_CAP, and the
                # types it has to mock (generated XML classes, domain objects) are
                # not inlined at all. Denying those reads made it write tests blind
                # (OP014-41576: 14 tests guessed the mocks, all failed). Reading is
                # read-only and confined to the repository.
                if phase.id == "unit_testing" and _source_readable_for_tests(
                        target, repo_root):
                    self.log(f"  . read approved (unit_testing: code under test): {target}")
                    return PermissionDecisionApproveOnce()
                self.log(f"  ! read denied (push-mode {phase.id}): {target}")
                return PermissionDecisionReject(
                    feedback="All material for this phase (code, plan, existing tests, "
                             "file listings) is already inlined in your prompt. Do not "
                             "read source files. You MAY read and write your own output "
                             "file. Produce your output file now."
                )
            # read / url / memory / etc -> approve for the PoC (tighten later)
            self.log(f"  . {kind} request -> approved")
            return PermissionDecisionApproveOnce()

        # Build the prompt: capability layer (skills/instructions) + phase task.
        # Unit-test mode's raise_pr prompt sets its own PR body format; the
        # build-mode pr-description template would contradict it.
        _skip = ("pr-description",) if (_ut_mode and phase.id == "raise_pr") else ()
        _add = ()
        if phase.id == "bug_analysis":
            # mode bug-analysis -> phase_skills.bug_analysis; story-analysis ->
            # phase_skills.story_analysis; empty or absent -> the engine's
            # analyze-bug / analyze-story. The other kind's skills never load:
            # they use different templates.
            import analysis as _ANsk
            _k = _ANsk.run_kind(run)
            _mine, _theirs = _analysis_skill_lists(repo_root, _k)
            _skip = _skip + tuple(n for n in _theirs if n not in _mine)
            _add = tuple(_mine)
            self.log(f"  [analysis] kind: {_k} (skills {', '.join(_mine)})")
        capability, cap_manifest = _load_capability_layer(repo_root, phase,
                                                          skip_skills=_skip,
                                                          add_skills=_add)
        # Every skill the analysis kind needs must be in the toolkit: without
        # it the model has neither the method nor the template.
        if phase.id == "bug_analysis":
            _loaded = {(e or {}).get("skill") for e in (cap_manifest or {}).get("skills", [])}
            _missing = [n for n in _add if n not in _loaded]
            if _missing:
                _key = "story_analysis" if _k == "story" else "bug_analysis"
                msg = (f"ANALYSIS: this {_k} analysis needs skill(s) "
                       f"{', '.join(_missing)} (phase_skills.{_key}, or the engine "
                       f"default) but the toolkit has none by that name. Update the "
                       f"toolkit the run loads (toolkit_ref), or fix "
                       f"phase_skills.{_key} in .harness/config.yaml.")
                self.log("  ! " + msg)
                run.halt_detail = msg[:300]
                return AgentResult(errored=True, error_msg=msg)
        task = _phase_instruction(phase, run, repo_root,
                                  review_dossier=review_dossier,
                                  unittest_dossier=unittest_dossier)
        full_prompt = (capability + "\n\n" if capability else "") + task

        # ---- CAPABILITY MANIFEST: log + persist the proof of injection ----
        # One human-readable log line per phase, plus a merge-written JSON in the
        # workspace (collected into the audit trail). This is the auditable evidence
        # that the organization's approved skills/templates were DELIVERED to the
        # model this run — hash-verified, independent of SDK skill telemetry.
        def _fmt(items):
            return "[" + ", ".join(f"{i['name']}({i['sha256'][:8]})" for i in items) + "]"
        self.log(f"  [capability] phase '{phase.id}': "
                 f"skills={_fmt(cap_manifest['skills'])} "
                 f"templates={_fmt(cap_manifest['assets'])} "
                 f"instructions={len(cap_manifest['instructions'])} file(s) "
                 f"knowledge={len([k for k in cap_manifest.get('knowledge', []) if 'path' in k])} file(s)")
        try:
            mf_path = repo_root / ".harness" / "capability-manifest.json"
            existing = {}
            if mf_path.exists():
                try:
                    existing = json.loads(mf_path.read_text(encoding="utf-8"))
                except Exception:
                    existing = {}
            phases = existing.get("phases", {})
            phases[phase.id] = {
                "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **cap_manifest,
            }
            existing["phases"] = phases
            mf_path.parent.mkdir(parents=True, exist_ok=True)
            mf_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        except Exception as e:
            self.log(f"  [capability] manifest write failed (non-fatal): {e}")

        # per-phase model: config phase_models[phase_id] overrides the default model.
        from config import HarnessConfig as _HC
        _cfg = _HC.load(repo_root / ".harness")
        phase_model = (_cfg.model_for_phase(phase.id) if _cfg else None) or self.model
        self.log(f"  [model] phase '{phase.id}' -> {phase_model}")
        try:
            if _cfg:
                self.log(f"  [timeout] phase '{phase.id}' -> {_cfg.timeout_for_phase(phase.id)}s")
        except Exception:
            pass
        # Record the model for THIS attempt before the SDK runs, so a phase that
        # errors mid-call still leaves a record of which model it tried. Loopbacks
        # re-enter this method and append a fresh entry (one per attempt). The
        # state_machine's credit reader reads the tail of this log to attribute a
        # credit delta to the right model.
        try:
            run.phase_model_log.append({"phase": phase.id, "model": phase_model})
        except Exception:
            pass
        if phase.id == "code_review" and _cfg and _cfg.review_model_conflict():
            self.log("  [warn] reviewer model == coding model — review independence is "
                     "reduced; set review_model to a different model for a true "
                     "independent review.")
        if (phase.id == "unit_test_review" and _cfg
                and _cfg.review_model_conflict("unit_test_review")):
            self.log("  [warn] unit test reviewer model == unit_testing model — review "
                     "independence is reduced; set review_model (or "
                     "phase_models.unit_test_review) to a different model.")

        # working_directory scopes the agent to the service repo so writes match
        # our globs. use_logged_in_user=True rides on an authed Copilot CLI login.
        #
        # AUTH — TWO DIFFERENT CREDENTIALS, DELIBERATELY SEPARATED.
        # The harness needs two things that are NOT interchangeable:
        #   1. repo access (checkout of engine/toolkit, git push, gh pr create,
        #      and the billing API in ai_credits.py) -> COPILOT_GITHUB_TOKEN,
        #      which in most installs is a PAT.
        #   2. Copilot MODEL calls (this call) -> a credential Copilot accepts.
        # Copilot does NOT accept every token type. Per GitHub's documentation the
        # supported kinds are an OAuth device-flow token (gho_), a GitHub App
        # user-to-server token (ghu_), a fine-grained PAT (github_pat_) carrying
        # the "Copilot Requests" permission, and, inside GitHub Actions, the
        # built-in Actions token (ghs_) when the workflow grants
        # `copilot-requests: write`. A CLASSIC PAT (ghp_) is NOT supported and the
        # model endpoint rejects it with:
        #   400 "checking third-party user token: bad request:
        #        Personal Access Tokens are not supported for this endpoint"
        # A classic PAT is a perfectly good repo token, so an install can easily
        # end up with a working checkout and a dead model call. That is why the
        # model credential is read from its OWN variable first and reported below.
        #
        # COPILOT_MODEL_TOKEN is the model credential. It is read ahead of
        # COPILOT_GITHUB_TOKEN so a repo PAT can never silently become the model
        # credential. The remaining names are the fallback chain for local use and
        # for installs that have not split the two yet.
        model_token = (os.environ.get("COPILOT_MODEL_TOKEN")
                       or os.environ.get("COPILOT_GITHUB_TOKEN")
                       or os.environ.get("GH_TOKEN")
                       or os.environ.get("GITHUB_TOKEN"))

        # Report WHICH KIND of credential is in play — never the credential.
        # One line here turns "the phase failed" into "the wrong token type".
        kind, supported = _describe_token(model_token)
        self.log(f"  [auth] copilot credential: {kind}")
        if model_token and not supported:
            self.log("  [auth] WARNING: this token type is not accepted for Copilot "
                     "model calls. Expect a 400 'Personal Access Tokens are not "
                     "supported for this endpoint'. Supply a supported credential "
                     "via COPILOT_MODEL_TOKEN: an OAuth login token (gho_), a "
                     "GitHub App user token (ghu_), a fine-grained PAT with the "
                     "Copilot Requests permission (github_pat_), or, in Actions, "
                     "the built-in token with `copilot-requests: write`.")

        client_kwargs = {"working_directory": str(repo_root)}
        if model_token:
            # The SDK spawns the Copilot CLI as a subprocess, and that subprocess
            # reads COPILOT_GITHUB_TOKEN / GH_TOKEN / GITHUB_TOKEN from the
            # environment on its own. If the environment still advertises the REPO
            # token while we hand the client the MODEL token, the two disagree and
            # which one wins is not something to leave to chance. Align them: the
            # model credential is the only one this subprocess should ever see.
            # Keep the repo token first: later steps in this process need it
            # (reference repo clones, billing), and the model token cannot read
            # other repos (OP018-6418, 2026-11-11).
            preserve_repo_token()
            os.environ["COPILOT_GITHUB_TOKEN"] = model_token

            # Default is to pass the token EXPLICITLY — env-var auto-detection has
            # not always propagated to the spawned CLI in CI. Set
            # COPILOT_SDK_TOKEN_MODE=env to rely on the environment instead, which
            # is the documented shape for the Actions token and the required shape
            # for a GitHub App installation token. No code change needed to switch.
            if os.environ.get("COPILOT_SDK_TOKEN_MODE", "explicit").strip().lower() != "env":
                client_kwargs["github_token"] = model_token
        else:
            client_kwargs["use_logged_in_user"] = True

        # Reset before the session so a phase that dies early can never report
        # the PREVIOUS phase's cost as its own.
        self._last_usage_metrics = {}

        # ---- STORY ATTACHMENTS (attachments.py) ----
        # Staged by the input guard just before this phase (state_machine), which
        # has already checked confirm_no_phi, the PII scan, types and sizes. Images
        # go as base64 blobs, text (incl. converted Word/PDF) as file attachments.
        _att_manifest = None
        _att_list: list = []
        try:
            if phase.id in (getattr(_cfg, "attachment_phases", None) or []):
                import attachments as _AT
                _att_manifest = _AT.load_manifest(repo_root)
                if _att_manifest and _att_manifest.get("ok"):
                    _att_list = _AT.sdk_attachments(_att_manifest)
                    full_prompt = full_prompt + _AT.prompt_note(_att_manifest)
                    self.log(f"  [attachments] phase '{phase.id}': sending "
                             f"{len(_att_list)} attachment(s)")
        except Exception as _ae:
            msg = (f"ATTACHMENT: could not prepare the story attachments for this "
                   f"phase ({type(_ae).__name__}: {_ae})")
            self.log("  ! " + msg)
            run.halt_detail = msg[:300]
            return AgentResult(errored=True, error_msg=msg)

        async with CopilotClient(**client_kwargs) as client:
            # The phase's model must accept the images (and their count, size and
            # type) — checked against what the service reports for the model,
            # before any model call. "auto" cannot be checked in advance.
            if _att_manifest and any(i.get("kind") == "image"
                                     for i in _att_manifest.get("items", [])):
                if str(phase_model).lower() == "auto":
                    self.log("  [attachments] WARNING: model is 'auto' — cannot confirm "
                             "in advance that the chosen model accepts images. Pin a "
                             "vision model for this phase in phase_models to be sure.")
                else:
                    _why = ""
                    try:
                        _info = {getattr(m, "id", None): m for m in await client.list_models()}
                        _mi = _info.get(phase_model)
                        _why = ("is not in this credential's model list" if _mi is None
                                else _AT.check_vision(_mi, _att_manifest))
                    except Exception as _ve:
                        self.log(f"  [attachments] could not read model capabilities "
                                 f"({type(_ve).__name__}) — continuing")
                    if _why:
                        msg = (f"ATTACHMENT: model '{phase_model}' {_why}. The story has "
                               f"image attachments for phase '{phase.id}'. Set a model "
                               f"that accepts images for this phase (phase_models / "
                               f"review_model; check with list_models.py), or remove "
                               f"'{phase.id}' from attachment_phases.")
                        self.log("  ! " + msg)
                        run.halt_detail = msg[:300]
                        return AgentResult(errored=True, error_msg=msg)

            # ---- STALL GUARD (backlog B9) ----
            # One phase = one phase_timeout. A model request that never returns
            # (open call + no event for stall_timeout) aborts the session, puts
            # the files back and runs the phase ONCE more in a fresh session,
            # with the time that is left. See stall_guard.py.
            import time as _time
            import stall_guard as _SG
            _phase_timeout = 300
            _stall_cfg = 0
            try:
                if _cfg:
                    _phase_timeout = _cfg.timeout_for_phase(phase.id)
                    _stall_cfg = getattr(_cfg, "stall_timeout", 0)
            except Exception:
                pass
            _stall = _SG.effective_stall_timeout(_stall_cfg, _phase_timeout)
            if _stall_cfg and not _stall:
                self.log(f"  [stall] stall_timeout={_stall_cfg}s is not under half of "
                         f"'{phase.id}' timeout ({_phase_timeout}s) — stall guard off "
                         f"for this phase")
            _deadline = _time.monotonic() + _phase_timeout
            _snap = (_SG.snapshot(repo_root, [getattr(phase, "required_artifact", None)])
                     if _stall else None)
            _prior_usage = None
            _prior_metrics = None
            _stalled_final = False
            for _attempt in (1, 2):
                _retry_stall = False
                _sess_kwargs = dict(on_permission_request=on_permission_request,
                                    model=phase_model)
                if _stall:
                    # Streaming makes a working model send events while it thinks
                    # and writes, so silence means a hung request (stall_guard.py).
                    _sess_kwargs["streaming"] = True
                async with await client.create_session(**_sess_kwargs) as session:
                    done = asyncio.Event()
                    _live = _SG.Liveness()
                    last_message = {"text": ""}
                    usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}
                    # Per-call cost, summed. Kept SEPARATE from `usage`: the executor
                    # adds every value in `usage` into run.total_tokens, so cost and the
                    # per-model breakdown must travel on their own field.
                    cost_acc = {"premium_cost": 0.0, "premium_seen": False,
                                "nano_aiu": 0.0, "nano_seen": False}
                    per_model: dict = {}
                    seen_events = {}
                    errors = []
                    # capability attribution: which skills the SDK loaded (definitive)
                    # and which tools it invoked (inferred from tool.execution_start).
                    skills_loaded: list[str] = []
                    tools_invoked: list[str] = []

                    def on_event(event):
                        t = event.type.value
                        _live.on_event(t)
                        # DIAGNOSTIC: count every event type so we can see what the SDK emits in CI
                        # (streamed deltas are counted but not listed one by one)
                        seen_events[t] = seen_events.get(t, 0) + 1
                        if t == "assistant.message":
                            try:
                                last_message["text"] = event.data.content or ""
                            except Exception:
                                pass
                        elif t == "assistant.usage":
                            try:
                                d = event.data
                                usage["input"] += getattr(d, "input_tokens", 0) or 0
                                usage["output"] += getattr(d, "output_tokens", 0) or 0
                                usage["cache_read"] += getattr(d, "cache_read_tokens", 0) or 0
                                usage["cache_write"] += getattr(d, "cache_write_tokens", 0) or 0
                                usage["reasoning"] += getattr(d, "reasoning_tokens", 0) or 0
                            except Exception:
                                pass
                            # Per-call cost and the model that ACTUALLY served the call
                            # (under `auto`, config only knows "auto"). Isolated in its
                            # own try so a change to these experimental fields can
                            # never disturb the token counts above.
                            try:
                                d = event.data
                                _c = getattr(d, "cost", None)
                                if _c is not None:
                                    cost_acc["premium_cost"] += float(_c)
                                    cost_acc["premium_seen"] = True
                                _cu = getattr(d, "copilot_usage", None)
                                _n = getattr(_cu, "total_nano_aiu", None) if _cu is not None else None
                                if _n is not None:
                                    cost_acc["nano_aiu"] += float(_n)
                                    cost_acc["nano_seen"] = True
                                _m = str(getattr(d, "model", None) or "unknown")
                                pm = per_model.setdefault(_m, {
                                    "requests": 0, "premium_cost": 0.0, "nano_aiu": 0.0,
                                    "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                                    "reasoning": 0})
                                pm["requests"] += 1
                                pm["premium_cost"] += float(_c or 0)
                                pm["nano_aiu"] += float(_n or 0)
                                pm["input"] += getattr(d, "input_tokens", 0) or 0
                                pm["output"] += getattr(d, "output_tokens", 0) or 0
                                pm["cache_read"] += getattr(d, "cache_read_tokens", 0) or 0
                                pm["cache_write"] += getattr(d, "cache_write_tokens", 0) or 0
                                pm["reasoning"] += getattr(d, "reasoning_tokens", 0) or 0
                            except Exception:
                                pass
                        elif "error" in t.lower():
                            # capture any error-type event so failures aren't silent
                            try:
                                errors.append(f"{t}: {getattr(event.data, 'message', str(event.data))[:300]}")
                            except Exception:
                                errors.append(t)
                        elif t == "session.skills_loaded":
                            # DEFINITIVE: the skills the SDK actually loaded this session.
                            try:
                                for n in _extract_names(event.data, "skills", "loaded", "items"):
                                    if n not in skills_loaded:
                                        skills_loaded.append(n)
                            except Exception:
                                pass
                        elif t in ("tool.execution_start", "tool.execution_complete"):
                            # INFERRED USE: a skill/tool was invoked. Skills surface as
                            # tool calls, so this is the closest signal to "was used".
                            # Record on _start (the canonical trigger); _complete is a
                            # harmless fallback if _start was missed.
                            try:
                                for n in _extract_names(event.data, "tools", "tool", "items"):
                                    if n not in tools_invoked:
                                        tools_invoked.append(n)
                            except Exception:
                                pass
                        # terminal events: idle OR any completion-style event ends the turn
                        if t in ("session.idle", "session.completed", "turn.completed", "session.error"):
                            done.set()

                    session.on(on_event)
                    if _att_list:
                        await session.send(full_prompt, attachments=_att_list)
                    else:
                        await session.send(full_prompt)
                    # guard against hanging forever if no terminal event arrives,
                    # and against a model request that never returns (B9)
                    _timed_out = False
                    _outcome = await _SG.wait(done, _live, _deadline, _stall, log=self.log)
                    if _outcome == "stalled":
                        _SG.record(run, phase.id)
                        self.log(f"  ! [stall] a model request did not return: no event "
                                 f"for {_live.silent_for():.0f}s, {_live.open_calls} "
                                 f"request(s) open (attempt {_attempt}/2)")
                        try:
                            await session.abort()
                        except Exception as _ab:
                            self.log(f"  [stall] abort failed ({type(_ab).__name__}) — "
                                     f"the session is closed anyway")
                        if _attempt == 1 and _SG.can_retry(_deadline, _phase_timeout):
                            self.log(f"  [stall] retrying phase '{phase.id}' once in a "
                                     f"fresh session ({_deadline - _time.monotonic():.0f}s "
                                     f"of the {_phase_timeout}s phase timeout left; not "
                                     f"counted against max_phase_runs)")
                            _retry_stall = True
                        else:
                            _timed_out = True
                            _stalled_final = True
                            self.log(f"  [stall] no retry: "
                                     + ("the retry stalled too" if _attempt == 2 else
                                        "less than a third of the phase timeout is left"))
                    elif _outcome == "timeout":
                        _timed_out = True
                        self.log(f"  [diag] timed out waiting for a terminal event after "
                                 f"{_phase_timeout}s - phase '{phase.id}' was cut off. If it "
                                 f"was still working, raise phase_timeouts.{phase.id} "
                                 f"(or phase_timeout) in .harness/config.yaml.")

                    # ---- SDK-REPORTED COST for this session (= this phase attempt) ----
                    # Must run INSIDE the session context: the session is gone once the
                    # `async with` exits. getMetrics first; the per-call event sum if it
                    # is unavailable. Never raises.
                    try:
                        _res = await session.rpc.usage.get_metrics(timeout=30)
                        usage_metrics = _usage_metrics_from_session(_res)
                    except Exception as _e:
                        usage_metrics = _usage_metrics_from_events(cost_acc, per_model)
                        self.log(f"  [cost] session metrics unavailable "
                                 f"({type(_e).__name__}); using the per-call event sum")
                    # Keep the event sum alongside as a cross-check on getMetrics.
                    usage_metrics["event_premium_cost"] = (
                        cost_acc["premium_cost"] if cost_acc["premium_seen"] else None)
                    usage_metrics["event_nano_aiu"] = (
                        cost_acc["nano_aiu"] if cost_acc["nano_seen"] else None)
                    self.log(_format_cost_line(phase.id, usage_metrics))
                    self._last_usage_metrics = usage_metrics

                    # DIAGNOSTICS — what did the SDK actually emit?
                    self.log(f"  [diag] events seen: {seen_events}")
                    if errors:
                        for e in errors:
                            self.log(f"  [diag] ERROR EVENT: {e}")

                    if _retry_stall:
                        # Keep the stalled attempt's cost; put the files back; go again.
                        _prior_metrics = _SG.merge_usage(_prior_metrics, usage_metrics)
                        _prior_usage = _SG.merge_usage(_prior_usage, usage)
                        _SG.restore(repo_root, _snap, log=self.log)
                        continue

                    # CAPABILITY ATTRIBUTION — what loaded vs what was invoked.
                    # 'configured' is what config.phase_skills SAID should load this
                    # phase; 'loaded' is what the SDK reported loading; 'invoked' is
                    # what was actually called. loaded != invoked (loaded only means
                    # available to the model).
                    try:
                        from config import HarnessConfig as _HC2
                        _cfg2 = _HC2.load(repo_root / ".harness")
                        if phase.id == "bug_analysis" and _cfg2:
                            import analysis as _ANcf
                            _configured = list(_cfg2.analysis_skills(_ANcf.run_kind(run)))
                        else:
                            _configured = list(_cfg2.skills_for_phase(phase.id)) if _cfg2 else []
                    except Exception:
                        _configured = []
                    self.log(f"  [skills] phase '{phase.id}': "
                             f"configured={_configured or '(none)'} | "
                             f"loaded={skills_loaded or '(none reported)'} | "
                             f"invoked={tools_invoked or '(none reported)'}")

                    if last_message["text"]:
                        self.log("  [agent] " + last_message["text"][:500])

                    # ---- ARTIFACT FALLBACK (push-mode reviewers/validators) ----
                    # In push mode the reviewer has everything inline and often emits
                    # the verdict as its CHAT MESSAGE without ever calling the write
                    # tool — so .harness/review.md is missing even though the review
                    # actually ran and PASSED. Rather than halt on ARTIFACT_MISSING or
                    # loop until the retry cap, capture the verdict from the message
                    # and write the artifact ourselves. Only do this when: the phase
                    # declares a required_artifact, that file does NOT already exist
                    # from this attempt (the model's own write wins if present), and
                    # the message actually carries a VERDICT line.
                    try:
                        req_art = getattr(phase, "required_artifact", None)
                        msg_text = last_message.get("text") or ""
                        if req_art and msg_text:
                            art_path = repo_root / req_art
                            already_written = art_path in [
                                (repo_root / p) if not Path(p).is_absolute() else Path(p)
                                for p in attempted_writes
                            ] or art_path.exists()
                            has_verdict = re.search(r"^\s*\**VERDICT:\s*\w",
                                                    msg_text, re.MULTILINE) is not None
                            if has_verdict and not art_path.exists():
                                art_path.parent.mkdir(parents=True, exist_ok=True)
                                art_path.write_text(msg_text.strip() + "\n",
                                                    encoding="utf-8")
                                self.log(f"  [artifact-fallback] {req_art} was not "
                                         f"written by the agent; captured the VERDICT "
                                         f"from the agent message and wrote it "
                                         f"({len(msg_text)} chars).")
                    except Exception as _e:
                        self.log(f"  [artifact-fallback] skipped ({type(_e).__name__}: {_e})")

                    # report token usage for this phase
                    total = usage["input"] + usage["output"]
                    if total > 0:
                        self.log(f"  [tokens] phase '{phase.id}': "
                                 f"in={usage['input']} out={usage['output']} "
                                 f"cache_r={usage['cache_read']} reasoning={usage['reasoning']}")
                    # stash on the result so the orchestrator can aggregate
                    self._last_usage = usage
                    self._last_skills = skills_loaded
                    self._last_tools = tools_invoked
                if not _retry_stall:
                    break
            if _prior_metrics is not None:
                self._last_usage_metrics = _SG.merge_usage(
                    _prior_metrics, getattr(self, "_last_usage_metrics", {}) or {})
                self._last_usage = _SG.merge_usage(
                    _prior_usage, getattr(self, "_last_usage", {}) or {})

        # ---- FATAL SESSION ERROR ----
        # A session that ended on `session.error` without the model producing a
        # single message or write did no work at all — e.g. Copilot rejected the
        # model credential ("Personal Access Tokens are not supported for this
        # endpoint"). Returning a normal result here made the executor report
        # exit 0 (OK); in the context phase the gate then found no context file
        # and halted as needs_input / NEEDS_CLARIFICATION, pointing developers at
        # the story. Report it as an error so it surfaces as SDK_ERROR instead.
        # Deliberately narrow: a session.error AFTER real output (messages or
        # writes) is left to the normal gates, which judge what was produced.
        # ---- PHASE TIMEOUT ----
        # A phase cut off by phase_timeout never reached a terminal event, so its
        # output is incomplete by definition. Reporting it as OK passed a half-done
        # coding change on to review and validation (OP014-22228, 2026-12-01:
        # coding timed out at 300s mid-way through ~25 services.properties edits,
        # was reported exit 0 and auto-approved). Halt as SDK_ERROR, like a
        # quota cut-off, so a resume re-runs this phase.
        try:
            if _timed_out and _stalled_final:
                _msg = (f"phase '{phase.id}' model stalled - a model request did not "
                        f"return (retried once). This is the service, not the work: "
                        f"resume to re-run the phase; a longer timeout does not help")
            if _timed_out and not _stalled_final:
                _msg = (f"phase '{phase.id}' timed out after {_phase_timeout}s before "
                        f"it finished - its output is incomplete. Raise "
                        f"phase_timeouts.{phase.id} (or phase_timeout) in "
                        f".harness/config.yaml on the base branch, then resume")
            if _timed_out:
                self.log(f"  ! {_msg}; reporting as SDK_ERROR so a resume re-runs "
                         f"this phase")
                try:
                    run.halt_detail = (f"stall: {_msg}" if _stalled_final
                                       else f"timeout: {_msg}")[:300]
                except Exception:
                    pass
                return AgentResult(errored=True, error_msg=_msg,
                                   attempted_writes=attempted_writes,
                                   tokens=getattr(self, "_last_usage", {}),
                                   usage_metrics=getattr(self, "_last_usage_metrics", {}) or {})
        except NameError:
            pass  # the session never opened; nothing timed out

        try:
            _sess_err = [e for e in errors if e.startswith("session.error")]
            # ...EXCEPT when the error is an account / service limit that cut the
            # session off mid-work (quota, rate limit). The output is then
            # incomplete by definition, and handing it to the gates passed half a
            # coding change on to review (petclinic-rest-api PC-101, 2026-11-01:
            # "You have exceeded your monthly quota" ended the coding session
            # after its writes; coding was reported exit 0 and the halt came one
            # phase later, so a resume would have skipped the unfinished coding).
            _interrupt = [e for e in _sess_err
                          if any(k in e.lower() for k in _INTERRUPTING_ERRORS)]
            if _interrupt and (attempted_writes
                               or (last_message.get("text") or "").strip()
                               or seen_events.get("assistant.message")):
                _msg = _interrupt[0][len("session.error: "):] or _interrupt[0]
                self.log(f"  ! session in phase '{phase.id}' was cut off by a service "
                         f"limit after doing part of its work — its output is "
                         f"incomplete; reporting as SDK_ERROR so a resume re-runs "
                         f"this phase")
                try:
                    run.halt_detail = f"sdk: {_msg}"[:300]
                except Exception:
                    pass
                return AgentResult(errored=True, error_msg=_msg,
                                   attempted_writes=attempted_writes,
                                   tokens=getattr(self, "_last_usage", {}),
                                   usage_metrics=getattr(self, "_last_usage_metrics", {}) or {})
            if (_sess_err and not attempted_writes
                    and not (last_message.get("text") or "").strip()
                    and not seen_events.get("assistant.message")):
                _msg = _sess_err[0][len("session.error: "):] or _sess_err[0]
                self.log(f"  ! fatal session error in phase '{phase.id}' — no work "
                         f"was done; reporting as SDK_ERROR")
                try:
                    run.halt_detail = f"sdk: {_msg}"[:300]
                except Exception:
                    pass
                return AgentResult(errored=True, error_msg=_msg,
                                   tokens=getattr(self, "_last_usage", {}),
                                   usage_metrics=getattr(self, "_last_usage_metrics", {}) or {})
        except NameError:
            # the session never opened, so none of the event bookkeeping exists;
            # fall through to the normal result
            pass

        return AgentResult(attempted_writes=attempted_writes, iterations_used=1,
                           tokens=getattr(self, "_last_usage", {}),
                           skills_loaded=getattr(self, "_last_skills", []),
                           tools_invoked=getattr(self, "_last_tools", []),
                           usage_metrics=getattr(self, "_last_usage_metrics", {}))
