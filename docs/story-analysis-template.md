# Story template — story analysis (one story, several repos)

Use this when one story needs changes in more than one repository — a frontend
and its backend, or several backend layers — or when you are not sure which
repositories it touches. Run it with `mode: story-analysis` in the repo where the
story starts (usually the one with the screen or the API the story names). The
run changes no code: it writes one document, reviewed in a pull request, that
becomes the build story of every repository it names.

Commit the story to the story branch as `stories/<feature_id>/<feature_id>.md`.
Put designs, prototypes (`.html`, images) and any contract you already have in
the same folder. Mocked data only: the story and every attachment are scanned
for PII/PHI before any model call.

`mode: story-analysis` is what makes it a story analysis (the caller workflow's
mode list must offer it). No contract line is needed: the analysis works out
which repository needs which contract.

---

```markdown
# <feature id>: <story title>

**Release PRs:** <optional: #412, #418 — the release's pull requests, or None>

## Description
As a <role>, I want <capability>, so that <benefit>.

## Acceptance criteria
1. <criterion, as written by the product owner>
2. <...>

## Known facts (optional — each one saves a question)
- Data source: <which API / field says, e.g., whether a member has Rx coverage>
- Repositories you already know are involved: <owner/name, ...>
- Integrations: <SSO target URL, existing service to reuse>

## Attachments
- <file name> — <what it shows, which acceptance criterion it belongs to>
```

---

## What comes back

`stories/<feature_id>/<feature_id>-analysis.md` in a document-only pull request:

- the repositories the story changes, the files in each, and why;
- a **Contract dependencies** row per repository (None, or the repository whose
  new or changed contract it needs);
- a **Build order** block written by the harness from those rows;
- acceptance criteria, each tagged `[repo: <name>]`;
- open questions as `[NEEDS CLARIFICATION]` lines — the run halts on them;
  answer in the story and resume.

## After the merge

Follow the Build order block, one repository at a time:

1. Copy the merged document, unchanged, to that repository's
   `stories/<feature_id>/<feature_id>-analysis.md` on its base branch.
2. If it needs an earlier step's contract: wait for that pull request to merge,
   then add the provider's contract files to the same folder (backend: its
   OpenAPI file; Angular: its `store/` folder).
3. Run the harness there with `mode: build`. It builds only that repository's
   rows and checks only its own acceptance criteria.

## Limits

- Only repositories listed in `.harness/repo_list.yaml` can be read; good
  `purpose` lines decide which ones the analysis asks for. Up to
  `reference_repos_max_analysis` (default 5) per run.
- The analysis reads code; it compiles and runs nothing.
- Copying the document to each repository is done by hand today.
