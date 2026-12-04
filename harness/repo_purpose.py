"""
repo_purpose.py — suggest the `purpose` line of .harness/repo_list.yaml for up
to three repos, from their code.

WHY
The analysis and context phases choose which other repos to read from each
repo's `purpose` alone (reference_repos.prompt_block). A vague or missing
purpose ("mpa backend repo") means the model may not ask for the repo that
holds a bug's cause. READMEs are often too thin to copy from, so this reads the
code instead.

HOW — facts first, then one short model call
  1. Clone each repo read-only (shallow, one branch; the repo's default branch
     unless one is given). Same token handling as reference_repos.py.
  2. Extract FACTS deterministically, no AI: build name and description,
     stack, inbound APIs (Spring mappings, OpenAPI paths), data it owns (Mongo
     collections, JPA tables), outbound calls (Feign clients, WebClient/
     RestTemplate paths, OpenAPI client libraries, SOAP), messaging topics,
     identity providers, Angular routes, and the README's opening lines.
     Configuration VALUES are never read: only key names, so no hostnames,
     passwords or member data leave the clone.
  3. One Copilot call per repo, every tool denied: the model gets the facts as
     JSON and writes one purpose line from them only.
  4. Report to the job summary (and repo-purpose.md / repo-purpose.yaml for the
     artifact): a ready-to-paste repo_list.yaml entry per repo, with the facts
     it rests on so a person can check it. Nothing is committed anywhere.

--facts-only skips step 3 (no credits): the summary then shows the facts and
no suggested line.

Run (CI: .github/workflows/repo-purpose.yml; locally with a logged-in CLI):
  python repo_purpose.py --repo BCBSM/dx_mpa --repo BCBSM/dx_mbp-user-service@develop
  python repo_purpose.py --repo owner/name --facts-only

Exit code: 0 when every repo was cloned and described; 1 otherwise (the other
repos are still reported).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

MAX_REPOS = 3
DEFAULT_MODEL = "claude-sonnet-5"
MODEL_TIMEOUT_S = 180
PURPOSE_MAX_CHARS = 320
LIST_CAP = 25            # most items kept per fact list
FILE_CAP = 4000          # most source files scanned per repo
FILE_BYTES_CAP = 400_000 # files larger than this are skipped

_SKIP_DIRS = {".git", "node_modules", "dist", "build", "target", "out", "coverage",
              ".angular", ".gradle", ".idea", ".vscode", "www", "platforms", "plugins"}
_TEST_PARTS = ("/src/test/", "/test/", "/tests/", "/__tests__/", "/e2e/")


# ---------------------------------------------------------------- input

@dataclass
class RepoSpec:
    name: str            # owner/name
    branch: str = ""     # "" = the repo's default branch


def parse_spec(text: str) -> RepoSpec:
    """'owner/name' or 'owner/name@branch'. Raises ValueError."""
    t = (text or "").strip()
    if not t:
        raise ValueError("empty repo")
    name, _, branch = t.partition("@")
    name, branch = name.strip().strip("/"), branch.strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
        raise ValueError(f"'{t}' is not owner/name or owner/name@branch")
    return RepoSpec(name=name, branch=branch)


def parse_specs(values) -> list:
    """Non-empty inputs as RepoSpecs, duplicates dropped, at most MAX_REPOS."""
    out, seen = [], set()
    for v in values or []:
        if not (v or "").strip():
            continue
        s = parse_spec(v)
        if s.name.lower() in seen:
            continue
        seen.add(s.name.lower())
        out.append(s)
    if not out:
        raise ValueError("give at least one repo (owner/name)")
    if len(out) > MAX_REPOS:
        raise ValueError(f"at most {MAX_REPOS} repos per run; got {len(out)}")
    return out


# ---------------------------------------------------------------- clone

def clone(spec: RepoSpec, dest: Path) -> tuple:
    """Shallow, read-only clone. Returns (branch, commit). Raises RuntimeError
    with a message that never contains the token."""
    import reference_repos as RR
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "--quiet", "--depth", "1", "--single-branch", "--no-tags"]
    if spec.branch:
        cmd += ["--branch", spec.branch]
    cmd += ["--", f"{server}/{spec.name}.git", str(dest)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=RR._clone_env(server),
                           timeout=RR.CLONE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(f"cloning {spec.name} took over {RR.CLONE_TIMEOUT_SECONDS} seconds")
    if r.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        hint = (" (the token was refused: check it can read this repo)"
                if "could not read Username" in r.stderr or "Authentication failed" in r.stderr
                else "")
        where = f" on branch '{spec.branch}'" if spec.branch else ""
        raise RuntimeError(f"could not clone {spec.name}{where}{hint}: {r.stderr.strip()[-300:]}")

    def git(*a):
        return subprocess.run(["git", "-C", str(dest), *a], capture_output=True,
                              text=True).stdout.strip()
    branch = spec.branch or git("rev-parse", "--abbrev-ref", "HEAD")
    sha = git("rev-parse", "--short", "HEAD")
    shutil.rmtree(dest / ".git", ignore_errors=True)
    return branch, sha


# ---------------------------------------------------------------- facts

def _files(root: Path, suffixes: tuple):
    n = 0
    for p in sorted(root.rglob("*")):
        if n >= FILE_CAP:
            return
        rel = p.relative_to(root).as_posix()
        if any(part in _SKIP_DIRS for part in rel.split("/")[:-1]):
            continue
        if not p.is_file() or not p.name.endswith(suffixes):
            continue
        try:
            if p.stat().st_size > FILE_BYTES_CAP:
                continue
        except OSError:
            continue
        n += 1
        yield p, rel


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _is_test(rel: str) -> bool:
    r = "/" + rel
    return any(t in r for t in _TEST_PARTS) or re.search(r"\.(spec|test)\.[jt]s$", rel) is not None


def _add(lst: list, item: str):
    item = (item or "").strip()
    if item and item not in lst and len(lst) < LIST_CAP:
        lst.append(item)


def _xml_text(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\s*([^<]+?)\s*</{tag}>", text)
    return m.group(1).strip() if m else ""


def _readme_lead(root: Path) -> str:
    """The README's opening prose: title and the first paragraph after it,
    without code blocks, links' URLs or setup steps. At most ~400 chars."""
    for name in ("README.md", "readme.md", "README.MD", "Readme.md", "README"):
        p = root / name
        if p.is_file():
            text = re.sub(r"```.*?```", "", _read(p), flags=re.DOTALL)
            text = re.sub(r"\]\([^)]*\)", "]", text)
            lines, out = [l.strip() for l in text.splitlines()], []
            for l in lines:
                if not l:
                    if out and not out[-1].startswith("#"):
                        break
                    continue
                if re.match(r"^(\d+\.|[-*])\s", l) or l.startswith(("|", "<", "!")):
                    if out:
                        break
                    continue
                out.append(l.lstrip("#").strip())
            return " ".join(out)[:400]
    return ""


