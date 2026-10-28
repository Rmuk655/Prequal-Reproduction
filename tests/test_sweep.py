import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import sweep_figure7 as sweep
from experiments import sweep_antagonist as antagonist
from experiments import compare_ll_clients as ll_clients


class SweepTests(unittest.TestCase):
    def test_coincidences_count_distinct_clients_not_repeated_requests(self):
        rows = [{"dispatch_us": at, "logical_client": client, "server": server}
                for at, client, server in [(0, 0, 0), (100, 0, 0), (200, 1, 0),
                                            (1000, 2, 0), (2000, 3, 0)]]
        result = ll_clients.coincidence_histogram(rows, 2, 0, 2000)
        one_ms = {(r["server"], r["distinct_clients"]): r["windows"]
                  for r in result if r["bin_ms"] == 1}
        self.assertEqual(one_ms[(0, 2)], 1)
        self.assertEqual(one_ms[(0, 1)], 1)
        self.assertEqual(one_ms[(1, 0)], 2)

    def test_selection_checks_detect_wrong_tie_break_and_duplicate_samples(self):
        row = {"candidate_counts": "0:0;1:0;2:0", "local_rif": 0,
               "minimum_ties": 3, "previous_server": 0, "server": 1}
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded", 3)["selection_violations"], 0)
        row["server"] = 0
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded", 3)["selection_violations"], 1)
        row.update(candidate_counts="0:0;0:0", minimum_ties=2)
        self.assertEqual(ll_clients.selection_checks([row], "ll_po2c", 3)["selection_violations"], 1)

    def test_logical_client_matrix_reuses_one_calibration_and_fixed_process_count(self):
        observed = []

        def run(args, calibration):
            observed.append((args.clients, args.client_processes, args.policies[0],
                             args.loads[0], args.repeat_seeds[0], calibration))
            return {}

        with tempfile.TemporaryDirectory() as directory:
            calibration = {"nominal_qps": 123}
            with patch.object(ll_clients.runner, "calibrate", return_value=calibration) as calibrate, \
                 patch.object(ll_clients.runner, "placement", return_value={}), \
                 patch.object(ll_clients.runner, "run", side_effect=run), \
                 patch.object(ll_clients, "diagnostics", return_value=({"p99_us": 1000}, [], [], [])), \
                 patch.object(ll_clients, "plot"):
                ll_clients.main(["--out", str(Path(directory) / "comparison")])
            self.assertEqual(calibrate.call_count, 1)
        self.assertEqual(len(observed), 48)
        self.assertEqual({row[:5] for row in observed},
                         {(clients, 10, policy, load, seed) for clients in (10, 25, 50, 100)
                          for policy in ("least_loaded", "ll_po2c") for load in (.7, .9)
                          for seed in (701, 702, 703)})
        self.assertTrue(all(row[-1] is calibration for row in observed))

    def test_shape_profiles_match_mean_capacity_and_cover_both_time_scales(self):
        groups = antagonist.profiles({})
        self.assertEqual(len(groups), 2)
        for group in groups:
            self.assertEqual({p["antagonist_pattern"] for p in group},
                             set(sweep.runner.ANTAGONIST_PATTERNS))
            for profile in group:
                args = sweep.runner.options(["--out", "unused"])
                for key, value in profile.items():
                    setattr(args, key, value)
                self.assertAlmostEqual(sweep.runner.expected_capacity(args), .825, places=3)
                self.assertTrue(sweep.valid_pool(profile))

    def test_shape_confirmation_rejects_missing_cells_and_timeout_ceiling_ties(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", 1)
            profile = antagonist.profiles(driver.base)[0][0]
            for load in (.7, .9):
                for policy in sweep.POOLED + sweep.LOCAL:
                    driver.state["cells"][f"{policy}-{load}"] = {
                        "profile": profile, "policy": policy, "load": load,
                        "stage": "screen", "status": "complete",
                        "summary": {"p99_us": 1000, "requests": 1000, "failures": 0},
                    }
            self.assertTrue(antagonist.uncensored(driver, profile))
            driver.state["cells"]["linear-0.9"]["summary"]["p99_us"] = 5_000_000
            self.assertFalse(antagonist.uncensored(driver, profile))
            driver.state["cells"]["linear-0.9"]["summary"]["p99_us"] = 1000
            driver.state["cells"]["linear-0.9"]["summary"]["failures"] = 10
            self.assertFalse(antagonist.uncensored(driver, profile))
            del driver.state["cells"]["linear-0.9"]
            self.assertFalse(antagonist.uncensored(driver, profile))

    def test_shape_confirmation_uses_new_seeds_and_longer_measurements(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", 1)
            driver.state["selected"] = [antagonist.profiles(driver.base)[0][0]]
            with patch.object(driver, "cell", return_value={"status": "failed"}) as cell:
                driver.confirm(seeds=(601, 602, 603), duration=90, warmup=10)
            self.assertEqual(len(cell.call_args_list), 54)
            self.assertEqual({call.args[3] for call in cell.call_args_list}, {601, 602, 603})
            self.assertTrue(all(call.args[-2:] == (90, 10) for call in cell.call_args_list))

    def test_confirmation_uses_fresh_seeds_and_preserves_paper_linear_row(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", 1)
            driver.state["selected"] = [{**driver.base, "linear_lambda": .1}]
            with patch.object(driver, "cell", return_value={"status": "failed"}) as cell:
                driver.confirm()
            main = cell.call_args_list[:54]
            self.assertEqual(len(main), 54)
            self.assertEqual({call.args[3] for call in main}, {401, 402, 403})
            self.assertEqual({call.args[1] for call in main}, set(sweep.runner.POLICIES))
            self.assertTrue(all(call.args[0]["linear_lambda"] == .5 for call in main))
            extra = cell.call_args_list[54:]
            self.assertEqual(len(extra), 6)
            self.assertTrue(all(call.args[0]["linear_lambda"] == .1 for call in extra))

    def test_numeric_spellings_share_a_cell_identity(self):
        self.assertEqual(sweep.identity({"rate": 3}), sweep.identity({"rate": 3.0}))
        self.assertNotEqual(sweep.identity({"rate": 2}), sweep.identity({"rate": 3}))

    def test_all_pool_choices_have_a_finite_reuse_budget(self):
        for size, probes, removal in sweep.POOLS:
            self.assertTrue(sweep.valid_pool(
                {"pool_size": size, "r_probe": probes, "r_remove": removal}
            ))
        self.assertFalse(sweep.valid_pool({"pool_size": 6, "r_probe": 2, "r_remove": 1}))

    def test_ranking_requires_both_loads_and_uses_worst_comparator_ratio(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", 1)
            profile = driver.base
            for load in (.7, .9):
                for policy, tail in (("prequal", 100), ("c3", 200), ("linear", 125)):
                    record = {
                        "profile": profile, "policy": policy, "load": load, "seed": 301,
                        "stage": "screen", "status": "complete", "summary": {"p99_us": tail},
                    }
                    driver.state["cells"][f"{policy}-{load}"] = record
            self.assertEqual(driver.rank(profile), .8)
            del driver.state["cells"]["linear-0.9"]
            self.assertEqual(driver.rank(profile), float("inf"))

    def test_resume_preserves_failed_cells_and_elapsed_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            driver = sweep.Sweep(output, 1)
            profile = driver.base
            key = sweep.identity([profile, "prequal", .9, 301, 20, 5])
            driver.state["cells"][key] = {
                "id": key, "stage": "screen", "profile": profile, "policy": "prequal",
                "load": .9, "seed": 301, "status": "failed", "error": "backend unavailable",
            }
            driver.previous_elapsed = 100
            driver.save()
            resumed = sweep.Sweep(output, 1, resume=True)
            with patch.object(sweep.runner, "run", side_effect=AssertionError("must not rerun")):
                result = resumed.cell(profile, "prequal", .9, 301, "screen")
            self.assertEqual(result["status"], "failed")
            self.assertGreaterEqual(resumed.previous_elapsed, 100)
            with (output / "screen.csv").open() as stream:
                self.assertEqual(next(csv.DictReader(stream))["status"], "failed")
            with self.assertRaises(ValueError):
                sweep.Sweep(output, 2, resume=True)

    def test_budget_is_checked_before_launching_a_new_cell(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", .001)
            with patch.object(sweep.runner, "run", side_effect=AssertionError("must not launch")):
                with self.assertRaises(sweep.BudgetExpired):
                    driver.cell(driver.base, "prequal", .7, 301, "screen")


if __name__ == "__main__":
    unittest.main()
