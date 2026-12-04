"""
test_repo_purpose.py — repo_purpose.py with NO network and NO SDK.

Proves:
  - inputs: owner/name and owner/name@branch, blanks ignored, at most 3;
  - facts come from code (Spring mappings, Mongo collections, Feign/WebClient
    calls, OpenAPI client libraries, SOAP, Okta, Angular routes and HTTP calls,
    OpenAPI paths), and configuration VALUES never appear in them;
  - the model's reply is cleaned to one YAML-safe line;
  - the report holds a ready-to-paste repo_list.yaml entry per repo, the facts,
    and a clone failure without stopping the other repos.

Run:  python test_repo_purpose.py   or   python -m pytest test_repo_purpose.py -v
"""
import json
import tempfile
from pathlib import Path

import repo_purpose as RP


def _w(root: Path, rel: str, text: str):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _backend(root: Path):
    _w(root, "README.md", "# Member Business Process User Service(mbp-user-service)\n\n"
       "MBP User Service repo for Member domain services to connect User's Mongo DB "
       "and Okta Services.\n\n** Build steps **\n\n1. Bring up the registry\n")
    _w(root, "pom.xml", """<project><parent><artifactId>spring-boot-starter-parent</artifactId></parent>
<artifactId>mbp-user-service</artifactId><name>mbp-user-service</name>
<description>Member user service</description>
<modules><module>mbp-user-service-application</module></modules>
<dependencies>
 <dependency><artifactId>spring-boot-starter-webflux</artifactId></dependency>
 <dependency><artifactId>spring-boot-starter-data-mongodb-reactive</artifactId></dependency>
 <dependency><artifactId>okta-spring-boot-starter</artifactId></dependency>
 <dependency><artifactId>mpa-person-service-openapi-client-code</artifactId></dependency>
</dependencies></project>""")
    _w(root, "app/src/main/java/com/bcbsm/mbp/user/web/UserController.java", """
package com.bcbsm.mbp.user.web;
@RestController
@RequestMapping("/users")
public class UserController {
  @GetMapping("/{id}/profile") public Mono<Profile> profile() { return null; }
  @PostMapping public Mono<Void> create() { return null; }
}""")
    _w(root, "app/src/main/java/com/bcbsm/mbp/user/data/Guardian.java", """
package com.bcbsm.mbp.user.data;
@Document(collection = "guardians")
public class Guardian {}""")
    _w(root, "app/src/main/java/com/bcbsm/mbp/user/data/UserProfile.java", """
package com.bcbsm.mbp.user.data;
@Document("userProfiles") public class UserProfile {}""")
    _w(root, "app/src/main/java/com/bcbsm/mbp/user/client/PersonClient.java", """
package com.bcbsm.mbp.user.client;
@FeignClient(name = "mpa-person-service") interface PersonApi {}
class PersonClient { WebClient w; void x(){ w.get().uri("/persons/{eid}?x=1").retrieve(); } }""")
    _w(root, "app/src/main/java/com/bcbsm/mbp/user/soap/EligClient.java", """
package com.bcbsm.mbp.user.soap;
public class EligClient { WebServiceTemplate t; }""")
    _w(root, "app/src/test/java/com/bcbsm/mbp/user/web/UserControllerTest.java", """
@RestController @GetMapping("/should-not-appear") class T {}""")
    _w(root, "app/src/main/resources/application.yml",
       "spring:\n  data:\n    mongodb:\n      uri: mongodb://admin:SECRETPASS@host:27017\n"
       "okta:\n  oauth2:\n    issuer: https://secret-issuer.example.com\n")
    _w(root, "api/user-service.yaml", "openapi: 3.0.1\npaths:\n  /users/{id}/profile:\n"
       "    get: {}\n  /users:\n    post: {}\n")
    _w(root, "contracts/eligibility.wsdl", "<definitions/>")


def _frontend(root: Path):
    _w(root, "package.json", json.dumps({
        "name": "mpa-web", "description": "Member portal",
        "dependencies": {"@angular/core": "^19.2.0", "@okta/okta-angular": "6"}}))
    _w(root, "src/app/app.routes.ts",
       "export const routes: Routes = [{ path: 'family', component: F },"
       " { path: 'claims/:id', component: C }];")
    _w(root, "src/app/person.service.ts",
       "export class PersonService { constructor(private http: HttpClient) {}\n"
       " getData(eid) { return this.http.get<Person[]>(`${environment.personApi}/persons/${eid}`); }\n"
       " list() { return this.http.post('/api/family/list', {}); } }")
    _w(root, "src/app/person.service.spec.ts", "this.http.get('/spec-only')")
    _w(root, "node_modules/x/index.ts", "this.http.get('/node-modules-only')")