_MAPPING_RE = re.compile(
    r"@(Request|Get|Post|Put|Delete|Patch)Mapping\s*(\((?P<args>[^)]*)\))?")
_PATH_IN_ARGS = re.compile(r'(?:value|path)?\s*=?\s*\{?\s*"([^"]*)"')
_METHOD_IN_ARGS = re.compile(r"RequestMethod\.(\w+)")


def _mappings(text: str) -> list:
    """'GET /owners/{id}' strings from a Spring controller: the class-level
    @RequestMapping joined to each method mapping."""
    out = []
    cls_idx = text.find(" class ")
    base = ""
    for m in _MAPPING_RE.finditer(text):
        kind, args = m.group(1), m.group("args") or ""
        pm = _PATH_IN_ARGS.search(args)
        path = pm.group(1) if pm else ""
        if kind == "Request" and cls_idx >= 0 and m.start() < cls_idx:
            base = path
            continue
        verb = kind.upper() if kind != "Request" else (
            (_METHOD_IN_ARGS.search(args).group(1) if _METHOD_IN_ARGS.search(args) else "ANY"))
        full = "/" + "/".join(x.strip("/") for x in (base, path) if x.strip("/"))
        out.append(f"{verb} {full}")
    return out


def extract_facts(root: Path) -> dict:
    """Deterministic facts about a repo checkout. Never reads configuration
    values: only key names."""
    root = Path(root)
    f = {"readme": _readme_lead(root), "build": {}, "stack": [], "inbound_apis": [],
         "openapi_paths": [], "data": [], "outbound_calls": [], "client_libraries": [],
         "soap": [], "messaging": [], "identity": [], "angular_routes": [],
         "http_calls": [], "config_keys": [], "packages": []}

    # ---- build files
    pom = root / "pom.xml"
    if pom.is_file():
        t = _read(pom)
        body = re.sub(r"<parent>.*?</parent>", "", t, flags=re.DOTALL)
        body_nodeps = re.sub(r"<dependencies>.*?</dependencies>", "", body, flags=re.DOTALL)
        body_nodeps = re.sub(r"<dependencyManagement>.*?</dependencyManagement>", "",
                             body_nodeps, flags=re.DOTALL)
        f["build"] = {k: v for k, v in {
            "artifactId": _xml_text(body_nodeps, "artifactId"),
            "name": _xml_text(body_nodeps, "name"),
            "description": _xml_text(body_nodeps, "description")}.items() if v}
        modules = re.findall(r"<module>\s*([^<]+?)\s*</module>", t)
        if modules:
            f["build"]["modules"] = modules[:LIST_CAP]
        _add(f["stack"], "Java / Maven")
    poms = [p for p, _ in _files(root, ("pom.xml",))]
    deps = set()
    for p in poms:
        deps.update(re.findall(r"<artifactId>\s*([^<]+?)\s*</artifactId>", _read(p)))
    for d in sorted(deps):
        dl = d.lower()
        if "webflux" in dl:
            _add(f["stack"], "Spring WebFlux (reactive)")
        elif "spring-boot-starter-web" == dl:
            _add(f["stack"], "Spring MVC")
        if "mongodb" in dl:
            _add(f["stack"], "MongoDB")
        if "data-jpa" in dl or dl in ("ojdbc8", "ojdbc11", "mssql-jdbc", "postgresql"):
            _add(f["stack"], "SQL / JPA")
        if "kafka" in dl:
            _add(f["stack"], "Kafka")
        if "okta" in dl:
            _add(f["identity"], "Okta")
        if "oauth2" in dl:
            _add(f["identity"], "OAuth2")
        if ("client" in dl and ("openapi" in dl or "api" in dl)) or dl.endswith("-client-code"):
            _add(f["client_libraries"], d)
        if "feign" in dl:
            _add(f["stack"], "OpenFeign")
        if "ws" in dl.split("-") or "jaxws" in dl or "cxf" in dl:
            _add(f["soap"], f"library {d}")
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            pj = json.loads(_read(pkg))
        except ValueError:
            pj = {}
        f["build"].update({k: pj[k] for k in ("name", "description") if pj.get(k)})
        alld = {**(pj.get("dependencies") or {}), **(pj.get("devDependencies") or {})}
        if "@angular/core" in alld:
            _add(f["stack"], f"Angular {str(alld['@angular/core']).lstrip('^~')}")
        if "@ionic/angular" in alld or "@ionic/core" in alld:
            _add(f["stack"], "Ionic")
        if "@capacitor/core" in alld:
            _add(f["stack"], "Capacitor")
        if "react" in alld:
            _add(f["stack"], "React")
        for d in alld:
            if "okta" in d:
                _add(f["identity"], "Okta")

    # ---- Java sources
    pkgs = {}
    for p, rel in _files(root, (".java", ".kt")):
        if _is_test(rel):
            continue
        t = _read(p)
        m = re.search(r"^\s*package\s+([\w.]+)", t, re.MULTILINE)
        if m:
            parts = m.group(1).split(".")
            key = ".".join(parts[:5])
            pkgs[key] = pkgs.get(key, 0) + 1
        if "@RestController" in t or "@Controller" in t:
            for mp in _mappings(t):
                if mp != "ANY /":
                    _add(f["inbound_apis"], mp)
        for c in re.findall(r'@Document\s*\(\s*(?:collection\s*=\s*)?"([^"]+)"', t):
            _add(f["data"], f"Mongo collection {c}")
        for c in re.findall(r'@Table\s*\(\s*name\s*=\s*"([^"]+)"', t):
            _add(f["data"], f"table {c}")
        for c in re.findall(r'(?:getCollection|collectionName)\s*\(\s*"([^"]+)"', t):
            _add(f["data"], f"Mongo collection {c}")
        for c in re.findall(r'@FeignClient\s*\(\s*(?:name|value)?\s*=?\s*"([^"]+)"', t):
            _add(f["outbound_calls"], f"Feign client {c}")
        if "WebClient" in t or "RestTemplate" in t:
            for u in re.findall(r'\.uri\s*\(\s*"([^"?]+)', t):
                _add(f["outbound_calls"], f"HTTP {u}")
            for u in re.findall(r'(?:getForObject|postForObject|exchange|getForEntity)\s*\(\s*"([^"?]+)', t):
                if not u.startswith("http"):
                    _add(f["outbound_calls"], f"HTTP {u}")
        if "WebServiceTemplate" in t or "@WebServiceClient" in t or "JAXBElement" in t:
            cls = re.search(r"\bclass\s+(\w+)", t)
            _add(f["soap"], f"SOAP client in {cls.group(1) if cls else rel}")
        for topic in re.findall(r'@KafkaListener\s*\([^)]*topics\s*=\s*\{?\s*"([^"]+)"', t):
            _add(f["messaging"], f"consumes {topic}")
        for q in re.findall(r'@JmsListener\s*\([^)]*destination\s*=\s*"([^"]+)"', t):
            _add(f["messaging"], f"consumes {q}")
    for k, n in sorted(pkgs.items(), key=lambda kv: -kv[1])[:8]:
        _add(f["packages"], k)

    # ---- API contracts, WSDLs, config keys
    for p, rel in _files(root, (".yaml", ".yml", ".json")):
        if _is_test(rel) or p.name == "package.json" or p.name.startswith(("package-lock", "tsconfig")):
            continue
        t = _read(p)
        if re.search(r"^\s*['\"]?(openapi|swagger)['\"]?\s*:", t, re.MULTILINE):
            for path in re.findall(r"^\s{2}(/[^\s:]*)\s*:", t, re.MULTILINE):
                _add(f["openapi_paths"], path)
            continue
        if p.suffix in (".yml", ".yaml") and re.match(r"(application|bootstrap)", p.name):
            for key in re.findall(r"^([A-Za-z][\w.-]*)\s*:", t, re.MULTILINE):
                _add(f["config_keys"], key)
    for p, rel in _files(root, (".wsdl",)):
        _add(f["soap"], f"WSDL {p.name}")

    # ---- Angular / TypeScript
    for p, rel in _files(root, (".ts",)):
        if _is_test(rel) or rel.endswith(".d.ts"):
            continue
        t = _read(p)
        if "Routes" in t or "RouterModule" in t:
            for r in re.findall(r"\bpath\s*:\s*['\"]([^'\"]+)['\"]", t):
                _add(f["angular_routes"], r)
        if "HttpClient" in t or "this.http." in t:
            for u in re.findall(r"this\.http\.\w+\s*(?:<[^>]*>)?\s*\(\s*[`'\"]([^`'\"?]+)", t):
                u = re.sub(r"\$\{[^}]*\}", "{x}", u)
                if not u.startswith("http"):
                    _add(f["http_calls"], u)
            for k in re.findall(r"environment\.(\w+)", t):
                _add(f["http_calls"], f"environment.{k}")
    return {k: v for k, v in f.items() if v}


