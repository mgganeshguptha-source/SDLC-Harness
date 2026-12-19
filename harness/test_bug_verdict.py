"""Bug-analysis verdicts: Defect / Not a defect / Not established.

- Defect documents behave as before (fix + acceptance criteria required).
- 'Not a defect' needs a Reason and no files; it is published with no fix.
- 'Not established' halts on its [NEEDS CLARIFICATION] lines, except in its
  FINAL form (the bug report says 'Evidence unavailable:', or the
  clarification-round limit is reached): then it is published for the lead.
- A build run never starts from a document whose verdict is not Defect.
- A document with no Verdict line (older toolkit) is treated as a Defect.
"""
import tempfile

import analysis as AN
import halt_gates as HG
from phases import phase_by_id
from test_analysis_mode import (CLEAN_DOC, STORY, ScriptedExecutor, _drive, _repo,
                                _run, _sm)

DEFECT_DOC = CLEAN_DOC.replace(
    "## 1. Symptom",
    "## Verdict\n\n- **Verdict:** Defect\n- **Reason:** Not applicable\n"
    "- **Basis:** Owner.java:42 drops the last name.\n"
    "- **Next step owner:** this team\n\n## 1. Symptom", 1)

NOT_DEFECT_DOC = (
    "# Bug analysis — PC-9\n\n"
    "## Verdict\n\n- **Verdict:** Not a defect\n- **Reason:** data\n"
    "- **Basis:** the log line shows lastName empty in the stored record; "
    "Owner.java:42 joins both names.\n- **Next step owner:** data team\n\n"
    "## 4. Root cause\nNo defect: Owner.java:42 returns first and last name.\n\n"
    "### Files the recommended option changes\n\nNone.\n\n"
    "## 11. Open questions and assumptions\n### Blocking questions\nNone.\n\n"
    "## 12. Suggested code fix\nNot applicable — verdict is Not a defect.\n\n"
    "## 13. Acceptance criteria\nNot applicable — verdict is Not a defect.\n")

NE_BODY = (
    "# Bug analysis — PC-9\n\n"
    "## Verdict\n\n- **Verdict:** Not established\n- **Reason:** Not applicable\n"
    "- **Basis:** paths checked show no defect; the payload decides.\n"
    "- **Next step owner:** reporter\n\n"
    "## 4. Root cause\nNot established. Paths checked: Owner.java:30-58. "
    "No defect found in the paths above. Open: empty lastName in data, or a "
    "mapping gap at OwnerMapper.java:12.\n\n"
    "### Files the recommended option changes\n\nNone.\n\n"
    "## 11. Open questions and assumptions\n### Blocking questions\n{blocking}\n\n"
    "### Evidence that would settle it\n\n"
    "| Open cause | Evidence to supply | Where to get it | What it settles | If not available |\n"
    "|---|---|---|---|---|\n"
    "| empty lastName | payload of the failing GET /owners/1 | gateway logs | empty: "
    "Not a defect (data); present: Defect at OwnerMapper.java:12 | log the payload |\n")
NE_OPEN = NE_BODY.format(blocking="- [NEEDS CLARIFICATION]: the payload of the failing "
                                  "GET /owners/1 request")
NE_FINAL = NE_BODY.format(blocking="None.")


def _run_with(story=STORY, rounds=0):
    run = _run()
    run.story = story
    run.clarification_log = [{"questions": ["q"]} for _ in range(rounds)]
    return run


# ------------------------------------------------------------------ parsing
def test_verdict_parsing():
    assert AN.verdict(DEFECT_DOC) == AN.VERDICT_DEFECT
    assert AN.verdict(NOT_DEFECT_DOC) == AN.VERDICT_NOT_DEFECT     # not read as Defect
    assert AN.verdict(NE_OPEN) == AN.VERDICT_NOT_ESTABLISHED
    assert AN.verdict(CLEAN_DOC) is None                           # legacy document
    tpl = "## Verdict\n\n- **Verdict:** <Defect / Not a defect / Not established>\n"
    assert AN.verdict(tpl) is None
    assert AN.verdict_problems(tpl)                                # template text left


def test_reason_parsing():
    assert AN.verdict_reason(NOT_DEFECT_DOC) == "data"
    assert AN.verdict_reason(NOT_DEFECT_DOC.replace("Reason:** data",
                                                    "Reason:** as designed (AC-3)")) == "as designed"
    assert AN.verdict_reason(NOT_DEFECT_DOC.replace("Reason:** data", "Reason:** bad luck")) is None


def test_evidence_unavailable_and_final_form():
    assert not AN.evidence_unavailable(STORY)
    s = STORY + "\nEvidence unavailable: logs are rotated after 24 hours\n"
    assert AN.evidence_unavailable(s)
    assert AN.final_form(_run_with(s), 2)[0]
    assert not AN.final_form(_run_with(rounds=1), 2)[0]
    assert AN.final_form(_run_with(rounds=2), 2)[0]
    assert not AN.final_form(_run_with(rounds=9), 0)[0]            # limit off
    story_run = _run_with(rounds=5)
    story_run.analysis_kind = AN.KIND_STORY
    assert not AN.final_form(story_run, 2)[0]                      # bug analyses only


