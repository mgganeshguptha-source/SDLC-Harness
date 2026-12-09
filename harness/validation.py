"""
validation.py — the deterministic validation gate.

THE HARNESS runs the tests, not the agent. After the unit_testing phase, the state
machine calls run_validation(); it shells out to the configured test command FROM
THE HARNESS (this is allowed — it's our trusted code, not the model), captures the
exit code, and returns pass/fail. A non-zero exit => VALIDATION_FAILED => the run
HALTS before documentation/PR.

This is the interlock that makes "you cannot ship red tests" a guarantee rather
than a hope: the green run is verified by code, as a precondition to proceeding.
"""
from __future__ import annotations
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from config import HarnessConfig


@dataclass
class ValidationResult:
    passed: bool
    exit_code: int
    summary: str
    output_tail: str
    # Why validation failed, so the state machine can route correctly:
    #   None       -> passed
    #   "test"     -> tests are RED  => loop back to coding
    #   "coverage" -> tests pass but per-change coverage below threshold
    #                 => loop back to unit_testing
    failure_kind: str | None = None
    # When failure_kind == "environment": which kind of environment problem, and
    # what a human should do about it. The state machine prints these in the halt
    # message so the operator is not told to chmod mvnw for a network problem.
    #   env_reason: "toolchain" | "dependency" | "network_auth" | "unattributable"
    #               | "npm_peer_conflict" | "npm_install" | "browser"
    #               | "angular_config" | "angular_cli" | "npx_tool_missing"
    #               | "compile_unattributable"
    env_reason: str | None = None
    env_hint: str = ""
    # Coverage detail (populated when the coverage gate ran), for messaging.
    coverage_pct: float | None = None
    coverage_target: float | None = None
    coverage_classes: list = field(default_factory=list)   # classes measured
    coverage_covered: int = 0
    coverage_missed: int = 0
    # Baseline check (baseline.py). failing_tests: '<class>#<method>' ids read
    # from the surefire reports of this build (filled only when the build ran
    # with test failures ignored). tolerated_tests: the ones among them that
    # already failed on the base branch and were ignored at the gate.
    failing_tests: list = field(default_factory=list)
    tolerated_tests: list = field(default_factory=list)
    tests_seen: int = 0


def _java_file_to_class_key(rel_path: str) -> tuple[str, str] | None:
    """Map a repo-relative .java source path to (package, ClassName) as JaCoCo
    reports them in its CSV.

    'src/main/java/org/springframework/samples/petclinic/owner/Owner.java'
      -> ('org.springframework.samples.petclinic.owner', 'Owner')
    Returns None for non-source or unparseable paths.
    """
    p = rel_path.replace("\\", "/").strip()
    if not p.endswith(".java"):
        return None
    # locate the source root marker
    for marker in ("src/main/java/", "src/test/java/", "src/main/kotlin/"):
        i = p.find(marker)
        if i != -1:
            pkgpath = p[i + len(marker):]
            break
    else:
        # no recognizable source root; fall back to basename only
        pkgpath = p.rsplit("/", 1)[-1]
    cls = pkgpath.rsplit("/", 1)[-1][:-len(".java")]
    pkg_dir = pkgpath[: -len(pkgpath.rsplit("/", 1)[-1])].rstrip("/")
    package = pkg_dir.replace("/", ".")
    return (package, cls)


def _parse_changed_coverage(csv_path: Path, metric: str,
                            changed_files: list) -> tuple[float | None, int, int, list]:
    """Per-change coverage: compute `metric` coverage over ONLY the JaCoCo rows
    whose (PACKAGE, CLASS) match the changed source files.

    Returns (percent | None, covered, missed, measured_class_labels).
    percent is None if the report is missing/unreadable OR none of the changed
    classes appear in the report (e.g. brand-new class with no test touching it
    still appears with 0 covered; truly absent => None so caller can decide).
    """
    if not csv_path.exists():
        return (None, 0, 0, [])

    # Build the set of (package, class) we care about. JaCoCo emits nested/inner
    # classes as 'Owner.Inner' or 'Owner$1'; match the top-level class as a prefix.
    wanted = set()
    for f in changed_files or []:
        key = _java_file_to_class_key(f)
        if key:
            wanted.add(key)
    if not wanted:
        return (None, 0, 0, [])

    try:
        import csv as _csv
        covered = missed = 0
        measured = []
        matched_any = False
        with csv_path.open(encoding="utf-8") as fh:
            for row in _csv.DictReader(fh):
                pkg = row.get("PACKAGE", "")
                cls = row.get("CLASS", "")
                # top-level class name (strip inner-class suffixes)
                top = cls.split("$", 1)[0].split(".", 1)[0]
                if (pkg, top) in wanted:
                    matched_any = True
                    m = int(row[f"{metric}_MISSED"])
                    c = int(row[f"{metric}_COVERED"])
                    missed += m
                    covered += c
                    measured.append(f"{pkg}.{cls}")
        if not matched_any:
            return (None, 0, 0, [])
        total = covered + missed
        if total == 0:
            # class(es) matched but have zero of this metric (e.g. an interface).
            # Treat as 100% — nothing to cover — rather than a failure.
            return (100.0, covered, missed, measured)
        return (100.0 * covered / total, covered, missed, measured)
    except Exception:
        return (None, 0, 0, [])


def _parse_changed_coverage_multi(csv_paths: list, metric: str,
                                  changed_files: list) -> tuple:
    """_parse_changed_coverage over several JaCoCo CSVs (one per module). Each
    class is counted once, from the first report that has it. Returns
    (percent | None, covered, missed, measured, missing_classes, reports_used).
    missing_classes are changed classes found in no report."""
    wanted = {k for k in (_java_file_to_class_key(f) for f in changed_files or []) if k}
    covered = missed = 0
    measured, used, seen, found = [], [], set(), set()
    try:
        import csv as _csv
        for path in csv_paths or []:
            if not Path(path).exists():
                continue
            hit = False
            with Path(path).open(encoding="utf-8") as fh:
                for row in _csv.DictReader(fh):
                    pkg, cls = row.get("PACKAGE", ""), row.get("CLASS", "")
                    top = cls.split("$", 1)[0].split(".", 1)[0]
                    label = f"{pkg}.{cls}"
                    if (pkg, top) in wanted and label not in seen:
                        seen.add(label)
                        hit = True
                        missed += int(row[f"{metric}_MISSED"])
                        covered += int(row[f"{metric}_COVERED"])
                        measured.append(label)
                        found.add((pkg, top))
            if hit:
                used.append(path)
    except Exception:
        return (None, 0, 0, [], sorted(f"{p}.{c}" for p, c in wanted), [])
    missing = sorted(f"{p}.{c}" for p, c in wanted - found)
    if not measured:
        return (None, 0, 0, [], missing, [])
    total = covered + missed
    pct = 100.0 if total == 0 else 100.0 * covered / total
    return (pct, covered, missed, measured, missing, used)
# ---- CHANGED-LINES COVERAGE (coverage_scope: "changed_lines") ----
# Coverage over only the lines this run added or changed, read from JaCoCo's
# XML report (it has per-line counts; the CSV has only per-class totals).
# Why: on a large existing class "90% of the changed class" means "90% of the
# whole class". OP014-41576 changed one method of the 600-line OverlayUtil at
# ~21% coverage, and unit_testing was sent back again and again to test code
# the story never touched.

def _changed_line_numbers(repo_root: Path, rel_path: str) -> set | None:
    """Line numbers (new side) this branch added or modified in rel_path, against
    the merge-base with the story's base branch, including uncommitted work. An
    untracked or new file counts every line. None when git cannot tell."""
    import handoff as _HO
    root = Path(repo_root)
    base = _HO.base_ref_from_env()
    mb = _HO._git(root, "merge-base", base, "HEAD") if base else ""
    if not mb:
        return None
    tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch",
                              "--", rel_path], capture_output=True, text=True)
    if tracked.returncode != 0:
        # Untracked: a file this run created and has not committed - every line.
        try:
            n = len((root / rel_path).read_text(encoding="utf-8", errors="replace").splitlines())
        except Exception:
            return None
        return set(range(1, n + 1))
    try:
        p = subprocess.run(["git", "-C", str(root), "diff", "-U0", mb, "--", rel_path],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if p.returncode != 0:
            return None
        diff = p.stdout
    except Exception:
        return None
    if not diff.strip():
        return set()          # tracked and identical to the merge-base
    lines = set()
    for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + count))
    return lines


def _jacoco_xml_candidates(csv_paths: list) -> list:
    """JaCoCo XML reports next to the given CSVs (jacoco.xml, jacocoTestReport.xml
    or any *.xml in the same folder)."""
    out = []
    for c in csv_paths or []:
        d = Path(c).parent
        for x in sorted(d.glob("*.xml")):
            if x not in out:
                out.append(x)
    return out


