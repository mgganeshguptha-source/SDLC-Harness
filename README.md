# SDLC-Harness

A deterministic pipeline that drives the GitHub Copilot SDK through ten fixed
phases with automated gates between them. A user story goes in; a reviewed pull
request comes out. Nothing reaches a PR unless it stayed in scope, compiled,
passed its tests, met the coverage bar, cleared an independent review, and
satisfied every acceptance criterion.

The operating principle is **bounded autonomy with deterministic control
points**: the AI executes each phase; continuous integration decides whether it
may proceed. Phases never advance on the model's own assessment — they advance
only when the engine returns one of a fixed set of exit codes.

---

## What it does

Given a single user story, the harness runs a fixed sequence of phases inside a
GitHub Actions workflow. Each phase is executed by a Copilot model constrained to
a narrow set of files it is allowed to write. Between phases, the engine — not the
model — checks that the work is admissible: the write boundary held, the required
artifact exists, the plan was followed, tests pass, coverage is met, an
independent reviewer approved, and each acceptance criterion is satisfied. If any
check fails, the run either loops back a bounded number of times or halts with a
structured reason for a human to adjudicate.

## What it deliberately does NOT do

- **It never merges.** The output is a pull request; a human approves and merges.
- **It never deploys.** The harness stops at the PR.
- **It never edits build files.** No phase may write `pom.xml`. A story that needs
  a new dependency halts by design (see Known limitations).
- **It offers no gate-bypass.** Halt messages never include a "skip this gate"
  option. This is intentional.

---

## The eleven phases

| # | Phase | What runs | May write | Required artifact |
|---|-------|-----------|-----------|-------------------|
| 0 | `repo_instructions` | Creates `.github/copilot-instructions.md` — **only when the repo has none** — with the toolkit's `build-copilot-instructions-<stack>` skill; unknowns are marked `[TODO — MUST COMPLETE]` for the PR reviewer | `.github/copilot-instructions.md`, `.harness/**` | `.github/copilot-instructions.md` |
| 1 | `context` | Turns the story into a context file; emits clarification + feasibility markers | `.github/story-context-files/**`, `.harness/**` | (clarification scan) |
| 2 | `design` | Technical design — **by exception only**, when context judges the story needs it | `.harness/**` | `.harness/design.md` |
| 3 | `prompt_steps` | The implementation plan (the approved scope) | `.harness/**` | `.harness/prompt-steps.md` |
| 4 | `coding` | Production source only — main code | `src/main/**`, `.harness/**` | — |
| 5 | `code_review` | An independent reviewer LLM inspects the change and writes a structured verdict | `.harness/**` | `.harness/review.md` |
| 6 | `unit_testing` | Test source only — **main code is frozen** so tests can't be gamed by editing code. The harness runs the configured test command immediately after this phase. | `src/test/**`, `.harness/**` | — |
| 7 | `unit_test_review` | An independent reviewer LLM judges the **tests this run wrote** (not the production code, which `code_review` already judged); findings loop back to `unit_testing`. Skipped when there are no AI-written tests. | `.harness/**` | `.harness/unit-test-review.md` |
| 8 | `validation` | AC conformance — an agent judges each acceptance criterion; the harness then parses the per-AC verdicts | `.harness/**` | `.harness/validation.md` |
| 9 | `documentation` | Documentation for the change; records service rules from answered clarifications in `docs/decisions/` and adds them to `.github/copilot-instructions.md` (additions only) | `docs/**`, `.github/copilot-instructions.md`, `.harness/**` | — |
| 10 | `raise_pr` | Opens the pull request | `.harness/**` | — |

The configured test command (`mvn test` by default) is run by the **harness**, not
the agent, immediately after the `unit_testing` phase — a non-zero exit halts the
run before it can advance. `unit_test_review` then reviews the tests that passed,
and the `validation` phase after it is a separate, per-acceptance-criterion
conformance check that can rely on reviewed tests as evidence.

`unit_test_review` (build mode) blocks only on test problems — ASSERTION (a test
that checks nothing), CORRECTNESS (a test that checks the wrong thing or accepts
a likely bug), ISOLATION (network, database, files, sleeps, clock, order),
SECURITY (data that looks like real personal data, secrets) and CONTRACT
(reflection into private members, a weakened existing test; the reviewer sees
the diff of any test that already existed). Everything else is a note. A test
that points to a production defect is a note starting `SUSPECTED DEFECT:`, listed
in the PR; this gate never sends work to `coding`. Its loopbacks have their own
budget, `max_unit_test_review_retries` (default 2). It is skipped when
`unit_testing` is skipped (`skip_phases`, `unit_tests: none`), when it is listed in
`skip_phases`, or when the run wrote no test file. Unit-test mode runs the same
phase as its review step (never skipped there).

`design` is skipped when the `context` phase judges the story follows an existing
pattern. This is the one branch point in the spine.

---

## Analysis mode (bug analysis and story analysis)

The ten phases above are **build mode**, the default. A run started with the
workflow input `mode: bug-analysis` (or `story-analysis`; `analysis` = bug-analysis) walks a separate, one-phase sequence instead. It
reads a bug report and the code, and opens a pull request that holds **one
file**: a root-cause and impact analysis. It changes no code.

| Phase | What runs | May write | Required artifact |
|-------|-----------|-----------|-------------------|
| `bug_analysis` | Reads the bug report (`stories/<feature_id>.md`), its evidence in `stories/<feature_id>/` (stack trace, logs, screenshots) and the code, with the toolkit's `analyze-bug` skill and template | `.harness/bug-analysis.md` only | `.harness/bug-analysis.md` |