# ------------------------------------------------------------ content checks
def test_not_a_defect_rules():
    assert AN.content_problems(NOT_DEFECT_DOC) == []               # no fix / AC needed
    assert AN.verdict_problems(NOT_DEFECT_DOC) == []
    no_reason = NOT_DEFECT_DOC.replace("- **Reason:** data\n", "")
    assert "Reason" in AN.verdict_problems(no_reason)[0]
    with_files = NOT_DEFECT_DOC.replace(
        "None.\n\n## 11", "| File | Change |\n|---|---|\n| `src/A.java` | edit |\n\n## 11")
    assert any("files table" in p for p in AN.verdict_problems(with_files))


def test_not_established_rules():
    assert AN.verdict_problems(NE_OPEN) == []
    # No marker and not final: contradictory.
    assert any("NEEDS CLARIFICATION" in p for p in AN.verdict_problems(NE_FINAL))
    assert AN.verdict_problems(NE_FINAL, final=True) == []
    no_table = NE_FINAL.split("### Evidence that would settle it")[0]
    assert any("Evidence that would settle it" in p
               for p in AN.verdict_problems(no_table, final=True))


def test_build_refuses_non_defect_verdicts():
    for doc in (NOT_DEFECT_DOC, NE_FINAL):
        p = AN.content_problems(doc, for_build=True)
        assert p and "no code fix to build" in p[0]
    assert AN.content_problems(DEFECT_DOC, for_build=True) == []
    assert AN.content_problems(CLEAN_DOC, for_build=True) == []    # legacy unchanged


# ----------------------------------------------------------------- the gate
def test_defect_is_published_as_before():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        run = _drive(_sm(ScriptedExecutor(doc=DEFECT_DOC), hd), _run())
        assert run.status == "done", (run.status, run.halt_detail)
        body = (hd / "pr-body.md").read_text(encoding="utf-8")
        assert "Verdict: Defect" in body and "mode: build" in body


def test_not_a_defect_is_published_with_no_fix():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        run = _drive(_sm(ScriptedExecutor(doc=NOT_DEFECT_DOC), hd), _run())
        assert run.status == "done", (run.status, run.halt_detail)
        assert (repo / run.analysis_doc).is_file()
        body = (hd / "pr-body.md").read_text(encoding="utf-8")
        assert "Verdict: Not a defect" in body and "No build run follows" in body


def test_not_established_halts_when_not_final():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        run = _drive(_sm(ScriptedExecutor(doc=NE_OPEN), hd), _run())
        assert run.status == "needs_input" and run.halt_gate == HG.CLARIFICATION
        assert run.analysis_doc is None


def test_not_established_final_form_is_published_on_declaration():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        run = _run_with(STORY + "\nEvidence unavailable: no access to UAT logs\n")
        # Even if the model still wrote a marker, the final form publishes.
        run = _drive(_sm(ScriptedExecutor(doc=NE_OPEN), hd), run)
        assert run.status == "done", (run.status, run.halt_detail)
        body = (hd / "pr-body.md").read_text(encoding="utf-8")
        assert "Verdict: Not established" in body
        assert "not a finding that the code is correct" in body


def test_not_established_final_form_is_published_at_round_limit():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        run = _drive(_sm(ScriptedExecutor(doc=NE_FINAL), hd), _run_with(rounds=2))
        assert run.status == "done", (run.status, run.halt_detail)


def test_final_form_with_open_questions_and_wrong_verdict_halts():
    with tempfile.TemporaryDirectory() as d:
        repo, hd = _repo(d)
        doc = DEFECT_DOC.replace("None.\n\n### Files",
                                 "- [NEEDS CLARIFICATION]: the payload\n\n### Files")
        run = _drive(_sm(ScriptedExecutor(doc=doc), hd), _run_with(rounds=2))
        assert run.status == "halted" and run.halt_gate == HG.ARTIFACT_MISSING
        assert run.analysis_doc is None


# ---------------------------------------------------------------- the prompt
def test_prompt_states_the_verdicts_and_final_form():
    import sdk_runner
    with tempfile.TemporaryDirectory() as d:
        repo, _ = _repo(d)
        text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"), _run(), repo)
        assert "VERDICT." in text and "Not a defect" in text and "FINAL FORM" not in text
        text = sdk_runner._phase_instruction(phase_by_id("bug_analysis"),
                                             _run_with(rounds=2), repo)
        assert "FINAL FORM" in text and "Do NOT write any" in text


def test_settle_table_with_template_rows_is_rejected():
    tpl_row = ("| <cause> | <exact log lines / payload / config value> | <log source> "
               "| <outcome> | <log lines to add> |\n")
    doc = NE_FINAL.split("| empty lastName")[0] + tpl_row
    assert any("template text" in p for p in AN.verdict_problems(doc, final=True))


def test_toolkit_template_sections_parse():
    """The toolkit template's own Verdict and settle sections, filled in, parse."""
    import pathlib
    tpl = pathlib.Path(__file__).resolve().parents[2] / "copilot-toolkit" / "skills" \
        / "analyze-bug" / "assets" / "bug-analysis-template.md"
    if not tpl.is_file():
        return                                   # toolkit not checked out beside the engine
    text = tpl.read_text(encoding="utf-8")
    assert AN.verdict(text) is None and AN.verdict_problems(text)   # placeholder left
    filled = text.replace("<Defect / Not a defect / Not established>", "Not established")
    assert AN.verdict(filled) == AN.VERDICT_NOT_ESTABLISHED
    assert not AN.settle_rows(filled)            # template row still there
