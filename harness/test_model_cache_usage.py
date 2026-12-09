"""Tests for per-model cache-token usage (metrics schema v15).

Cache-read and cache-write tokens are kept per model so a run's SDK nano-AIU
can be checked against GitHub's per-token prices model by model.
"""
import sys
import types
import unittest
from types import SimpleNamespace as NS

# sdk_runner imports the Copilot SDK at module load; stub it for the test.
sys.modules.setdefault("copilot", types.SimpleNamespace(CopilotClient=object))

from executor import _accumulate_usage_metrics  # noqa: E402
from sdk_runner import _usage_metrics_from_session  # noqa: E402
from state import RunState  # noqa: E402


def _metrics_payload():
    use = NS(input_tokens=950478, output_tokens=10789, cache_read_tokens=855489,
             cache_write_tokens=0, reasoning_tokens=0)
    mm = NS(requests=NS(count=13, cost=1.0), usage=use, total_nano_aiu=93793140000.0)
    return NS(model_metrics={"gpt-5.6-sol": mm}, total_premium_request_cost=1.0,
              total_nano_aiu=93793140000.0, total_user_requests=1,
              total_api_duration_ms=1000)


class SessionMetricsTest(unittest.TestCase):
    def test_cache_tokens_read_per_model(self):
        um = _usage_metrics_from_session(_metrics_payload())
        m = um["models"]["gpt-5.6-sol"]
        self.assertEqual(m["cache_read"], 855489)
        self.assertEqual(m["cache_write"], 0)

    def test_missing_cache_write_is_none(self):
        payload = _metrics_payload()
        del payload.model_metrics["gpt-5.6-sol"].usage.cache_write_tokens
        um = _usage_metrics_from_session(payload)
        self.assertIsNone(um["models"]["gpt-5.6-sol"]["cache_write"])


class AccumulateTest(unittest.TestCase):
    def test_cache_tokens_summed_across_phases(self):
        run = RunState.__new__(RunState)
        run.total_premium_cost = None
        run.total_nano_aiu = None
        run.model_usage = {}
        run.cost_source = None
        um = _usage_metrics_from_session(_metrics_payload())
        _accumulate_usage_metrics(run, um)
        _accumulate_usage_metrics(run, um)
        agg = run.model_usage["gpt-5.6-sol"]
        self.assertEqual(agg["cache_read"], 2 * 855489)
        self.assertEqual(agg["cache_write"], 0)
        self.assertEqual(agg["input"], 2 * 950478)

    def test_old_entry_without_cache_keys_gains_them(self):
        run = RunState.__new__(RunState)
        run.total_premium_cost = None
        run.total_nano_aiu = None
        run.cost_source = None
        # As loaded from a run-state.json written before v15.
        run.model_usage = {"gpt-5.6-sol": {"requests": 1, "input": 10, "output": 2,
                                           "premium_cost": 0.0, "nano_aiu": 5.0}}
        _accumulate_usage_metrics(run, _usage_metrics_from_session(_metrics_payload()))
        agg = run.model_usage["gpt-5.6-sol"]
        self.assertEqual(agg["cache_read"], 855489)
        self.assertEqual(agg["input"], 10 + 950478)


if __name__ == "__main__":
    unittest.main()