**Other repos.** BCBSM services are one repo per layer, so a bug's cause can sit
in another service. The analysis phase is offered the repos in
`.harness/repo_list.yaml`. When the execution path leaves this repo, it writes
`REFERENCE REPO NEEDED: <repo> — <why>`; the harness clones those repos
read-only (shallow, listed branch) and runs the phase once more to follow the
bug into them and decide which repo the fix belongs in. Up to
`reference_repos_max_analysis` repos per run (default 5; build runs use
`reference_repos_max`, default 3). The limit bounds clone and phase time, not
tokens: the prompt carries only repo names and paths, and the model reads only
the files it opens. Give `bug_analysis` enough `phase_timeouts` for the second
pass.

**Repo list check.** Before any model call, on fresh runs and resumes, the
harness asks the server whether every repo and branch in `repo_list.yaml`
exists (`repo_list_check.py`; `git ls-remote`, no clone, no credits). A bug or
story analysis halts and lists every wrong entry with the closest branch name,
even for a repo the analysis might not have needed. A build run only warns: it
halts later, at the clone, if it needs that repo. Unit-test mode reads no other
repo and is not checked. If the server cannot be reached (after one retry) the
run continues with a warning. Set `repo_list_check: false` in
`.harness/config.yaml` to turn the check off (default `true`); the run then
halts only when it needs a listed repo and cannot clone it.

What the harness does after the phase, in code (`analysis.py`):

1. **Analysis gate.** An open `[NEEDS CLARIFICATION]` line in the document means
   the evidence did not establish a root cause. The run halts (`needs_input`) and
   nothing is published. Add the missing evidence to the bug report on the base
   branch and re-run with `resume: true`. If the evidence cannot be supplied, add
   a line `Evidence unavailable: <what, and why>` to the bug report instead; the
   next run publishes the final form of *Not established* (see **Verdict** below).
   After `analysis_max_clarification_rounds` halts (default 2; 0 = no limit) the
   next run does the same without the line.
2. **Stamp.** Records the commit, branch and bug-report hash the analysis read,
   at the top of the document. The model is not asked for these.
3. **Publish.** A *Defect* document must have a *Suggested code fix* and
   *Acceptance criteria* (it halts otherwise); the other verdicts are checked as
   below. The harness copies the bug report's contract
   line into it, writes it to `stories/<feature_id>/<feature_id>-analysis.md`
   and writes the PR body with the reviewer's checklist.
