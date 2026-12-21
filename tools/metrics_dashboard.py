#!/usr/bin/env python3
"""
metrics_dashboard.py - build a static HTML dashboard from SDLC-Harness run metrics.

Reads the per-run metrics JSON files that every run publishes to the
harness-metrics branch (metrics/<yyyy>/<mm>/<feature>-<run>.json) and writes ONE
self-contained HTML file (no network, no external files) that can be opened in
any browser and circulated.

USAGE
    python tools/metrics_dashboard.py <input_dir> [-o dashboard.html] [--csv runs.csv]
        [--nano-per-credit 1e9] [--usd-per-credit 0.01]
        [--tags story-tags.csv] [--blended-rate 50]

    --tags         optional CSV the team keeps by hand, one row per story and type
                   of work (see TAG_COLUMNS). It adds sprint, release, manual
                   effort and review findings to the Value & KPIs tab.
    --blended-rate USD per hour used to value effort. Changeable on the page too.

    <input_dir>  a folder holding metrics JSON files copied from one or more
                 service repos. It is searched recursively, so any layout works
                 (e.g. one sub-folder per repo). run-state.json, run-summary.json
                 and any JSON that is not a run-metrics file are skipped.

RULES APPLIED (stated on the page as well)
    - A STORY is (repo, feature_id). Its runs are ordered by started_at.
    - Story usage  = sum of nano_aiu_total over its runs. Each file's total covers
      only the phases that run executed (a resumed run carries earlier phases'
      per-phase values forward, so per-phase values are NOT summed blindly).
    - Phases a run executed = phases with a tokens_<phase> key, accepted only when
      their nano-AIU adds up to nano_aiu_total (1% tolerance). Otherwise all
      phases with usage are tried; if neither adds up the run is counted as
      "not reconciled" and reported in the page's data notes.
    - A story is COMPLETED when its latest run has status "done". The AC verdict
      is shown beside it and is not used to decide completion.
    - Halt gate / reason are read only from runs whose status is not "done"
      (a resumed run can carry a stale halt_gate from the earlier attempt).
    - COST is an ESTIMATE. Schema 16+ records carry est_ai_credits_total /
      est_usd_total and the rates the run used (the repo's .harness/config.yaml),
      and those stored figures are used as they are. Older records are converted
      here from nano_aiu_total with --nano-per-credit / --usd-per-credit (defaults
      match the engine: 1e9 nano-AIU = 1 AI credit, 1 AI credit = $0.01). The page
      says how many runs used each source. Story cost = sum of its runs' cost.

Python 3.8+, standard library only.
"""

import argparse
import csv
import datetime
import json
import os
import sys

CANONICAL_PHASES = [
    "repo_instructions", "context", "design", "prompt_steps", "coding",
    "code_review", "unit_testing", "unit_test_review", "validation", "documentation",
    "raise_pr",
]
SKIP_FILENAMES = {"run-state.json", "run-summary.json"}
TOLERANCE = 0.01
# Defaults match the engine (config.py nano_aiu_per_credit / usd_per_ai_credit).
DEFAULT_NANO_PER_CREDIT = 1e9
DEFAULT_USD_PER_CREDIT = 0.01


