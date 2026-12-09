"""
test_test_deps.py — test classpath for the unit_testing prompt (test_deps.py),
and Gradle failing-test detail (validation.py / baseline.py).

Run:  python -m pytest test_test_deps.py -v
"""
import os
import tempfile
import time
from pathlib import Path

import baseline as BL
import test_deps as TD
import validation as V


def _tree(files: dict) -> Path:
    root = Path(tempfile.mkdtemp())
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


GRADLE_ROOT = """
subprojects {
    dependencies {
        testImplementation 'org.junit.jupiter:junit-jupiter:5.10.0'
        // testImplementation 'org.assertj:assertj-core:3.24.2'
    }
}
"""
GRADLE_MODULE = """
dependencies {
    implementation project(':mpa-data')
    testImplementation "org.mockito:mockito-core:5.5.0"
    testRuntimeOnly("org.junit.platform:junit-platform-launcher")
    testImplementation libs.reactor.test
}
"""
POM = """<project><dependencies>
  <dependency><groupId>org.springframework.boot</groupId>
    <artifactId>spring-boot-starter-test</artifactId><scope>test</scope></dependency>
  <dependency><groupId>io.projectreactor</groupId><artifactId>reactor-core</artifactId></dependency>
  <!-- <dependency><groupId>x</groupId><artifactId>gone</artifactId><scope>test</scope></dependency> -->
</dependencies></project>"""
SRC = "mpa-app/mpa-common/src/main/java/com/bcbsm/mpa/LoggingAspect.java"


# ------------------------------------------------------------------ test_deps
def test_gradle_module_and_root_lines_nearest_first():
    root = _tree({"mpa-app/build.gradle": GRADLE_ROOT,
                  "mpa-app/mpa-common/build.gradle": GRADLE_MODULE, SRC: "class A {}"})
    found = TD.declared(root, [SRC])
    assert [r for r, _ in found] == ["mpa-app/mpa-common/build.gradle", "mpa-app/build.gradle"]
    mod = found[0][1]
    assert 'testImplementation "org.mockito:mockito-core:5.5.0"' in mod
    assert 'testRuntimeOnly("org.junit.platform:junit-platform-launcher")' in mod
    assert "testImplementation libs.reactor.test" in mod
    assert not any("project(" in d for d in mod)
    assert found[1][1] == ["testImplementation 'org.junit.jupiter:junit-jupiter:5.10.0'"]


def test_block_says_use_only_listed():
    root = _tree({"mpa-app/mpa-common/build.gradle": GRADLE_MODULE, SRC: "x"})
    b = TD.prompt_block(root, [SRC], log=lambda *_: None)
    assert "TEST DEPENDENCIES DECLARED" in b and "Use ONLY" in b and "mockito-core" in b


def test_maven_test_scope_only_and_starter_note():
    root = _tree({"pom.xml": POM, "src/main/java/a/B.java": "x"})
    found = TD.declared(root, ["src/main/java/a/B.java"])
    assert found == [("pom.xml", ["org.springframework.boot:spring-boot-starter-test"])]
    b = TD.prompt_block(root, ["src/main/java/a/B.java"], log=lambda *_: None)
    assert "mockito-junit-jupiter" in b


def test_nothing_declared_gives_safe_fallback():
    root = _tree({"build.gradle": "dependencies { implementation 'a:b:1' }",
                  "src/main/java/a/B.java": "x"})
    b = TD.prompt_block(root, ["src/main/java/a/B.java"], log=lambda *_: None)
    assert "No test dependencies are declared" in b and "openMocks" in b


def test_non_jvm_or_no_build_file_gives_nothing():
    root = _tree({"src/app/a.service.ts": "x", "src/main/java/a/B.java": "x"})
    assert TD.prompt_block(root, ["src/app/a.service.ts"], log=lambda *_: None) == ""
    assert TD.prompt_block(root, ["src/main/java/a/B.java"], log=lambda *_: None) == ""


# ------------------------------------------------------------------ Gradle results
GRADLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.bcbsm.mpa.LoggingAspectTest" tests="3" failures="1" errors="1">
  <testcase name="ok" classname="com.bcbsm.mpa.LoggingAspectTest" time="0.01"/>
  <testcase name="counts" classname="com.bcbsm.mpa.LoggingAspectTest" time="0.01">
    <failure message="expected: &lt;2&gt; but was: &lt;1&gt;" type="org.opentest4j.AssertionFailedError">org.opentest4j.AssertionFailedError: expected: &lt;2&gt; but was: &lt;1&gt;
	at org.junit.jupiter.api.AssertionUtils.fail(AssertionUtils.java:55)
	at com.bcbsm.mpa.LoggingAspectTest.counts(LoggingAspectTest.java:40)</failure>
  </testcase>
  <testcase name="proceeds" classname="com.bcbsm.mpa.LoggingAspectTest" time="0.01">
    <error message="boom" type="java.lang.NullPointerException">java.lang.NullPointerException: boom
	at com.bcbsm.mpa.LoggingAspect.logCsMethod(LoggingAspect.java:30)</error>
  </testcase>
</testsuite>"""
XML_REL = "mpa-app/mpa-common/build/test-results/test/TEST-com.bcbsm.mpa.LoggingAspectTest.xml"


def test_gradle_failure_detail_from_xml():
    root = _tree({XML_REL: GRADLE_XML})
    d = V._gradle_test_failures(root, log=lambda *_: None)
    assert "LoggingAspectTest#counts <<< FAILURE!" in d
    assert "expected: <2> but was: <1>" in d
    assert "LoggingAspectTest#proceeds <<< ERROR!" in d and "NullPointerException" in d
    assert "#ok" not in d


def test_failing_test_detail_picks_gradle_from_console_marker():
    root = _tree({XML_REL: GRADLE_XML})
    out = ("> Task :mpa-common:test FAILED\nThere were failing tests. See the report at: "
           "file:///x/mpa-common/build/reports/tests/test/index.html")
    src, d = V._failing_test_detail(root, out, log=lambda *_: None)
    assert src == "Gradle test results" and "expected: <2>" in d
    # a red build with no test marker (e.g. compile error) attaches nothing
    assert V._failing_test_detail(root, "compileTestJava FAILED", log=lambda *_: None) == ("", "")


def test_gradle_detail_skips_results_from_an_earlier_build():
    root = _tree({XML_REL: GRADLE_XML})
    old = time.time() - 3600
    os.utime(root / XML_REL, (old, old))
    assert V._gradle_test_failures(root, log=lambda *_: None, since=time.time()) == ""


def test_gradle_detail_only_classes_filter():
    root = _tree({XML_REL: GRADLE_XML})
    assert V._gradle_test_failures(root, log=lambda *_: None, only_classes={"x.Other"}) == ""


def test_baseline_reads_gradle_results():
    root = _tree({XML_REL: GRADLE_XML})
    failing, seen = BL.read_test_results(root)
    assert seen == 3
    assert failing == ["com.bcbsm.mpa.LoggingAspectTest#counts",
                       "com.bcbsm.mpa.LoggingAspectTest#proceeds"]