4. **Release scope** (`release_scope.py`). When the bug report has a
   `**Release PRs:** #412, #418` line, the harness fetches the files those pull
   requests changed (before the model runs; an unreadable PR halts) and compares
   them with the document's *Files the recommended option changes* table, repo
   by repo (`owner/repo#77` lines fetch other repos' PRs). Every application
   file outside the release is listed in a **Release scope check** section under
   the stamp, with a reviewer decision (`Approve / Reject`) per file, and in the
   PR checklist; a file in a repo with no release PRs is outside the release.
   Test files are listed, not flagged. The same section records the repos the
   fix changes. A missing files table halts (`release_scope`). With no line, or
   `None`, nothing is flagged and the document says so.
5. **Pull request.** The workflow opens a PR from
   `harness/<feature>/analysis-<actor>-<date>-<run_id>` carrying exactly that file.

**Verdict.** Every bug analysis opens with a `## Verdict` section stating one of
three verdicts:

| Verdict | Means | Required | After the merge |
|---|---|---|---|
| **Defect** | The code is wrong for valid input. | Cited chain symptom → path → defective line; fix, files table, acceptance criteria. | Build run makes the fix. |
| **Not a defect** | The code is correct and evidence proves the cause is elsewhere. | `Reason:` one of data, environment, config, downstream service, as designed; cited evidence (log, payload, config, or the requirement); files table `None.`. | No build run. Close or route to the owner named. |
| **Not established** | The evidence cannot decide either way. Not a finding that the code is correct. | Paths checked, causes still open (code ones included), and the *Evidence that would settle it* table: per cause, what to supply, where to get it, which verdict it would produce, what to capture next time. | Normally halts on its `[NEEDS CLARIFICATION]` lines. Final form (evidence declared unavailable, or round limit reached): published; no build run. |

Code that only reads as correct is not *Not a defect*: without outside evidence
the verdict is *Not established*. A build run started from a document whose
verdict is not *Defect* halts. A document with no Verdict line (an older toolkit)
is treated as a *Defect*, as before.

A lead reviews the document in the PR, edits the fix and acceptance criteria
where needed, and merges it into the story branch. The fix is a **separate build
run** of the same `feature_id` (`mode: build`): it reads
`<feature_id>-analysis.md` **as its story** (build mode looks for it before
`<feature_id>-story.md` and `<feature_id>.md`; analysis and unit-test runs never
read it, and it is never sent as an attachment). The harness recognises an
analysis by the "Analysed source" stamp it wrote into the document, not by the file
name, so renaming it to `<feature_id>.md` changes nothing; do not remove the stamp. The bug report is left as the
developer wrote it. The context, planning and coding prompts are told to make
the suggested fix, use its acceptance criteria and respect its release-scope
decisions. Deterministic checks back that up: the build run halts before
`context` when the acceptance criteria are missing or a criterion still holds
template text, when no approved fix can be found (the Suggested code fix may be
emptied by the reviewer as long as Fix options still shows the chosen option's
Change line, with a Recommendation line or a single option left), or when a
flagged file has no decision; and after `coding` when
the run changed a file the reviewer rejected or left undecided. A build run
changes only the repo it runs in: when the document puts the fix in another
repo, the run halts before `context` and says where to run it (copy the
document to that repo's `stories/<feature_id>/<feature_id>-analysis.md`). When
the fix spans repos, run one build per repo in the document's order; each run
enforces only its own repo's release-scope decisions, and its prompts tell it to
make only its own repo's rows of the files table. The build PR's Evidence lists
any application file the run changed that is neither in the approved analysis for
this repo nor in the release PRs' files ("Outside the release, not in the
approved analysis"), for the reviewer; it never stops the run.

**Fix in several repos.** Copy the same, unedited document into each repo's
`stories/<feature_id>/<feature_id>-analysis.md` and run one build per repo,
provider first; merge each before building the next. The contract requirement
differs per repo (a consumer needs its provider's changed contract), so such a
document must carry a *Contract dependencies* table (one row per fix repo:
`None` or the provider's `owner/name`); the analysis is not published without a
filled row for every fix repo. The harness writes the rows under the stamp, and
each build run's dependency check uses its own repo's row — a consumer then needs
the provider's contract files attached under `stories/<feature_id>/`, as for
any contract hand-off. A single-repo document keeps the bug report's line.

Set a stronger model for the analysis with `phase_models: {bug_analysis: ...}`
in `.harness/config.yaml`. The story's PII/PHI input guard, the mandatory
contract line and `.harness/repo_list.yaml` apply as in build mode.

### Story analysis (one story, several repos)

A feature story that needs changes in more than one repo — frontend and
backend, or several backend layers — goes through the same mode: run with
`mode: story-analysis`. `mode: bug-analysis` is the bug analysis; the original
`mode: analysis` still works and means bug-analysis. The kind is fixed at init
(`RunState.analysis_kind`); a resume keeps it. The phase is still
`bug_analysis`, so its model, timeout, attachments and reference-repo settings
apply unchanged. What differs:

| | Bug analysis | Story analysis |
|---|---|---|
| Skill / template (`phase_skills` key) | `bug_analysis` → `analyze-bug` | `story_analysis` → `analyze-story` (empty/absent: these defaults) |
| Story's contract line | required | not needed — finding the contracts is the analysis's job |
| Contract dependencies table | required when 2+ repos | required for every repo, even one |
| Sections the build reads | Fix options, Suggested code fix | Implementation options, Suggested implementation |
| Build order block | when 2+ repos | always |

**Build order.** The harness — not the model — writes a *Build order* block
under the stamp from the Contract dependencies rows: a repo that needs another
repo's contract comes after it (ties keep the files table's order; a cycle is
flagged). Each step says what to do: copy the document unchanged to that repo's
`stories/<feature_id>/<feature_id>-analysis.md`, wait for the provider's PR to
merge and attach its contract files, run `mode: build`. The build run then works
exactly as for a multi-repo bug analysis: only its own repo's rows, only the
ACs tagged `[repo: <name>]` with it, its own contract row. See
`docs/story-analysis-template.md`.

**Each build sees only its own part.** The reviewed document stays ONE file,
copied unchanged to every repo. When a build run reads it, the harness cuts it
down to that repo's part before any model sees it (`harness/analysis_slice.py`,
plain text processing, no model): other repos' rows in tables with a Repository
column, their `### <repo>` subsections of the Suggested implementation / code
fix section, their `[repo: ...]`-tagged ACs and the Build order block are
removed; the Contract dependencies and Repositories tables, the harness blocks
and untagged ACs are kept. The document names every repository by its
`owner/name`: the harness replaces "this repo" in `[repo: ...]` tags, table cells
and headings before publishing, because the same file is read in other repos.
The harness's own checks still read the full
document. If the repo is unknown, only one repo is named, or no AC would be
left for this repo, the full document is used. The log shows
`[analysis-slice]` per phase.

Repos the story may touch must be in `.harness/repo_list.yaml` with good
`purpose` lines — a repo not listed there cannot be found. Raise
`reference_repos_max_analysis` (default 5) for stories that touch more repos.

**Not built yet** (next steps): engine-side evidence collection (callers of the
code a fix touches) and the evidence gates that rest on it; copying the
analysis to the other repos a fix or story spans (done by hand today, following
the Build order block); a check in the
build run that the code the analysis cites has not
changed since. Files a build run adds outside the analysis and the release are
flagged in its PR, not blocked. Do not use analysis
mode on real client bugs before those controls exist.

## Writing repo_list.yaml purposes (repo-purpose workflow)

The analysis and context phases choose which other repos to read from each
entry's `purpose` in `.harness/repo_list.yaml`, so a vague purpose can make them
miss the repo that holds a bug's cause. `.github/workflows/repo-purpose.yml`
(caller sample: `docs/service repo-config/SDLC-Repo-Purpose.yml`) suggests the
line for up to three repos at a time:

1. Clones each repo read-only (shallow; default branch unless `owner/name@branch`).
2. Extracts facts from the code with a script (`harness/repo_purpose.py`): APIs it
   serves, data it owns (Mongo collections, tables), calls it makes (Feign,
   WebClient, OpenAPI client libraries, SOAP), messaging, identity provider,
   Angular routes and HTTP calls, the README's opening lines. Configuration key
   names only — never values.
3. One Copilot call per repo, tools denied, writes a line of at most 40 words from
   those facts only. `facts_only: true` skips it (no credits).
4. Writes a ready-to-paste `repos:` block and the facts behind each line to the job
   summary and the `repo-purpose` artifact. It commits nothing: check each line
   against its facts, then paste it in.

## Unit-test mode (tests for existing code)

`mode: unit-test` adds unit tests to code that has little or no coverage — a
sprint task such as "add unit tests for the claims package", not a story. No
story file is needed: `feature_id` is the task id, and a story file named for it,
if present, is passed to the test author as task notes.

Flow: **baseline build + coverage before** (no AI) → `unit_testing` → build +
coverage gate → `unit_test_review` (of the tests) → `raise_pr`.

The review step was called `code_review` in this mode until December 2026; it
reviews tests, so it now has the same name as build mode's test review. Its
verdict is `.harness/unit-test-review.md`, its retry budget
`max_unit_test_review_retries` (default 2), its model
`phase_models.unit_test_review`, else `review_model`, and its timeout
`phase_timeouts.unit_test_review` (`phase_timeouts.code_review` no longer applies
to this mode). A run started on the older engine resumes on the renamed phase.

- **What to test** — the `unit_test:` block in `.harness/config.yaml`
  (`scope: repo | packages | classes`). The caller workflow template has no
  dispatch input for it. (The engine still accepts an optional `test_targets`
  input that, when filled, replaces the config for one run; a caller that wants
  it can add the input back.) Configuration,
  DTO, `*Application` and similar files are excluded by default (Angular: modules,
  routing, models, environments); `exclude` adds more.
- **Batches** — the harness measures each file's coverage on the baseline build
  and takes at most `max_classes_per_run` (default 5), lowest coverage first. The
  PR lists the files still below target; a later run with a new task id takes the
  next batch. Files already at target are skipped; if all are, the run ends
  without any AI phase.
- **Coverage gate and loopback** — after `unit_testing` the harness builds, runs
  the tests and measures the batch (taken together) against
  `unit_test.min_coverage` (default 90). Below target, or red tests, loop back to
  `unit_testing` with per-class figures, bounded by `max_coverage_retries`,
  `max_build_test_fix_retries` and `unit_test.max_phase_runs` (default 5); then halt
  for a person.
- **Production code is frozen** — `unit_testing` may write test files only, and
  every loopback (red build, coverage, review) goes to `unit_testing`. Behaviour
  that looks wrong is not asserted and not fixed: the test author lists it in
  `.harness/suspected-defects.md` and the harness copies it into the PR.
- **Review** — the reviewer judges the tests: no-assertion tests (`ASSERTION`),
  wrong expectations (`CORRECTNESS`), real network/DB/files/sleeps (`ISOLATION`),
  real-looking personal data (`SECURITY`), reflection or weakened existing tests
  (`CONTRACT`). Coverage itself is never a review finding.
- **PR** — test files only, titled `Harness unit tests: <id>`, with a measured
  before/after coverage table appended by the harness.
- Requires `runs_build: true` (the run cannot measure coverage otherwise). In
  this mode `skip_phases: [unit_testing]` is ignored. It is refused for a repo
  set to `unit_tests: none`.

### Repos with no unit-test set-up (`unit_tests: none`)

Some repos have no test sources and no test libraries in their build. The
toolkit's backend defaults still ask for JUnit 5 + Mockito tests, so the planner
lists Mockito as a needed class and the External Classes check stops the run on
every story. Set `unit_tests: none` in `.harness/config.yaml` for such a repo
(`unit_tests_none.py`):

- `unit_testing` is skipped and the coverage gate is off (`min_coverage` 0).
- context, design, prompt_steps, coding and code_review are told the repo has no
  unit-test set-up, that this overrides any default test constraint, and not to
  write tests, test classes or test dependencies.
- Test-framework rows (JUnit, Mockito, AssertJ, Hamcrest, Reactor Test, Spring
  Test…) are dropped from the External Classes check before it decides to halt,
  and logged; any other unknown class still halts.
- The PR's Evidence says no unit tests were written because of this setting.
- Analysis mode reads the setting of each repo it can see (this repo, and each
  cloned reference repo whose `.harness/config.yaml` is committed). For a repo
  set to `none` it writes regression rows and acceptance criteria as manual
  checks; if the published document still asks for automated tests in a fix
  repo set to `none`, the PR checklist says so.

Default `unit_tests: required` keeps today's behaviour. Adding a test set-up to
such a repo is a build change for its owners; change the setting back after it.
- **Tests that already fail on the base branch** (Maven; see the baseline check)
  are never changed by default. The test author triages each one that belongs
  to a class in the batch — `STALE` (the expectation is out of date), `DEFECT`
  (the code looks wrong) or `FLAKY` — in `.harness/failing-tests-triage.md`,
  and the PR lists them with that triage. An edit to any already-failing test
  is put back by the harness; deleting one sends `unit_testing` back.
- **Opt-in repair** — `unit_test.repair_failing: true` lets the test author fix
  a test it marked `STALE`, for a class in the batch (those classes go first in
  the batch). The test is kept under its name, the repair must pass at the
  build gate (it is no longer ignored there), and the reviewer sees it before
  and after: a repair that just copies what the code does, or that removes,
  loosens or disables a check, is blocking. `DEFECT` and `FLAKY` tests are
  never repaired. Build mode has no repair: an edit there to an
  already-failing test is kept (the story may need it) and marked in the PR.
- **Angular repos with out-of-date specs** — `test_scope: "changed"` makes the
  build gate run only the spec files the run wrote or changed (`ng test
  --include=<file>`), in both build and unit-test mode; the baseline check runs
  `compile_command` (e.g. `npx ng build`) instead of the old suite. Coverage is
  measured on the changed files only. The test entry point itself (`src/test.ts`,
  `zone.js/testing`) must work. See Mode C in `docs/config-reference.md`.
- **No test written** — `unit_testing` must write or change a test, or (build
  mode only) write why none is needed to `.harness/no-tests.md`; that reason goes
  into the PR. Otherwise it is sent back once, then the run halts (`no_tests`).

### Resuming a halted run

One rule for developers: **make every change on the story (base) branch** — the
story, its attachments, `.harness/config.yaml`, and any code a halt asks for.
Never commit to `harness-wip/<feature>`; it belongs to the harness.

On `resume=true` the workflow:

1. Uses the base branch recorded when the run started (`base` may be left blank;
   a different `base` is refused).
2. Saves the working branch as `harness-wip-backup/<feature>` (one per feature,
   replaced each resume, deleted with the working branch on a clean success).
3. Takes `.harness/config.yaml` and `.harness/repo_list.yaml` from the base
   branch. The log lists every setting that changed since the last attempt and
   warns about changes that only affect phases this resume will not redo. A
   config that does not parse stops the run with its line number (fresh runs
   too), instead of running on the built-in defaults.
4. With `discard_code_on_resume: true` (the default), a run that reached
   `coding` re-enters at `coding` on a tree rebuilt from the **current tip** of
   the base branch, so a fix pushed there is included. Context, design and the
   approved plan are kept; only the code is redone.
   `.github/copilot-instructions.md` goes back to what `repo_instructions` wrote.
   A `start_phase` after `coding` is refused while this is on — set
   `discard_code_on_resume: false` on the base branch to keep the code and, for
   example, retry only `unit_testing`.
5. With `discard_code_on_resume: false`, the latest base branch is merged into
   the working branch first (before step 3), so a code fix pushed there (for
   example a `pom.xml` dependency) is included. Conflicts in harness files
   (`.harness/`, the story folder) are settled automatically. A conflict in any
   other file stops the resume and lists two options: merge the base into
   `harness-wip/<feature>` yourself and push, or set
   `discard_code_on_resume: true` for a clean code run from the base, which
   keeps every manual change made there.

### Where the code PR goes (pr_target_pattern)

With `pr_target_pattern` set in the caller workflow (e.g. `feature/*`), code PRs
(build, unit-test) go to the branch the story branch was created from, found at
the start of the run: of the matching branches, the one sharing the most recent
commit with the story branch. The story branch stays the harness workspace and
is never merged up, so `stories/`, `.harness/config.yaml`, `repo_list.yaml` and
the analysis document never reach feature or master. The PR carries the run's
code and any code fix pushed on the story branch. Analysis PRs still go to the
story branch. When no branch matches or two match equally, the run stops before
any model call and asks for `pr_target` on the run form. Unset: code PRs go to
the story branch, as before.

### Answering clarifications, and learning from the answers

- **Answer in the story, then resume.** When the context gate halts on
  `[NEEDS CLARIFICATION]`, answer each question in `stories/<feature_id>-story.md`
  on the **base** branch (preferably as a new acceptance criterion) and re-run with
  `resume=true`. A resume at `context` re-reads the story from the base branch and
  warns if it has not changed. A resume at a later phase keeps the original story,
  because the plan and code were built from it.
- **Answers in any form.** Developers may answer under any heading (e.g.
  "Response to clarification"), with or without repeating the question. Each
  halt's questions are kept in `run-state.json`, and on resume the `context` and
  `documentation` phases receive them so answer-only responses can be matched to
  their questions. (A fresh run, `resume=false`, starts without them.)
- **A missing context file is not a question.** If the context phase writes no
  file, the run halts as `artifact_missing`. Only a file written in that attempt is
  scanned, so an old context file left in the folder cannot pass the gate.
- **Answers become decisions.** The documentation phase sorts each answer in the
  story: a rule for this service, a one-off detail of this story, or (when
  toolkit proposals are on) a toolkit fix. Developers need not tag anything; a tag
  (`[service]`, `[story-only]`, `[toolkit-skill]`, `[toolkit-instruction]`) only
  overrides that call. Service rules are written to `docs/decisions/<feature_id>.md`
  on the WIP branch and carried into the **harness PR** — the only `docs/` path the
  PR includes — so the reviewer approves them with the code. Once merged into the
  base branch, the `context`, `design`, `prompt_steps` and `validation` phases of
  every later story in that service load them, whoever runs them.
- **Toolkit fixes become toolkit PRs.** With the caller input
  `toolkit_proposals: true`, a proposed edit to an existing toolkit skill or
  instruction is raised as a PR on the toolkit repo for its owner to review; it is
  never merged automatically. It uses `TOOLKIT_PR_TOKEN` if passed, otherwise
  `COPILOT_GITHUB_TOKEN`, which must then be able to push to the toolkit repo.
- **The service's own `.github/copilot-instructions.md`** is inlined in every phase
  and listed in the capability manifest. Because about half of stories are worked
  outside the harness, the harness keeps this file current for IDE users too: the
  `repo_instructions` phase creates it when the repo has none, and the
  documentation phase appends each new service rule under "Service rules (from
  answered clarifications)". A documentation-phase edit that removes more than 10%
  of the file is reverted. Both changes ship in the harness PR for review. Set
  `manage_copilot_instructions: false` to turn this off.
- `python harness_report.py metrics/` reports clarification rounds per feature,
  re-runs on an unchanged story, and questions asked again in the same story or in
  another story of the same repo. It also reports per-STORY figures (runs, nano-AIU,
  tokens, context-phase nano-AIU, phase reruns and loopbacks per completed story,
  halted runs included) and the lessons summary (see below).
  `--summary-json` prints the same as one JSON object: keep it as a baseline.
- **Lessons (memory step 1, write-only).** Each gate failure is recorded in
  `metrics/lessons/` with how it was cleared: `validated` when the agent's own
  edits in the same run cleared it with inputs unchanged, otherwise `inconclusive`
  with the reason. No code is stored and nothing is fed back into prompts yet;
  lead approval and retrieval of approved lessons are later steps.

---

## The gates

Each gate sits between phases and is enforced by the engine, not the model.

- **Context gate** — scans the context file for two markers from the
  `build-context` skill. `[NEEDS CLARIFICATION]` **always blocks, in every mode.**
  The feasibility verdict (`VERDICT: GO / NO_GO` with `[BLOCKER]: (CLASS)`) blocks
  only when `blocker_gate: blocking` — except `(SCOPE_MISMATCH)`, the story
  belongs to another repository, which halts in every mode (`off` included).
  A story overrides it with `**Scope confirmed:** this repository`; the
  override is stated in the PR.
- **Write boundary (the interlock)** — every file the agent attempts to write, in
  every phase, is checked against that phase's allowed-writes globs. Any
  out-of-bounds write fails the phase immediately with `BOUNDARY_VIOLATION`. This
  is a pure function with no SDK dependency, and it is the one behaviour proven by
  automated test before any credits are spent.
- **Plan-path gate** — after `prompt_steps`, the engine reads the plan's Impacted
  Files and confirms every planned path sits under a package root that actually
  exists in the repo. A plan that guessed a package name (a path under a root that
  isn't there) halts here, before the expensive coding phase — the coding phase
  cannot create arbitrary directories, so such a plan is unexecutable. New
  sub-packages under a real root are allowed.
- **Scope gate** — after coding, the engine compares what was created against the
  approved plan. An unplanned **edit** to an existing file is allowed (flagged for
  review); **creating** a production class the plan never listed is a hard
  `SCOPE_VIOLATION`. A second check independently rejects **duplicate classes**
  (the same class name at two paths), which is the symptom that a bad plan or a
  workaround produces.
- **Fix-loop file limit** — when the build gate or the compile check sends
  `coding` back, it may edit only the plan's files, files this run had already
  changed, and a file the compiler names in a compile error. An edit to any
  other existing production file is reverted (kept as
  `.harness/unplanned-edits.patch`) and the run halts for the developer. A
  failing test's stack trace does not count as naming a file. Loops ordered by
  the reviewer or the AC gate are not limited. See `harness/fix_scope.py`.
- **`runs_build`** — set in the service repo's `.harness/config.yaml` only
  (not set = `true`). The caller workflow's old `runs_build` input is accepted
  and ignored. It switches the baseline build check, the compile check, the
  build gate and the coverage gate on or off together.
- **Compile check** — with `runs_build: true`, the harness compiles the
  production code right after `coding`, before `code_review`. A compile error
  goes straight back to `coding` (bounded by `max_compile_fix_retries`, and not counted against
  `max_phase_runs`). The
  command is `compile_command`, or is derived from a plain Maven `test_command`;
  for any other build set `compile_command`, or the check is skipped. See
  `harness/compile_check.py`.
- **Stall guard** — a model request that stays open with no session event of
  any kind for `stall_timeout` seconds (default 180, 0 = off) is treated as hung:
  the session is aborted, the files the attempt changed are put back, and the
  phase runs once more in a fresh session within the same phase timeout. It is
  not counted against `max_phase_runs`. If the retry also stalls, or less than a
  third of the phase timeout is left, the phase halts as SDK_ERROR ("model
  stalled"). Sessions are created with streaming on while the guard is active.
  See `harness/stall_guard.py`.
- **Review gate** — the independent reviewer's verdict must be present and parse.
  A stale verdict file from a previous attempt is deleted before the reviewer
  runs, so "the file exists" means "the reviewer wrote it this attempt." Blocking
  findings are limited to five classes: correctness, contract,
  reactive/concurrency, security, error handling. A finding the reviewer labels
  as style (or writes as a `[NOTE]`) never blocks. A `CHANGES_REQUESTED` verdict
  is turned into PASS only when every finding is labelled that way, and the log
  says so; a finding with no recognised class, or an objection written as
  prose, blocks.
- **Baseline build check** — with `runs_build: true`, before the first AI phase of a
  fresh run the harness runs `test_command` once on the untouched base code. A
  missing library or a compile error halts there, before any model call. Tests
  that already fail are recorded and the run continues: the validation gate then
  fails only on tests that are not on that list, the phases are told to leave
  them alone, and the pull request lists them. The result is saved on
  `harness-metrics` (`metrics/baseline/`), keyed by the base commit, the
  library-store commit and the command, so the build is repeated only when one
  of them changes. See `harness/baseline.py`.
- **Validation gate** — after the `unit_testing` phase, the harness itself runs the
  configured test command (`test_command`, default `mvn test`). A non-zero exit is
  `VALIDATION_FAILED` and halts the run before it advances. The agent does not run
  the tests; the harness does.
- **Coverage gate** — line coverage on the **changed classes only** must meet
  `min_coverage` (default 90%).
- **AC conformance gate** — after the `validation` phase, reads
  `.harness/validation.md` and requires a verdict for every acceptance criterion:
  MET / NOT_MET / UNVERIFIABLE. Blocks only when `ac_gate: blocking`.
  NOT_MET loops back to `coding` with the validator's evidence, up to
  `max_ac_retries`, then stops for a person. **No verdict** means nobody checked the
  criterion, not that the code is wrong, so it never goes to `coding`: validation
  alone runs once more for the missing ids (before any NOT_MET is sent to `coding`),
  and what is still missing goes to the PR as "not checked by the harness". No
  verdict on any criterion stops the run. UNVERIFIABLE never loops to `coding` either (`unverifiable_handling`,
  default `test_then_checklist`): one the validator marks `Resolve by: TEST` goes to
  `unit_testing` to add a test; `MANUAL` ones, and anything still unverified, are
  listed in the PR as an unticked reviewer checklist, which the service repo's
  `ac-checklist` workflow (`docs/service repo-config/ac-checklist.yml`) fails on
  until every box is ticked. Make that check required in branch protection to
  block the merge.
  Criteria tagged for another repository (`- AC-1 [repo: dx_other-service]: …`,
  written by `analyze-bug` for a multi-repo fix) are left out of this gate and
  listed in the PR as checked by that repository's own run; untagged criteria
  belong to this repository. If every criterion is tagged for another
  repository, the run halts right after `context`.
  **One list:** after `context`, the context file's criteria are the only ones the
  later phases see; the harness puts the exact ids and text in each prompt and takes
  the story's own list out. Right after `context` it checks that every numbered
  story criterion is there, as itself or split (AC-3 → AC-3.1, AC-3.2): if not,
  `context` runs once more, then the run stops before any code is written
  (`ac_gate: off` skips the check).

### Advisory vs blocking

`blocker_gate` and `ac_gate` ship **advisory** on purpose. Both can stop a run
early, and switching them to blocking before their verdicts have been seen to be
right on a given codebase is how a new control loses trust. Move them to blocking
once the verdicts look sound. Clarifications and the write boundary always block,
in every mode.

---

## Control limits

There are three independent ceilings. All are real; each guards a different loop.

| Limit | Config / location | Counts | Default |
|-------|-------------------|--------|---------|
| Iteration cap | `max_iterations` per phase (`phases.py`) | inner agent attempts accumulated within one phase — a credit guard | 4–12, per phase |
| Per-gate retry | `max_review_retries`, `max_unit_test_review_retries`, `max_ac_retries`, `max_coverage_retries` | loop-backs from a specific gate to its loopback phase | 2 each |
| Global cap | `max_phase_runs` | total phase runs across **all** loop types | 3 |

The global cap is the outer bound across all loop types; the per-gate retries
(2 each) operate beneath it.

---

## How a run is triggered

The service repository holds a thin caller workflow (~30 lines,
`workflow_dispatch` only) that calls this engine's reusable workflow at `@v1`.
Runs execute on GitHub-hosted Ubuntu runners.

Three repositories are involved:

| Repo | Contents |
|------|----------|
| `SDLC-Harness` | The Python engine + the reusable workflow (this repo) |
| `YOUR-TOOLKIT-REPO` | Skills + instruction files, fetched at run time, never committed to service repos |
| service repo | Service code + the thin caller workflow + `.harness/config.yaml` |

At run time the engine fetches the toolkit fresh, so the standards applied are
always current and are never copied into the service repo.

### Branches created per run

- `harness-wip/<feature>` — resume point, force-pushed as the run progresses
- `harness-wip-backup/<feature>` — the working branch as it was before the last
  resume; deleted with the working branch on a clean success
- `harness-audit/<feature>/<date>-<outcome>-<run_id>` — the audit trail
- `harness-metrics` — accumulates one metrics record per run
- `harness/<feature>/<date>-<run_id>` — the branch the pull request is opened from
- `harness/<feature>/analysis-<actor>-<date>-<run_id>` — analysis mode: the branch
  of the document-only pull request

---

## Models per phase

| Phase | Model | Why |
|-------|-------|-----|
| default (all phases) | `gpt-5-mini` | — |
| `code_review` | `claude-haiku-4.5` | a different vendor from the coder, deliberately |
| `design`, `validation` | `claude-sonnet-4.5` | architecture trade-offs and per-AC judgement |
| `bug_analysis` (analysis mode) | the default, unless `phase_models.bug_analysis` is set | root-cause reasoning; set a stronger model here |

Set in `.harness/config.yaml` (`model`, `phase_models`, `review_model`).

---

## Module layout

Flat package under `harness/`.

| File | Responsibility |
|------|----------------|
| `run.py` | The CLI entry point (`init`, run) |
| `state_machine.py` | The deterministic engine; walks the phases in order, advances only on pinned exit codes |
| `phases.py` | The ten-phase spine, declared: each phase's name, allowed writes, artifact, iteration cap. Also the analysis-mode sequence and the helpers that pick a sequence by run mode |
| `failing_tests.py` | Tests that already fail on the base branch: which belong to the batch, the triage file, the guard that puts back edits to them (unit-test mode) or marks them in the PR (build mode), the opt-in repair of `STALE` ones, and the reviewer's before/after view |
| `unit_test_mode.py` | Unit-test mode: scope resolution and excludes, per-file coverage from JaCoCo / Istanbul, batch selection, the config overrides that send every loopback to `unit_testing`, its prompts, review dossier and PR coverage table |
| `unit_test_review.py` | Build mode's `unit_test_review` phase: when it is skipped, its review material (tests this run wrote or changed, with diffs, and the production files it changed), prompt and loopback feedback |
| `test_deps.py` | Test libraries a JVM module declares (Gradle test configurations, Maven test scope), read from the build files up to the repo root and put in the `unit_testing` prompt so the agent uses only what is on the test classpath |
| `analysis.py` | Analysis mode: the analysis gate (open questions halt), the analysed-source stamp, publishing the document to the story folder, the PR body |
| `release_scope.py` | Analysis mode: reads the bug report's Release PRs, fetches their files, flags fix files outside them in the document and PR; build mode: reads the reviewer's Approve / Reject decisions |
| `repo_purpose.py` | Repo-purpose workflow: clones up to 3 repos, extracts facts from their code, asks Copilot for one `repo_list.yaml` purpose line each; job summary only |
| `unit_tests_none.py` | `unit_tests: none`: repo with no unit-test set-up — skips unit_testing and coverage, prompt override, drops test-framework rows from the External Classes halt, PR note |
| `repo_list_check.py` | Start of run: every repo and branch in `.harness/repo_list.yaml` must exist on the server; analysis runs halt on a wrong one, build runs warn, unit-test mode is not checked |
| `reference_repos.py` | Reads `.harness/repo_list.yaml`; clones a listed repo when the context phase (build) or bug_analysis phase (analysis) asks for it, read-only, for that phase only; limit per run from `reference_repos_max` / `reference_repos_max_analysis` |
| `plan_check.py` | The plan-path gate; after `prompt_steps`, verifies each planned path sits under a real package root before coding runs, halts on external classes the plan marks UNKNOWN or NEW_DEPENDENCY, and halts on `<placeholder>` file paths that match no existing file (a one-folder placeholder such as `properties/<env>/x.properties` that matches files is read as `*`) |
| `stall_guard.py` | B9: spots a model request that never returns (open call + no event for `stall_timeout`), puts the files back and lets the phase run once more within its timeout |
| `tests_written.py` | #7: `unit_testing` must write a test or give a reason in `.harness/no-tests.md`; on a resume, tests the story already has count |
| `scope_gate.py` | #20: a story that belongs to another repository (SCOPE_MISMATCH) halts after context in every `blocker_gate` mode |
| `classpath_check.py` | Checks a flagged external class against the module's real compile classpath before the run halts. A class inherited from a parent POM or pulled in transitively is cleared and the run continues; only a class genuinely absent halts. Needs `runs_build: true`; when the classpath cannot be resolved nothing is cleared |
| `contracts.py` | The pinned exit-code contract the orchestrator speaks |
| `executor.py` | The PhaseExecutor: builds the prompt, runs the agent, enforces the write boundary, iteration cap, artifact and scope checks |
| `boundaries.py` | The write-boundary interlock as a pure function (`is_write_allowed`) |
| `state.py` | The run state, persisted to `.harness/run-state.json`; makes a run resumable |
| `sdk_runner.py` | The real AgentRunner, backed by the Copilot SDK — the only file that talks to Copilot |
| `fake_runner.py` | A no-network, no-credit stand-in that can be told to misbehave, for testing the interlock |
| `clarification.py` | The context gate (clarifications + feasibility) |
| `review.py` | The code-review gate (parses the independent reviewer's verdict) |
| `validation.py` | The test/coverage validation gate; the harness shells out to the configured test command after `unit_testing` — the harness runs the tests, not the agent; on a red build it attaches failing-test detail from surefire reports (Maven) or `build/test-results` XML (Gradle) |
| `ac_validation.py` | The AC conformance gate; reads `.harness/validation.md` after the `validation` phase and judges each acceptance criterion; the one criteria list given to every phase after `context`, the check that context dropped none of the story's, and the validation re-run for missing verdicts |
| `halt_gates.py` | The closed vocabulary of reasons a run may stop |
| `blocked.py` | Lets a phase declare a change it is not permitted to make, and halt cleanly |
| `resume.py` | Re-enters a halted run at a chosen phase without redoing passed phases |
| `execution_record.py` | Appends the actual-vs-approved execution record; backs the scope gate |
| `config.py` | Loads `.harness/config.yaml`; supplies defaults when absent |
| `story_source.py` | Where the story comes from: `stories/<feature_id>-story.md` (or `<feature_id>.md`), else `story_file` |
| `metrics.py` | Writes one metrics record per run (one file per run, not a shared append log) |
| `ai_credits.py` | Reads actual AI-credit consumption from GitHub's billing API |
| `harness_report.py` | Aggregates the per-run metrics records, per run and per story, and the lessons |
| `lessons.py` | Records each gate failure and how it was cleared (`metrics/lessons/`); write-only |
| `audit_summary.py` | Prints a human-readable audit summary for the most recent run |
| `list_models.py` | Lists the models available to the Copilot login, with image (vision) support and limits; with `--repo`, checks each model `.harness/config.yaml` pins against that list. Runs automatically in every run ("List available models" step). Spends no credits |
| `test_boundaries.py` | Proves the write-boundary interlock before any SDK or credit spend (14 tests) |
| `test_learning.py` | Clarification fixes: context-file guard, story refresh on resume, knowledge loading, repeat-question report |

---

## Configuration

All per-repo behaviour lives in `.harness/config.yaml` in the service repo. The
engine, skills and instruction files are central and shared; the build command,
quality bar and gate modes belong to the service. Start from
`docs/service repo-config/config-backend.yaml` or `config-frontend.yaml`: every
setting grouped by purpose (repo and stack, build and tests, unit tests and
coverage, models, skills, gates, retries, other repos, attachments, contracts,
knowledge, cost), one line each with its accepted values. The detail and the
lessons behind the values are in `docs/config-reference.md`. Key
settings: `test_command`, `min_coverage`, `write_exclude`, `model` /
`phase_models` / `review_model`, `blocker_gate`, `ac_gate`, `max_phase_runs`.

---

## Before you run in your environment

The engine ships with placeholder identifiers. Substitute these before the first
run in a new organization:

- `YOUR-ORG` → your GitHub organization name
- `YOUR-TOOLKIT-REPO` → your toolkit repository name/path
- The caller workflow's reusable-workflow reference → your `SDLC-Harness` location
- `.harness/config.yaml` → your test command, target module and validation scope
- `.harness/repo_list.yaml` → other repos context may ask to read, or `repos: []`. Required on every fresh run; add `!.harness/repo_list.yaml` to `.gitignore`. See `docs/service repo-config/repo_list.yaml`

Environment notes:

- **Runners.** Verified on GitHub-hosted Ubuntu. A self-hosted requirement is a
  workflow-file change, not an engine change.
- **CI platform.** The engine is plain Python. Porting to another CI system
  (e.g. CloudBees) is a workflow-file change, not an engine change.
- **Credit reporting** requires the `Plan: Read` permission and is unavailable for
  org-billed Copilot seats; expect blank credit metrics on org-billed seats. The
  run itself is unaffected.

---

## Known limitations

State these openly.

- **A story needing a new dependency halts.** No phase may write `pom.xml`. The
  coding phase declares `.harness/blocked.md` and the run stops with instructions
  to add the dependency on the base branch and resume. Deliberate, but a real constraint.
- **Already-failing tests are itemised for Maven only.** The baseline check reads
  surefire/failsafe XML reports. A build that writes none (Angular/Karma, Gradle)
  cannot say which tests fail, so a failing base build halts there. A test that
  already fails cannot catch a fault in the code it covers, and a test that
  fails only sometimes may be recorded as already failing. They stay red until
  a person fixes them or a unit-test run with `repair_failing: true` repairs a
  stale one; the triage and the PR list keep them visible meanwhile. The guard
  compares Java method text: it finds a test method by name, so an overloaded
  test method is matched by its first declaration.
- **Bug-fix analysis is at its first step.** Analysis mode produces a reviewed
  root-cause and impact document (see "Analysis mode"). The engine does not yet
  collect caller evidence itself, read other repositories, or bind the later
  build run to the approved document; test-before-fix is not built.
- **Skill attribution is best-effort.** The SDK reports its own agent rather than
  the repo skills it loaded, so per-run skill attribution is approximate.
- **Local runs have no enforcement.** A helper exists to run phases locally with
  freshly fetched standards, but it cannot enforce the sequence or record the run.
  Enforcement is a property of the CI path only; local is for development.

---

## Running the tests

From `harness/`:

```
python -m pytest test_boundaries.py -q
```

This proves the write-boundary interlock (14 tests) with no network and no credit
spend, using the fake runner.