def num(value):
    """Return a float for int/float values, else None (bool is not a number)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def is_metrics_file(doc):
    """A run-metrics file is a flat dict with feature_id, run_id and schema_version."""
    if not isinstance(doc, dict):
        return False
    if "phase_token_log" in doc or "clarification_log" in doc:
        return False  # run-state.json
    return "feature_id" in doc and "run_id" in doc and "schema_version" in doc


def phase_names(doc):
    names = list(CANONICAL_PHASES)
    seq = doc.get("phase_seq")
    if isinstance(seq, str):
        for name in seq.split(","):
            name = name.strip()
            if name and name not in names:
                names.append(name)
    for key in doc:
        if key.startswith("model_"):
            name = key[len("model_"):]
            if name and name not in names:
                names.append(name)
    return names


def close(part, total):
    return total > 0 and abs(part - total) <= TOLERANCE * total


# Hand-kept tag file (CSV). Header names are case-insensitive; only story and
# type are required. One row per story and type of work.
TAG_COLUMNS = [
    "story", "type", "sprint", "release_month",   # "release" accepted as an alias
    "manual_effort_hours",        # planned effort to do this WITHOUT the harness
    "dev_hours_with_harness",     # people's time with the harness: story writing,
                                  # answering clarifications, PR review, fixes
    "issues_found_in_pr_review",  # issues a reviewer found in the harness PR before merge
    "defects_found_later",        # defects raised later against the merged change
]
TAG_TYPES = {
    "build": "build", "build story": "build", "build_story": "build",
    "bug_analysis": "bug_analysis", "bug analysis": "bug_analysis", "bug-analysis": "bug_analysis",
    "story_analysis": "story_analysis", "story analysis": "story_analysis",
    "story-analysis": "story_analysis",
    "unit_test": "unit_test", "unit test": "unit_test", "unit-test": "unit_test",
    "unit testing": "unit_test", "unit_testing": "unit_test",
}
TAG_NUMBERS = ("manual_effort_hours", "dev_hours_with_harness",
               "issues_found_in_pr_review", "defects_found_later")


def load_tags(path):
    """Read the tag CSV. Returns (rows, problems). Bad rows are reported, not fatal."""
    rows, problems, seen = [], [], set()
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                return [], ["tag file is empty"]
            names = {(n or "").strip().lower().replace(" ", "_"): n for n in reader.fieldnames}
            if "story" not in names or "type" not in names:
                return [], ["tag file needs at least the columns story and type"]
            for line, raw in enumerate(reader, start=2):
                get = lambda key: (raw.get(names[key]) or "").strip() if key in names else ""
                story = get("story")
                if not story:
                    continue
                wtype = TAG_TYPES.get(get("type").lower())
                if not wtype:
                    problems.append("line %d: unknown type '%s' (use build, bug_analysis, "
                                    "story_analysis or unit_test)" % (line, get("type")))
                    continue
                key = (story.upper(), wtype)
                if key in seen:
                    problems.append("line %d: %s / %s appears twice; the first row is used"
                                    % (line, story, wtype))
                    continue
                seen.add(key)
                row = {"story": story, "type": wtype,
                       "sprint": get("sprint"),
                       "release": get("release_month") or get("release")}
                for col in TAG_NUMBERS:
                    text = get(col).lower().replace("hrs", "").replace("hours", "").replace("h", "").strip()
                    if not text:
                        row[col] = None
                        continue
                    try:
                        row[col] = float(text)
                    except ValueError:
                        row[col] = None
                        problems.append("line %d: %s is not a number ('%s')" % (line, col, get(col)))
                rows.append(row)
    except OSError as exc:
        return [], ["tag file could not be read: %s" % exc]
    return rows, problems


def cost_of(doc, total_nano, nano_per_credit, usd_per_credit):
    """Estimated (credits, usd, npc, upc, source) for one run.

    source "stored"  : the record's own est_* fields (schema 16+, repo's rates).
           "default" : converted here from nano-AIU with the command-line rates.
           ""        : no figure (no usage reported, or a rate switched off).
    """
    if "est_ai_credits_total" in doc or "est_usd_total" in doc:
        return (num(doc.get("est_ai_credits_total")), num(doc.get("est_usd_total")),
                num(doc.get("est_nano_aiu_per_credit")), num(doc.get("est_usd_per_ai_credit")),
                "stored")
    if not total_nano or nano_per_credit <= 0:
        return None, None, None, None, ""
    credits = total_nano / nano_per_credit
    usd = credits * usd_per_credit if usd_per_credit > 0 else None
    return credits, usd, nano_per_credit, (usd_per_credit if usd_per_credit > 0 else None), "default"


def work_type(doc):
    """build | bug_analysis | story_analysis | unit_test, from the record's mode.

    analysis_kind (schema 17, metrics.py) says which kind of analysis ran. Older analysis
    records do not carry it; they count as bug analysis, the only kind that
    existed before story analysis was added (Dec 2026).
    """
    mode = str(doc.get("mode") or "build").strip().lower().replace("_", "-")
    if mode in ("unit-test", "unittest"):
        return "unit_test"
    if mode in ("analysis", "bug-analysis", "story-analysis"):
        kind = str(doc.get("analysis_kind") or "").strip().lower()
        if mode == "story-analysis" or kind == "story":
            return "story_analysis"
        return "bug_analysis"
    return "build"


def normalise(doc, source, nano_per_credit=DEFAULT_NANO_PER_CREDIT,
              usd_per_credit=DEFAULT_USD_PER_CREDIT):
    """Turn one metrics JSON into the compact record the page uses."""
    names = phase_names(doc)
    nano = {}
    for name in names:
        value = num(doc.get("nano_aiu_" + name))
        if value:
            nano[name] = value
    with_tokens = [n for n in names if num(doc.get("tokens_" + n)) is not None]
    with_nano = [n for n in names if n in nano]
    total = num(doc.get("nano_aiu_total"))

    reconciled = None  # None = no total to check against
    if total:
        if with_tokens and close(sum(nano.get(n, 0.0) for n in with_tokens), total):
            executed, reconciled = with_tokens, True
        elif close(sum(nano.values()), total):
            executed, reconciled = with_nano, True
        else:
            executed, reconciled = (with_tokens or with_nano), False
    else:
        executed = with_tokens or with_nano
        total = sum(nano.get(n, 0.0) for n in executed)

    ac_values = [num(doc.get(k)) for k in ("ac_met", "ac_not_met", "ac_unverifiable")]
    ac = None
    if any(v for v in ac_values):
        ac = [int(v or 0) for v in ac_values]

    clar = num(doc.get("clarifications"))
    if clar is None and isinstance(doc.get("clarification_items"), list):
        clar = float(len(doc["clarification_items"]))

    loopbacks = {}
    for key, value in doc.items():
        if key.startswith("loopback_") and num(value):
            loopbacks[key[len("loopback_"):]] = int(value)

    credits, usd, npc, upc, cost_src = cost_of(doc, total, nano_per_credit, usd_per_credit)
    # Per-phase USD at the run's own rates (for the phase panel).
    phase_usd = {}
    if npc and upc:
        phase_usd = {n: nano[n] / npc * upc for n in executed if n in nano}

    started = doc.get("started_at") if isinstance(doc.get("started_at"), str) else ""
    return {
        "repo": str(doc.get("repo") or "unknown repo"),
        "f": str(doc.get("feature_id")),
        "wt": work_type(doc),
        "akind": bool(doc.get("analysis_kind")),
        "id": str(doc.get("run_id")),
        "actor": str(doc.get("actor") or ""),
        "t": started,
        "d": started[:10],
        "st": str(doc.get("status") or "unknown"),
        "resumed": bool(doc.get("resumed")),
        "gate": doc.get("halt_gate") or "",
        "phase": doc.get("halt_phase") or "",
        "detail": doc.get("halt_detail") or "",
        "cl": int(clar or 0),
        "ac": ac,
        "verdict": doc.get("ac_verdict") or "",
        "lb": loopbacks,
        "dur": num(doc.get("duration_sec")) or 0.0,
        "aiu": (total or 0.0) / 1e9,
        "cr": credits,
        "usd": usd,
        "npc": npc,
        "upc": upc,
        "cs": cost_src,
        "pu": phase_usd,
        "premium": num(doc.get("premium_cost_total")),
        "tokens": num(doc.get("tokens_total")),
        "ph": executed,
        "pn": {n: nano[n] / 1e9 for n in executed if n in nano},
        "pd": {n: num(doc.get("dur_" + n)) for n in executed if num(doc.get("dur_" + n))},
        "pm": {n: doc.get("model_" + n) for n in executed if doc.get("model_" + n)},
        "ok": reconciled,
        "schema": doc.get("schema_version"),
        "engine": str(doc.get("engine_ref") or ""),
        "src": source,
    }


def load_runs(input_dir, nano_per_credit=DEFAULT_NANO_PER_CREDIT,
              usd_per_credit=DEFAULT_USD_PER_CREDIT):
    runs, skipped, unreadable = {}, 0, []
    for root, _dirs, files in os.walk(input_dir):
        for filename in sorted(files):
            if not filename.lower().endswith(".json"):
                continue
            path = os.path.join(root, filename)
            if filename in SKIP_FILENAMES:
                skipped += 1
                continue
            try:
                with open(path, "r", encoding="utf-8-sig") as handle:
                    doc = json.load(handle)
            except (OSError, ValueError) as exc:
                unreadable.append("%s (%s)" % (os.path.relpath(path, input_dir), exc))
                continue
            if not is_metrics_file(doc):
                skipped += 1
                continue
            run = normalise(doc, os.path.relpath(path, input_dir),
                            nano_per_credit, usd_per_credit)
            key = (run["repo"], run["f"], run["id"], run["t"])
            runs[key] = run  # the same file copied twice is counted once
    ordered = sorted(runs.values(), key=lambda r: (r["t"], r["repo"], r["f"], r["id"]))
    return ordered, skipped, unreadable


def write_csv(runs, path):
    columns = ["repo", "feature_id", "run_id", "actor", "started_at", "status", "resumed",
               "halt_gate", "halt_phase", "halt_detail", "clarifications", "ac_met",
               "ac_not_met", "ac_unverifiable", "ac_verdict", "loopbacks_total",
               "duration_sec", "usage_aiu", "est_ai_credits", "est_usd", "cost_source",
               "nano_aiu_per_credit", "usd_per_ai_credit", "phases_executed", "usage_reconciled",
               "schema_version", "engine_ref", "source_file"]
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for r in runs:
            ac = r["ac"] or ["", "", ""]
            writer.writerow([
                r["repo"], r["f"], r["id"], r["actor"], r["t"], r["st"], r["resumed"],
                r["gate"], r["phase"], r["detail"], r["cl"], ac[0], ac[1], ac[2],
                r["verdict"], sum(r["lb"].values()), r["dur"], round(r["aiu"], 3),
                "" if r["cr"] is None else round(r["cr"], 4),
                "" if r["usd"] is None else round(r["usd"], 4), r["cs"],
                "" if r["npc"] is None else r["npc"], "" if r["upc"] is None else r["upc"],
                " ".join(r["ph"]), "" if r["ok"] is None else r["ok"],
                r["schema"], r["engine"], r["src"],
            ])


def build_html(runs, skipped, unreadable, title, tags=None, tag_problems=None,
               blended_rate=None, tag_source=""):
    phases = list(CANONICAL_PHASES)
    for r in runs:
        for name in r["ph"]:
            if name not in phases:
                phases.append(name)
    meta = {
        "title": title,
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "phases": phases,
        "files": len(runs),
        "skipped": skipped,
        "unreadable": unreadable,
        "schemas": sorted({str(r["schema"]) for r in runs}),
        "rate": blended_rate,
        "tagSource": tag_source,
        "tagProblems": tag_problems or [],
    }
    payload = json.dumps({"meta": meta, "runs": runs, "tags": tags or []}, ensure_ascii=True)
    payload = payload.replace("</", "<\\/")
    return TEMPLATE.replace("__TITLE__", html_escape(title)).replace("/*__DATA__*/null", payload)


def html_escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


TEMPLATE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{
  color-scheme: light;
  --bg:#ffffff; --panel:#f5f7fb; --line:#e2e7ef; --axis:#c5ccd8;
  --ink:#172440; --ink-2:#47536b; --muted:#77819a;
  --accent:#1D6EE4; --navy:#0B3D7A;
  --good:#1B9E8F; --bad:#E54A24; --wait:#8a6400; --neutral:#a3abba;
  --font: Arial, "Helvetica Neue", Helvetica, sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--bg);color:var(--ink);font:14px/1.45 var(--font)}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px 40px}
header{display:flex;flex-wrap:wrap;gap:16px 32px;align-items:flex-end;justify-content:space-between;padding:24px 0 16px;border-bottom:2px solid var(--navy)}
h1{font-size:24px;line-height:1.2;margin:0 0 4px;color:var(--navy)}
.meta{color:var(--ink-2);font-size:13px}
.filters{display:flex;flex-wrap:wrap;gap:12px}
.filters label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
select{font:14px var(--font);color:var(--ink);background:#fff;border:1px solid var(--axis);border-radius:6px;padding:6px 10px;min-width:170px}
select:focus-visible,button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:20px 0}
.tile{background:var(--panel);border-radius:8px;padding:14px 16px;border:0;border-left:4px solid var(--accent);font:inherit;text-align:left;cursor:pointer;display:block;width:100%}
.tile:hover{filter:brightness(.97)} .tile:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.tile.sel{outline:2px solid var(--navy);outline-offset:1px;background:#fff}
.tile.wait{border-left-color:var(--wait)}
.tile.cost{border-left-color:var(--navy);cursor:default}
.tile.cost:hover{filter:none}
section.full{margin-bottom:16px}
.seg{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.seg button{font:13px var(--font);color:var(--ink-2);background:#fff;border:1px solid var(--axis);border-radius:999px;padding:4px 12px;cursor:pointer}
.seg button[aria-selected="true"]{background:var(--navy);border-color:var(--navy);color:#fff}
.seg button[disabled]{color:var(--neutral);cursor:default}
.tsum{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin:0 0 14px}
.tsum div{background:var(--panel);border-radius:6px;padding:8px 10px}
.tsum b{display:block;font-size:18px;color:var(--ink)}
.tsum span{font-size:12px;color:var(--muted)}
table.types{margin:0}
table.types td,table.types th{padding:9px 12px}
table.types tr.total td{font-weight:bold;border-top:2px solid var(--axis)}
table.types td.lab{color:var(--ink);font-weight:bold;white-space:nowrap}
#vTypes th,#vTrend th{white-space:normal;vertical-align:bottom}
#vTiles{grid-template-columns:repeat(auto-fit,minmax(330px,1fr))}
#vTiles b{white-space:nowrap}
#vTypes td.n,#vTrend td.n,#vItems td.n{white-space:nowrap}
#vItems{font-size:12.5px} #vItems th,#vItems td{padding:7px 8px}
table.types td.lab small,table.types td small{display:block;font-weight:normal;color:var(--muted);font-size:12px}
button.cnt{font:inherit;color:var(--accent);background:none;border:0;padding:2px 6px;margin:-2px -6px;border-radius:4px;cursor:pointer;font-variant-numeric:tabular-nums;text-decoration:underline;text-decoration-color:var(--axis);text-underline-offset:3px}
button.cnt:hover{background:var(--panel)} button.cnt.sel{background:var(--navy);color:#fff;text-decoration:none}
button.cnt[disabled]{color:var(--muted);text-decoration:none;cursor:default}
.tiles.cost3{grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
.tile:not(button){cursor:default}
.tile:not(button):hover{filter:none}
td.reason{overflow-wrap:anywhere;min-width:32ch}
.showing{font-size:13px;color:var(--ink-2);margin:0 0 12px;display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.showing button{font:12.5px var(--font);color:var(--accent);background:#fff;border:1px solid var(--accent);border-radius:999px;padding:2px 10px;cursor:pointer}
.tile.good{border-left-color:var(--good)} .tile.bad{border-left-color:var(--bad)}
.tile b{display:block;font-size:30px;line-height:1.1;color:var(--ink)}
.tile span{font-size:13px;color:var(--ink-2)}
.tile small{display:block;font-size:12px;color:var(--muted);margin-top:2px;min-height:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:16px;margin-bottom:16px}
section{border:1px solid var(--line);border-radius:8px;padding:16px;min-width:0}
nav.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0 4px}
nav.tabs button{font:bold 15px var(--font);color:var(--navy);background:#fff;border:2px solid var(--navy);border-radius:8px;padding:10px 22px;cursor:pointer;min-width:170px}
nav.tabs button:hover{background:var(--panel)}
nav.tabs button[aria-selected="true"]{background:var(--navy);color:#fff}
.filters label.off{opacity:.5}
.ratebar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px;margin:16px 0 0;padding:10px 14px;background:var(--panel);border-radius:8px;font-size:13px;color:var(--ink-2)}
.ratebar input{font:14px var(--font);width:90px;padding:5px 8px;border:1px solid var(--axis);border-radius:6px}
.ratebar input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
tr.hl td{background:#eaf1fd}
td.neg{color:var(--bad)} td.pos{color:var(--good)}
.funnel{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:8px;margin:0 0 14px}
.funnel div{background:var(--panel);border-radius:6px;padding:10px 12px;border-left:4px solid var(--accent)}
.funnel div.l2{border-left-color:var(--wait)} .funnel div.l3{border-left-color:var(--bad)}
.funnel b{display:block;font-size:22px;color:var(--ink)}
.tgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));grid-auto-flow:row dense;gap:14px;margin:16px 0}
@media (min-width:700px){.tchart.wide{grid-column:span 2}}
.tchart .eb{font-size:11px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted);margin:0 0 2px}
.tchart{border:1px solid var(--line);border-radius:8px;padding:12px 14px 6px;min-width:0}
.tchart h3{margin:0;font-size:13.5px;color:var(--navy)}
.tchart .last{font-size:12px;color:var(--muted);margin:2px 0 6px}
.tchart .last b{color:var(--ink);font-size:16px;margin-right:6px}
.tchart svg{display:block;width:100%;height:auto;overflow:visible}
.tchart .lg{display:flex;flex-wrap:wrap;gap:4px 12px;font-size:12px;color:var(--ink-2);margin:2px 0 4px}
.tchart .lg i{display:inline-block;width:14px;height:3px;border-radius:2px;margin-right:5px;vertical-align:middle}
.tgroup{font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);margin:18px 0 8px}
.nodata{border:1px dashed var(--axis);border-radius:8px;padding:28px 20px;text-align:center;color:var(--ink-2);font-size:14px}
.nodata b{display:block;color:var(--navy);font-size:16px;margin-bottom:6px}
.filters label.hideP{display:none}
#trTable td,#trTable th{white-space:nowrap} .funnel span{font-size:12.5px;color:var(--ink-2)} .funnel small{display:block;font-size:12px;color:var(--muted)}
h2{font-size:16px;margin:0 0 2px;color:var(--navy)}
.sub{font-size:12.5px;color:var(--muted);margin:0 0 14px}
h3{font-size:13px;margin:16px 0 8px;color:var(--ink-2)}
.bars{display:grid;gap:8px}
.bar{display:grid;grid-template-columns:128px 1fr 190px;gap:10px;align-items:center;font-size:13px}
.bar .lab{color:var(--ink-2);overflow-wrap:anywhere}
.bar .track{height:16px;border-left:1px solid var(--axis);display:flex;gap:2px}
.bar .fill{height:100%;background:var(--accent);border-radius:0 4px 4px 0;min-width:2px}
.bar .seg{height:100%;min-width:2px}
.bar .seg:last-child{border-radius:0 4px 4px 0}
.bar .val{color:var(--ink);font-variant-numeric:tabular-nums;font-size:12.5px}
.bar .val em{font-style:normal;color:var(--muted)}
.fill:hover,.seg:hover{filter:brightness(.88)}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:12.5px;color:var(--ink-2);margin-bottom:10px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
.empty{color:var(--muted);font-size:13px;padding:8px 0}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px}
th{text-align:left;font-size:12px;color:var(--muted);font-weight:normal;padding:6px 10px;border-bottom:1px solid var(--axis);white-space:nowrap}
td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
td.nw{white-space:nowrap}
tr.runs>td{background:var(--panel);padding:0}
tr.runs table{font-size:12.5px}
tr.runs th,tr.runs td{border-bottom:1px solid var(--line);padding:6px 10px}
.pill{display:inline-flex;align-items:center;gap:5px;border-radius:999px;padding:2px 9px;font-size:12px;white-space:nowrap;border:1px solid currentColor;background:#fff}
.pill.done{color:var(--good)} .pill.halted{color:var(--bad)} .pill.needs_input{color:var(--wait)}
button.tog{font:13px var(--font);color:var(--accent);background:none;border:0;padding:0;cursor:pointer;font-weight:bold;text-align:left}
button.tog span{display:inline-block;width:14px}
.notes{font-size:12.5px;color:var(--ink-2);border-top:1px solid var(--line);margin-top:24px;padding-top:12px}
.notes li{margin:3px 0;max-width:110ch}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:#fff;font-size:12px;padding:6px 9px;border-radius:5px;max-width:260px;display:none;z-index:9}
@media (max-width:520px){.bar{grid-template-columns:96px 1fr}.bar .val{grid-column:2}}
@media print{.filters{display:none} section{break-inside:avoid}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <h1 id="title"></h1>
    <div class="meta" id="meta"></div>
  </div>
  <div class="filters">
    <label for="fRepo">Repository<select id="fRepo"></select></label>
    <label for="fSprint">Sprint<select id="fSprint" data-pt="sprint"></select></label>
    <label for="fRelease">Release month<select id="fRelease" data-pt="release"></select></label>
    <label for="fMonth">Month<select id="fMonth" data-pt="month"></select></label>
  </div>
</header>
<nav class="tabs" role="tablist">
  <button type="button" role="tab" id="tabBtnRuns" data-tab="runs" aria-selected="true">Run insights</button>
  <button type="button" role="tab" id="tabBtnValue" data-tab="value" aria-selected="false">Value &amp; KPIs</button>
  <button type="button" role="tab" id="tabBtnTrend" data-tab="trend" aria-selected="false">Trend</button>
</nav>
<div id="tabRuns">

<div class="tiles cost3" id="tiles"></div>

<section class="full">
  <h2>Work by type</h2>
  <p class="sub">Each kind of harness run counted on its own. A finished bug analysis is a finished analysis, not a fixed bug: the fix is a separate build run. Select a number to list those items in the Stories table.</p>
  <div class="scroll"><table class="types" id="types"></table></div>
</section>

<div class="grid">
  <section>
    <h2>Where runs stop</h2>
    <p class="sub">Runs that did not finish, by the gate that stopped them.</p>
    <div class="bars" id="halts"></div>
  </section>
  <section>
    <h2>Story readiness</h2>
    <p class="sub">Clarification questions the context gate raised, per story.</p>
    <div class="bars" id="clar"></div>
  </section>
</div>

<section class="full">
  <h2>Reasons recorded</h2>
  <p class="sub">Every run that did not finish, with the reason the harness recorded. These are past runs: a story listed here may have been completed by a later run.</p>
  <div class="scroll"><table id="haltTable"></table></div>
</section>

<div class="grid">
  <section>
    <h2>Acceptance criteria outcome</h2>
    <p class="sub">Verdict per criterion, from the most recent run of each story that judged them.</p>
    <div class="legend">
      <span><i style="background:var(--good)"></i>Met</span>
      <span><i style="background:var(--bad)"></i>Not met</span>
      <span><i style="background:var(--neutral)"></i>Could not be verified</span>
    </div>
    <div class="bars" id="ac"></div>
  </section>
  <section>
    <h2>Rework inside the run</h2>
    <p class="sub">Times a gate sent the work back for another attempt, by gate.</p>
    <div class="bars" id="loops"></div>
  </section>
</div>

<div class="grid">
  <section>
    <h2>Estimated cost by story</h2>
    <p class="sub">Every run of the story added up: halted, resumed and the run that finished. Highest first.</p>
    <div class="bars" id="costStory"></div>
  </section>
  <section>
    <h2>Spend on runs that did not finish</h2>
    <p class="sub">Estimated cost of runs that halted or stopped for clarification, by the gate that stopped them.</p>
    <p class="sub" id="wasteLine"></p>
    <div class="bars" id="waste"></div>
  </section>
</div>

<div class="grid">
  <section>
    <h2>Cost by phase</h2>
    <p class="sub">Estimated USD, summed over the runs shown. Most-used model in grey.</p>
    <div class="bars" id="usage"></div>
  </section>
  <section>
    <h2>Time by type of work</h2>
    <p class="sub">Average time taken for each type, then the average time one run spends in each phase. Choose a type.</p>
    <div class="seg" id="timeTabs" role="tablist"></div>
    <div class="tsum" id="timeSum"></div>
    <div class="bars" id="time"></div>
  </section>
</div>

<section id="storiesSec">
  <h2>Stories</h2>
  <p class="sub">One row per story and type of work. Open a row to see each run behind it.</p>
  <div class="showing" id="showing"></div>
  <div class="scroll"><table id="stories"></table></div>
</section>
</div>

<div id="tabValue" hidden>
  <div class="ratebar">
    <label for="rate">Blended rate (USD per hour)</label>
    <input id="rate" type="number" min="0" step="1" inputmode="decimal">
    <span id="rateNote"></span>
  </div>
  <div class="tiles" id="vTiles"></div>

  <section class="full">
    <h2>Cost avoidance by type of work</h2>
    <p class="sub">Completed items that have manual effort in the tag file. Effort with the harness = harness run time + people's time with the harness. Value = hours saved &times; blended rate; net = value &minus; estimated AI cost.</p>
    <div class="scroll"><table class="types" id="vTypes"></table></div>
    <p class="sub" id="vMissing" style="margin:10px 0 0"></p>
  </section>

  <section class="full">
    <h2 id="vTrendH">By period</h2>
    <p class="sub">Follows the period filter you chose: by sprint, release month or month (by sprint when none is chosen). Every value is listed for the repository shown, and the one you selected is highlighted. Story readiness = share of items whose runs raised no clarification questions.</p>
    <div class="scroll"><table class="types" id="vTrend"></table></div>
  </section>

  <section class="full">
    <h2>Where issues were found</h2>
    <p class="sub">Inside the run, the harness gates send work back (loopbacks). After the run, issues come from the tag file: found by a reviewer in the harness pull request, or raised as defects after merge. A blank cell in the tag file shows as —, not 0.</p>
    <div class="funnel" id="vFunnel"></div>
    <div class="scroll"><table class="types" id="vQual"></table></div>
  </section>

  <section class="full">
    <h2>Items</h2>
    <p class="sub">One row per story and type of work (all repositories together, as the tag file has one row per story and type).</p>
    <div class="scroll"><table id="vItems"></table></div>
  </section>
</div>

<div id="tabTrend" hidden>
  <section class="full" style="margin-top:16px">
    <h2>Trend</h2>
    <p class="sub">How each measure moves from one period to the next, for the repository shown. The sprint, release month and month filters above do not apply here. A hollow point marks a period with fewer than 3 runs.</p>
    <div class="seg" id="trTabs" role="tablist"></div>
    <p class="sub" id="trNote" style="margin:0"></p>
  </section>
  <div id="trBody"></div>
</div>

<ul class="notes" id="notes"></ul>
</div>
<div id="tip"></div>

<script>
const DATA=/*__DATA__*/null;
const META=DATA.meta, RUNS=DATA.runs, PH=META.phases;
const LABEL={done:'Completed',halted:'Halted',needs_input:'Needs input'};
const ICON={done:'✓',halted:'■',needs_input:'?'};
const GATE={clarification:'Clarification',feasibility:'Not feasible in this repo',write_boundary:'Write outside allowed paths',scope:'Scope',code_review:'Code review',unit_test_review:'Unit test review',review:'Code review',coverage:'Coverage',test_build:'Build or tests',validation:'Build or tests',ac_conformance:'Acceptance criteria',ac:'Acceptance criteria',artifact_missing:'Phase produced no artifact',iteration_cap:'Turn budget used up',phase_run_cap:'Phase re-entered too often',no_tests:'No tests written',manual_change_required:'Manual change needed',input_guard:'Input guard (PII, type, size)',dependencies_missing:'Contract line missing in story',contract_missing:'Upstream contract missing',reference_repo:'Reference repo',baseline_build:'Base branch build',sdk_error:'SDK or sign-in failure',config_error:'Environment / config',plan_path:'Plan path',blocker:'Blocker',other:'Unclassified'};
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const short=r=>r.indexOf('/')>=0?r.split('/').slice(1).join('/'):r;
const f1=n=>Number(n).toLocaleString('en-US',{minimumFractionDigits:1,maximumFractionDigits:1});
const kind=st=>st==='done'?'done':(st==='needs_input'?'needs_input':'halted');
const gateOf=r=>r.gate||(r.st==='needs_input'?'clarification':'not recorded');
const gateName=g=>GATE[g]||g;
const pill=r=>`<span class="pill ${kind(r.st)}" title="status: ${esc(r.st)}">${ICON[kind(r.st)]} ${LABEL[kind(r.st)]}</span>`;
const plural=(v,w)=>v+' '+w+(v===1?'':'s');
// Money: an estimate is never shown as a bare 0 when it was not reported.
const usd=v=>v==null?'—':'$'+Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const crd=v=>v==null?'—':Number(v).toLocaleString('en-US',{minimumFractionDigits:1,maximumFractionDigits:1});
// Sum that stays null when nothing in the list carried a figure.
const sumN=(xs,f)=>{let t=null;xs.forEach(x=>{const v=f(x);if(v!=null){t=(t||0)+v}});return t};
const median=xs=>{if(!xs.length)return null;const a=xs.slice().sort((x,y)=>x-y),m=Math.floor(a.length/2);return a.length%2?a[m]:(a[m-1]+a[m])/2};
// Durations in words: 42 sec, 1 min 30 sec, 1 h 5 min.
const dur=s=>{s=Math.round(Number(s)||0);if(s<60)return s+' sec';const m=Math.floor(s/60),x=s%60;
  if(m<60)return m+' min'+(x?' '+x+' sec':'');return Math.floor(m/60)+' h'+(m%60?' '+(m%60)+' min':'')};
const openRows=new Set();
// Kinds of work, in the order the table lists them.
const TYPES=[['build','Build story','story in, reviewed pull request out'],['bug_analysis','Bug analysis','root cause and fix plan; the fix is a later build run'],['story_analysis','Story analysis','repos a story changes, and per-repo stories'],['unit_test','Unit testing','tests added to existing code']];
const TYPE_NAME={};TYPES.forEach(t=>TYPE_NAME[t[0]]=t[1]);
// All times are shown in US Eastern time (EST, or EDT in summer).
const ETF=new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23',timeZoneName:'short'});
function et(iso){if(!iso)return null;const d=new Date(iso);if(isNaN(d))return null;const p={};ETF.formatToParts(d).forEach(x=>p[x.type]=x.value);
  return {day:p.year+'-'+p.month+'-'+p.day,full:p.year+'-'+p.month+'-'+p.day+' '+p.hour+':'+p.minute+' '+p.timeZoneName}}
RUNS.forEach(r=>{const e=et(r.t);if(e){r.d=e.day;r.tt=e.full}else{r.tt=r.t}});
// Hand-kept tags: one row per story and type of work.
const TAGS={};(DATA.tags||[]).forEach(t=>{TAGS[t.story.toUpperCase()+'|'+t.type]=t});
const tagOf=(f,wt)=>TAGS[String(f).toUpperCase()+'|'+wt]||null;
const UNTAGGED='Untagged';
RUNS.forEach(r=>{const t=tagOf(r.f,r.wt);r.sprint=t&&t.sprint||UNTAGGED;r.release=t&&t.release||UNTAGGED;r.month=(r.d||'').slice(0,7)});
// One period filter at a time: sprint, release month or month.
const PERIOD={sprint:'Sprint',release:'Release month',month:'Month'};
const PSEL={sprint:'fSprint',release:'fRelease',month:'fMonth'};
// The active period filter: {pt, pval}; pval '' when none is chosen.
function activePeriod(){for(const pt in PSEL){const v=$(PSEL[pt]).value;if(v)return {pt,pval:v}}return {pt:'',pval:''}}
// Breakdown table follows the active filter; with none, sprint if the tag file gave any, else month.
function breakdownType(pt){if(pt)return pt;return (DATA.tags||[]).length?'sprint':'month'}
const pv=(r,pt)=>pt==='month'?r.month:(pt==='sprint'?r.sprint:r.release);
const pLabel=(pt,v)=>pt==='month'&&v?monthName(v):v;
// The tile the reader selected: it limits the Stories table to what the tile counts.
// story: a test on a story (its latest run decides). run: a test on a single run.
const WHICH={all:['attempted',s=>true],done:['completed',s=>s.last.st==='done'],open:['not finished',s=>s.last.st!=='done']};
let sel=null;
let timeType=null; // type shown in the Time by type of work panel // {t: type or '' for all types, w: 'all' | 'done' | 'open'}

function fill(sel,opts){sel.innerHTML=opts.map(o=>`<option value="${esc(o[0])}">${esc(o[1])}</option>`).join('')}
const MONTHS=['January','February','March','April','May','June','July','August','September','October','November','December'];
const monthName=m=>(MONTHS[parseInt(m.slice(5,7),10)-1]||m)+' '+m.slice(0,4);
fill($('fRepo'),[['','All repositories']].concat([...new Set(RUNS.map(r=>r.repo))].sort().map(r=>[r,short(r)])));
function periodValues(pt){const vs=[...new Set(RUNS.map(r=>pv(r,pt)).filter(Boolean))];
  return vs.filter(v=>v!==UNTAGGED).sort().concat(vs.includes(UNTAGGED)?[UNTAGGED]:[])}
for(const pt in PSEL){fill($(PSEL[pt]),[['','All '+PERIOD[pt].toLowerCase()+'s']].concat(periodValues(pt).map(v=>[v,pLabel(pt,v)])))}
// Choosing a value in one period filter clears and locks the other two; "All" unlocks them.
function syncPeriods(changed){const on=$(PSEL[changed]).value!=='';
  for(const pt in PSEL){if(pt===changed)continue;const el=$(PSEL[pt]);if(on)el.value='';el.disabled=on;el.parentElement.classList.toggle('off',on)}}
$('title').textContent=META.title;

function bars(el,rows,fmt){
  if(!rows.length){el.innerHTML='<div class="empty">Nothing to show for this selection.</div>';return}
  const max=Math.max.apply(null,rows.map(r=>r.v))||1;
  el.innerHTML=rows.map(r=>`<div class="bar"><div class="lab">${esc(r.k)}</div><div class="track"><div class="fill" style="width:${r.v/max*100}%" data-tip="${esc(r.k)}: ${esc(fmt(r.v))}"></div></div><div class="val">${esc(fmt(r.v))}${r.note?` <em>${esc(r.note)}</em>`:''}</div></div>`).join('');
}
function rateText(runs){const seen={};runs.forEach(r=>{if(r.npc){const k=Number(r.npc).toLocaleString('en-US')+' nano-AIU per credit, '+(r.upc?'$'+r.upc+' per credit':'no USD rate');seen[k]=(seen[k]||0)+1}});
  const ks=Object.keys(seen);return ks.length?ks.map(k=>k+(ks.length>1?' ('+plural(seen[k],'run')+')':'')).join('; '):'none'}
function topKey(counts){let best='',n=0;for(const k in counts){if(counts[k]>n){n=counts[k];best=k}}return best}

function render(){
  const repo=$('fRepo').value, ap=activePeriod(), pt=ap.pt, pval=ap.pval;
  const runs=RUNS.filter(r=>(!repo||r.repo===repo)&&(!pval||pv(r,pt)===pval));
  const by={}, order=[];
  runs.forEach(r=>{const k=r.repo+'|'+r.f+'|'+r.wt;if(!by[k]){by[k]=[];order.push(k)}by[k].push(r)});
  const stories=order.map(k=>{
    const rs=by[k], last=rs[rs.length-1];
    let acRun=null; for(let i=rs.length-1;i>=0;i--){if(rs[i].ac){acRun=rs[i];break}}
    return {k,f:last.f,repo:last.repo,wt:last.wt,rs,last,
      cl:rs.reduce((a,r)=>a+r.cl,0),aiu:rs.reduce((a,r)=>a+r.aiu,0),
      cr:sumN(rs,r=>r.cr),usd:sumN(rs,r=>r.usd),
      lb:rs.reduce((a,r)=>a+Object.keys(r.lb).reduce((x,y)=>x+r.lb[y],0),0),
      ac:acRun?acRun.ac:null,verdict:acRun?acRun.verdict:''};
  });
  const multi=new Set(stories.map(s=>s.repo)).size>1;
  const name=s=>multi&&stories.filter(x=>x.f===s.f).length>1?s.f+' ('+short(s.repo)+')':s.f;
  const done=stories.filter(s=>s.last.st==='done').length;
  const stopped=runs.filter(r=>r.st!=='done');
  const days=runs.map(r=>r.d).filter(Boolean).sort();
  const gen=et(META.generated);
  $('meta').textContent='Generated '+(gen?gen.full:META.generated)+(runs.length&&days.length?' · runs from '+days[0]+' to '+days[days.length-1]:'')+' · '+plural(new Set(runs.map(r=>r.repo)).size,'repository').replace('repositorys','repositories');

  // Tiles: runs and estimated cost. Counts by kind of work are in the table below.
  const totalUsd=sumN(runs,r=>r.usd), stoppedUsd=sumN(stopped,r=>r.usd);
  const nHalt=stopped.filter(r=>kind(r.st)==='halted').length, nClar=stopped.length-nHalt;
  const doneItems=stories.filter(s=>s.last.st==='done'), firstTime=doneItems.filter(s=>s.rs.length===1).length;
  const devs=new Set(runs.map(r=>r.actor).filter(Boolean)).size, nRepos=new Set(runs.map(r=>r.repo)).size;
  $('tiles').innerHTML=[
    ['',runs.length,'Harness runs',(runs.length-stopped.length)+' finished, '+nHalt+' halted, '+nClar+' stopped for clarification'],
    ['cost',usd(totalUsd),'Est. total cost','every run: finished, halted and stopped'],
    ['good',doneItems.length?Math.round(firstTime/doneItems.length*100)+'%':'—','Completed on the first run',doneItems.length?firstTime+' of '+doneItems.length+' completed items needed one run':'nothing completed yet'],
    ['',doneItems.length?f1(doneItems.reduce((a,s)=>a+s.rs.length,0)/doneItems.length):'—','Average runs per completed item','including halted and clarification runs'],
    ['',devs,devs===1?'Developer using the harness':'Developers using the harness','across '+plural(nRepos,'repository').replace('repositorys','repositories')]
  ].map(t=>`<div class="tile ${t[0]}"><b>${t[1]}</b><span>${t[2]}</span><small>${esc(t[3])}</small></div>`).join('');

  // Work by type: one row per kind of run, then a total.
  const cnt=(t,w,n)=>`<button type="button" class="cnt${sel&&sel.t===t&&sel.w===w?' sel':''}" data-t="${t}" data-w="${w}"${n?'':' disabled'}>${n}</button>`;
  const row=(t,label,hint,ss,rr)=>{const tk=t==='*'?'':t,dn=ss.filter(s=>s.last.st==='done'),op=ss.filter(s=>s.last.st!=='done');
    const wait=op.filter(s=>kind(s.last.st)==='needs_input').length, med=median(dn.filter(s=>s.usd!=null).map(s=>s.usd));
    return `<tr${t==='*'?' class="total"':''}><td class="lab">${esc(label)}${hint?'<small>'+esc(hint)+'</small>':''}</td><td class="n">${cnt(tk,'all',ss.length)}</td><td class="n">${cnt(tk,'done',dn.length)}</td><td class="n">${cnt(tk,'open',op.length)}${op.length?'<small>'+wait+' waiting, '+(op.length-wait)+' halted</small>':''}</td><td class="n">${rr.length}</td><td class="n">${usd(sumN(rr,r=>r.usd))}</td><td class="n">${t==='*'?'':usd(med)}</td></tr>`};
  $('types').innerHTML='<tr><th>Type</th><th class="n">Attempted</th><th class="n">Completed</th><th class="n">Not finished</th><th class="n">Runs</th><th class="n">Est. cost, all runs</th><th class="n">Est. cost per completed (median)</th></tr>'+
    TYPES.map(t=>row(t[0],t[1],t[2],stories.filter(s=>s.wt===t[0]),runs.filter(r=>r.wt===t[0]))).join('')+
    row('*','All types','',stories,runs);

  const g={}; stopped.forEach(r=>{const k=gateOf(r);g[k]=(g[k]||0)+1});
  bars($('halts'),Object.keys(g).map(k=>({k:gateName(k),v:g[k]})).sort((a,b)=>b.v-a.v),v=>plural(v,'run'));
  $('haltTable').innerHTML=stopped.length?'<tr><th>Story</th><th>Date</th><th>Gate</th><th>Phase</th><th>Reason</th></tr>'+stopped.map(r=>`<tr><td class="nw">${esc(r.f)}</td><td class="nw">${esc(r.d)}</td><td>${esc(gateName(gateOf(r)))}</td><td>${esc(r.phase)}</td><td class="reason">${esc(r.detail)}</td></tr>`).join(''):'<tr><td class="empty">Every run in this selection finished.</td></tr>';

  bars($('clar'),stories.filter(s=>s.cl).map(s=>({k:name(s),v:s.cl})).sort((a,b)=>b.v-a.v),v=>plural(v,'question'));

  const acs=stories.filter(s=>s.ac);
  const maxAc=Math.max.apply(null,[1].concat(acs.map(s=>s.ac[0]+s.ac[1]+s.ac[2])));
  const names=['met','not met','could not be verified'], cols=['var(--good)','var(--bad)','var(--neutral)'];
  $('ac').innerHTML=acs.length?acs.map(s=>{const t=s.ac[0]+s.ac[1]+s.ac[2];
    return `<div class="bar"><div class="lab">${esc(name(s))}</div><div class="track">${s.ac.map((n,i)=>n?`<div class="seg" style="width:${n/maxAc*100}%;background:${cols[i]}" data-tip="${esc(s.f)}: ${n} ${names[i]}"></div>`:'').join('')}</div><div class="val">${s.ac[0]} of ${t} met</div></div>`}).join(''):'<div class="empty">No run in this selection judged acceptance criteria.</div>';

  const l={}; runs.forEach(r=>{for(const k in r.lb){l[k]=(l[k]||0)+r.lb[k]}});
  bars($('loops'),Object.keys(l).map(k=>({k:gateName(k),v:l[k]})).sort((a,b)=>b.v-a.v),v=>plural(v,'loopback'));

  bars($('costStory'),stories.filter(s=>s.usd!=null).map(s=>({k:name(s),v:s.usd,note:plural(s.rs.length,'run')})).sort((a,b)=>b.v-a.v),v=>usd(v));
  const wg={}; stopped.forEach(r=>{if(r.usd!=null){const k=gateOf(r);wg[k]=(wg[k]||0)+r.usd}});
  bars($('waste'),Object.keys(wg).map(k=>({k:gateName(k),v:wg[k]})).sort((a,b)=>b.v-a.v),v=>usd(v));
  $('wasteLine').textContent=stoppedUsd!=null&&totalUsd?usd(stoppedUsd)+' of '+usd(totalUsd)+' ('+Math.round(stoppedUsd/totalUsd*100)+'% of estimated spend) went on runs that did not finish. Some of it was needed: a clarification stop is the gate working.':'';

  const u={},uc={},tm={},tc={},mc={};
  runs.forEach(r=>r.ph.forEach(p=>{
    if(r.pu[p]!=null){u[p]=(u[p]||0)+r.pu[p];uc[p]=(uc[p]||0)+(r.pn[p]||0)*1e9/(r.npc||1e9)}
    if(r.pd[p]){tm[p]=(tm[p]||0)+r.pd[p];tc[p]=(tc[p]||0)+1}
    if(r.pm[p]){mc[p]=mc[p]||{};mc[p][r.pm[p]]=(mc[p][r.pm[p]]||0)+1}
  }));
  bars($('usage'),PH.filter(p=>u[p]).map(p=>({k:p,v:u[p],note:topKey(mc[p]||{})})),v=>usd(v));
  // Credits beside each phase's USD.
  [...$('usage').querySelectorAll('.bar')].forEach((el,i)=>{const p=PH.filter(p=>u[p])[i];const val=el.querySelector('.val');
    val.innerHTML=esc(usd(u[p]))+' <em>'+esc(topKey(mc[p]||{}))+'</em>'});
  // Time by type of work: one type at a time.
  const has=TYPES.filter(t=>runs.some(r=>r.wt===t[0])).map(t=>t[0]);
  if(!has.includes(timeType)){timeType=has[0]||null}
  $('timeTabs').innerHTML=TYPES.map(t=>`<button type="button" role="tab" data-tt="${t[0]}" aria-selected="${t[0]===timeType}"${has.includes(t[0])?'':' disabled'}>${esc(t[1])}</button>`).join('');
  const tr=runs.filter(r=>r.wt===timeType), ti=stories.filter(s=>s.wt===timeType&&s.last.st==='done');
  const avg=xs=>xs.length?xs.reduce((a,x)=>a+x,0)/xs.length:null;
  const aRun=avg(tr.map(r=>r.dur||0)), aDone=avg(ti.map(s=>s.rs.reduce((a,r)=>a+(r.dur||0),0)));
  $('timeSum').innerHTML=timeType?[
    [aRun==null?'—':dur(aRun),'Average time per run ('+plural(tr.length,'run')+')'],
    [aDone==null?'—':dur(aDone),'Average time to complete an item, all attempts ('+plural(ti.length,'item')+')']
  ].map(x=>`<div><b>${esc(x[0])}</b><span>${esc(x[1])}</span></div>`).join(''):'';
  const ptm={},pcn={};
  tr.forEach(r=>r.ph.forEach(p=>{if(r.pd[p]){ptm[p]=(ptm[p]||0)+r.pd[p];pcn[p]=(pcn[p]||0)+1}}));
  bars($('time'),PH.filter(p=>pcn[p]).map(p=>({k:p,v:ptm[p]/pcn[p]})),v=>dur(v));

  const runF=null;
  const shown=!sel?stories:stories.filter(s=>(!sel.t||s.wt===sel.t)&&WHICH[sel.w][1](s));
  $('showing').innerHTML=sel?`<span>Showing: <b>${esc(sel.t?TYPE_NAME[sel.t]:'All types')}, ${esc(WHICH[sel.w][0])}</b> — ${plural(shown.length,'item')}</span><button type="button" id="clearSel">Show all</button>`:'';
  $('stories').innerHTML=shown.length?'<tr><th>Story</th><th>Type</th><th>Repository</th><th>Latest status</th><th>AC verdict</th><th class="n">Runs</th><th class="n">Questions</th><th class="n">Criteria met</th><th class="n">Loopbacks</th><th class="n">Time taken</th><th class="n">Est. cost (USD)</th><th>Last run</th></tr>'+shown.map(s=>{
    const o=openRows.has(s.k)||!!runF, rows=runF?s.rs.filter(runF):s.rs;
    return `<tr><td class="nw"><button class="tog" data-k="${esc(s.k)}" aria-expanded="${o}"><span>${o?'▾':'▸'}</span>${esc(s.f)}</button></td><td class="nw">${esc(TYPE_NAME[s.wt]||s.wt)}</td><td>${esc(short(s.repo))}</td><td>${pill(s.last)}</td><td>${esc(s.verdict)}</td><td class="n">${s.rs.length}</td><td class="n">${s.cl}</td><td class="n">${s.ac?s.ac[0]+' of '+(s.ac[0]+s.ac[1]+s.ac[2]):''}</td><td class="n">${s.lb}</td><td class="n nw" title="All runs added up">${dur(s.rs.reduce((a,r)=>a+(r.dur||0),0))}</td><td class="n">${usd(s.usd)}</td><td class="nw">${esc(s.last.d)}</td></tr>`+
    (o?`<tr class="runs"><td colspan="12"><table><tr><th>Run on (US Eastern)</th><th>Status</th><th>By</th><th>Stopped at</th><th>Reason</th><th>Phases executed</th><th class="n">Est. cost (USD)</th><th class="n">Time taken</th></tr>${rows.map(r=>`<tr><td class="nw">${esc(r.tt)}</td><td>${pill(r)}${r.resumed?' <span title="resumed run">↻</span>':''}</td><td>${esc(r.actor)}</td><td>${r.st!=='done'?esc(gateName(gateOf(r))):''}</td><td>${r.st!=='done'?esc(r.detail):''}</td><td>${esc(r.ph.join(', '))}</td><td class="n">${usd(r.usd)}${r.ok===false?' *':''}</td><td class="n nw">${dur(r.dur)}</td></tr>`).join('')}</table></td></tr>`:'');
  }).join(''):'<tr><td class="empty">No stories in this selection.</td></tr>';

  const bad=runs.filter(r=>r.ok===false).length, nototal=runs.filter(r=>r.ok===null).length;
  const notes=[
    'Cost is an ESTIMATE: the nano-AIU the Copilot SDK reported, converted to AI credits and USD. The nano-AIU-to-credit rate is inferred from sample runs and is not documented by GitHub. Reconcile with the organisation\'s Copilot billing report before quoting it as spend. Rates used: '+rateText(runs)+'.',
    'Completed on the first run and average runs count completed items only, using the runs shown (a period filter can hide earlier runs of an item). Developers are counted, never ranked.',
    'All dates and times are US Eastern (EST, or EDT in summer). The month filter uses Eastern dates. Only one period filter (sprint, release month or month) applies at a time. Sprint and release month come from the tag file; stories not in it are Untagged.',
    'Value figures are ESTIMATES: manual effort and people\'s time come from the tag file; hours saved = manual effort − (harness run time + people\'s time); value = hours saved × blended rate; net = value − estimated AI cost.',
    'An item is one story (feature id) in one repository for one type of work, judged by its latest run: completed when that run finished. A bug that was analysed and then fixed appears twice, once as Bug analysis and once as Build story.',
    'Story cost is the sum of its runs. A story is completed when its latest run finished with status done; the AC verdict is shown separately. ↻ marks a resumed run.',
    'Time taken is the whole workflow run, start to finish, so it is longer than the sum of phase times. A story\'s time taken adds up all its runs.',
    'Figures describe pilot runs and are observations, not benchmarks.',
    'Data: '+META.files+' run files read (schema version '+META.schemas.join(', ')+'), '+META.skipped+' other JSON files skipped'+(META.unreadable.length?', '+META.unreadable.length+' unreadable: '+META.unreadable.join('; '):'')+'.'
  ];
  if(bad){notes.push('* '+plural(bad,'run')+' in this selection: per-phase usage did not add up to the run total, so the phase split for those runs is approximate.')}
  if(nototal){notes.push(plural(nototal,'run')+' in this selection had no run total; usage was summed from the phases.')}
  const nDef=runs.filter(r=>r.cs==='default').length, nNone=runs.filter(r=>r.cs==='').length;
  if(nDef){notes.push(plural(nDef,'run')+' came from metrics files older than schema 16, which store no cost; their cost was converted here at the default rates above, not at the repo\'s own configured rates.')}
  const nOldA=runs.filter(r=>r.wt==='bug_analysis'&&!r.akind).length;
  if(nOldA){notes.push(plural(nOldA,'analysis run')+' came from metrics files that do not record the kind of analysis, and are counted as Bug analysis.')}
  if(nNone){notes.push(plural(nNone,'run')+' had no cost figure (no usage reported, or the estimate is switched off in the repo config) and show —.')}
  if(DATA.tags&&DATA.tags.length){notes.push('Tag file: '+(META.tagSource||'tags')+', '+plural(DATA.tags.length,'row')+'. Sprint and release come from it; runs of a story and type not in it show as Untagged.')}
  else{notes.push('No tag file was supplied, so sprint, release, manual effort and review findings are empty and every run shows as Untagged.')}
  (META.tagProblems||[]).forEach(x=>notes.push('Tag file: '+x));
  $('notes').innerHTML=notes.map(n=>'<li>'+esc(n)+'</li>').join('');
  renderValue(runs,repo,pt,pval);
  if(!$('tabTrend').hidden)renderTrend(repo);
}

// ---------- Value & KPIs tab ----------
// Hours as "45 min", "1 h 30 min", "12 h" (negative when the harness took longer).
const hrs=h=>{if(h==null)return '—';const neg=h<0,m=Math.round(Math.abs(h)*60),H=Math.floor(m/60),M=m%60;
  const t=H&&M?num0(H)+' h '+M+' min':(H?num0(H)+' h':M+' min');return (neg&&m?'−':'')+t};
const num0=n=>Number(n).toLocaleString('en-US');
const big=n=>n==null?'—':(n>=1e9?f1(n/1e9)+' B':n>=1e6?f1(n/1e6)+' M':n>=1e3?f1(n/1e3)+' K':num0(n));
let RATE=META.rate;
try{const v=parseFloat(localStorage.getItem('harnessRate'));if(v>0&&!META.rate)RATE=v}catch(e){}
// Items for value: story + type across repositories (the tag file's grain).
function valueItems(runs){
  const by={},order=[];
  runs.forEach(r=>{const k=String(r.f).toUpperCase()+'|'+r.wt;if(!by[k]){by[k]=[];order.push(k)}by[k].push(r)});
  return order.map(k=>{const rs=by[k],t=tagOf(rs[0].f,rs[0].wt);
    // Done when the latest run in every repository it ran in finished.
    const latest={};rs.forEach(r=>{latest[r.repo]=r});
    const done=Object.keys(latest).every(x=>latest[x].st==='done');
    const runH=rs.reduce((a,r)=>a+(r.dur||0),0)/3600, ai=sumN(rs,r=>r.usd);
    const man=t?t.manual_effort_hours:null, dev=t?t.dev_hours_with_harness:null;
    const withH=runH+(dev||0), saved=man!=null?man-withH:null;
    const value=saved!=null&&RATE?saved*RATE:null, net=value!=null?value-(ai||0):null;
    return {k,f:rs[0].f,wt:rs[0].wt,rs,t,done,repos:Object.keys(latest),runH,dev,man,withH,saved,ai,value,net,
      clar:rs.some(r=>r.cl>0||r.st==='needs_input'),
      lb:rs.reduce((a,r)=>a+Object.keys(r.lb).reduce((x,y)=>x+r.lb[y],0),0),
      rev:t?t.issues_found_in_pr_review:null,later:t?t.defects_found_later:null}});
}
function renderValue(runs,repo,pt,pval){
  $('rate').value=RATE||'';
  $('rateNote').textContent=RATE?'Used for every value figure below. Change it to recalculate.':'Enter a rate to see value figures.';
  const items=valueItems(runs), done=items.filter(i=>i.done);
  const devs=new Set(runs.map(r=>r.actor).filter(Boolean)).size;
  const spend=sumN(runs,r=>r.usd), tok=sumN(runs,r=>r.tokens);
  const valued=done.filter(i=>i.man!=null);
  const netAll=RATE?sumN(valued,i=>i.net):null, savedAll=sumN(valued,i=>i.saved);
  $('vTiles').innerHTML=[
    ['',devs,devs===1?'Active user':'Active users','people who triggered runs'],
    ['',big(tok),'Tokens used','input + output, all runs'],
    ['cost',usd(spend),'Est. token spend','every run: finished, halted and stopped'],
    ['cost',devs?usd(spend==null?null:spend/devs):'—','Est. token cost per developer','spend ÷ active users'],
    ['good',hrs(savedAll),'Hours saved',valued.length?'on '+plural(valued.length,'completed item')+' with manual effort':'no completed item has manual effort'],
    ['good',RATE?usd(netAll):'—','Est. net cost avoidance',RATE?'at $'+RATE+'/h, after estimated AI cost':'enter a blended rate']
  ].map(t=>`<div class="tile ${t[0]}"><b>${t[1]}</b><span>${t[2]}</span><small>${esc(t[3])}</small></div>`).join('');

  // Cost avoidance by type
  const row=(label,its,total)=>{const v=its.filter(i=>i.man!=null);
    const n=sumN(v,i=>i.net);
    return `<tr${total?' class="total"':''}><td class="lab">${esc(label)}</td><td class="n">${its.length}</td><td class="n">${v.length}</td><td class="n">${hrs(sumN(v,i=>i.man))}</td><td class="n">${hrs(sumN(v,i=>i.runH))}</td><td class="n">${hrs(sumN(v,i=>i.dev||0))}</td><td class="n">${hrs(sumN(v,i=>i.saved))}</td><td class="n">${RATE?usd(sumN(v,i=>i.value)):'—'}</td><td class="n">${usd(sumN(v,i=>i.ai))}</td><td class="n ${n!=null&&n<0?'neg':''}">${RATE?usd(n):'—'}</td></tr>`};
  $('vTypes').innerHTML='<tr><th>Type</th><th class="n">Completed</th><th class="n">With manual effort</th><th class="n">Manual effort</th><th class="n">Harness run time</th><th class="n">People\'s time with harness</th><th class="n">Hours saved</th><th class="n">Value of hours saved</th><th class="n">Est. AI cost</th><th class="n">Est. net cost avoidance</th></tr>'+
    TYPES.map(t=>{const its=done.filter(i=>i.wt===t[0]);return its.length?row(t[1],its,false):''}).join('')+row('All types',done,true);
  const miss=done.filter(i=>i.man==null).length;
  $('vMissing').textContent=miss?plural(miss,'completed item')+' have no manual effort in the tag file and are left out of the value figures.':'';

  // By period: all periods of the chosen kind, repository filter only.
  const pr=RUNS.filter(r=>!repo||r.repo===repo);
  const bt=breakdownType(pt);
  $('vTrendH').textContent='By '+PERIOD[bt].toLowerCase();
  $('vTrend').innerHTML='<tr><th>'+PERIOD[bt]+'</th><th class="n">Items attempted</th><th class="n">Completed</th><th class="n">Story readiness</th><th class="n">Est. AI cost</th><th class="n">Est. AI cost per completed item</th><th class="n">Hours saved</th><th class="n">Est. net cost avoidance</th></tr>'+
    periodValues(bt).map(v=>{const its=valueItems(pr.filter(r=>pv(r,bt)===v));if(!its.length)return'';const dn=its.filter(i=>i.done),vd=dn.filter(i=>i.man!=null);
      const ready=its.filter(i=>!i.clar).length, ai=sumN(its,i=>i.ai), aiDone=sumN(dn,i=>i.ai);
      return `<tr${pt===bt&&v===pval?' class="hl"':''}><td class="lab">${esc(pLabel(bt,v))}</td><td class="n">${its.length}</td><td class="n">${dn.length}</td><td class="n">${Math.round(ready/its.length*100)}% <small>${ready} of ${its.length}</small></td><td class="n">${usd(ai)}</td><td class="n">${dn.length?usd(aiDone==null?null:aiDone/dn.length):'—'}</td><td class="n">${hrs(sumN(vd,i=>i.saved))}</td><td class="n">${RATE?usd(sumN(vd,i=>i.net)):'—'}</td></tr>`}).join('');

  // Where issues were found
  const L=sumN(items,i=>i.lb)||0, R=sumN(items,i=>i.rev), D=sumN(items,i=>i.later);
  $('vFunnel').innerHTML=[
    ['',L,'Caught inside the run','gate loopbacks (review, coverage, criteria)'],
    ['l2',R==null?'—':R,'Found in PR review','from the tag file, before merge'],
    ['l3',D==null?'—':D,'Found after merge','defects, from the tag file']
  ].map(x=>`<div class="${x[0]}"><b>${x[1]}</b><span>${x[2]}</span><small>${x[3]}</small></div>`).join('');
  $('vQual').innerHTML='<tr><th>Type</th><th class="n">Completed</th><th class="n">Caught inside the run</th><th class="n">Found in PR review</th><th class="n">Found after merge</th></tr>'+
    TYPES.map(t=>{const its=done.filter(i=>i.wt===t[0]);if(!its.length)return'';const r=sumN(its,i=>i.rev),d=sumN(its,i=>i.later);
      return `<tr><td class="lab">${esc(t[1])}</td><td class="n">${its.length}</td><td class="n">${its.reduce((a,i)=>a+i.lb,0)}</td><td class="n">${r==null?'—':r}</td><td class="n">${d==null?'—':d}</td></tr>`}).join('');

  // Items
  $('vItems').innerHTML=items.length?'<tr><th>Story</th><th>Type</th><th>Sprint</th><th>Release month</th><th>Status</th><th class="n">Manual effort</th><th class="n">Run time</th><th class="n">People\'s time</th><th class="n">Hours saved</th><th class="n">Est. AI cost</th><th class="n">Est. net cost avoidance</th><th class="n">PR review issues</th><th class="n">Defects after merge</th></tr>'+
    items.map(i=>`<tr><td class="nw">${esc(i.f)}</td><td class="nw">${esc(TYPE_NAME[i.wt]||i.wt)}</td><td class="nw">${esc(i.t&&i.t.sprint||UNTAGGED)}</td><td class="nw">${esc(i.t&&i.t.release||UNTAGGED)}</td><td>${i.done?'<span class="pill done">✓ Completed</span>':'<span class="pill needs_input">Not finished</span>'}</td><td class="n">${hrs(i.man)}</td><td class="n">${hrs(i.runH)}</td><td class="n">${hrs(i.dev)}</td><td class="n">${i.done?hrs(i.saved):'—'}</td><td class="n">${usd(i.ai)}</td><td class="n ${i.done&&i.net!=null&&i.net<0?'neg':''}">${i.done&&RATE?usd(i.net):'—'}</td><td class="n">${i.rev==null?'—':i.rev}</td><td class="n">${i.later==null?'—':i.later}</td></tr>`).join(''):'<tr><td class="empty">No items in this selection.</td></tr>';
}
// ---------- Trend tab ----------
let trendType=(DATA.tags||[]).length?'sprint':'month';
const MON={jan:1,feb:2,mar:3,apr:4,may:5,jun:6,jul:7,aug:8,sep:9,oct:10,nov:11,dec:12};
// Order periods: sprints by their number, release months by date, months as YYYY-MM.
function periodKey(pt,v){
  if(pt==='month')return v;
  if(pt==='release'){const m=String(v).toLowerCase().match(/([a-z]{3})[a-z]*[\s\-\/]*(\d{4})/)||[];const y=String(v).match(/(\d{4})[\-\/](\d{1,2})/);
    if(m[1]&&MON[m[1]])return m[2]+'-'+String(MON[m[1]]).padStart(2,'0');if(y)return y[1]+'-'+y[2].padStart(2,'0');return 'z'+v}
  const n=String(v).match(/(\d+)/);return n?String(n[1]).padStart(6,'0')+v:'z'+v}
const SERIES_COL=['#1D6EE4','#1B9E8F','#0B3D7A','#E54A24'];
function lineChart(labels,series,fmt,low,afmt,wide){afmt=afmt||fmt;
  const W=wide?740:360,H=150,L=44,R=26,T=10,B=26,iw=W-L-R,ih=H-T-B;
  const all=[];series.forEach(s=>s.vals.forEach(v=>{if(v!=null)all.push(v)}));
  if(!all.length)return '<div class="empty">No values for these periods.</div>';
  let max=Math.max.apply(null,all);if(max<=0)max=1;
  const mag=Math.pow(10,Math.floor(Math.log10(max))),nice=[1,2,2.5,5,10].map(x=>x*mag).find(x=>x>=max)||max;
  const x=i=>L+(labels.length===1?iw/2:i*iw/(labels.length-1)), y=v=>T+ih-(v/nice)*ih;
  let g='';
  [0,.5,1].forEach(f=>{const yy=T+ih-f*ih;g+=`<line x1="${L}" x2="${W-R}" y1="${yy}" y2="${yy}" stroke="var(--line)"/><text x="${L-6}" y="${yy+4}" text-anchor="end" font-size="10" fill="var(--muted)">${esc(afmt(nice*f))}</text>`});
  const step=Math.ceil(labels.length/6);
  labels.forEach((lb,i)=>{if(i%step&&i!==labels.length-1)return;const t=lb.length>10?lb.slice(0,9)+'…':lb;g+=`<text x="${x(i)}" y="${H-8}" text-anchor="middle" font-size="10" fill="var(--muted)">${esc(t)}</text>`});
  series.forEach(s=>{let d='',pen=false;s.vals.forEach((v,i)=>{if(v==null){pen=false;return}d+=(pen?'L':'M')+x(i).toFixed(1)+' '+y(v).toFixed(1);pen=true});
    g+=`<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    s.vals.forEach((v,i)=>{if(v==null)return;const tip=(series.length>1?s.name+', ':'')+labels[i]+': '+fmt(v);
      g+=`<circle cx="${x(i)}" cy="${y(v)}" r="4" fill="${low[i]?'#fff':s.color}" stroke="${s.color}" stroke-width="2"/><circle cx="${x(i)}" cy="${y(v)}" r="11" fill="transparent" data-tip="${esc(tip)}"/>`})});
  return `<svg viewBox="0 0 ${W} ${H}" role="img">${g}</svg>`;
}
function renderTrend(repo){
  const pr=RUNS.filter(r=>!repo||r.repo===repo);
  $('trTabs').innerHTML=Object.keys(PERIOD).map(k=>`<button type="button" role="tab" data-tr="${k}" aria-selected="${k===trendType}">By ${esc(PERIOD[k].toLowerCase())}</button>`).join('');
  const pt=trendType;
  const vals=[...new Set(pr.map(r=>pv(r,pt)).filter(v=>v&&v!==UNTAGGED))].sort((a,b)=>periodKey(pt,a)<periodKey(pt,b)?-1:1);
  const untagged=pr.filter(r=>pv(r,pt)===UNTAGGED).length;
  $('trNote').textContent=pt!=='month'&&untagged?plural(untagged,'run')+' have no '+PERIOD[pt].toLowerCase()+' in the tag file and are left out of this trend.':'';
  const nm=PERIOD[pt].toLowerCase();
  if(vals.length<2){
    $('trBody').innerHTML=`<div class="nodata"><b>Not enough data to show a trend by ${esc(nm)}.</b>${vals.length?'Runs cover only one '+esc(nm)+' ('+esc(pLabel(pt,vals[0]))+').':'No run has a '+esc(nm)+(pt==='month'?'.':' in the tag file.')} A trend needs at least two.</div>`;return}
  const labels=vals.map(v=>pLabel(pt,v)), P=vals.map(v=>{const rs=pr.filter(r=>pv(r,pt)===v),its=valueItems(rs),dn=its.filter(i=>i.done);return {rs,its,dn}});
  const low=P.map(p=>p.rs.length<3);
  const pct=v=>v==null?'—':Math.round(v)+'%', cnt=v=>v==null?'—':num0(Math.round(v*10)/10);
  const usd0=v=>'$'+num0(Math.round(v));
  const M=[
    ['Adoption',[
      ['Active users',P.map(p=>new Set(p.rs.map(r=>r.actor).filter(Boolean)).size),cnt],
      ['Repositories using the harness',P.map(p=>new Set(p.rs.map(r=>r.repo)).size),cnt],
      ['Harness runs',P.map(p=>p.rs.length),cnt],
      ['Items attempted',P.map(p=>p.its.length),cnt]]],
    ['Output',[
      ['Items completed by type',TYPES.map((t,i)=>({name:t[1],color:SERIES_COL[i],vals:P.map(p=>p.dn.filter(x=>x.wt===t[0]).length)})),cnt]]],
    ['Quality',[
      ['Completed on the first run',P.map(p=>p.dn.length?p.dn.filter(i=>i.rs.length===1).length/p.dn.length*100:null),pct],
      ['Average runs per completed item',P.map(p=>p.dn.length?p.dn.reduce((a,i)=>a+i.rs.length,0)/p.dn.length:null),v=>v==null?'—':f1(v)],
      ['Story readiness',P.map(p=>p.its.length?p.its.filter(i=>!i.clar).length/p.its.length*100:null),pct],
      ['Runs halted by a gate',P.map(p=>p.rs.filter(r=>kind(r.st)==='halted').length),cnt]]],
    ['Issues',[
      ['Where issues were found',[
        {name:'Inside the run',color:SERIES_COL[0],vals:P.map(p=>p.its.reduce((a,i)=>a+i.lb,0))},
        {name:'In PR review',color:SERIES_COL[1],vals:P.map(p=>sumN(p.its,i=>i.rev))},
        {name:'After merge',color:SERIES_COL[3],vals:P.map(p=>sumN(p.its,i=>i.later))}],cnt]]],
    ['Cost',[
      ['Tokens used',P.map(p=>sumN(p.rs,r=>r.tokens)),v=>big(v)],
      ['Est. spend',P.map(p=>sumN(p.rs,r=>r.usd)),usd,usd0],
      ['Est. AI cost per completed item',P.map(p=>{const a=sumN(p.dn,i=>i.ai);return p.dn.length&&a!=null?a/p.dn.length:null}),usd,usd0],
      ['Share of spend on runs that did not finish',P.map(p=>{const t=sumN(p.rs,r=>r.usd),u=sumN(p.rs.filter(r=>r.st!=='done'),r=>r.usd);return t?(u||0)/t*100:null}),pct]]],
    ['Time',[
      ['Average time to complete an item, all attempts',P.map(p=>p.dn.length?p.dn.reduce((a,i)=>a+i.runH,0)/p.dn.length*3600:null),v=>v==null?'—':dur(v),v=>Math.round(v/60)+' min']]],
    ['Value',[
      ['Hours saved',P.map(p=>sumN(p.dn.filter(i=>i.man!=null),i=>i.saved)),hrs],
      ['Est. net cost avoidance',P.map(p=>RATE?sumN(p.dn.filter(i=>i.man!=null),i=>i.net):null),usd,usd0]]]
  ];
  let html='<div class="tgrid">', rows='';
  M.forEach(([grp,charts])=>{
    charts.forEach(([title,data,fmt,afmt])=>{
      const multi=Array.isArray(data)&&data.length&&typeof data[0]==='object'&&data[0]!==null&&data[0].vals;
      const series=multi?data:[{name:title,color:SERIES_COL[0],vals:data}];
      const lastV=series.map(s=>s.vals[s.vals.length-1]);
      const head=multi?'':`<div class="last"><b>${esc(fmt(lastV[0]))}</b>latest (${esc(labels[labels.length-1])})</div>`;
      const lg=multi?`<div class="lg">${series.map(s=>`<span><i style="background:${s.color}"></i>${esc(s.name)} ${esc(fmt(s.vals[s.vals.length-1]))}</span>`).join('')}</div>`:'';
      html+=`<div class="tchart${multi?' wide':''}"><div class="eb">${esc(grp)}</div><h3>${esc(title)}</h3>${head}${lg}${lineChart(labels,series,fmt,low,afmt,multi)}</div>`;
      series.forEach(s=>{rows+=`<tr><td class="lab">${esc(multi?title+': '+s.name:title)}</td>${s.vals.map(v=>`<td class="n">${esc(fmt(v))}</td>`).join('')}</tr>`});
    });
  });
  html+=`</div><section class="full"><h2>Trend figures</h2><p class="sub">The same numbers as the charts, one column per ${esc(nm)}.</p><div class="scroll"><table class="types" id="trTable"><tr><th>Measure</th>${labels.map((l,i)=>`<th class="n">${esc(l)}${low[i]?' *':''}</th>`).join('')}</tr>${rows}</table></div><p class="sub" style="margin:8px 0 0">* fewer than 3 runs in that ${esc(nm)}.${RATE?'':' Enter a blended rate on the Value &amp; KPIs tab to see net cost avoidance.'}</p></section>`;
  $('trBody').innerHTML=html;
}
function showTab(t){const v=t==='value',tr=t==='trend';$('tabRuns').hidden=v||tr;$('tabValue').hidden=!v;$('tabTrend').hidden=!tr;
  $('tabBtnRuns').setAttribute('aria-selected',String(!v&&!tr));$('tabBtnValue').setAttribute('aria-selected',String(v));$('tabBtnTrend').setAttribute('aria-selected',String(tr));
  // Period filters do not apply on the Trend tab.
  for(const k in PSEL){$(PSEL[k]).parentElement.classList.toggle('hideP',tr)}
  if(tr)renderTrend($('fRepo').value)}

$('types').addEventListener('click',e=>{const b=e.target.closest('button.cnt');if(!b||b.disabled)return;
  const n={t:b.dataset.t,w:b.dataset.w};sel=sel&&sel.t===n.t&&sel.w===n.w?null:n;render();
  if(sel){$('storiesSec').scrollIntoView({behavior:'smooth',block:'start'})}});
$('timeTabs').addEventListener('click',e=>{const b=e.target.closest('button[data-tt]');if(!b||b.disabled)return;timeType=b.dataset.tt;render()});
$('showing').addEventListener('click',e=>{if(e.target.id==='clearSel'){sel=null;render()}});
$('fRepo').addEventListener('change',render);
for(const pt in PSEL){$(PSEL[pt]).addEventListener('change',()=>{syncPeriods(pt);render()})}
document.querySelector('nav.tabs').addEventListener('click',e=>{const b=e.target.closest('button[data-tab]');if(!b)return;showTab(b.dataset.tab);try{history.replaceState(null,'','#'+b.dataset.tab)}catch(x){location.hash=b.dataset.tab}});
$('rate').addEventListener('input',()=>{const v=parseFloat($('rate').value);RATE=v>0?v:null;try{if(RATE)localStorage.setItem('harnessRate',String(RATE))}catch(e){}
  const ap=activePeriod(),pt=ap.pt,pval=ap.pval,repo=$('fRepo').value;renderValue(RUNS.filter(r=>(!repo||r.repo===repo)&&(!pval||pv(r,pt)===pval)),repo,pt,pval)});
$('trTabs').addEventListener('click',e=>{const b=e.target.closest('button[data-tr]');if(!b)return;trendType=b.dataset.tr;renderTrend($('fRepo').value)});
showTab(location.hash==='#value'?'value':(location.hash==='#trend'?'trend':'runs'));
$('stories').addEventListener('click',e=>{const b=e.target.closest('button.tog');if(!b)return;const k=b.dataset.k;if(openRows.has(k)){openRows.delete(k)}else{openRows.add(k)}render()});
const tip=$('tip');
document.addEventListener('mousemove',e=>{const t=e.target.closest('[data-tip]');
  if(!t){tip.style.display='none';return}
  tip.textContent=t.dataset.tip;tip.style.display='block';
  tip.style.left=Math.min(e.clientX+12,innerWidth-270)+'px';tip.style.top=(e.clientY+14)+'px'});
render();
</script>
</body>
</html>
'''


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a static HTML dashboard from SDLC-Harness run metrics JSON files.")
    parser.add_argument("input_dir", help="folder holding metrics JSON files (searched recursively)")
    parser.add_argument("-o", "--output", default="harness-dashboard.html",
                        help="HTML file to write (default: harness-dashboard.html)")
    parser.add_argument("--csv", default=None, help="also write one row per run to this CSV file")
    parser.add_argument("--title", default="SDLC-Harness Run Insights", help="page title")
    parser.add_argument("--nano-per-credit", type=float, default=DEFAULT_NANO_PER_CREDIT,
                        help="nano-AIU per AI credit, used only for records without stored "
                             "cost (schema < 16). Default 1e9, as the engine.")
    parser.add_argument("--usd-per-credit", type=float, default=DEFAULT_USD_PER_CREDIT,
                        help="USD per AI credit, used only for records without stored cost. "
                             "Default 0.01, as the engine.")
    parser.add_argument("--tags", default=None,
                        help="optional CSV with sprint, release, manual effort and review "
                             "findings per story and type of work")
    parser.add_argument("--blended-rate", type=float, default=None,
                        help="USD per hour used to value effort (can be changed on the page)")
    args = parser.parse_args(argv)

    if not os.path.isdir(args.input_dir):
        print("ERROR: not a folder: %s" % args.input_dir, file=sys.stderr)
        return 2

    runs, skipped, unreadable = load_runs(args.input_dir, args.nano_per_credit,
                                          args.usd_per_credit)
    if not runs:
        print("ERROR: no run-metrics JSON files found under %s" % args.input_dir, file=sys.stderr)
        return 1

    tags, tag_problems = [], []
    if args.tags:
        if os.path.isfile(args.tags):
            tags, tag_problems = load_tags(args.tags)
        else:
            tag_problems = ["tag file not found: %s" % args.tags]
    rate = args.blended_rate if args.blended_rate and args.blended_rate > 0 else None

    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(build_html(runs, skipped, unreadable, args.title, tags, tag_problems,
                                rate, os.path.basename(args.tags) if args.tags else ""))
    if args.csv:
        write_csv(runs, args.csv)

    stories = {(r["repo"], r["f"]) for r in runs}
    not_reconciled = [r for r in runs if r["ok"] is False]
    print("[dashboard] %d runs, %d stories, %d repos -> %s"
          % (len(runs), len(stories), len({r["repo"] for r in runs}), args.output))
    print("[dashboard] skipped %d non-metrics JSON, %d unreadable" % (skipped, len(unreadable)))
    est = [r["usd"] for r in runs if r["usd"] is not None]
    print("[dashboard] estimated cost: $%.2f over %d runs (%d stored, %d converted at default rates)"
          % (sum(est), len(est), sum(1 for r in runs if r["cs"] == "stored"),
             sum(1 for r in runs if r["cs"] == "default")))
    for item in unreadable:
        print("[dashboard]   unreadable: %s" % item)
    for r in not_reconciled:
        print("[dashboard]   phase usage does not add up to run total: %s" % r["src"])
    if args.tags:
        print("[dashboard] tags: %d rows from %s" % (len(tags), args.tags))
        for item in tag_problems:
            print("[dashboard]   tag file: %s" % item)
    if args.csv:
        print("[dashboard] csv -> %s" % args.csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
