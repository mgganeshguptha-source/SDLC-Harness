# `.harness/config.yaml` — reference

The sample configs (`docs/service repo-config/config-backend.yaml`,
`config-frontend.yaml`) keep one short comment per setting. This page holds the
detail: what each setting controls and the lessons behind the sample values.
Sections follow the samples' numbering. Any key left out of a repo's config
uses the engine default (`harness/config.py`).

## 1. Repo and stack

- **`repo_stacks`** — drives which instruction subfolders (`backend/`,
  `angular-frontend/`, `mobile-frontend/`) and which stack-tagged skills load.
  Files directly under `instructions/` are cross-cutting guardrails (HIPAA,
  logging, prompt injection) and always load. Values: `["backend"]`,
  `["angular-frontend"]`, `["mobile-frontend"]` / `["ionic"]`,
  `["backend","angular-frontend"]` (full stack), `[]` or `["*"]` (no filtering).
  Validated end to end on backend repos; frontend and mobile are wired but less
  tested.
- **`target_module`** — the hand-written application module. BCBSM backend repos
  are aggregators (root pom + `<svc>-application` + `<svc>-openapi-code`). Blank =
  auto-detect the `-application` module and mark every other module as
  generated (never edited). Set it only for a layout auto-detection gets wrong.
  Angular repos have one project at the root: leave blank.
- **`source_globs` / `test_globs`** — blank = preset from `repo_stacks`. Backend:
  code `src/main/**`, tests `src/test/**`. Angular: code `src/app/**` (coding never
  writes `*.spec.ts`), tests `src/app/**/*.spec.ts` (unit_testing writes only
  these). Set only for unusual layouts (e.g. `projects/<lib>/src/**`).
- **`write_exclude`** — deny wins over every phase's allowed writes. The generated
  module(s) are added automatically; list only extra patterns.

## 2. Build and tests

- **`runs_build`** — the only place this is set (the caller workflow's old input
  is not read). `true` turns on:
  - the **baseline check**: `test_command` once on the untouched base before the
    first AI phase. A base that does not build halts there; tests that already
    fail are recorded and ignored at the build gate (Maven). Reused until the
    base branch, library store or `test_command` changes;
  - the **compile check** right after coding;
  - the **build gate** after unit_testing, coverage and their loopbacks.

  `false` = the runner cannot build the repo; the developer builds and tests
  locally before approving, and the PR says so.
- **`test_command`** — run by the harness, never the agent. Maven
  `./mvnw test`, Gradle `./gradlew test`, npm `npm test`.
  Frontend notes (dx_mycoverage-ui):
  - Install from the public npm registry; the repo has no private packages and
    no `.npmrc`. No `package-lock.json`, so `npm ci` cannot be used; `npm install`
    may pick newer patch/minor versions than a developer's machine.
    `--no-package-lock` stops a lock file being written into the PR.
  - Use `npm install`, not `npm ci`, where packages are committed under
    `node_modules/`: `npm ci` deletes the folder first (OP018-6418).
  - `--legacy-peer-deps`: libraries declaring older Angular peers (primeng@17 in
    an Angular 19 app) fail a plain install with ERESOLVE. Remove once peers
    match or a lock file / `.npmrc` is committed.
  - Never `ng serve`: it starts a dev server that never exits, so the build gate
    waits until timeout and fails. Use `ng build` with the configuration the
    serve target uses (`angular.json` → serve → configurations → development →
    buildTarget).
  - Mode B (build only) runs `ng build`. To also run existing specs once they
    pass on master, append
    `&& npx ng test --watch=false --browsers=ChromeHeadless --no-progress`.
- **`compile_command`** — blank = derived from a plain Maven `test_command` (goal
  `compile`); skipped for other builds unless set; `off` disables. Angular
  type-check example: `npx tsc --noEmit -p tsconfig.app.json`.
- **`test_scope`** — `all` = `test_command` as written; `changed` = only the spec
  files this run wrote or changed (frontend Mode C; the baseline then runs
  `compile_command`).
- **`test_filter`** — narrows the suite, e.g. `-Dtest=OwnerServiceTest`. Leave
  blank unless runs are slow.
- **`pre_validation_command`** — a fixed, reviewed formatting goal (e.g.
  `spring-javaformat:apply`, `npx prettier --write src/app`) run before
  validation. Not arbitrary execution.

## 3. Unit tests and coverage

- **`unit_tests`** — `required` (default) or `none` for a repo with no unit-test
  set-up. `none` skips unit_testing, turns coverage off, tells the phases not to
  write tests and stops JUnit/Mockito rows halting the plan (README:
  "Repos with no unit-test set-up"). Analysis runs read it too (this repo and
  committed configs of cloned repos) and write manual checks for those repos.