# ---------------------------------------------------------------- inputs
def test_parse_specs():
    s = RP.parse_specs(["BCBSM/dx_mpa", " ", "BCBSM/dx_mbp-user-service@develop", ""])
    assert [(x.name, x.branch) for x in s] == [("BCBSM/dx_mpa", ""),
                                               ("BCBSM/dx_mbp-user-service", "develop")]
    assert len(RP.parse_specs(["a/b", "A/B"])) == 1
    for bad in (["dx_mpa"], [], ["a/b", "c/d", "e/f", "g/h"], ["a/b/c"]):
        try:
            RP.parse_specs(bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


# ---------------------------------------------------------------- facts
def test_backend_facts():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _backend(root)
        f = RP.extract_facts(root)
    assert f["build"]["artifactId"] == "mbp-user-service"
    assert f["build"]["modules"] == ["mbp-user-service-application"]
    assert "Spring WebFlux (reactive)" in f["stack"] and "MongoDB" in f["stack"]
    assert "GET /users/{id}/profile" in f["inbound_apis"] and "POST /users" in f["inbound_apis"]
    assert not any("should-not-appear" in x for x in f["inbound_apis"])     # tests skipped
    assert "Mongo collection guardians" in f["data"]
    assert "Mongo collection userProfiles" in f["data"]
    assert "Feign client mpa-person-service" in f["outbound_calls"]
    assert "HTTP /persons/{eid}" in f["outbound_calls"]
    assert "mpa-person-service-openapi-client-code" in f["client_libraries"]
    assert "Okta" in f["identity"]
    assert any("EligClient" in x for x in f["soap"]) and "WSDL eligibility.wsdl" in f["soap"]
    assert "/users/{id}/profile" in f["openapi_paths"]
    assert "spring" in f["config_keys"] and "okta" in f["config_keys"]
    assert f["readme"].startswith("Member Business Process User Service")
    assert "Bring up the registry" not in f["readme"]
    blob = json.dumps(f)
    for secret in ("SECRETPASS", "secret-issuer", "27017"):
        assert secret not in blob, secret                                  # no config values


def test_frontend_facts():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _frontend(root)
        f = RP.extract_facts(root)
    assert f["build"]["name"] == "mpa-web"
    assert "Angular 19.2.0" in f["stack"] and "Okta" in f["identity"]
    assert f["angular_routes"] == ["family", "claims/:id"]
    assert "/api/family/list" in f["http_calls"]
    assert "{x}/persons/{x}" in f["http_calls"] and "environment.personApi" in f["http_calls"]
    assert not any("spec-only" in x or "node-modules" in x for x in f["http_calls"])


# ---------------------------------------------------------------- model reply
def test_clean_purpose():
    assert RP.clean_purpose('purpose: "Spring WebFlux service: Mongo guardians"\nextra') == \
        "Spring WebFlux service: Mongo guardians"
    assert RP.clean_purpose("```\nA  b   c\n```") == "A b c"
    long = RP.clean_purpose("word " * 200)
    assert len(long) <= RP.PURPOSE_MAX_CHARS + 2 and long.endswith("…")


# ---------------------------------------------------------------- end to end
def test_run_and_render_with_fake_clone_and_model():
    def cloner(spec, dest):
        if spec.name == "BCBSM/missing":
            raise RuntimeError("could not clone BCBSM/missing (the token was refused)")
        dest.mkdir(parents=True, exist_ok=True)
        (_backend if "user" in spec.name else _frontend)(dest)
        return (spec.branch or "master"), "abc1234"

    def describer(results):
        for r in results:
            if not r.error:
                r.purpose = RP.clean_purpose(
                    f"Spring WebFlux user service: Mongo guardians, userProfiles; Okta; "
                    f"calls mpa-person-service ({r.spec.name})")
                r.premium = 1.0

    with tempfile.TemporaryDirectory() as d:
        specs = RP.parse_specs(["BCBSM/dx_mbp-user-service@develop", "BCBSM/dx_mpa-web",
                                "BCBSM/missing"])
        results = RP.run(specs, Path(d) / "w", "claude-sonnet-5", cloner=cloner,
                         describer=describer)
        assert not any((Path(d) / "w").glob("*/*"))                       # clones removed
    md, snippet = RP.render(results, "claude-sonnet-5")
    assert "  - name: BCBSM/dx_mbp-user-service\n    branch: develop\n    purpose: \"Spring WebFlux" in snippet
    assert "  - name: BCBSM/dx_mpa-web\n    purpose:" in snippet
    assert "BCBSM/missing" not in snippet
    assert "**Not described:** could not clone BCBSM/missing" in md
    assert "Mongo collection guardians" in md and "Branch `develop`, commit `abc1234`" in md
    import yaml
    data = yaml.safe_load(snippet)
    assert data["repos"][0]["purpose"].startswith("Spring WebFlux user service")


def test_facts_only_and_unknown():
    r = RP.Result(spec=RP.RepoSpec("o/r"), branch="main", commit="1", facts={"stack": ["x"]})
    md, snippet = RP.render([r], None)
    assert "fill in by hand" in snippet and "Model: none" in md
    r.purpose = "UNKNOWN — facts too thin"
    _, snippet = RP.render([r], "m")
    assert "fill in by hand" in snippet


def test_main_rejects_bad_input(capsys=None):
    assert RP.main(["--repo", "not-a-repo", "--facts-only"]) == 1


if __name__ == "__main__":
    import sys
    fns = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in fns:
        try:
            f()
            print(f"  ok   {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {n}  {type(e).__name__}: {e}")
    print(f"\n{len(fns) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