# ---------------------------------------------------------------- model

PROMPT = """You write the `purpose` line for one entry of a repo list. An AI agent
analysing a bug in ANOTHER service reads only this line to decide whether to
open this repo, so it must name what the repo OWNS and CONNECTS TO in the words
that appear in code and stack traces.

Write ONE line, at most 40 words, in this order where the facts support it:
what it is (stack, in 2-4 words); the APIs or screens it serves; the data it
owns (collection or table names); what it calls (services, client libraries,
SOAP, identity provider). Use the exact names from the facts. No marketing
words, no guesses, no hostnames, no setup steps. If the facts are too thin to
say what the repo does, write exactly: UNKNOWN — facts too thin.

Reply with the line only. Tools are disabled.

REPO: {repo}
FACTS (JSON, extracted from the code by a script):
{facts}
"""


def clean_purpose(text: str) -> str:
    """The model's reply as one YAML-safe line."""
    t = (text or "").strip()
    t = re.sub(r"^```\w*|```$", "", t).strip()
    t = t.splitlines()[0].strip() if t else ""
    t = re.sub(r"^(purpose\s*:\s*)", "", t, flags=re.IGNORECASE).strip().strip("\"'")
    t = re.sub(r"\s+", " ", t)
    if len(t) > PURPOSE_MAX_CHARS:
        t = t[:PURPOSE_MAX_CHARS].rsplit(" ", 1)[0] + " …"
    return t