- **`skip_phases`** — `unit_testing` and `unit_test_review` may be skipped.
  Skipping `unit_testing`: the AI writes no tests but the build gate still runs
  (and `unit_test_review` is skipped with it). Skipping `unit_test_review`: the
  tests the run wrote are not reviewed by a model.
- **`max_unit_test_review_retries`** — (default 2) how many times the
  `unit_test_review` gate may send the tests back to `unit_testing` before the
  run halts (gate `unit_test_review`). Separate from `max_review_retries`.
  Used by both build mode and unit-test mode (whose review step is the same
  `unit_test_review` phase).
- **`min_coverage`** — fraction on the changed classes (0.90 = 90%); 0 = gate off.
  Frontend: read from the Istanbul summary; only TypeScript counts, a
  templates/styles-only change counts as covered.
- **`coverage_scope`** — `changed` (the whole of each changed class),
  `changed_lines` (only the lines this run added or changed; suits large existing
  classes) or `global` (whole module, legacy). `changed_lines` needs the JaCoCo
  XML next to the CSV (Maven's `jacoco:report` writes it; with jacococli add
  `--xml`); without it the gate falls back to `changed` and logs it.
- **`coverage_command`** (Maven/JaCoCo) — produces the CSV after tests pass
  (`jacoco:report` binds to prepare-package, which `test` never reaches). Two
  rules for multi-module repos (BCBSM, 2026-10-22):
  - include a lifecycle phase (`test-compile`): a bare plugin goal resolves no
    sibling modules; `test-compile` keeps the tests' `jacoco.exec`;
  - use the full plugin name: the `jacoco:` prefix only resolves in modules that
    declare the plugin.

  Use the JaCoCo version the build already uses. A missing report halts as an
  environment failure (new tests cannot fix it). Single-module repos:
  `mvn -s $MAVEN_SETTINGS jacoco:report`. Frontend: blank — coverage comes from
  the test command (`--code-coverage --karma-config="$HARNESS_KARMA_CONFIG"`,
  the engine's Karma config adds an Istanbul json-summary reporter; if the repo
  adds its own `karma.conf.js`, add `{ type: 'json-summary' }` there instead).
- **`max_coverage_retries`** — independent of other budgets, all bounded by
  `max_phase_runs`.
- **Starting coverage** (backend, build mode, no setting): when the gate is on,
  the harness runs `coverage_command` once before the first unit_testing pass
  and tells that pass the target and the changed classes' coverage now. With
  `coverage_scope: changed` it also says the WHOLE class is measured, not only
  the changed lines, so a legacy class is covered in one pass instead of over
  several loopbacks. With `changed_lines` it lists the changed line numbers and
  says not to test code the story did not change. Every module's report is read.
  It costs one extra coverage run per story (not repeated on
  coverage loopbacks, or when code, tests and coverage settings are unchanged) and never halts: if
  no report is produced, the prompt says coverage was not measured.

### Frontend modes

| Mode | Settings | Precondition |
|---|---|---|
| **B. Build only** (sample default) | `skip_phases: ["unit_testing"]`, `min_coverage: 0`, `test_command` = install + `ng build` | none |
| **A. Unit tests on** | `skip_phases: []`, `min_coverage: 0.90`, `test_command` = install + `npx ng test --watch=false --browsers=ChromeHeadless --no-progress --code-coverage --karma-config="$HARNESS_KARMA_CONFIG"` | existing specs pass on the base branch |
| **C. New specs only** | `test_scope: "changed"`, `skip_phases: []`, `min_coverage: 0.80`, `test_command` as A, `compile_command` = install + `ng build` | the test entry point works (`src/test.ts`, zone.js/testing, Karma config); old specs may be broken |

In Mode C put `{spec_files}` in `test_command` to choose where the `--include`
list goes; otherwise it is appended.

## 4. Unit-test mode (`unit_test:`)

Read only by a run started with `mode: unit-test` (tests for existing code, no
story; production code never changes). This block is the only place that says
what to test. `repair_failing` (backend): tests already failing on the base are
always triaged and listed, never changed by default; `true` lets a test the
author marks STALE be repaired (its class goes first; the repair must pass and
is reviewed). Karma/Jest cannot list failing tests individually, so a failing
frontend base halts before any phase. Refused when `unit_tests: none`.

`scope` is `repo`, `packages` or `classes` (letter case ignored). Any other
value halts at init, and so does a `scope:` key left blank; leave the key out to
mean `repo`.

