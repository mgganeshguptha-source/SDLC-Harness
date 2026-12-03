# Bug report template — analysis mode

Use this for a run with `mode: analysis`. Commit the report to the story branch
as `stories/<feature_id>.md` (or `stories/<feature_id>/<feature_id>.md`). Put the
evidence files in `stories/<feature_id>/` on the same branch: log extracts as
`.log` or `.txt`, screenshots as images, request and response samples as `.json`.

Use mocked data only. The harness scans the report and every attachment for
PII/PHI before any model call and halts on a match.

The more evidence the report carries, the less the analysis has to ask. Without
a stack trace, log lines or reproduction steps, expect the run to halt with
questions instead of naming a root cause.

---

```markdown
Title: <one line — what is wrong>

**Requires a new or changed contract from:** None

**Release PRs:** <#412, #418 — the pull requests of the release this bug was found in, or None>

Environment: <where it was seen: environment, release or branch, date>

Expected behaviour: <what should happen>

Actual behaviour: <what happens instead; the exact error text if there is one>

Steps to reproduce:
1. <step>
2. <step>

Frequency: <always / sometimes — and under what conditions>

Evidence:
- Stack trace: <paste here, or name the attached file>
- Log lines: <paste here, or name the attached file>
- Request / response: <name the attached file>

Suspected area (optional): <class, screen or endpoint, if known>

Already ruled out (optional): <what has been checked>

Attachments: <the files in stories/<feature_id>/ and what each shows>
```

---

## Release PRs

List the pull requests (in this repository) that make up the release under
test: `#412`, `412` or a PR URL. The harness reads the files they changed and
flags, in the analysis, every application file the proposed fix would change
outside them. Pull requests in other repositories are listed but not checked.
`None` (or no line) skips the check; the analysis says so.

The token in `COPILOT_GITHUB_TOKEN` must be able to read those pull requests. If
one cannot be read, the run halts before the model is called.

## What comes back

A pull request into the story branch with one file,
`stories/<feature_id>/<feature_id>-analysis.md`: symptom, execution path,
root cause with file and line, alternatives ruled out, fix options, impact
analysis, regression scope, open questions, a **suggested code fix** and
**acceptance criteria**. No code is changed.

Review it in the pull request: edit the suggested code fix and the acceptance
criteria where needed, fill its **Lead approval** section, set **Approve** or
**Reject** for each row of its **Release scope check** table (when there is
one) and merge. Then run the harness again for the same `feature_id` with
`mode: build`. The build run reads `<feature_id>-analysis.md` as its story;
this bug report is not changed and not used by it. The build run halts if a
criterion still holds template text, if a release-scope row has no decision,
or if it changes a file you rejected.

## If the run halts with questions

The analysis could not establish a root cause from the evidence. Add what it
asks for to the report (or as files in the story folder) on the story branch,
then re-run with `resume: true` and the same base.
