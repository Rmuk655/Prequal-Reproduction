import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import run_experiment as runner
from experiments import validate_workload_scaling as validation


class WorkloadScalingTests(unittest.TestCase):
    def setUp(self):
        cores = patch.object(runner, "physical_cores",
                             return_value=[[2 * i, 2 * i + 1] for i in range(11)])
        cores.start()
        self.addCleanup(cores.stop)
        args = runner.options([
            "--out", "unused", "--figure", "7", "--servers", "100", "--clients", "100",
            "--auto-fit", "--server-cores", "8",
            "--antagonist-on-ms", "2000", "--antagonist-off-ms", "8000",
        ])
        self.baseline = {"reference_settings": vars(args), "timing": {"factor": 14.}}

    def test_joint_scaling_preserves_service_budget_and_physical_timing_across_fleets(self):
        anchor = self.baseline["reference_settings"]
        for servers in (10, 50, 100):
            args = validation.settings_for(self.baseline, Path("unused"), "joint", servers, 14.)
            self.assertAlmostEqual(args.cost_mean / args.allocation,
                                   anchor["cost_mean"] / anchor["allocation"])
            self.assertAlmostEqual(args.cost_sd / args.cost_mean, 1.)
            self.assertAlmostEqual(args.burst / args.allocation, 4.)
            self.assertEqual(args.clients, args.servers)
            self.assertEqual(args.r_probe, 3.)
            self.assertEqual(args.q_rif, .75)
            effective, timing = runner.scaled_timings(
                args, args.servers * args.allocation * 1e6 / runner.expected_work_cost(args))
            self.assertEqual(timing["factor"], 14.)
            self.assertEqual(effective.phase_seconds, 210.)
            self.assertEqual(effective.antagonist_on_ms, 28000)
            self.assertEqual(effective.antagonist_off_ms, 112000)
            self.assertEqual(effective.request_timeout_ms, 70000)
            self.assertEqual(effective.probe_max_age_ms, 14000)

    def test_similarity_points_preserve_declared_worker_count_when_packing_changes(self):
        self.baseline["reference_settings"]["workers"] = 10
        for servers in (10, 50, 100):
            args = validation.settings_for(self.baseline, Path("unused"), "current", servers, 14)
            self.assertEqual(args.workers, 10)

    def test_current_profile_does_not_change_work_cost_or_historical_probe_budgets(self):
        args = validation.settings_for(self.baseline, Path("unused"), "current", 10, 14.)
        self.assertEqual(args.cost_mean, self.baseline["reference_settings"]["cost_mean"])
        self.assertEqual(args.time_scale, "auto")
        self.assertEqual(args.wrr_report_ms, 0)
        self.assertEqual(args.yarp_poll_ms, 0)
        with self.assertRaisesRegex(ValueError, "unknown similarity profile"):
            validation.settings_for(self.baseline, Path("unused"), "invalid", 10, 14.)

    def test_client_occupancy_includes_requests_crossing_window_boundaries(self):
        self.assertEqual(validation.clipped_area([-5, 2, 8, 11], [3, 4, 12, 14], 0, 10), 7.)
        with self.assertRaisesRegex(ValueError, "invalid occupancy"):
            validation.clipped_area([5], [4], 0, 10)

    def test_backend_state_uses_time_weighted_samples_without_extrapolation(self):
        self.assertEqual(validation.sampled_area([-1, 2, 8, 12], [1, 3, 0, 9], 0, 10), 20.)
        with self.assertRaisesRegex(ValueError, "does not cover"):
            validation.sampled_area([1, 12], [1, 2], 0, 10)
        with self.assertRaisesRegex(ValueError, "does not cover"):
            validation.sampled_area([0, 0, 12], [1, 2, 3], 0, 10)

    def test_outstanding_distribution_is_per_client_and_includes_idle_clients(self):
        rows = [
            {"status": 0, "logical_client": 0, "dispatch_us": -1,
             "scheduled_us": -1, "latency_us": 3},
            {"status": 0, "logical_client": 0, "dispatch_us": 1,
             "scheduled_us": 1, "latency_us": 2},
            {"status": 3, "logical_client": 1, "dispatch_us": 0,
             "scheduled_us": 0, "latency_us": 10},
        ]
        result = validation.client_occupancy(rows, 0, 4, 2)
        self.assertEqual(result["client_outstanding_time_distribution"], {0: .625, 1: .25, 2: .125})
        self.assertEqual(result["client_outstanding_p90"], 2)
        self.assertEqual(result["client_outstanding_pr_zero"], .625)

    def test_controls_are_fresh_seed_matched_and_include_both_corrected_ll_rules(self):
        workloads, controls = validation.plan()
        self.assertEqual(len(workloads), 30)
        self.assertEqual(len(controls), 40)
        self.assertFalse({j["seed"] for j in workloads} & {j["seed"] for j in controls})
        self.assertEqual({j["servers"] for j in controls}, {100})
        policies = {j["policy"] for j in controls}
        self.assertIn("least_loaded_cyclic", policies)
        self.assertIn("least_loaded_random", policies)
        self.assertNotIn("least_loaded", policies)
        self.assertEqual(len({(j["policy"], j["seed"], j["load"]) for j in controls}), 40)

    def test_similarity_requires_all_relationships_not_only_throughput(self):
        state = {"points": {}, "cells": []}
        metrics = {k: 1. for k in (
            "rho_worker", "service_norm_mean", "service_norm_p90", "queue_norm_p99",
            "server_rif_mean", "client_outstanding_mean", "cpu_util_cv",
            "antagonist_on_fraction", "lambda_mean_server_response",
            "quota_period_over_tau", "antagonist_on_over_tau", "deadline_over_tau",
            "client_outstanding_pr_zero", "client_outstanding_p90",
            "admission_rif_p90", "admission_rif_p99",
        )}
        for profile, servers in validation.POINTS:
            state["points"][f"{profile}-{servers}"] = {"isolated": {
                "service_norm_mean": 1., "service_norm_p90": 1.,
                "service_norm_p50": 1., "service_norm_p99": 1.,
                "service_wall_us_p50": 1000., "service_wall_us_p90": 2000.,
            }}
        workloads, _ = validation.plan()
        for job in workloads:
            state["cells"].append({**job, "status": "complete", "relationships": dict(metrics)})
        self.assertTrue(all(c["within_tolerance"] for c in validation.similarity_checks(state)))
        for cell in state["cells"]:
            if cell["profile"] == "joint" and cell["servers"] == 10 and cell["load"] == .9:
                cell["relationships"]["server_rif_mean"] = 4.
        failed = [c for c in validation.similarity_checks(state) if not c["within_tolerance"]]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["metric"], "server_rif_mean")
        state["cells"].pop()
        with self.assertRaisesRegex(RuntimeError, "both seeds"):
            validation.similarity_checks(state)

    def test_budget_exhaustion_preserves_status_without_starting_partial_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            baseline_path = root / "baseline.json"
            baseline_path.write_text(json.dumps(self.baseline))
            args = argparse.Namespace(
                baseline=baseline_path, out=root / "batch", budget_hours=.00001, dry_run=False)
            with patch.object(validation.signal, "signal"), \
                    patch.object(validation.signal, "setitimer"), \
                    patch.object(runner, "calibrate") as calibrate, \
                    patch.object(runner, "check_cpu_quota") as quota:
                state = validation.run(args)
            calibrate.assert_not_called()
            quota.assert_not_called()
            self.assertEqual(state["status"], "budget_exhausted")
            self.assertEqual(state["cells"], [])
            self.assertEqual(json.loads((args.out / "batch.json").read_text())["status"],
                             "budget_exhausted")


if __name__ == "__main__":
    unittest.main()