async def _ask(client, model: str, prompt: str) -> dict:
    from copilot.rpc import PermissionDecisionReject
    out = {"text": "", "premium": 0.0, "error": None}

    def deny_all(request, invocation):
        return PermissionDecisionReject(feedback="Tools are disabled. Answer from the facts only.")

    async with await client.create_session(on_permission_request=deny_all,
                                           model=model) as session:
        done = asyncio.Event()

        def on_event(event):
            t, d = event.type.value, event.data
            if t == "assistant.message":
                out["text"] = getattr(d, "content", "") or out["text"]
            elif t == "assistant.usage":
                c = getattr(d, "cost", None)
                if c is not None:
                    out["premium"] += float(c)
            elif t == "session.error":
                out["error"] = (getattr(d, "message", None) or str(d))[:300]
            if t in ("session.idle", "session.completed", "turn.completed", "session.error"):
                done.set()

        session.on(on_event)
        await session.send(prompt)
        try:
            await asyncio.wait_for(done.wait(), timeout=MODEL_TIMEOUT_S)
        except asyncio.TimeoutError:
            out["error"] = f"no answer within {MODEL_TIMEOUT_S}s"
    return out


async def describe_all(results: list, model: str, workdir: Path) -> None:
    """Fill result.purpose for every cloned repo: one session each."""
    from copilot import CopilotClient
    import sdk_runner
    model_token = (os.environ.get("COPILOT_MODEL_TOKEN") or os.environ.get("COPILOT_GITHUB_TOKEN")
                   or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    kwargs = {"working_directory": str(workdir)}
    if model_token:
        sdk_runner.preserve_repo_token()
        os.environ["COPILOT_GITHUB_TOKEN"] = model_token
        if os.environ.get("COPILOT_SDK_TOKEN_MODE", "explicit").strip().lower() != "env":
            kwargs["github_token"] = model_token
    else:
        kwargs["use_logged_in_user"] = True
    async with CopilotClient(**kwargs) as client:
        for r in results:
            if r.error:
                continue
            res = await _ask(client, model, PROMPT.format(
                repo=r.spec.name, facts=json.dumps(r.facts, indent=1)[:20000]))
            r.premium = res["premium"]
            if res["error"]:
                r.error = f"model call failed: {res['error']}"
            else:
                r.purpose = clean_purpose(res["text"])


# ---------------------------------------------------------------- report

@dataclass
class Result:
    spec: RepoSpec
    branch: str = ""
    commit: str = ""
    facts: dict = field(default_factory=dict)
    purpose: str = ""
    premium: float = 0.0
    error: str = ""


def _yaml_entry(r: Result) -> str:
    lines = [f"  - name: {r.spec.name}"]
    if r.spec.branch:
        lines.append(f"    branch: {r.spec.branch}")
    if r.purpose and not r.purpose.startswith("UNKNOWN"):
        lines.append("    purpose: " + json.dumps(r.purpose, ensure_ascii=False))
    else:
        lines.append("    purpose: \"\"   # fill in by hand: the facts below were too thin")
    return "\n".join(lines)


_FACT_LABELS = [("readme", "README (opening)"), ("build", "Build"), ("stack", "Stack"),
                ("inbound_apis", "APIs it serves"), ("openapi_paths", "OpenAPI paths"),
                ("data", "Data it owns"), ("outbound_calls", "Calls it makes"),
                ("client_libraries", "Client libraries"), ("soap", "SOAP"),
                ("messaging", "Messaging"), ("identity", "Identity"),
                ("angular_routes", "Angular routes"), ("http_calls", "HTTP calls (frontend)"),
                ("config_keys", "Config keys (names only)"), ("packages", "Main packages")]


def render(results: list, model: str | None) -> tuple:
    """(markdown report, yaml snippet)."""
    md = ["## Suggested repo_list.yaml purposes", ""]
    md.append("Generated from each repo's code. **Review before pasting into "
              "`.harness/repo_list.yaml`**: the line is a suggestion, and the facts it "
              "rests on are listed under each repo. Nothing was committed.")
    md.append(f"\nModel: `{model}`" if model else "\nModel: none (`--facts-only`)")
    ok = [r for r in results if not r.error and r.purpose]
    snippet = "repos:\n" + "\n".join(_yaml_entry(r) for r in results if not r.error) + "\n"
    md += ["", "```yaml", snippet.rstrip(), "```", ""]
    for r in results:
        md.append(f"### {r.spec.name}")
        if r.error:
            md += [f"**Not described:** {r.error}", ""]
            continue
        md.append(f"Branch `{r.branch}`, commit `{r.commit}`"
                  + (f", premium requests {r.premium:.2f}" if r.premium else ""))
        if r.purpose:
            md += ["", f"> {r.purpose}"]
        md += ["", "<details><summary>Facts read from the code</summary>", ""]
        for key, label in _FACT_LABELS:
            v = r.facts.get(key)
            if not v:
                continue
            if isinstance(v, dict):
                v = ", ".join(f"{k}: {x if not isinstance(x, list) else ', '.join(x)}"
                              for k, x in v.items())
            elif isinstance(v, list):
                v = ", ".join(f"`{x}`" for x in v)
            md.append(f"- **{label}:** {v}")
        md += ["", "</details>", ""]
    if not ok and model:
        md.append("_No purpose line was produced._")
    return "\n".join(md) + "\n", snippet


# ---------------------------------------------------------------- main

def run(specs: list, workdir: Path, model: str | None, cloner=clone, describer=None) -> list:
    results = []
    for s in specs:
        r = Result(spec=s)
        dest = workdir / s.name.replace("/", "__")
        try:
            r.branch, r.commit = cloner(s, dest)
            r.facts = extract_facts(dest)
        except RuntimeError as e:
            r.error = str(e)
        results.append(r)
    if model:
        (describer or (lambda rs: asyncio.run(describe_all(rs, model, workdir))))(results)
    for s in specs:
        shutil.rmtree(workdir / s.name.replace("/", "__"), ignore_errors=True)
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", action="append", default=[],
                    help="owner/name or owner/name@branch (up to 3; blanks ignored)")
    ap.add_argument("--model", default=os.environ.get("HARNESS_PURPOSE_MODEL") or DEFAULT_MODEL)
    ap.add_argument("--facts-only", action="store_true", help="no model call, no credits")
    ap.add_argument("--workdir", default=os.environ.get("RUNNER_TEMP") or "/tmp")
    ap.add_argument("--out", default="repo-purpose", help="writes <out>.md and <out>.yaml")
    a = ap.parse_args(argv)
    try:
        specs = parse_specs(a.repo)
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    workdir = Path(a.workdir) / "repo-purpose-clones"
    model = None if a.facts_only else a.model
    results = run(specs, workdir, model)
    md, snippet = render(results, model)
    Path(f"{a.out}.md").write_text(md, encoding="utf-8")
    Path(f"{a.out}.yaml").write_text(snippet, encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    print(md)
    failed = [r for r in results if r.error]
    for r in failed:
        print(f"::error title=Repo not described::{r.spec.name}: {r.error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
