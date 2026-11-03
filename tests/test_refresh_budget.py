import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import run_experiment as runner
from experiments import validate_refresh_budget as refresh


class RefreshBudgetTests(unittest.TestCase):
    def test_plan_has_matched_budgets_and_unmodified_controls(self):
        jobs = refresh.plan()
        self.assertEqual(len(jobs), 44)
        for seed in (3201, 3202):
            for load in (.7, .9):
                group = [j for j in jobs if j["seed"] == seed and j["load"] == load]
                self.assertEqual(len(group), 11)
                for policy in ("wrr", "yarp_po2c", "prequal"):
                    self.assertEqual({j["budget_multiplier"] for j in group
                                      if j["policy"] == policy}, {1, 2, 4})
                self.assertTrue(all(j["budget_multiplier"] == 1 for j in group
                                    if j["policy"] in ("random", "round_robin")))

    def test_budget_changes_do_not_change_workload_or_non_probe_timers(self):
        with patch.object(runner, "physical_cores",
                          return_value=[[2*i, 2*i+1] for i in range(11)]):
            base = runner.options(["--out", "unused", "--servers", "100", "--clients", "100",
                                   "--auto-fit", "--server-cores", "8"])
            baseline = {"reference_settings": vars(base), "timing": {"factor": 14}}
            variants = [refresh.cell_settings(baseline, Path("unused"), {
                "seed": 3201, "load": .9, "policy": "wrr", "budget_multiplier": b,
            }) for b in (1, 2, 4)]
        for args, multiplier in zip(variants, (1, 2, 4)):
            self.assertEqual(args.r_probe, base.r_probe * multiplier)
            self.assertEqual(args.wrr_report_ms, 0)
            self.assertEqual(args.yarp_poll_ms, 0)
            for key in ("cost_mean", "cost_sd", "allocation", "burst", "history_ms",
                        "antagonist_on_ms", "antagonist_off_ms", "request_timeout_ms",
                        "pool_size", "r_remove", "idle_probe_ms", "probe_max_age_ms"):
                self.assertEqual(getattr(args, key), getattr(variants[0], key))

    def test_transport_metrics_reject_missing_counters(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client-0.log"
            path.write_text("requests sent=10\nprobes sent=20\n"
                            "probe_replies received=19 failed=1\n"
                            "telemetry sent=10 received=10 failed=0\n")
            result = refresh.transport_metrics({"path": directory})
            self.assertEqual(result["lifetime_reports_per_sent_query"], 3)
            self.assertEqual(result["probe_failed"], 1)
            path.write_text("requests sent=10\n")
            with self.assertRaisesRegex(ValueError, "missing"):
                refresh.transport_metrics({"path": directory})


if __name__ == "__main__":
    unittest.main()
