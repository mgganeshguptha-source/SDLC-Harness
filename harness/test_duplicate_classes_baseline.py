"""Duplicate-class gate must ignore same-named classes that pre-date the run
(OP014-22228, 2026-11-30: one FirstNameAttrBuilder per SSO vendor package was
flagged as soon as coding edited or deleted one of them)."""
import subprocess
from pathlib import Path

from execution_record import find_duplicate_classes, source_files_on_ref

ROOT = "mpa-app/svc/src/main/java/x/sso/"
GENERIC = ROOT + "FirstNameAttrBuilder.java"
BLUE = ROOT + "blue365/FirstNameAttrBuilder.java"
OPTUM = ROOT + "optum/FirstNameAttrBuilder.java"
ROOTS = ("mpa-app/svc/src/main/",)


def _write(repo: Path, *rels):
    for r in rels:
        p = repo / r
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("class FirstNameAttrBuilder {}", encoding="utf-8")


def test_pre_existing_duplicates_are_not_flagged_when_edited(tmp_path):
    _write(tmp_path, GENERIC, BLUE, OPTUM)
    base = {GENERIC, BLUE, OPTUM}
    assert find_duplicate_classes(tmp_path, [OPTUM], ROOTS, baseline=base) == {}


def test_deleting_one_pre_existing_copy_is_not_flagged(tmp_path):
    _write(tmp_path, GENERIC, BLUE)          # optum deleted by the phase
    base = {GENERIC, BLUE, OPTUM}
    assert find_duplicate_classes(tmp_path, [OPTUM], ROOTS, baseline=base) == {}


def test_new_path_for_existing_name_is_flagged(tmp_path):
    _write(tmp_path, GENERIC, BLUE, OPTUM)
    base = {GENERIC, BLUE}                    # optum is new in this run
    dupes = find_duplicate_classes(tmp_path, [OPTUM], ROOTS, baseline=base)
    assert dupes == {"FirstNameAttrBuilder": sorted([GENERIC, BLUE, OPTUM])}


def test_no_baseline_keeps_old_behaviour(tmp_path):
    _write(tmp_path, GENERIC, BLUE)
    dupes = find_duplicate_classes(tmp_path, [GENERIC], ROOTS)
    assert set(dupes["FirstNameAttrBuilder"]) == {GENERIC, BLUE}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def test_source_files_on_ref_reads_base_branch(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "base")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    _write(tmp_path, GENERIC, BLUE)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _write(tmp_path, OPTUM)                   # working tree only
    assert source_files_on_ref(tmp_path, "base", ROOTS) == {GENERIC, BLUE}


def test_source_files_on_ref_unreadable_returns_none(tmp_path):
    assert source_files_on_ref(tmp_path, "origin/nope", ROOTS) is None
    assert source_files_on_ref(tmp_path, "", ROOTS) is None