The scope must match the list filled in: `scope: repo` with `packages` or
`classes` set, or `scope: packages` with `classes` set (and the reverse), halts
at init before any build or model call. Fix the scope or empty the unused list.
The workflow's `test_targets` input overrides all three for one run, so this
check does not apply to such a run.

## 5. Models and timeouts

- Use only models the run's **model** credential can call (the list differs per
  organisation; gpt-5.5 was not available at BCBSM). Check with
  `harness/list_models.py` under `COPILOT_MODEL_TOKEN || github.token`. An
  unavailable model fails the first phase with `Model "<name>" is not available`.
- `auto` lets Copilot pick per task, billed at the chosen model's rate. Pin
  phases that need a consistent judge.
- **`unit_test_review` model** — `phase_models.unit_test_review` if set, else
  `review_model`, else `model`. Should differ from the `unit_testing` model (the
  log warns when it does not).
- **`review_model`** — set here, not in `phase_models`; should differ from the
  coding model (same is allowed, with a warning).
- **`phase_timeout`** — a phase cut off usually leaves no artifact, so the run
  halts at that phase's gate and the log shows `[diag] timed out waiting…`.
  Read-heavy phases on large repos need more.
- **`stall_timeout`** — a request open with no event for this long is treated as
  hung: aborted, files put back, run once more within the same timeout. Must be
  under half the phase timeout (otherwise off for that phase).

## 6. Skills and instructions

- **`phase_skills`** and **`phase_file_scope`** both REPLACE the engine default
  wholesale: list every phase. A skill must exist in the toolkit.
  - Backend repos leave out `review-angular-code` (it would nitpick reactive
    Java). Frontend repos leave out `analyze-service` (written for
    microservices).
  - An instruction file loads in a phase when its `applyTo` meets that phase's
    scope; `applyTo: "**"` always loads. Never leave `code_review` or
    `validation` out of `phase_file_scope`: an empty scope drops every
    path-scoped instruction (naming, error handling, reactive, OWASP).
  - Angular instructions use `applyTo src/app/**`, so Java `src/main/**` scopes
    would load none of them.
- **Analysis skills.** Both analysis kinds run the `bug_analysis` phase; the
  mode picks the `phase_skills` key: `bug_analysis` for `mode: bug-analysis`
  (or `analysis`), `story_analysis` for `mode: story-analysis`
  (`story_analysis` is a skills key only, not a phase). A key that is absent
  or empty falls back to the engine's built-in skill (`analyze-bug` /
  `analyze-story`). The other kind's skills never load. A run halts before
  any model call if a skill it needs is not in the toolkit.
- **`manage_copilot_instructions`** — additions only; an edit removing more than
  10% of the file is reverted.
- **`manage_gitignore`** — adds `.harness/*`, `!.harness/config.yaml`, `audit/`,
  `metrics/` in a marked block, and fixes a whole-folder `.harness/` line.

## 7. Gates

- **`blocker_gate`** — the feasibility half of the context gate. `[NEEDS
  CLARIFICATION]` always blocks; a `(SCOPE_MISMATCH)` blocker (story belongs to
  another repo) halts in every mode — if wrong, add `**Scope confirmed:** this
  repository` to the story. Start advisory; move to blocking once verdicts prove
  sound.
- **`ac_gate`** — per-criterion verdicts from validation. Same advice. With
  `blocking`: NOT_MET goes to coding (`max_ac_retries`), then stops for a person; a
  criterion with no verdict never goes to coding — validation runs once more for the
  missing ones, then they go to the PR as unticked reviewer checks; no verdict on
  anything stops the run. `advisory` never repeats or stops, but the PR checklist is
  the same. `off` also skips the check that context kept every story criterion.
- **`unverifiable_handling`** — UNVERIFIABLE means no evidence, not wrong code.
  `test_then_checklist` (recommended): "Resolve by: TEST" items go to
  unit_testing up to `max_unverifiable_test_retries`, the rest become an unticked
  PR checklist that `ac-checklist.yml` enforces. `checklist`: no loop.
  `loopback`: legacy, treated like NOT_MET. Replaces `halt_on_inconclusive`.
- **`dependency_gate`** — every story needs
  `**Requires a new or changed contract from:** None` or the upstream repo name;
  with a repo, attach its OpenAPI file (backend) or `src/app/store/` (Angular)
  under `stories/<feature_id>/`.

## 8. Loops and retries

`max_phase_runs` is the global backstop across all loops. Each loopback is a
full AI phase run, so keep budgets low. Environment failures (missing library,
JVM cannot start, missing coverage report) never loop. A test that does not
compile goes to unit_testing (`test_failure_loopback_phase`): coding may write
only production code.