def _parse_changed_lines_coverage(xml_paths: list, metric: str, repo_root: Path,
                                  changed_files: list) -> tuple:
    """Coverage of the changed lines of the changed Java files.

    Returns (percent | None, covered, missed, measured, note):
      percent None  -> could not measure (no XML, git could not diff, or a
                       changed file is in no XML report); note says why
      measured      -> 'File.java: N changed line(s) measured' entries
    A changed line JaCoCo does not instrument (blank, comment, brace, import) is
    not counted. Changed files whose changed lines are all non-instrumentable
    count as fully covered: there is nothing to test."""
    import xml.etree.ElementTree as ET
    if not xml_paths:
        return (None, 0, 0, [], "no JaCoCo XML report found next to the CSV")
    want = {}
    for f in changed_files or []:
        key = _java_file_to_class_key(f)
        if key:
            want[(key[0].replace(".", "/"), Path(f).name)] = f
    if not want:
        return (None, 0, 0, [], "no changed Java source files")
    found = {}
    for x in xml_paths:
        try:
            root = ET.parse(str(x)).getroot()
        except Exception:
            continue
        for pkg in root.iter("package"):
            pname = pkg.get("name", "")
            for sf in pkg.findall("sourcefile"):
                k = (pname, sf.get("name", ""))
                if k in want and k not in found:
                    found[k] = sf
    missing = [want[k] for k in want if k not in found]
    if missing:
        return (None, 0, 0, [], "changed file(s) in no JaCoCo XML report: "
                + ", ".join(missing))
    m = (metric or "LINE").upper()
    covered = missed = 0
    measured = []
    for k, rel in want.items():
        nums = _changed_line_numbers(repo_root, rel)
        if nums is None:
            return (None, 0, 0, [], f"could not diff {rel} against the base branch")
        n = 0
        for ln in found[k].findall("line"):
            try:
                nr = int(ln.get("nr", "0"))
            except ValueError:
                continue
            if nr not in nums:
                continue
            mi, ci = int(ln.get("mi", 0)), int(ln.get("ci", 0))
            mb, cb = int(ln.get("mb", 0)), int(ln.get("cb", 0))
            if mi + ci == 0:
                continue
            n += 1
            if m == "BRANCH":
                covered += cb
                missed += mb
            elif m == "INSTRUCTION":
                covered += ci
                missed += mi
            else:
                covered += 1 if ci > 0 else 0
                missed += 0 if ci > 0 else 1
        measured.append(f"{Path(rel).name}: {n} changed line(s) measured")
    total = covered + missed
    pct = 100.0 if total == 0 else 100.0 * covered / total
    return (pct, covered, missed, measured, "")


_ISTANBUL_METRIC = {"LINE": "lines", "BRANCH": "branches",
                    "METHOD": "functions", "INSTRUCTION": "statements"}


def _find_istanbul_summary(repo_root: Path, configured: str = "") -> Path | None:
    """Locate an Istanbul json-summary (coverage-summary.json). Configured path
    first; otherwise the newest coverage-summary.json under coverage/ (any depth),
    never inside node_modules."""
    if configured:
        c = Path(configured)
        c = c if c.is_absolute() else repo_root / c
        return c if c.is_file() else None
    try:
        found = [f for f in (repo_root / "coverage").rglob("coverage-summary.json")
                 if "node_modules" not in f.parts]
    except Exception:
        found = []
    return max(found, key=lambda f: f.stat().st_mtime) if found else None


def _parse_istanbul(summary_path: Path, metric: str, changed_files: list,
                    scope: str) -> tuple:
    """Coverage from an Istanbul json-summary: (pct | None, covered, missed, measured).

    Keys are file paths as instrumented (usually absolute); a changed file matches
    a key that ends with its repo-relative path. Only TypeScript production files
    count — templates and styles carry no line coverage. A change with no
    TypeScript file at all is reported as 100% (nothing to cover)."""
    import json as _json
    key = _ISTANBUL_METRIC.get(str(metric).upper(), "lines")
    try:
        data = _json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception:
        return (None, 0, 0, [])
    if scope != "changed":
        t = (data.get("total") or {}).get(key) or {}
        tot, cov = int(t.get("total") or 0), int(t.get("covered") or 0)
        return ((100.0 * cov / tot) if tot else None, cov, tot - cov, ["(global)"])
    wanted = [str(f).replace("\\", "/") for f in (changed_files or [])
              if str(f).endswith(".ts") and not str(f).endswith(".spec.ts")]
    if not wanted:
        return (100.0, 0, 0, ["(no TypeScript in the change)"])
    covered = total = 0
    measured = []
    for fk, entry in data.items():
        if fk == "total":
            continue
        k = fk.replace("\\", "/")
        if any(k.endswith("/" + w) or k == w for w in wanted):
            m = (entry or {}).get(key) or {}
            total += int(m.get("total") or 0)
            covered += int(m.get("covered") or 0)
            measured.append(k.rsplit("/src/", 1)[-1] if "/src/" in k else k)
    if not measured:
        return (None, 0, 0, [])
    if total == 0:
        return (100.0, covered, 0, measured)
    return (100.0 * covered / total, covered, total - covered, measured)


