# Harness metrics dashboard

`tools/metrics_dashboard.py` turns the per-run metrics files on each service
repo's `harness-metrics` branch into one self-contained HTML page (it opens
offline, with no external files) plus an optional CSV of runs.

The page has three tabs:

- **Run insights**: runs, cost, work by type, where runs stop, story readiness,
  cost and time by type of work, and every story with its runs.
- **Value & KPIs**: active users, tokens, estimated spend, hours saved, cost
  avoidance by type of work, a breakdown by sprint / release month / month, and
  where issues were found.
- **Trend**: small line charts by sprint, release month or month (adoption,
  output by type, quality, issues, cost, time, value), with the same figures in
  a table. With fewer than two periods it says there is not enough data to show
  a trend. The sprint / release month / month filters do not apply on this tab;
  sprint and release month come from the tag file, and runs not in it are left
  out of those trends (the page says how many).

Filters: Repository, plus ONE of Sprint, Release month or Month at a time.

## Running it

In CI, use the caller workflow in [`metrics-dashboard.yml`](metrics-dashboard.yml)
(copy it to `.github/workflows/` on the default branch of a repo that holds
`COPILOT_GITHUB_TOKEN`).

By hand:

```
python tools/metrics_dashboard.py <folder-with-metrics-json> -o harness-dashboard.html \
    --csv runs.csv --tags story-tags.csv --blended-rate 50
```

## The tag file (optional)

The metrics record what the harness did. What it cannot know (sprint, release
month, how long the work would take by hand, what reviewers found) comes from a
CSV the team keeps by hand. In CI it lives at
`harness-dashboard/story-tags.csv` on the default branch of the repo that runs
the dashboard workflow.

One row per story and type of work. A bug that is analysed and then fixed has
two rows: one `bug_analysis`, one `build`. See
[`story-tags.sample.csv`](story-tags.sample.csv).

| Column | Required | Meaning |
|---|---|---|
| `story` | yes | Story / feature id, as given to the harness (e.g. `OP014-39827`) |
| `type` | yes | `build`, `bug_analysis`, `story_analysis` or `unit_test` |
| `sprint` | no | Sprint name, e.g. `Sprint 24` |
| `release_month` | no | Release month, e.g. `Dec 2026` (`release` also accepted) |
| `manual_effort_hours` | no | Planned effort to do this work WITHOUT the harness |
| `dev_hours_with_harness` | no | People's time with the harness: writing the story, answering clarifications, reviewing and fixing the PR |
| `issues_found_in_pr_review` | no | Issues a reviewer found in the harness PR before merge |
| `defects_found_later` | no | Defects raised later against the merged change |

- Header names are case-insensitive. Hours may be written `24` or `24 hrs`.
- Leave a cell blank when unknown. A blank shows as `-`, never as 0.
- Rows with an unknown type or a non-number are skipped and listed at the foot
  of the page and in the workflow log. A story + type listed twice uses the
  first row.
- Runs whose story + type is not in the file show as **Untagged** for sprint
  and release month.

## How the value figures are worked out (all estimates)

For each **completed** story + type with `manual_effort_hours`:

- effort with the harness = harness run time + `dev_hours_with_harness`
- hours saved = `manual_effort_hours` - effort with the harness
- value = hours saved x blended rate
- net cost avoidance = value - estimated AI cost of all that item's runs

The blended rate comes from the workflow input `blended_rate` and can be
changed on the page. The AI cost is the engine's estimate (nano-AIU converted
at the repo's configured rates); reconcile it with the organisation's Copilot
billing report before quoting it as spend.
