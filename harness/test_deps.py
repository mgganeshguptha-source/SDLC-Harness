"""
test_deps.py — the test libraries a JVM module declares, for the unit_testing prompt.

WHY
The unit_testing agent may not run the build (shell is denied), and a module
with no tests yet gives it nothing to copy conventions from. It then guesses
the test classpath: in BCBSM Unit_Test (2026-12-09) it used AssertJ, then
MockitoExtension (mockito-junit-jupiter); neither was on mpa-common's test
classpath, and two of three attempts were spent on compile errors. This module
reads the build files that apply to the code under test and lists what they
declare for tests, so the prompt can say "use only these".

WHAT IT READS
For each production file under test, every build file from its folder up to the
repo root: build.gradle, build.gradle.kts, pom.xml. Gradle: test configurations
(testImplementation, testCompileOnly, testRuntimeOnly, testAnnotationProcessor,
and the old testCompile / testRuntime), plus any line naming
spring-boot-starter-test. Maven: <dependency> blocks with <scope>test</scope>.
Lines are shown as written, so version-catalog aliases (libs.x) stay visible.

LIMITS
Dependencies added by convention plugins (buildSrc, included builds), a
Maven parent POM outside the repo, or a BOM are not seen. The prompt says so.
Read-only; never raises.
"""
from __future__ import annotations

import re
from pathlib import Path

BUILD_FILES = ("build.gradle", "build.gradle.kts", "pom.xml")
_JVM_EXT = (".java", ".kt")
_BLOCK_CAP = 3500

_GRADLE_TEST_CONF = re.compile(
    r"^\s*(testImplementation|testCompileOnly|testRuntimeOnly|"
    r"testAnnotationProcessor|testCompile|testRuntime)\b")
_MAVEN_DEP = re.compile(r"<dependency>(.*?)</dependency>", re.S)


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}>\s*([^<]*?)\s*</{name}>", block)
    return m.group(1) if m else ""


def build_files_for(repo_root, rel_files) -> list:
    """Build files that apply to these files, nearest first, each once."""
    root = Path(repo_root).resolve()
    out: list = []
    for rel in rel_files or []:
        if not str(rel).endswith(_JVM_EXT):
            continue
        d = (root / rel).parent
        try:
            d = d.resolve()
        except Exception:
            continue
        while True:
            for name in BUILD_FILES:
                f = d / name
                if f.is_file() and f not in out:
                    out.append(f)
            if d == root or root not in d.parents:
                break
            d = d.parent
    return out


def gradle_test_lines(text: str) -> list:
    out = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith("//"):
            continue
        if _GRADLE_TEST_CONF.match(ln) or "spring-boot-starter-test" in s:
            if s not in out:
                out.append(s)
    return out


def maven_test_deps(text: str) -> list:
    text = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    out = []
    for block in _MAVEN_DEP.findall(text):
        if _tag(block, "scope").lower() != "test":
            continue
        ga = f"{_tag(block, 'groupId')}:{_tag(block, 'artifactId')}"
        v = _tag(block, "version")
        item = f"{ga}:{v}" if v else ga
        if item not in out:
            out.append(item)
    return out


def declared(repo_root, rel_files) -> list:
    """[(repo-relative build file, [declared test deps])], nearest first."""
    root = Path(repo_root).resolve()
    res = []
    for f in build_files_for(root, rel_files):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        deps = maven_test_deps(text) if f.name == "pom.xml" else gradle_test_lines(text)
        res.append((f.relative_to(root).as_posix(), deps))
    return res


def prompt_block(repo_root, rel_files, log=print) -> str:
    """The dossier section, or '' when no JVM file / no build file is in play."""
    found = declared(repo_root, rel_files)
    if not found:
        return ""
    all_deps = [d for _, ds in found for d in ds]
    lines = ["--- TEST DEPENDENCIES DECLARED IN THE BUILD FILES (the test classpath; "
             "the harness read these for you) ---"]
    for rel, deps in found:
        lines.append(f"{rel}:")
        lines += [f"  {d}" for d in deps] or ["  (no test dependencies declared here)"]
    if any("spring-boot-starter-test" in d for d in all_deps):
        lines.append("Note: spring-boot-starter-test brings JUnit 5, AssertJ, Hamcrest, "
                     "Mockito and mockito-junit-jupiter (MockitoExtension).")
    if all_deps:
        lines.append("Use ONLY test libraries listed above (or brought in by them). Do not "
                     "import a library that is not listed: the test will not compile, "
                     "and you cannot run the build to find out.")
    else:
        lines.append("No test dependencies are declared in these files; they may come "
                     "from a convention plugin or parent POM the harness cannot see. "
                     "Stay with the smallest safe set: JUnit 5 assertions "
                     "(org.junit.jupiter.api.Assertions) and plain Mockito "
                     "(Mockito.mock / MockitoAnnotations.openMocks). Do not use AssertJ, "
                     "Hamcrest or @ExtendWith(MockitoExtension.class) unless an existing "
                     "test in this module already does.")
    block = "\n".join(lines)
    if len(block) > _BLOCK_CAP:
        block = block[:_BLOCK_CAP] + "\n... [TRUNCATED by harness]"
    log(f"  [unit_testing] test dependencies inlined from {len(found)} build file(s): "
        + ", ".join(r for r, _ in found))
    return block