def _parse_coverage(csv_path: Path, metric: str) -> float | None:
    """Global coverage across ALL rows (legacy 'global' scope)."""
    if not csv_path.exists():
        return None
    try:
        import csv as _csv
        covered = missed = 0
        with csv_path.open(encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                missed += int(row[f"{metric}_MISSED"])
                covered += int(row[f"{metric}_COVERED"])
        total = covered + missed
        if total == 0:
            return None
        return 100.0 * covered / total
    except Exception:
        return None


def _condense_report(text: str, frames_per_trace: int = 6) -> str:
    """Shorten a surefire report's stack traces WITHOUT losing the root cause.

    A Spring context failure is ~150 frames, and the real reason ("row column
    count mismatch") sits in the LAST 'Caused by:' block. Cutting the report at a
    character cap kept only the top frames, so the cause never reached the log or
    the fixing phase (petclinic-rest-api PC-101, 2026-11-01). Keep every
    exception and 'Caused by:' line with its first few frames; drop the rest of
    each frame run and say how many were dropped."""
    out, kept, dropped = [], 0, 0
    for ln in text.splitlines():
        if ln.lstrip().startswith("at "):
            if kept < frames_per_trace:
                out.append(ln)
                kept += 1
            else:
                dropped += 1
            continue
        if dropped:
            out.append(f"\t... {dropped} more frame(s) omitted by harness")
            dropped = 0
        if re.match(r"^\s*\.\.\. \d+ more\s*$", ln):
            continue
        out.append(ln)
        kept = 0
    if dropped:
        out.append(f"\t... {dropped} more frame(s) omitted by harness")
    return "\n".join(out)


def _root_causes(text: str) -> list:
    """The last 'Caused by:' line of each stack trace in a report."""
    causes, last = [], None
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("Caused by:"):
            last = s
        elif "<<< ERROR!" in s or "<<< FAILURE!" in s:
            # The next failing test starts: the previous trace's cause is final.
            if last:
                causes.append(last)
            last = None
    if last:
        causes.append(last)
    return list(dict.fromkeys(causes))


def _surefire_failures(repo_root: Path, log=print, max_chars: int = 4000,
                       only_classes: set | None = None) -> str:
    """Extract the failing-test detail from surefire .txt reports.

    only_classes: when given, only the reports of these test classes (fully
    qualified) are included — used to leave out tests that already failed on
    the base branch (baseline.py).

    Module-aware via rglob, so it works for single-module and aggregator repos
    alike. Only reports that actually contain failures/errors are included, and
    the whole thing is capped so a large suite cannot flood the feedback prompt.
    """
    try:
        reports = sorted(repo_root.rglob("target/surefire-reports/*.txt"))
    except Exception:
        return ""
    chunks: list[str] = []
    for rp in reports:
        if only_classes is not None and rp.stem not in only_classes:
            continue
        try:
            text = rp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        # Surefire writes a header line like:
        #   Tests run: 5, Failures: 1, Errors: 0, Skipped: 0
        # Skip clean reports.
        if "Failures: 0, Errors: 0" in text:
            continue
        if "Tests run:" not in text:
            continue
        causes = _root_causes(text)
        head = ("ROOT CAUSE: " + " | ".join(causes) + "\n") if causes else ""
        chunks.append(f"### {rp.name}\n{head}{_condense_report(text.strip())}")
    if not chunks:
        return ""
    joined = "\n\n".join(chunks)
    if len(joined) > max_chars:
        joined = joined[:max_chars] + "\n... [truncated by harness]"
    log(f"  [harness] attached failing-test detail from {len(chunks)} surefire report(s)")
    return joined


# Gradle writes JUnit XML per test class here (one folder per test task, e.g.
# build/test-results/test/). Its console output on a red test says only "There
# were failing tests. See the report at: ..." — the assertion and stack trace
# live in these files.
_GRADLE_RESULT_GLOB = "build/test-results/*/TEST-*.xml"
_GRADLE_FAIL_MARKERS = ("there were failing tests", "build/test-results",
                        "build/reports/tests/")


def _gradle_test_failures(repo_root: Path, log=print, max_chars: int = 4000,
                          only_classes: set | None = None,
                          since: float | None = None) -> str:
    """Failing-test detail from Gradle's JUnit XML results.

    Same shape and caps as _surefire_failures: one block per failing test with
    its message and a condensed stack trace. `since` leaves out result files an
    earlier build wrote (a test_command without `clean` keeps them)."""
    import xml.etree.ElementTree as ET
    try:
        files = sorted(Path(repo_root).rglob(_GRADLE_RESULT_GLOB))
    except Exception:
        return ""
    chunks: list[str] = []
    for f in files:
        if "node_modules" in f.parts or ".harness" in f.parts:
            continue
        try:
            if since is not None and f.stat().st_mtime < since - 2:
                continue
            suite = ET.parse(str(f)).getroot()
        except Exception:
            continue
        for tc in suite.iter("testcase"):
            cls = tc.get("classname") or suite.get("name") or ""
            if only_classes is not None and cls not in only_classes:
                continue
            bad = tc.find("failure")
            if bad is None:
                bad = tc.find("error")
            if bad is None:
                continue
            kind = "FAILURE" if bad.tag == "failure" else "ERROR"
            msg = (bad.get("message") or "").strip()
            trace = (bad.text or "").strip()
            causes = _root_causes(trace)
            head = ("ROOT CAUSE: " + " | ".join(causes) + "\n") if causes else ""
            body = _condense_report(trace) if trace else msg
            if msg and msg not in body:
                body = msg + "\n" + body
            chunks.append(f"### {cls}#{tc.get('name') or ''} <<< {kind}!\n{head}{body}")
    if not chunks:
        return ""
    joined = "\n\n".join(chunks)
    if len(joined) > max_chars:
        joined = joined[:max_chars] + "\n... [truncated by harness]"
    log(f"  [harness] attached failing-test detail for {len(chunks)} test(s) "
        f"from Gradle test results")
    return joined


def _failing_test_detail(repo_root: Path, out: str, log=print,
                         only_classes: set | None = None,
                         since: float | None = None) -> tuple:
    """(label, detail) for a red build: surefire reports for Maven, JUnit XML
    results for Gradle. ('', '') when neither has anything."""
    low = (out or "").lower()
    if "surefire-reports" in low or only_classes is not None:
        d = _surefire_failures(repo_root, log=log, only_classes=only_classes)
        if d:
            return "surefire-reports", d
    if any(m in low for m in _GRADLE_FAIL_MARKERS) or only_classes is not None:
        d = _gradle_test_failures(repo_root, log=log, only_classes=only_classes,
                                  since=since)
        if d:
            return "Gradle test results", d
    return "", ""


# ---- ENVIRONMENT SIGNATURES ----
# Failures that no coding or unit_testing phase can fix, because the cause is not
# in src/main or src/test. Each group has its own remedy, printed in the halt
# message. All matching is on lower-cased output.
#
# DEPENDENCY and NETWORK/AUTH signatures are specific to Maven's resolver and
# never appear in a compile error or a red test, so they are trusted on sight.
# Observed at BCBSM (run 36233435904): an internal parent POM
# (mem-starter-parent) that only the corporate artifact repository serves.
# Before this list existed the failure was routed to 'coding' and
# 'unit_testing' as a code defect, and burned the retry budget on a problem
# neither phase could touch.
_DEPENDENCY_SIGNATURES = (
    "non-resolvable parent pom",
    "non-resolvable import pom",
    "unresolvablemodelexception",
    "could not resolve dependencies",
    "could not transfer artifact",
    "failed to read artifact descriptor",
    "or one of its dependencies could not be resolved",   # plugin resolution
    "could not find artifact",
    "was cached in the local repository, resolution will not be reattempted",
    "in offline mode",                    # library-store (offline) build: not in the store
)
_NETWORK_AUTH_SIGNATURES = (
    "unknownhostexception",
    "unknown host",
    "connection refused",
    "connect timed out",
    "connection timed out",
    "no route to host",
    "pkix path building failed",
    "unable to find valid certification path",
    "status code: 401",
    "status code: 403",
    "401 unauthorized",
    "403 forbidden",
    "not authorized",
)
# TOOLCHAIN signatures mean the build tool itself never started. Some of these
# strings are generic ("no such file or directory", "permission denied") and can
# legitimately appear in a TEST's own output, so they are only trusted when the
# build lifecycle shows no sign of having run (see _lifecycle_started).
_TOOLCHAIN_SIGNATURES = (
    "mvnw: permission denied",
    "mvnw: not found",
    "./mvnw: 1: ",                       # sh wrapper error prefix on a broken mvnw
    "permission denied",
    "no such file or directory",
    "command not found",
    "unable to access jarfile",
    "could not create the java virtual machine",
    "no java virtual machine",
    "java_home is not defined",
    "could not find or load main class",
    "mavenwrappermain",
    "no compiler is provided in this environment",
)
# FORKED TEST JVM could not start. Maven itself ran (compile done, the
# "T E S T S" banner printed), so _lifecycle_started() is true and the generic
# toolchain check above is skipped - but no test ever executed. The cause is
# the JVM or its options (e.g. an obsolete -XX flag in the surefire argLine),
# never the code, so these are trusted even after the lifecycle started.
# Observed at BCBSM: "Unrecognized VM option 'MaxPermSize=256m'" was treated
# as a code failure and looped coding/unit_testing three times.
# npm could not install packages (backlog B4): registry unreachable, a package or
# version that does not exist there, or an unresolvable peer-dependency tree.
# The code phases cannot fix any of these.
# ERESOLVE is split out: it is not a missing package but a peer-dependency
# conflict that npm 7+ refuses by default (observed at BCBSM, dx_mycoverage-ui:
# primeng@17 declares Angular 17/18 peers in an Angular 19 app). The fix is a
# flag or a dependency upgrade, not network access, so it gets its own hint.
# The build cannot find files under node_modules/ that it names by path, e.g. an
# angular.json "scripts" entry 'node_modules/mpa-js/bootstrap/bootstrap.bundle.min.js'.
# No phase can create those: they come from npm, or from files committed under
# node_modules/ (dx_mpa_responsive commits mpa-js there, and `npm ci` deletes
# node_modules/ first). Only the explicit 'node_modules/...' path form counts: a
# bare import of an uninstalled package in src/app ("Can't resolve 'some-pkg'")
# can be the code's own mistake and stays a code failure (OP018-6418, 2026-11-11).
_NODE_MODULES_PATH_RX = re.compile(r"can't resolve '(?:\./)?node_modules/((?:@[^/']+/)?[^/']+)")


# Maven names the artifacts it could not resolve as group:artifact:type[:classifier]:version,
# after one of these phrases (Maven 3.8 / 3.9 wording). Used only to tell the
# person WHAT to add to the library store and WHERE (OP018-6434, 2026-11-15:
# mem-starter-parent 4.2.7-SNAPSHOT missing from dx_Artifactory).
_MAVEN_MISSING_RX = re.compile(
    r"(?:could not find artifact|failure to find|could not transfer artifact"
    r"|following artifacts could not be resolved:)\s+"
    r"((?:[\w.\-]+:){3,4}[\w.\-]+(?:\s*\(absent\))?(?:\s*,\s*(?:[\w.\-]+:){3,4}[\w.\-]+(?:\s*\(absent\))?)*)",
    re.IGNORECASE)
_MAVEN_COORD_RX = re.compile(r"(?:[\w.\-]+:){3,4}[\w.\-]+")


def missing_maven_artifacts(output: str) -> list:
    """[(coordinates, store-relative folder)] for artifacts Maven could not resolve.

    The folder is the Maven-layout path under a library-store folder, e.g.
    com/bcbsm/mem/pom/mem-starter-parent/4.2.7-SNAPSHOT/."""
    seen, found = set(), []
    for m in _MAVEN_MISSING_RX.finditer(output or ""):
        for coord in _MAVEN_COORD_RX.findall(m.group(1)):
            parts = coord.split(":")
            group, artifact, version = parts[0], parts[1], parts[-1]
            if coord in seen:
                continue
            seen.add(coord)
            found.append((coord, f"{group.replace('.', '/')}/{artifact}/{version}/"))
    return found


def missing_node_modules_packages(output: str) -> list:
    """Package names from "Can't resolve 'node_modules/<pkg>/...'" lines."""
    seen = []
    for m in _NODE_MODULES_PATH_RX.finditer((output or "").lower()):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


_NPM_PEER_SIGNATURES = (
    "npm err! code eresolve", "npm error code eresolve",
)
_NPM_SIGNATURES = (
    "npm err! code e404", "npm error code e404",
    "npm err! code etarget", "npm error code etarget",
    "npm err! code enotfound", "npm error code enotfound",
    "npm err! code e401", "npm error code e401",
    "npm err! code e403", "npm error code e403",
)
# npx could not find the tool in the project's node_modules/ (backlog: OP014-40628,
# 2026-11-27). Without a local install, `npx tsc` downloads the unrelated npm
# package named "tsc" (tsc@2.0.4), which only prints "This is not the tsc command
# you are looking for" and exits 1. The compile check took that for a compile
# error and sent 'coding' back twice to "fix" code that was never compiled.
# With --no-install (npx --no), npm refuses instead: "npx canceled due to missing
# packages" / "could not determine executable to run". No code phase can install
# packages, so all of these are environment failures.
_NPX_TOOL_MISSING_SIGNATURES = (
    "this is not the tsc command you are looking for",
    "npx canceled due to missing packages",
    "npm error could not determine executable to run",
    "npm err! could not determine executable to run",
)
# npx is about to download a tool that is not installed locally. On its own this
# is only a warning (the download may work), so it counts only when the failed
# output names no source file, compile error or test result.
_NPX_AUTO_INSTALL_SIGNATURES = (
    "npm warn exec the following package was not found and will be installed",
    "npm warn exec the following packages were not found and will be installed",
)
# The test browser could not start (Karma) — no Chrome on the runner, or Chrome
# refused to launch. Environment, like a JVM that cannot start.
_BROWSER_START_SIGNATURES = (
    "no binary for chromeheadless",
    "no binary for chrome browser",
    "cannot start chromeheadless",
    "cannot start chrome",
    "chromeheadless have not captured",
)
_FORK_START_SIGNATURES = (
    "error occurred in starting fork",
    "unrecognized vm option",
    "could not create the java virtual machine",
)

_HINTS = {
    "angular_config": (
        "The Angular CLI rejected the build command: test_command names a\n"
        "           configuration (e.g. --configuration development) that the repo's\n"
        "           angular.json does not define for that target. No code phase can\n"
        "           fix this. Change test_command in the service's\n"
        "           .harness/config.yaml to a configuration angular.json has (or\n"
        "           drop --configuration to use the defaults), on the story branch\n"
        "           (a resume reads config from there), then resume."),
    "angular_cli": (
        "The Angular CLI stopped with an unhandled exception before building\n"
        "           (see the output tail). This is the CLI or workspace setup —\n"
        "           angular.json, the builder packages, or the command in\n"
        "           test_command — not the code the phases wrote. Fix it in the\n"
        "           repo or in .harness/config.yaml, then resume."),
    "toolchain": (
        "The build tool could not start. Check that the Maven wrapper is complete\n"
        "           (mvnw plus .mvn/wrapper/), executable, and uses LF line endings,\n"
        "           and that a JDK is on the runner. The harness workflow makes\n"
        "           mvnw executable and falls back to the runner's mvn when\n"
        "           .mvn/wrapper/ is missing — if this still fails, the wrapper\n"
        "           or JDK setup on the runner needs attention."),
    "dependency": (
        "Maven could not download a parent POM, dependency or plugin. The code\n"
        "           was never compiled, so no phase can fix this. Usually the\n"
        "           artifact lives in a private/internal repository the runner\n"
        "           cannot reach. Fix one of:\n"
        "             - give the runner a settings.xml with that repository and\n"
        "               read credentials (secrets), if it is reachable from here;\n"
        "             - run the harness on a self-hosted runner inside the network\n"
        "               that normally builds this repo;\n"
        "             - if the build runs from a library store (maven_libs_repo),\n"
        "               the artifact is missing from it. Ask whoever maintains the\n"
        "               store (BCBSM DevOps; during the PoC, add it by hand) to\n"
        "               add it in Maven layout under the store's library folder:\n"
        "               <libs-folder>/<group as folders>/<artifact>/<version>/\n"
        "               (the path of each missing artifact is listed above).\n"
        "               Check its parent POMs too - each must be in the store or\n"
        "               on Maven Central. Then resume;\n"
        "             - or, if a NEW dependency is the cause, add it by hand.\n"
        "           Then resume from the phase that halted."),
    "network_auth": (
        "Maven could not reach, or was refused by, a repository (host lookup,\n"
        "           connection, TLS certificate, or 401/403). Check the runner's\n"
        "           network access, proxy/certificate setup, and repository\n"
        "           credentials, then resume."),
    "coverage_report": (
        "The build and tests passed, but no coverage report (JaCoCo CSV or\n"
        "           Istanbul coverage-summary.json) was produced, so coverage cannot be\n"
        "           measured. New tests cannot\n"
        "           fix this. Read the coverage command output above. Common cause in\n"
        "           a multi-module repo: a bare 'jacoco:report' runs no lifecycle\n"
        "           phase, so sibling modules cannot be resolved and the goal fails.\n"
        "           Set coverage_command in the service's .harness/config.yaml to\n"
        "           include a phase (e.g. 'mvn -s $MAVEN_SETTINGS test-compile\n"
        "           jacoco:report'), then resume from unit_testing. Angular: run the\n"
        "           tests with --code-coverage and a json-summary reporter, or set\n"
        "           min_coverage: 0."),
    "coverage_class_missing": (
        "The build and tests passed and a coverage report exists, but the\n"
        "           changed class is in none of the coverage reports read, so its\n"
        "           coverage cannot be measured. New tests cannot fix this. Check\n"
        "           that the coverage command writes a report for the module that\n"
        "           holds the changed class (Gradle: every subproject with\n"
        "           build/jacoco/test.exec), or set coverage_csv in the service's\n"
        "           .harness/config.yaml to that module's report path from the repo\n"
        "           root. Then resume from unit_testing with\n"
        "           discard_code_on_resume: false."),
    "npm_peer_conflict": (
        "npm refused to install: a package's declared peer dependencies do not\n"
        "           match the versions in package.json (npm ERESOLVE). The code was\n"
        "           never compiled, so no phase can fix this. The npm output above\n"
        "           names the package and the peer range it expects. Fix one of:\n"
        "             - install the way the developers do: add --legacy-peer-deps\n"
        "               (or --force) to the npm install in test_command in\n"
        "               .harness/config.yaml on the story (base) branch;\n"
        "             - or upgrade the package to a version that supports this\n"
        "               framework version (a team decision);\n"
        "             - or commit a package-lock.json / an .npmrc with\n"
        "               legacy-peer-deps=true so CI installs like a developer.\n"
        "           Then resume."),
    "npm_install": (
        "npm could not install the packages (package or version not found, or\n"
        "           the registry could not be reached or refused access). The code\n"
        "           was never compiled, so no phase can fix this. Read the npm error\n"
        "           code above: E404/ETARGET = the package or version is not on the\n"
        "           registry in test_command (a private package needs that registry\n"
        "           and a token, e.g. via .npmrc and a secret); ENOTFOUND = registry\n"
        "           unreachable from the runner; E401/E403 = credentials missing or\n"
        "           refused. Fix it, then resume."),
    "node_modules_missing": (
        "The build names files under node_modules/ that are not on the runner\n"
        "           (see the package names in the detail line). No phase can create\n"
        "           them. Usual causes: the package is not in package.json (it is\n"
        "           committed under node_modules/, or a CI script copies it there),\n"
        "           or it comes from a private registry the runner cannot reach.\n"
        "           Note: `npm ci` deletes node_modules/ first, so it removes\n"
        "           committed packages — use `npm install` in test_command for such\n"
        "           a repo. Or set runs_build: false in .harness/config.yaml and\n"
        "           let the developer build locally. Then resume."),
    "npx_tool_missing": (
        "npx could not find the build tool (e.g. tsc, ng) in the project's\n"
        "           node_modules/, so the code was never compiled. No phase can fix\n"
        "           this. Install the packages first in the same command, e.g.\n"
        "             cd <module> && npm install ... && npx --no-install tsc ...\n"
        "           (use the same npm install as test_command). --no-install makes\n"
        "           npx fail at once instead of downloading an unrelated package of\n"
        "           the same name. Fix compile_command / test_command in\n"
        "           .harness/config.yaml on the story (base) branch — a resume\n"
        "           reads config from there — then resume."),
    "compile_unattributable": (
        "The compile check failed, but its output names no source file and no\n"
        "           compile error, so the code 'coding' wrote cannot be shown to be\n"
        "           the cause. The harness halted instead of sending 'coding' back to\n"
        "           guess. Read the tail above: usually compile_command cannot run as\n"
        "           written (packages not installed, wrong directory, wrong tool).\n"
        "           Run compile_command by hand on the story branch, fix it in\n"
        "           .harness/config.yaml there, then resume."),
    "browser": (
        "The test browser (headless Chrome) could not start, so no spec ran.\n"
        "           No phase can fix this. On a GitHub-hosted runner Chrome is\n"
        "           installed; in a container running as root use\n"
        "           --browsers=ChromeHeadlessNoSandbox in test_command. Then resume."),
    "unattributable": (
        "The build failed the same way again after a phase changed the code, and\n"
        "           the failure names no source file, no test and no compile error —\n"
        "           so the code phases cannot be what is wrong. Read the tail above,\n"
        "           fix the build environment, then resume."),
}


# Maven's [ERROR] boilerplate: says nothing about THIS failure.
_MAVEN_ERROR_NOISE = (
    "re-run maven using the -x switch",
    "to see the full stack trace",
    "for more information about the errors",
    "[help ",
)


def maven_error_summary(output: str, max_lines: int = 40) -> str:
    """Maven's own [ERROR] lines, minus boilerplate - the reason a build failed.

    The tail alone is not enough: with -e (as company pipelines run Maven) the
    last lines are a stack trace and the real message ("Failed to execute goal
    ... Formatting violations found in the following files: ...") sits above
    it, cut off. Observed in a BCBSM-style run: the fixing phase got only the
    stack trace and had to guess the cause.
    """
    keep = []
    for line in output.splitlines():
        stripped = line.strip()
        # Angular / Karma (backlog B4): TypeScript compile errors and failed specs
        # carry no [ERROR] prefix and are often far above the output tail.
        if (" - error TS" in stripped or ") FAILED" in stripped
                or stripped.endswith(" FAILED")):
            if line not in keep:
                keep.append(line)
            continue
        if not stripped.startswith("[ERROR]"):
            continue
        body = stripped[len("[ERROR]"):].strip()
        # The line that NAMES the failure ("Failed to execute goal ...",
        # "Non-resolvable parent POM ...") ends in "-> [Help 1]". Trim that
        # link and keep the line; dropping it hid the actual cause.
        cut = body.lower().rfind("-> [help")
        if cut != -1:
            body = body[:cut].rstrip()
            line = line[:line.lower().rfind("-> [help")].rstrip()
        if not body or any(n in body.lower() for n in _MAVEN_ERROR_NOISE):
            continue
        if line not in keep:
            keep.append(line)
    return "\n".join(keep[:max_lines])


# Lines of maven_error_summary() that name a build but not its cause.
_CAUSE_SKIP = ("failed to execute goal", "compilation error", "compilation failure",
               "build failure", "there are test failures", "tests run:", "failures:",
               "errors:", "please refer to", "see dump files")


def first_cause(output: str, limit: int = 180) -> str:
    """The first line of a failed build's output that says WHY it failed (a
    compiler error, a missing library, a failed test) — "" when none is found.
    Workspace paths are shortened to the file name."""
    lines = [re.sub(r"^\[ERROR\]\s*", "", ln.strip())
             for ln in maven_error_summary(output or "").splitlines()]
    lines = [ln for ln in lines if ln]
    pick = next((ln for ln in lines
                 if not any(s in ln.lower() for s in _CAUSE_SKIP)), "")
    if not pick:
        # Only the "Failed to execute goal ...: <reason>" line is left: keep
        # the reason after the plugin coordinates.
        goal = next((ln for ln in lines if ln.lower().startswith("failed to execute goal")), "")
        pick = goal.split(": ", 1)[1].strip() if ": " in goal else ""
    pick = re.sub(r"(?:[A-Za-z]:)?[/\\][^\s:\[\]]*[/\\]([^/\\\s:\[\]]+)", r"\1", pick)
    pick = re.sub(r"\s+", " ", pick).strip()
    return pick if len(pick) <= limit else pick[:limit - 3].rstrip() + "..."


def with_cause(summary: str, output: str) -> str:
    """`summary`, followed by the first cause found in the build output."""
    cause = first_cause(output)
    return f"{summary} — {cause}" if cause else summary


def _lifecycle_started(low: str) -> bool:
    """True when Maven clearly got far enough to build or test something.

    Used to keep generic launcher strings ("no such file or directory") from
    misclassifying a test that failed on a missing file as an environment fault.
    """
    return ("tests run:" in low
            or "compilation error" in low
            or "compilation failure" in low
            or "t e s t s" in low
            # Karma / Angular (backlog B4)
            or "executed " in low and " of " in low and ("success" in low or "failed" in low)
            or " - error ts" in low
            # Gradle: "46 tests completed, 2 failed" / "There were failing tests"
            or ("tests completed" in low and "failed" in low)
            or "there were failing tests" in low)


def classify_environment_failure(exit_code: int, output: str) -> str | None:
    """Return the environment reason when the build failed for a cause no code
    phase can fix, else None.

    Order matters: dependency and network/auth signatures are specific and win;
    generic toolchain strings only count when the lifecycle never started.
    """
    low = (output or "").lower()
    # Angular CLI exits 127 on its own "An unhandled exception occurred", which
    # is NOT "command not found": the CLI started and rejected the command or the
    # workspace. Checked before the 126/127 rule, which would blame the Maven
    # wrapper (petclinic-angular-demo PC-102, 2026-11-02: --configuration
    # development on an angular.json that defines only 'production').
    if "an unhandled exception occurred" in low:
        if "is not set in the workspace" in low:
            return "angular_config"
        return "angular_cli"
    # npx ran a tool that is not installed in the project (see the signatures).
    # Before the 126/127 rule, whose hint is about the Maven wrapper.
    if any(s in low for s in _NPX_TOOL_MISSING_SIGNATURES):
        return "npx_tool_missing"
    if (any(s in low for s in _NPX_AUTO_INSTALL_SIGNATURES)
            and not is_code_attributable(output)):
        return "npx_tool_missing"
    # 126 = found but not executable (e.g. ./mvnw without the +x bit).
    # 127 = command not found (missing wrapper / mvn not on PATH).
    if exit_code in (126, 127):
        return "toolchain"
    if any(s in low for s in _DEPENDENCY_SIGNATURES):
        return "dependency"
    if any(s in low for s in _FORK_START_SIGNATURES):
        return "toolchain"
    if any(s in low for s in _NPM_PEER_SIGNATURES):
        return "npm_peer_conflict"
    if _NODE_MODULES_PATH_RX.search(low):
        return "node_modules_missing"
    if any(s in low for s in _NPM_SIGNATURES):
        return "npm_install"
    if any(s in low for s in _BROWSER_START_SIGNATURES):
        return "browser"
    if any(s in low for s in _NETWORK_AUTH_SIGNATURES) and not _lifecycle_started(low):
        return "network_auth"
    if any(s in low for s in _TOOLCHAIN_SIGNATURES) and not _lifecycle_started(low):
        return "toolchain"
    return None


def environment_hint(reason: str | None) -> str:
    return _HINTS.get(reason or "", "")


def is_code_attributable(output: str) -> bool:
    """True when a failed build points at code the phases own: a source path, a
    compile error, or a test result. A failure with none of these cannot be fixed
    by editing src/main or src/test — used by the state machine to stop repeating
    loopbacks against an unrecognised environment fault."""
    low = (output or "").lower()
    return (_lifecycle_started(low)
            or "/src/main/" in low or "\\src\\main\\" in low
            or "/src/test/" in low or "\\src\\test\\" in low
            or ".java:[" in low
            # Angular / TypeScript (backlog B4)
            or "src/app/" in low or "src\\app\\" in low
            or " - error ts" in low)


def _is_environment_failure(exit_code: int, output: str) -> bool:
    """Backward-compatible boolean wrapper around classify_environment_failure."""
    return classify_environment_failure(exit_code, output) is not None


# ---------------------------------------------------------------- B8: scoped tests
# test_scope: changed (frontend). The repo's existing specs may be out of date
# and not compile; Karma cannot itemise results per test, so one broken old spec
# fails every run. Instead the gate runs only the spec files this run wrote or
# changed, passed to `ng test` as --include=<file>.
_OFF_WORDS = {"off", "none", "false", "no", "skip"}


def run_spec_files(repo_root: Path) -> list:
    """Spec files this run wrote or changed: against the base branch when known
    (includes work committed on harness-wip by an earlier run), otherwise the
    working tree against HEAD. Untracked files count. Deleted files do not."""
    import handoff as _HO
    repo_root = Path(repo_root)
    files = []
    try:
        base = _HO.base_ref_from_env()
        files = _HO.changed_files(repo_root, base) if base else []
    except Exception:
        files = []
    if not files:
        for args in (["diff", "--name-only", "--diff-filter=ACMRT", "HEAD"],
                     ["ls-files", "--others", "--exclude-standard"]):
            try:
                r = subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True,
                                   text=True, timeout=60)
                if r.returncode == 0:
                    files += [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            except Exception:
                pass
    out = set()
    for f in files:
        f = f.replace("\\", "/")
        if (f.endswith(".spec.ts") and "node_modules/" not in f
                and not f.startswith((".harness/", ".github/"))
                and (repo_root / f).is_file()):
            out.add(f)
    return sorted(out)


def _strip_module(spec: str, cmd: str, module: str) -> str:
    """A test_command that first does `cd <module>` runs ng test inside it, so
    the --include paths must be relative to that folder."""
    m = (module or "").strip().strip("/")
    if m and re.search(r"\bcd\s+\.?/?" + re.escape(m) + r"/?(\s|&|;|$)", cmd) \
            and spec.startswith(m + "/"):
        return spec[len(m) + 1:]
    return spec


def scoped_test_command(cfg, specs: list) -> str:
    """test_command with an --include for each spec file. {spec_files} in the
    command marks where the list goes; otherwise it is appended to the last
    command, after ' -- ' when that command is an npm/yarn/pnpm test script."""
    import shlex
    raw = (getattr(cfg, "test_command", "") or "").rstrip()
    module = getattr(cfg, "target_module", "") or ""
    inc = " ".join("--include=" + shlex.quote(_strip_module(f, raw, module)) for f in specs)
    if "{spec_files}" in raw:
        return raw.replace("{spec_files}", inc)
    last = re.split(r"&&|\|\||;", raw)[-1]
    if re.search(r"\bng\s+test\b", last):
        return f"{raw} {inc}"
    if re.search(r"\b(npm|pnpm|yarn)\s+(run\s+)?test\b", last):
        sep = " " if re.search(r"(^|\s)--(\s|$)", last) else " -- "
        return f"{raw}{sep}{inc}"
    return f"{raw} {inc}"


SCOPED_TESTS_NOTE = (
    "\nWHICH TESTS RUN (test_scope: changed): the harness runs ONLY the spec files you "
    "write or change in this run, with ng test --include. The repo's other spec files "
    "are NOT run and many of them are out of date. So: (1) put every test for this "
    "change in a spec file you write or change now; (2) if you extend an existing spec "
    "file, you own all of it — it will be compiled and run, so bring anything stale in "
    "it up to date with the current code (imports, renamed or removed members, removed "
    "Angular testing APIs such as 'async' -> 'waitForAsync'); (3) a spec file that "
    "imports another stale spec or helper is run too, so prefer self-contained specs.\n")


def scoped_tests_note(cfg) -> str:
    """Prompt text for the test-writing phase when test_scope is 'changed'."""
    try:
        return SCOPED_TESTS_NOTE if cfg is not None and cfg.scoped_tests() else ""
    except Exception:
        return ""


def _no_spec_gap(cfg, changed_files) -> str:
    """When no spec file ran: the reason the gate must fail, or '' when it may
    pass. Production TypeScript changed and a coverage bar is set => there is
    no test evidence for the change."""
    if not (getattr(cfg, "min_coverage", 0) or 0) > 0:
        return ""
    ts = [f for f in (changed_files or []) if str(f).endswith(".ts")
          and not str(f).endswith(".spec.ts")]
    if not ts:
        return ""
    return (f"No spec file was written or changed for the changed code ({', '.join(ts[:8])}"
            f"{' ...' if len(ts) > 8 else ''}), so no test ran and coverage cannot be "
            f"measured (test_scope: changed runs only this run's spec files). Write "
            f"<name>.spec.ts next to each changed file.")


def run_validation(repo_root: Path, harness_dir: Path, log=print,
                   changed_files: list | None = None,
                   known_failing: list | None = None,
                   baseline: bool = False,
                   compile_command: str | None = None,
                   config_override=None) -> ValidationResult:
    """Run the repo's test command and judge the result.

    known_failing: tests that already failed on the base branch (baseline.py).
        When given, Maven is told not to stop on test failures and the result
        is judged per test: only a failing test that is NOT on the list fails
        the gate.
    baseline: this is the baseline check itself — the untouched base code. No
        formatting step and no coverage gate; the failing tests are returned.
    compile_command: run THIS command instead of the test command — the compile
        check after coding (compile_check.py). No formatting step, no coverage
        gate; the same environment-failure classification applies.
    config_override: an already-loaded HarnessConfig to use instead of loading
        .harness/config.yaml — unit-test mode passes one with its own coverage
        target and metric applied (unit_test_mode.apply_overrides).
    """
    cfg = config_override if config_override is not None else HarnessConfig.load(harness_dir)
    # Per-test judgement needs Maven to run every module even when tests fail.
    _tolerant = baseline or bool(known_failing)
    _build_env = None
    if _tolerant:
        import baseline as _BL
        _build_env = _BL.tolerant_env()
    import time as _time
    _started = _time.time()

    # ---- DETERMINISTIC PRE-STEP: normalize formatting ----
    # The harness applies the project's required format (spring-javaformat) before
    # validating. This is a fixed, known goal run by trusted harness code — not the
    # agent, and not arbitrary execution. It turns a mechanical "format violation"
    # into a non-issue so validation tests true correctness, not whitespace.
    if cfg.pre_validation_command and not (baseline or compile_command):
        log(f"  [harness] formatting: {cfg.pre_validation_command}")
        try:
            fmt = subprocess.run(
                cfg.pre_validation_command,
                cwd=str(repo_root), shell=True, capture_output=True,
                text=True, timeout=cfg.test_timeout,
            )
            if fmt.returncode == 0:
                log("  [harness] formatting applied (or already clean)")
            else:
                # Distinguish "this repo has no formatter configured" from "the
                # formatter ran and failed". The first is benign and extremely
                # common — the sample repo has no spring-javaformat plugin, so
                # every run logged "formatting step returned exit 1", which reads
                # like a failure to anyone new and sent joiners hunting a
                # non-problem. The second is worth seeing.
                _out = (fmt.stdout or "") + (fmt.stderr or "")
                _missing = (
                    "No plugin found for prefix" in _out
                    or "Could not find goal" in _out
                    or "does not exist or no valid version" in _out
                    or "Unknown lifecycle phase" in _out
                )
                if _missing:
                    log("  [harness] formatting skipped — no formatter plugin "
                        "configured in this repo (this is fine)")
                    log('             set pre_validation_command: "" in '
                        '.harness/config.yaml to silence this')
                else:
                    # Non-fatal: log and continue; validation will catch real problems.
                    log(f"  [harness] formatting step returned exit {fmt.returncode} "
                        f"(continuing)")
                    _tail = "\n".join(_out.strip().splitlines()[-5:])
                    if _tail:
                        log(f"             {_tail}")
        except Exception as e:
            log(f"  [harness] formatting step error: {type(e).__name__}: {e} (continuing)")

    cmd = compile_command or cfg.resolved_test_command()
    # ---- B8: run only this run's spec files (test_scope: changed) ----
    _no_specs = False
    if not compile_command and not baseline and getattr(cfg, "scoped_tests", lambda: False)():
        _specs = run_spec_files(repo_root)
        if _specs:
            cmd = scoped_test_command(cfg, _specs)
            log(f"  [harness] test_scope: changed — running only the {len(_specs)} spec "
                f"file(s) this run wrote or changed: {', '.join(_specs[:10])}"
                f"{' ...' if len(_specs) > 10 else ''}")
        else:
            _no_specs = True
            _build = (getattr(cfg, "compile_command", "") or "").strip()
            _gap = _no_spec_gap(cfg, changed_files)
            if _build and _build.lower() not in _OFF_WORDS and not _gap:
                cmd = _build
                log("  [harness] test_scope: changed — no spec file was written or changed "
                    "in this run; building only (compile_command)")
            else:
                if _gap:
                    log("  ! NO TESTS FOR THE CHANGE: " + _gap)
                    return ValidationResult(False, 0, "NO TESTS FOR THE CHANGE", _gap,
                                            failure_kind="coverage",
                                            coverage_target=cfg.min_coverage)
                log("  [harness] test_scope: changed — no spec file was written or changed "
                    "in this run and no compile_command is set; nothing to run")
                return ValidationResult(True, 0, "NO TESTS RUN — no spec file changed", "")
    _what = ("baseline build" if baseline
             else "compile check" if compile_command else "validation")
    log(f"  [harness] running {_what}: {cmd}")
    log(f"  [harness] cwd: {repo_root}")
    log(f"  [harness] build output is collected and shown when the command ends "
        f"(time limit {cfg.test_timeout}s) ...")
    if _tolerant:
        log(f"  [harness] test failures do not stop the build ({_BL.IGNORE_FLAG}); "
            "results are read per test from the surefire reports")

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            shell=True,                # needed for mvnw.cmd on Windows
            capture_output=True,
            text=True,
            timeout=cfg.test_timeout,
            env=_build_env,
        )
    except subprocess.TimeoutExpired:
        return ValidationResult(False, -1, "TIMEOUT", f"test run exceeded {cfg.test_timeout}s")
    except Exception as e:
        return ValidationResult(False, -2, f"ERROR: {type(e).__name__}: {e}", "")

    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    # Strip terminal colour codes (Angular CLI / Karma colour their output even
    # when piped); they break error parsing and clutter the log.
    out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out)
    tail = "\n".join(out.splitlines()[-25:])  # last lines hold the BUILD result
    # Put Maven's actual error lines first: the tail can be all stack trace.
    if proc.returncode != 0:
        errors = maven_error_summary(out)
        if errors and errors not in tail:
            tail = "--- MAVEN ERRORS ---\n" + errors + "\n\n--- OUTPUT TAIL ---\n" + tail

    # Maven's tail on a TEST failure says only "See .../surefire-reports for the
    # individual test results" — the actual failing test, assertion and stack trace
    # live in files on disk. Without them the loopback feedback carries no
    # diagnosis, so the fixing phase is reduced to guessing: in run 31257053514 it
    # burned every retry speculating (e.g. "switching to @Slf4j avoids missing
    # Log4j classes at test runtime") because it never saw the actual error.
    # Pull the failure detail out of the reports and attach it to the feedback.
    # Gradle: the same detail is in build/test-results/*/TEST-*.xml.
    if proc.returncode != 0:
        _src, detail = _failing_test_detail(repo_root, out, log=log, since=_started)
        if detail:
            tail = tail + f"\n\n--- FAILING TEST DETAIL (from {_src}) ---\n" + detail

    passed = proc.returncode == 0

    # ---- PER-TEST JUDGEMENT (baseline.py) ----
    # The build ran with test failures ignored, so exit 0 only says that
    # everything compiled. Read the failing tests from this build's reports.
    _failing_now, _tests_seen, _new, _tolerated = [], 0, [], []
    if _tolerant:
        _failing_now, _tests_seen = _BL.read_test_results(repo_root, since=_started)
        if not baseline:
            _new, _tolerated = _BL.split_new(_failing_now, known_failing or [])
        if passed and _new:
            # Tests that pass on the base branch (or are new) fail now.
            passed = False
            tail = _BL.failure_lines(_new, len(_tolerated), _tests_seen)
            _src, _detail = _failing_test_detail(
                repo_root, out, log=log,
                only_classes={_BL.class_of(t) for t in _new}, since=_started)
            if _detail:
                tail += f"\n\n--- FAILING TEST DETAIL (from {_src}) ---\n" + _detail
            log(f"  ! {len(_new)} test(s) fail that do not fail on the base branch; "
                f"{len(_tolerated)} already-failing test(s) ignored")
        elif passed and _tolerated:
            log(f"  [harness] {len(_tolerated)} failing test(s) already fail on the base "
                f"branch and are ignored; no other test fails")
    failure_kind = None if passed else "test"

    # ---- ENVIRONMENT FAILURE: the build never ran ----
    # exit 126/127 or a launcher error means the tool could not start — the wrapper
    # isn't executable, isn't found, or the JVM couldn't launch. No code or test
    # phase can fix this, so mark it distinctly; the state machine halts on it
    # instead of looping coding/unit_testing against an unfixable error.
    _env = (None if (passed or proc.returncode == 0)
            else classify_environment_failure(proc.returncode, out))
    if _env:
        failure_kind = "environment"
        _labels = {
            "toolchain": "build tool could not start",
            "dependency": "a parent POM, dependency or plugin could not be resolved",
            "network_auth": "a repository could not be reached or refused access",
            "npm_peer_conflict": "npm peer-dependency conflict (ERESOLVE) — packages were not installed",
            "npm_install": "npm could not install the packages",
            "browser": "the test browser (headless Chrome) could not start",
            "angular_config": "the Angular build configuration in test_command is not defined in angular.json",
            "angular_cli": "the Angular CLI stopped with an unhandled exception",
            "node_modules_missing": "files under node_modules/ are missing on the runner",
            "npx_tool_missing": "npx could not find the tool in node_modules/ (packages not installed)",
        }
        summary = (f"ENVIRONMENT FAILURE (exit {proc.returncode}) — "
                   f"{_labels.get(_env, 'build did not run')}")
        if _env == "node_modules_missing":
            _pk = missing_node_modules_packages(out)
            if _pk:
                summary += f": {', '.join(_pk[:8])}"
        _missing = missing_maven_artifacts(out) if _env == "dependency" else []
        if _missing:
            summary += f": {', '.join(c for c, _ in _missing[:8])}"
        log(f"  ! {summary}")
        _hint = environment_hint(_env)
        if _missing:
            _hint = ("Missing artifact(s) and the library-store folder each belongs in:\n"
                     + "".join(f"             - {c}\n               -> <libs-folder>/{f}\n"
                               for c, f in _missing[:8])
                     + "           " + _hint)
        for _coord, _folder in _missing[:8]:
            log(f"    missing: {_coord}  ->  store folder <libs-folder>/{_folder}")
        log("    This is an environment problem, not a code problem — no phase "
            "can fix it, so the harness will halt instead of looping.")
        report = harness_dir / "validation-report.txt"
        try:
            report.write_text(
                f"command: {cmd}\nexit_code: {proc.returncode}\n"
                f"summary: {summary}\nenvironment_reason: {_env}\n\n--- tail ---\n"
                + tail.replace("http://", "hxxp://") + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass
        return ValidationResult(
            False, proc.returncode, summary, tail, failure_kind="environment",
            env_reason=_env, env_hint=_hint,
        )

    # Maven prints BUILD SUCCESS / BUILD FAILURE; use exit code as source of truth,
    # the text scan is only for a friendlier summary line.
    if "BUILD SUCCESS" in out:
        summary = "BUILD SUCCESS"
    elif "BUILD FAILURE" in out:
        summary = with_cause("BUILD FAILURE", out)
    else:
        summary = f"exit {proc.returncode}"
    if _new and proc.returncode == 0:
        summary = (f"TESTS FAILED — {len(_new)} failing test(s) that do not fail on "
                   f"the base branch")
    elif baseline and passed and _failing_now:
        summary = f"BUILD OK — {len(_failing_now)} test(s) fail on the base code"
    elif passed and _tolerated:
        summary += f" ({len(_tolerated)} test(s) already failing on the base ignored)"

    # ---- COVERAGE GATE (only if tests passed and a threshold is set) ----
    coverage_note = ""
    cov_pct = None
    cov_covered = cov_missed = 0
    cov_measured: list = []
    if baseline or compile_command:
        pass          # these checks measure nothing: no coverage gate
    elif _no_specs:
        pass          # build only (B8): no spec ran, nothing to measure
    elif passed and cfg.min_coverage > 0 and cfg.resolved_coverage_format() == "istanbul":
        # ---- ISTANBUL (Karma / Jest json-summary) — frontend, backlog B5 ----
        # The report is normally written by the TEST command itself (e.g.
        # ng test --code-coverage with a json-summary reporter); a separate
        # coverage_command runs only if one is configured.
        cov_out, cov_rc = "", None
        if (cfg.coverage_command or "").strip():
            log(f"  [harness] coverage: {cfg.coverage_command}")
            try:
                _cov = subprocess.run(cfg.coverage_command, cwd=str(repo_root), shell=True,
                                      capture_output=True, text=True, timeout=cfg.test_timeout,
                                      env=_build_env)
                cov_rc = _cov.returncode
                cov_out = (_cov.stdout or "") + "\n" + (_cov.stderr or "")
            except Exception as e:
                log(f"  [harness] coverage command error: {e}")
        summary_path = _find_istanbul_summary(repo_root, cfg.coverage_json)
        if summary_path is None:
            detail = (
                "No Istanbul coverage-summary.json was found "
                f"({cfg.coverage_json or 'searched coverage/**'}). The test command must "
                "write one: run the tests with coverage on and a 'json-summary' reporter "
                "(for Angular/Karma: ng test --code-coverage --karma-config="
                "$HARNESS_KARMA_CONFIG uses the engine's karma.harness.conf.js), or set "
                "min_coverage: 0 to turn the gate off."
                + (f"\ncoverage command: {cfg.coverage_command} (exit {cov_rc})\n"
                   + "\n".join(cov_out.strip().splitlines()[-20:]) if cov_out else ""))
            log("  ! COVERAGE REPORT MISSING: " + detail)
            return ValidationResult(
                False, proc.returncode, "COVERAGE REPORT MISSING",
                tail + "\n\n" + detail,
                failure_kind="environment",
                env_reason="coverage_report",
                env_hint=environment_hint("coverage_report"),
            )
        try:
            log(f"  [harness] coverage report: {summary_path.relative_to(repo_root)}")
        except Exception:
            log(f"  [harness] coverage report: {summary_path}")
        log(f"  [harness] coverage scope: changed files = "
            f"{changed_files if changed_files else '(none recorded)'}")
        cov_pct, cov_covered, cov_missed, cov_measured = _parse_istanbul(
            summary_path, cfg.coverage_metric, changed_files or [],
            # Istanbul's summary has no per-line data: changed_lines is measured
            # per changed file here (JaCoCo only).
            "changed" if cfg.coverage_scope in ("changed", "changed_lines")
            else cfg.coverage_scope)
        scope_lbl = ("changed-file" if cfg.coverage_scope in ("changed", "changed_lines")
                     else "global")
        if cov_pct is None:
            passed = False
            failure_kind = "coverage"
            summary = "COVERAGE UNREADABLE"
            coverage_note = (f"Could not measure {cfg.coverage_metric} coverage for the "
                             f"changed file(s) {changed_files or '[]'} in {summary_path.name}.")
            log("  ! " + coverage_note)
        elif cov_pct < cfg.min_coverage:
            passed = False
            failure_kind = "coverage"
            summary = f"COVERAGE {cov_pct:.1f}% < {cfg.min_coverage:.1f}% ({scope_lbl})"
            coverage_note = (
                f"{scope_lbl} {cfg.coverage_metric} coverage {cov_pct:.1f}% is below the "
                f"required {cfg.min_coverage:.1f}% (covered={cov_covered}, missed={cov_missed}; "
                f"measured: {', '.join(cov_measured) if cov_measured else 'n/a'})")
            log("  ! " + coverage_note)
        else:
            coverage_note = (f"{scope_lbl} {cfg.coverage_metric} coverage {cov_pct:.1f}% "
                             f"(>= {cfg.min_coverage:.1f}%)")
            log(f"  [harness] {coverage_note}")
    elif passed and cfg.min_coverage > 0:
        log(f"  [harness] coverage: {cfg.coverage_command}")
        cov_out = ""
        cov_rc = None
        try:
            _cov = subprocess.run(cfg.coverage_command, cwd=str(repo_root), shell=True,
                                  capture_output=True, text=True, timeout=cfg.test_timeout,
                                  env=_build_env)
            cov_rc = _cov.returncode
            cov_out = (_cov.stdout or "") + "\n" + (_cov.stderr or "")
        except Exception as e:
            log(f"  [harness] coverage command error: {e} (continuing to parse if report exists)")

        # Locate the JaCoCo CSV module-aware. `coverage_csv` is configured
        # MODULE-relative (target/site/jacoco/...), which equals the repo root only
        # in a single-module repo. In an aggregator repo the report lives under
        # <app-module>/, so joining it to repo_root finds nothing and the gate
        # reports "unmeasurable" while the tests are actually green.
        csv_path = cfg.resolved_coverage_csv(repo_root)
        if csv_path is None:
            # NO REPORT ANYWHERE. Tests are green, so this is the coverage
            # TOOLING, not missing tests: looping to unit_testing "to add tests"
            # cannot make a report appear. Observed at BCBSM: two coverage
            # loopbacks (~3M tokens) on green tests because a bare
            # `jacoco:report` wrote nothing - and its output was discarded, so
            # nobody could see why. Halt as an environment failure and show it.
            cov_errors = maven_error_summary(cov_out)
            cov_tail = "\n".join(cov_out.strip().splitlines()[-20:])
            detail = (f"coverage command: {cfg.coverage_command} (exit {cov_rc})\n"
                      + ("--- coverage MAVEN ERRORS ---\n" + cov_errors + "\n" if cov_errors else "")
                      + "--- coverage output tail ---\n" + cov_tail)
            log(f"  ! COVERAGE REPORT MISSING: no {Path(cfg.coverage_csv).name} found after "
                f"'{cfg.coverage_command}' (exit {cov_rc})")
            log("  --- coverage command output ---\n" + detail)
            return ValidationResult(
                False, proc.returncode, "COVERAGE REPORT MISSING",
                tail + "\n\n" + detail,
                failure_kind="environment",
                env_reason="coverage_report",
                env_hint=environment_hint("coverage_report"),
            )
        else:
            try:
                log(f"  [harness] coverage report: {csv_path.relative_to(repo_root)}")
            except Exception:
                log(f"  [harness] coverage report: {csv_path}")
        _lines_done = False
        if cfg.coverage_scope == "changed_lines":
            # Coverage of only the lines this run changed (JaCoCo XML).
            try:
                _csvs_l = cfg.coverage_csv_candidates(repo_root) or [csv_path]
            except Exception:
                _csvs_l = [csv_path]
            (cov_pct, cov_covered, cov_missed, cov_measured,
             _lnote) = _parse_changed_lines_coverage(
                _jacoco_xml_candidates(_csvs_l), cfg.coverage_metric, repo_root,
                changed_files or [])
            if cov_pct is not None:
                _lines_done = True
                log(f"  [harness] coverage scope: changed lines — "
                    f"{'; '.join(cov_measured)}")
            else:
                log(f"  ! changed-lines coverage not measurable ({_lnote}) — "
                    f"falling back to changed-class coverage")
        if _lines_done:
            pass
        elif cfg.coverage_scope in ("changed", "changed_lines"):
            # PER-CHANGE coverage: only the classes the coding phase wrote this run.
            log(f"  [harness] coverage scope: changed classes = "
                f"{changed_files if changed_files else '(none recorded)'}")
            # A multi-module build writes one report per module and the changed
            # class is in only one of them: read them all (OP014-41576).
            try:
                _csvs = cfg.coverage_csv_candidates(repo_root) or [csv_path]
            except Exception:
                _csvs = [csv_path]
            (cov_pct, cov_covered, cov_missed, cov_measured,
             cov_missing, cov_used) = _parse_changed_coverage_multi(
                _csvs, cfg.coverage_metric, changed_files or [])
            if len(_csvs) > 1:
                def _rel(p):
                    try:
                        return str(Path(p).relative_to(repo_root))
                    except Exception:
                        return str(p)
                log(f"  [harness] coverage reports read: {len(_csvs)}; changed classes found in: "
                    f"{', '.join(_rel(p) for p in cov_used) or 'none'}")
            if cov_pct is not None and cov_missing:
                log(f"  ! changed class(es) in no coverage report, not counted: "
                    f"{', '.join(cov_missing)}")
            if cov_pct is None and cov_missing:
                # The report exists and the tests are green, but no report has the
                # changed class: coverage TOOLING, not missing tests. Looping to
                # unit_testing "to add tests" cannot fix it - OP014-41576 spent
                # three unit_testing runs this way and halted on PHASE_RUN_CAP.
                reports = "\n".join(f"  - {_p}" for _p in _csvs)
                detail = (f"Changed class(es) not in any coverage report: "
                          f"{', '.join(cov_missing)}\nReports read:\n{reports}\n"
                          f"coverage command: {cfg.coverage_command} (exit {cov_rc})")
                log(f"  ! COVERAGE REPORT WITHOUT THE CHANGED CLASS: {', '.join(cov_missing)} "
                    f"is in none of the {len(_csvs)} coverage report(s) read")
                log("  --- coverage detail ---\n" + detail)
                return ValidationResult(
                    False, proc.returncode, "COVERAGE REPORT WITHOUT CHANGED CLASS",
                    tail + "\n\n" + detail,
                    failure_kind="environment",
                    env_reason="coverage_class_missing",
                    env_hint=environment_hint("coverage_class_missing"),
                )
        else:
            cov_pct = _parse_coverage(csv_path, cfg.coverage_metric)

        if cov_pct is None:
            # Can't measure -> treat as a gate failure (don't silently pass). For
            # "changed" scope this also fires when none of the changed classes
            # appear in the report (misconfigured JaCoCo, or no changed source).
            passed = False
            failure_kind = "coverage"
            summary = "COVERAGE UNREADABLE"
            if cfg.coverage_scope in ("changed", "changed_lines"):
                coverage_note = (
                    f"Could not measure {cfg.coverage_metric} coverage for the changed "
                    f"class(es) {changed_files or '[]'} from {cfg.coverage_csv}. "
                    f"Check that JaCoCo (jacoco-maven-plugin) is configured and that the "
                    f"changed files are main source.")
            else:
                coverage_note = f"Could not read {cfg.coverage_metric} coverage from {cfg.coverage_csv}"
            log("  ! " + coverage_note)
        elif cov_pct < cfg.min_coverage:
            passed = False
            failure_kind = "coverage"
            scope_lbl = ("changed-lines" if _lines_done else
                         "changed-class" if cfg.coverage_scope in ("changed", "changed_lines")
                         else "global")
            summary = f"COVERAGE {cov_pct:.1f}% < {cfg.min_coverage:.1f}% ({scope_lbl})"
            coverage_note = (
                f"{scope_lbl} {cfg.coverage_metric} coverage {cov_pct:.1f}% is below the "
                f"required {cfg.min_coverage:.1f}% "
                f"(covered={cov_covered}, missed={cov_missed}; "
                f"measured: {', '.join(cov_measured) if cov_measured else 'n/a'})")
            log("  ! " + coverage_note)
        else:
            scope_lbl = ("changed-lines" if _lines_done else
                         "changed-class" if cfg.coverage_scope in ("changed", "changed_lines")
                         else "global")
            coverage_note = (f"{scope_lbl} {cfg.coverage_metric} coverage {cov_pct:.1f}% "
                             f"(>= {cfg.min_coverage:.1f}%)")
            log(f"  [harness] {coverage_note}")

    # Write a validation report into the workspace (auditable artifact).
    # NOTE: petclinic's nohttp checkstyle scans the whole tree including .harness/,
    # and would flag any literal http:// URL we capture from Maven output. Neutralize
    # such URLs in the persisted report so our own audit file can't fail the build.
    report = harness_dir / "validation-report.txt"
    safe_tail = tail.replace("http://", "hxxp://")
    cov_line = f"coverage: {coverage_note}\n" if coverage_note else ""
    try:
        report.write_text(
            f"command: {cmd}\nexit_code: {proc.returncode}\nsummary: {summary}\n{cov_line}\n--- tail ---\n{safe_tail}\n",
            encoding="utf-8",
        )
    except Exception:
        pass

    final_tail = tail if not coverage_note else (tail + "\n\nCOVERAGE: " + coverage_note)
    return ValidationResult(
        passed, proc.returncode, summary, final_tail,
        failure_kind=failure_kind,
        coverage_pct=cov_pct,
        coverage_target=(cfg.min_coverage if cfg.min_coverage > 0 else None),
        coverage_classes=cov_measured,
        coverage_covered=cov_covered,
        coverage_missed=cov_missed,
        failing_tests=_failing_now,
        tolerated_tests=_tolerated,
        tests_seen=_tests_seen,
    )
