import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiments import stale_info_sweep as sweep
from experiments import plot_stale_info as plots


class StaleInfoTests(unittest.TestCase):
    def test_grid_measures_baseline_once_and_zero_uses_explicit_near_instant_interval(self):
        observed = []
        calibration = {"nominal_qps": 100, "alpha_us": 1000, "rif1_samples": 20}

        def run(options, frozen):
            self.assertEqual(frozen, calibration)
            self.assertEqual(options.loads, [.85])
            self.assertEqual(options.workers, 1)
            self.assertEqual(options.allocation, 1)
            self.assertFalse(options.work_conserving)
            observed.append((options.clients, options.policies[0],
                             options.yarp_poll_ms, options.repeat_seeds[0]))
            directory = Path(options.out)
            directory.mkdir()
            return {}

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            argv = ["--out", str(output)]
            with patch.object(sweep, "source_identity", return_value="frozen"), \
                 patch.object(sweep, "binary_identity", return_value={"generator": "hash"}), \
                 patch.object(sweep.runner, "placement", return_value={}), \
                 patch.object(sweep.runner, "calibrate", return_value=calibration) as calibrate, \
                 patch.object(sweep.runner, "run", side_effect=run), \
                 patch.object(plots, "summarize", return_value=(
                     {"p99_us": 1000, "timeouts": 1}, [{"time_s": 0, "rif_max": 1}])), \
                 patch.object(plots, "plot"):
                sweep.main(argv)
                self.assertEqual(len(observed), 108)
                self.assertEqual(calibrate.call_count, 1)
                sweep.main([*argv, "--resume"])
                self.assertEqual(len(observed), 108)
                self.assertEqual(calibrate.call_count, 1)
                with self.assertRaisesRegex(ValueError, "identical source, binaries"):
                    sweep.main([*argv, "--resume", "--near-instant-ms", "2"])
                with self.assertRaises(FileExistsError):
                    sweep.main(argv)
            state = json.loads((output / "stale_info.json").read_text())
        self.assertEqual(state["status"], "complete")
        self.assertEqual(len([r for r in observed if r[1] == "ll_po2c"]), 3)
        expected = {(10, f"yarp_po{d}c", p, seed) for d in (1, 2, 3, 5, 10)
                    for p in (1, 10, 50, 100, 250, 500, 1000) for seed in (901, 902, 903)}
        self.assertEqual({r for r in observed if r[1] != "ll_po2c"}, expected)

    def test_invalid_endpoint_and_duplicate_intervals_fail_before_creating_output(self):
        for extra in (["--near-instant-ms", "0"], ["--near-instant-ms", "nan"],
                      ["--poll-intervals-ms", "0", "0"], ["--clients", "9"],
                      ["--poll-intervals-ms", "1001"], ["--candidate-counts", "2", "2"]):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "sweep"
                with self.assertRaises(SystemExit), patch.object(sweep, "source_identity") as source:
                    sweep.main(["--out", str(output), *extra])
                source.assert_not_called()
                self.assertFalse(output.exists())

    def fixture(self, directory):
        trial = {"path": str(directory), "start_us": 0, "server_starts_us": [0, 0],
                 "warmup_s": 0, "client_cpu_seconds": .2, "client_wall_seconds": 1,
                 "phases": [{"start_s": 0, "end_s": 1, "qps": 100, "policy": "yarp_po2c"}]}
        manifest = {"settings": {"servers": 2}, "deadline_us": 5_000_000, "trials": [trial]}
        for server, rif in ((0, 2), (1, 6)):
            with (directory / f"server-{server}.csv").open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=["elapsed_us", "cpu_us", "rif"])
                writer.writeheader()
                for elapsed in (0, 250000, 500000, 750000, 1000000):
                    writer.writerow({"elapsed_us": elapsed, "cpu_us": elapsed // 2, "rif": rif})
        row = {"scheduled_us": 100, "dispatch_us": 101, "latency_us": 1000,
               "status": 0, "local_rif": 0, "server": 0,
               "candidate_counts": "0:0;1:0", "candidate_cache_rifs": "2;6",
               "candidate_cache_age_us": "10000;20000", "candidate_cache_age_upper_us": "11000;22000",
               "selected_cache_rif": 2, "selected_cache_age_us": 10000,
               "selected_cache_age_upper_us": 11000, "cache_fallback": 0}
        return manifest, row

    def test_summary_retains_timeouts_separates_successful_p99_and_computes_queue_spread(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, row = self.fixture(Path(directory))
            rows = [row, {**row, "scheduled_us": 200, "status": 2, "latency_us": 5_001_000}]
            with patch.object(plots.analysis, "read_requests", return_value=rows):
                summary, timeline = plots.summarize(manifest)
        self.assertEqual(summary["p99_us"], 5_000_000)
        self.assertTrue(summary["p99_censored"])
        self.assertEqual(summary["successful_p99_us"], 1000)
        self.assertEqual(summary["deadline_miss_rate"], .5)
        self.assertEqual(summary["timeouts"], 1)
        self.assertEqual(summary["rif_fleet_max_p99"], 6)
        self.assertEqual(summary["rif_variance_mean"], 4)
        self.assertEqual(summary["work_cpu_fraction"], .5)
        self.assertEqual(summary["selected_cache_age_p99_us"], 10000)
        self.assertEqual(summary["selected_cache_age_upper_p99_us"], 11000)
        self.assertEqual(len(timeline), 4)
        self.assertEqual(timeline[0]["server_0_rif"], 2)

    def test_unknown_cache_is_explicit_and_all_failure_successful_p99_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, row = self.fixture(Path(directory))
            row.update(status=2, cache_fallback=1, candidate_cache_rifs="-1;-1",
                       candidate_cache_age_us="-1;-1", candidate_cache_age_upper_us="-1;-1",
                       selected_cache_rif=-1, selected_cache_age_us=-1, selected_cache_age_upper_us=-1)
            with patch.object(plots.analysis, "read_requests", return_value=[row]):
                summary, _ = plots.summarize(manifest)
        self.assertIsNone(summary["successful_p99_us"])
        self.assertIsNone(summary["selected_cache_age_p99_us"])
        self.assertEqual(summary["cache_fallback_fraction"], 1)
        self.assertEqual(summary["sampled_cache_unavailable_fraction"], 1)

    def test_summary_rejects_nonminimum_selection_and_invalid_age_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, row = self.fixture(Path(directory))
            with patch.object(plots.analysis, "read_requests", return_value=[{**row, "server": 1}]):
                with self.assertRaisesRegex(ValueError, "invalid"):
                    plots.summarize(manifest)
            with patch.object(plots.analysis, "read_requests", return_value=[
                    {**row, "candidate_cache_age_upper_us": "9000;22000"}]):
                with self.assertRaisesRegex(ValueError, "upper bound"):
                    plots.summarize(manifest)

    def test_plot_uses_log_tail_axis_and_one_horizontal_baseline(self):
        state = {"settings": {"clients": [10], "candidate_counts": [1, 2, 3, 5, 10],
                               "poll_intervals_ms": [0, 500], "near_instant_ms": 1,
                               "seeds": [901]},
                 "status": "complete", "cells": []}
        metrics = ["p99_us", "successful_p99_us", "p50_us", "p90_us", "p999_us",
                   "rif_fleet_max_p99", "rif_variance_mean", "deadline_miss_rate", "failure_rate",
                   "selected_cache_age_p99_us"]
        for d in (1, 2, 3, 5, 10):
            for interval in (0, 500):
                state["cells"].append({
                    "key": {"clients": 10, "policy": f"yarp_po{d}c", "poll_interval_ms": interval},
                    "summary": {metric: 1000 * d for metric in metrics}})
        state["cells"].append({
            "key": {"clients": 10, "policy": "ll_po2c", "poll_interval_ms": None},
            "summary": {metric: None if metric.startswith("selected_cache") else 2000
                        for metric in metrics}})
        with patch.object(plots.analysis, "save_plot") as save:
            plots.plot(Path("unused"), state)
        p99 = next(c.args[0] for c in save.call_args_list if c.args[2] == "stale-info-p99")
        ax = p99.axes[0]
        self.assertEqual(ax.get_yscale(), "log")
        self.assertEqual(len(ax.lines), 6)
        self.assertEqual(list(ax.lines[-1].get_ydata()), [2, 2])
        self.assertIn("not measured state age", ax.get_xlabel())
        self.assertIn("0*", ax.get_xticklabels()[0].get_text())


if __name__ == "__main__":
    unittest.main()