- **`discard_code_on_resume`** (default `true`) — on a resume of a run that
  reached coding, the code is discarded and redone from the approved plan on a
  tree rebuilt from the base branch tip; the old working branch is kept as
  `harness-wip-backup/<feature_id>`. Set `false` to keep the code and resume at a
  later phase with `start_phase` (e.g. unit_testing); a phase after coding is
  refused while this is `true`. Read from the base branch on every resume, so
  change it there, never on `harness-wip/<feature_id>`. With `false`, the latest
  base branch is merged into the run's code on resume; a conflict in a non-harness
  file stops the resume with the options (merge it yourself on
  `harness-wip/<feature_id>`, or set this to `true` for a clean code run).

## 9. Other repos

Repos come from `.harness/repo_list.yaml`. The limits bound clone time and
phase time, not tokens (README: reference repos).

- **`repo_list_check`** (default `true`) — checks every listed repo and branch
  at the start of the run: a wrong one halts a bug or story analysis and only
  warns in a build run. `false`: no check at the start; the run halts later, and
  only if it needs a listed repo and cannot clone it. By then an AI pass has
  been spent. Unit-test mode is never checked.

## 10. Story attachments and input guard

- Accepted: `.png .jpg .jpeg` (`.webp .gif` if the model lists them), `.docx`
  (converted with its images), `.pdf` (text; a scanned PDF halts — export pages
  as PNG), `.md .txt .log .json .yaml .yml .csv .xml .ts`, `.html .htm` (sent
  as raw markup, not converted; inline base64 data is replaced by a placeholder;
  the PII scan decodes HTML entities). Refused: `.doc`, `.xlsx`, `.pptx`, `.zip`,
  anything else.
- Each phase in `attachment_phases` needs a vision model when there are images
  (checked before the call; `auto` cannot be checked — pin one).
- The PII scan is deterministic, before any model call; a match halts with
  values masked. It matches formats: an SSN as `123-45-6789`, or 9 digits next
  to an SSN label; a date next to a date-of-birth label; North American phone
  numbers; email addresses. In a table whose header row has an SSN or
  date-of-birth column (Markdown, CSV/TSV or space-aligned), the rows below the
  header are scanned for that value type up to the first blank line. Member IDs
  and names are not scanned. The developer also ticks `confirm_no_phi` on every run. Turn
  the scan off only when all input is mocked. With OCR on but unavailable, the
  run halts rather than send an unscanned image.

## 11. Contract hand-off

When a story changes contract files, they are published (PII-scanned) to
`harness-metrics` under `contracts/<feature_id>/`, never into the PR. Built-in
patterns: backend controllers, `*Request` / `*Response` / `*Dto`, the OpenAPI
file; Angular `src/app/store/**`, `*.actions / *.reducer / *.selectors /
*.effects / *.state.ts`, `*bridge*.ts`. `api_spec_files` not set = auto-detect
(e.g. `<service>-openapi-code/src/main/resources/<service>.yml`); coding may
edit those files even inside the excluded openapi module.

## 12. Decisions and knowledge

Answers to `[NEEDS CLARIFICATION]` given in the story on the base branch (then
resume) are reused: each service rule is recorded in
`docs/decisions/<feature_id>.md` and added as one line to
`.github/copilot-instructions.md`, both shipped in the harness PR. One-off,
story-only answers are not recorded. `decisions_dir` must stay under `docs/`.

**Lessons (`lessons_capture`, default true).** Every gate failure (compile,
scope, code review, unit-test review, build/tests, coverage, AC, and any halt)
is recorded with a normalised error signature, a redacted excerpt and an input
fingerprint, in `metrics/lessons/<feature>/<run label>.jsonl` on
`harness-metrics`. When a later attempt in the SAME run clears the gate with
inputs unchanged and only the agent's edits in between, the lesson is
`validated` and gets a fix summary (files and line counts, no code). Otherwise
it is `inconclusive` with the reason (later run, input changed, no code change,
tests removed or weakened). Nothing is read back into a prompt and no gate
changes. `lessons_capture_skip` leaves gates out (`environment` = config and
SDK errors). `python harness_report.py metrics/` summarises them.

## 13. Cost metrics

`sdk` reads each phase session's own usage (premium-request cost, nano-AI
units): works on org-billed seats, unaffected by other runs. `account` reads the
account counter before and after (account-wide, blank on org-billed seats).
SDK units have no documented conversion to money: reconcile with the org
billing report before quoting a figure.

Removed keys: `retain_audit_branch` (run artifacts live on `harness-metrics`;
the engine ignores the key).
