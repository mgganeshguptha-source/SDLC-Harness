"""Estimated cost fields on the metrics record (schema 16).

The record carries this run's ESTIMATED AI credits and USD plus the two rates
that produced them, computed exactly as the run log's estimate banner does.
A figure that cannot be computed is null, never 0.
"""
from pathlib import Path
from types import SimpleNamespace

import metrics
from state import RunState

quiet = lambda *a, **k: None


def _cfg(npc=1e9, upc=0.01):
    return SimpleNamespace(nano_aiu_per_credit=npc, usd_per_ai_credit=upc,
                           credit_source="sdk")


def test_estimate_uses_the_configured_rates():
    est = metrics._cost_estimate(116_057_702_500.0, _cfg())
    assert est["est_ai_credits_total"] == 116.0577
    assert est["est_usd_total"] == 1.1606
    assert est["est_nano_aiu_per_credit"] == 1e9
    assert est["est_usd_per_ai_credit"] == 0.01


def test_estimate_follows_a_repo_override():
    est = metrics._cost_estimate(2e9, _cfg(npc=5e8, upc=0.02))
    assert est["est_ai_credits_total"] == 4.0
    assert est["est_usd_total"] == 0.08


def test_defaults_apply_without_a_config():
    est = metrics._cost_estimate(3e9, None)
    assert est["est_ai_credits_total"] == 3.0
    assert est["est_usd_total"] == 0.03


def test_no_usage_reported_gives_nulls_not_zero():
    est = metrics._cost_estimate(None, _cfg())
    assert est["est_ai_credits_total"] is None
    assert est["est_usd_total"] is None


def test_zero_rates_switch_the_estimate_off():
    est = metrics._cost_estimate(3e9, _cfg(npc=0, upc=0.01))
    assert est["est_ai_credits_total"] is None and est["est_usd_total"] is None
    assert est["est_nano_aiu_per_credit"] is None
    est = metrics._cost_estimate(3e9, _cfg(npc=1e9, upc=0))
    assert est["est_ai_credits_total"] == 3.0 and est["est_usd_total"] is None
    assert est["est_usd_per_ai_credit"] is None


def test_record_carries_the_cost_fields():
    run = RunState(feature_id="OP-1", story="s", current_phase="context")
    rec = metrics.build_record(run, Path("."), _cfg(), log=quiet)
    assert rec["schema_version"] == 18
    for key in ("est_ai_credits_total", "est_usd_total",
                "est_nano_aiu_per_credit", "est_usd_per_ai_credit"):
        assert key in rec
    assert rec["est_nano_aiu_per_credit"] == 1e9


def test_record_names_the_kind_of_analysis():
    run = RunState(feature_id="OP-1", story="s", current_phase="bug_analysis")
    run.mode = "analysis"
    run.analysis_kind = "story"
    assert metrics.build_record(run, Path("."), _cfg(), log=quiet)["analysis_kind"] == "story"
    run.analysis_kind = "bug"
    assert metrics.build_record(run, Path("."), _cfg(), log=quiet)["analysis_kind"] == "bug"


def test_build_runs_carry_no_analysis_kind():
    run = RunState(feature_id="OP-1", story="s", current_phase="context")
    assert metrics.build_record(run, Path("."), _cfg(), log=quiet)["analysis_kind"] is None
