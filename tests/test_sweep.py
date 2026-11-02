import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import sweep_figure7 as sweep
from experiments import sweep_antagonist as antagonist
from experiments import compare_ll_clients as ll_clients
from experiments import supplemental


class SweepTests(unittest.TestCase):
    def setUp(self):
        topology = patch.object(sweep.runner, "physical_cores",
                                return_value=[[2 * i, 2 * i + 1] for i in range(11)])
        topology.start()
        self.addCleanup(topology.stop)

    def test_sweep_scales_contexts_and_both_pool_searches_with_fleet(self):
        for servers in (3, 9, 64):
            observed = []
            with tempfile.TemporaryDirectory() as directory:
                with patch.object(sweep.runner, "physical_cores",
                                  return_value=[[i] for i in range(servers + 1)]):
                    driver = sweep.Sweep(Path(directory) / "sweep", 1, servers=servers)
                with patch.object(driver, "profile",
                                  side_effect=lambda profile, *args: observed.append(profile)), \
                     patch.object(driver, "best", side_effect=lambda profiles, count=1: profiles[:count]), \
                     patch.object(driver, "mean_tail", return_value=1000), \
                     patch.object(driver, "candidates", return_value=[]):
                    driver.screen()
                self.assertEqual({p["clients"] for p in observed[:9]},
                                 {servers, 2 * servers, 4 * servers})
                self.assertEqual({p["workers"] for p in observed[:9]}, {1, 2, servers})
                self.assertTrue(all(p["servers"] == servers and sweep.valid_pool(p)
                                    for p in observed))
                self.assertTrue(all(sweep.valid_pool(p)
                                    for group in antagonist.profiles(driver.base) for p in group))
                if servers == 9:
                    self.assertEqual(driver.base["pool_size"], 4)
                if servers == 64:
                    self.assertTrue(any(p["pool_size"] > 8 for p in observed))

    def test_cell_passes_resolved_fleet_to_calibration_and_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            driver = sweep.Sweep(Path(directory) / "sweep", 1, servers=9)
            seen = []

            def run(args, calibration):
                seen.append((args.servers, args.clients, args.workers, args.pool_size))
                raise RuntimeError("stop after inspecting execution settings")

            with patch.object(sweep.runner, "calibrate", return_value={}) as calibrate, \
                 patch.object(sweep.runner, "run", side_effect=run), \
                 patch.object(sweep.runner, "placement", return_value={"servers": 9}) as placement:
                record = driver.cell(driver.base, "prequal", .9, 301, "screen")
            self.assertEqual(record["status"], "failed")
            self.assertEqual(seen, [(9, 9, 9, 4)])
            self.assertEqual(calibrate.call_args.args[0].servers, 9)
            placement.assert_called_once_with(9, 1, 1)

    def test_shared_core_sweep_uses_and_restores_packing_and_client_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            with patch.object(sweep.runner, "check_cpu_quota"):
                driver = sweep.Sweep(output, 1, servers_per_core=10, client_cores=2)
                self.assertEqual((driver.base["servers"], driver.base["workers"]), (90, 1))
                settings = driver.state["config_settings"]
                self.assertEqual((settings["allocation"], settings["burst"]), (.025, .1))
                self.assertEqual(settings["client_processes"], 2)
                self.assertEqual(len(set(driver.state["pinning"]["server_cpus"])), 9)
                self.assertEqual(len(driver.state["pinning"]["client_cpus"]), 4)
                resumed = sweep.Sweep(output, 1, resume=True)
                self.assertEqual(resumed.state["config_settings"], settings)

    def test_shared_core_cell_collects_logs_per_process_not_per_logical_client(self):
        def run(args, calibration):
            directory = Path(args.out)
            directory.mkdir(parents=True)
            (directory / "summary.csv").write_text("p99_us\n1000\n")
            logs = directory / "prequal-90-r0"
            logs.mkdir()
            for index in range(args.client_processes):
                (logs / f"client-{index}.log").write_text("probes sent=7\n")
            return {"trials": [{"client_cpu_seconds": 1, "client_wall_seconds": 5}]}

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(sweep.runner, "check_cpu_quota"):
                driver = sweep.Sweep(Path(directory) / "sweep", 1,
                                     servers_per_core=10, client_cores=2)
            with patch.object(sweep.runner, "calibrate", return_value={}), \
                 patch.object(sweep.runner, "run", side_effect=run):
                record = driver.cell(driver.base, "prequal", .9, 301, "screen")
            self.assertEqual(record["status"], "complete")
            self.assertEqual(record["probes_sent"], 14)

    def test_auto_fit_sweep_reserves_for_largest_client_context_and_freezes_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            with patch.object(sweep.runner, "check_cpu_quota"):
                driver = sweep.Sweep(output, 1, servers=100, auto_fit=True, server_cores=5)
                settings = driver.state["config_settings"]
                self.assertEqual(driver.base["pool_size"], 16)
                self.assertEqual((settings["clients"], settings["client_logical_cpus"],
                                  settings["client_processes"], settings["client_cores"]),
                                 (100, 8, 8, 4))
                self.assertEqual((settings["servers_per_core"], settings["burst"]), (20, .05))
                resumed = sweep.Sweep(output, 1, resume=True)
                self.assertEqual(resumed.state["config_settings"], settings)
                with self.assertRaisesRegex(ValueError, "original experiment settings"):
                    sweep.Sweep(output, 1, resume=True, clients_per_cpu=100)

    def test_layout_is_validated_before_creating_sweep_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            with self.assertRaisesRegex(ValueError, "available physical cores"):
                sweep.Sweep(output, 1, servers=11)
            self.assertFalse(output.exists())
            config = Path(directory) / "invalid.yaml"
            config.write_text("figure: '7'\nservers: 9\npool_size: 6\n")
            with self.assertRaisesRegex(ValueError, "initial pool/rate"):
                sweep.Sweep(output, 1, config=config)
            self.assertFalse(output.exists())
            config.write_text("figure: '6'\nservers: 9\n")
            with self.assertRaisesRegex(ValueError, "Figure 7 config"):
                sweep.Sweep(output, 1, config=config)
            self.assertFalse(output.exists())

    def test_resume_freezes_server_count_and_rejects_changed_layout_or_workload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sweep"
            config = Path(directory) / "profile.yaml"
            config.write_text("figure: '7'\nservers: auto\npool_size: auto\npool_fraction: .6\n")
            sweep.Sweep(output, 1, servers=9, config=config)
            resumed = sweep.Sweep(output, 1, resume=True, config=config)
            self.assertEqual(resumed.base["servers"], 9)
            with self.assertRaisesRegex(ValueError, "original experiment settings"):
                sweep.Sweep(output, 1, resume=True, servers=10, config=config)
            with patch.object(sweep.runner, "physical_cores",
                              return_value=[[100 + i] for i in range(11)]):
                with self.assertRaisesRegex(ValueError, "CPU pinning"):
                    sweep.Sweep(output, 1, resume=True, config=config)
            config.write_text(config.read_text() + "cost_mean: 1000\n")
            with self.assertRaisesRegex(ValueError, "original experiment settings"):
                sweep.Sweep(output, 1, resume=True, config=config)

    def test_candidate_sweep_reuses_frozen_workload_and_resumes_without_repeating_cells(self):
        observed = []
        frozen = {"nominal_qps": 606.3184712146715, "alpha_us": 41097}

        def run(args, calibration):
            observed.append((args.clients, args.client_processes, args.policies[0],
                             args.loads[0], args.repeat_seeds[0], calibration,
                             args.retain_latency, args.work_conserving))
            return {}

        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / "reference.json"
            reference.write_text(json.dumps({"calibration": frozen}))
            argv = ["--out", str(Path(directory) / "candidates"), "--calibration-from", str(reference),
                    "--candidate-counts", *map(str, range(1, 11))]
            with patch.object(ll_clients.runner, "calibrate") as calibrate, \
                 patch.object(ll_clients.runner, "run", side_effect=run), \
                 patch.object(ll_clients, "diagnostics", return_value=({"p99_us": 1000}, [], [], [])), \
                 patch.object(ll_clients, "plot"):
                ll_clients.main(argv)
                self.assertEqual(len(observed), 240)
                ll_clients.main([*argv, "--resume"])
                self.assertEqual(len(observed), 240)
                calibrate.assert_not_called()
                with self.assertRaisesRegex(ValueError, "same source commit and experiment settings"):
                    ll_clients.main([*argv, "--resume", "--clients", "10"])
            state = json.loads((Path(directory) / "candidates" / "comparison.json").read_text())
        self.assertEqual(state["status"], "complete")
        self.assertEqual({row[:5] for row in observed},
                         {(clients, 10, f"ll_po{d}c", load, seed)
                          for clients in (10, 20, 50, 100) for d in range(1, 11)
                          for load in (.7, .9) for seed in (701, 702, 703)})
        self.assertTrue(all(row[5] == frozen and row[6:] == (False, False) for row in observed))
        self.assertTrue(all(c["key"]["policy"] == f"ll_po{c['key']['candidates']}c"
                            for c in state["cells"]))

    def test_candidate_checks_require_requested_sample_size_and_actual_minimum(self):
        row = {"candidate_counts": "0:2;1:0;2:1", "local_rif": 0,
               "minimum_ties": 1, "server": 1}
        self.assertEqual(ll_clients.selection_checks([row], "ll_po3c", 10)["selection_violations"], 0)
        self.assertEqual(ll_clients.selection_checks([row], "ll_po4c", 10)["selection_violations"], 1)
        row["server"] = 2
        self.assertEqual(ll_clients.selection_checks([row], "ll_po3c", 10)["selection_violations"], 1)

    def test_candidate_plot_places_all_quantiles_against_candidate_count(self):
        state = {"settings": {"candidate_counts": [1, 2], "clients": [10, 20],
                               "loads": [.7], "seeds": [701, 702]}, "cells": []}
        for clients in (10, 20):
            for d in (1, 2):
                for seed, factor in ((701, 1), (702, 3)):
                    summary = {}
                    for index, label in enumerate(ll_clients.analysis.QUANTILES, 1):
                        summary[label + "_us"] = 1000 * index * d * factor
                        summary[label + "_censored"] = d == 2 and label == "p999" and seed == 702
                    state["cells"].append({"key": {"clients": clients, "load": .7,
                                                     "candidates": d, "seed": seed},
                                           "summary": summary})
        with patch.object(ll_clients.analysis, "save_plot") as save:
            ll_clients.plot(Path("unused"), state)
        self.assertEqual(save.call_args.args[2], "ll-candidates-load0.7")
        axes = save.call_args.args[0].axes
        self.assertEqual(len(axes), 2)
        for ax in axes:
            self.assertEqual(len(ax.lines), 4)
            for index, line in enumerate(ax.lines, 1):
                self.assertEqual(list(line.get_xdata()), [1, 2])
                self.assertEqual(list(line.get_ydata()), [2 * index, 4 * index])

    def test_supplemental_resume_extends_only_budget_and_records_reviewed_source(self):
        settings = {"budget_hours": 6, "figures": ["9"], "seeds": [801]}
        state = {"settings": settings.copy(), "source_commit": "old"}
        with self.assertRaisesRegex(ValueError, "reviewed-resume-source"):
            supplemental.prepare_resume(state, {**settings, "budget_hours": 10}, "new", None)
        supplemental.prepare_resume(state, {**settings, "budget_hours": 10}, "new", "old")
        self.assertEqual(state["source_history"], ["old", "new"])
        self.assertEqual(state["settings"]["budget_hours"], 10)
        for changed in ({**settings, "budget_hours": 9}, {**settings, "budget_hours": 10, "seeds": [802]}):
            with self.assertRaises(ValueError):
                supplemental.prepare_resume(state, changed, "new", None)

    def test_supplemental_profiles_cover_paper_grids_without_invalid_reuse(self):
        profiles = supplemental.profiles()
        self.assertEqual(len(profiles), 48)
        rates = [p for p in profiles if p["figure"] == "8"]
        self.assertEqual(len(rates), 7)
        self.assertEqual([p["r_probe"] for p in rates], supplemental.PROBE_RATES)
        self.assertTrue(all(p["r_remove"] == .25 and p["target_cpu"] == 1.5 for p in rates))
        for p in profiles:
            self.assertTrue((1 - p["pool_size"] / 10) * p["r_probe"] - p["r_remove"] > 0)
        quantiles = [p for p in profiles if p["figure"] == "9"]
        for inclusive in (False, True):
            self.assertEqual([p["q_rif"] for p in quantiles if p["hcl_inclusive"] == inclusive],
                             supplemental.QUANTILES)
        self.assertTrue(all(p["slow_servers"] == 5 for p in quantiles))
        linear = [p for p in profiles if p["figure"] == "10"]
        self.assertEqual([p["linear_lambda"] for p in linear], supplemental.LAMBDAS)
        self.assertTrue(all(p["target_cpu"] == .94 and p["slow_servers"] == 5 for p in linear))

    def test_supplemental_summary_uses_measured_cpu_and_observed_thresholds(self):
        records = [{"scheduled_us": i * 100000, "status": 2 if i == 3 else 0,
                    "latency_us": 1000, "local_rif": 0, "rif_limit": 3 if i < 3 else -1,
                    "infinite_limit": int(i == 3), "pool_fallback": 0,
                    "selected_hot": 0, "pool_occupancy": 4,
                    "selected_latency_us": 0 if i == 3 else 1000,
                    "selected_latency_stale": int(i == 2),
                    "latency_rif_fallback": int(i == 3)} for i in (1, 2, 3)]
        with tempfile.TemporaryDirectory() as directory:
            with (Path(directory) / "server-0.csv").open("w") as stream:
                stream.write("elapsed_us,cpu_us,rif\n0,0,1\n1000000,200000,7\n2000000,400000,9\n")
            manifest = {"deadline_us": 5000000, "settings": {"allocation": .25},
                        "trials": [{"path": directory, "server_starts_us": [0], "start_us": 0,
                                    "warmup_s": 0, "client_cpu_seconds": 1, "client_wall_seconds": 2.1,
                                    "phases": [{"start_s": 0, "end_s": 2.1, "qps": 100}]}]}
            with patch.object(supplemental.analysis, "read_requests", return_value=records):
                summary, histogram = supplemental.summarize(manifest)
        self.assertAlmostEqual(summary["work_cpu_in_allocations"], .8)
        self.assertEqual(summary["limit_p99"], 3)
        self.assertEqual(summary["rif_p99"], 9)
        self.assertEqual(summary["p99_us"], 5000000)
        self.assertAlmostEqual(summary["infinite_limit_fraction"], 1 / 3)
        self.assertAlmostEqual(summary["selected_latency_stale_fraction"], 1 / 3)
        self.assertAlmostEqual(summary["latency_rif_fallback_fraction"], 1 / 3)
        self.assertAlmostEqual(summary["selected_zero_latency_fraction"], 1 / 3)
        self.assertIn({"signal": "infinite_limit", "value": 1, "count": 1}, histogram)

    def test_cpu_heatmap_normalizes_unequal_repeat_counts_and_leaves_pending_blank(self):
        cells = [{"profile": {"step": step},
                  "histograms": [{"signal": "cpu_percent_bin", "value": value, "count": count}
                                 for value, count in [(0, 2 * repeats), (5, 6 * repeats)]]}
                 for step, repeats in [(0, 1), (1, 3)]]
        image = supplemental.cpu_frequencies(cells, 3, 10)
        self.assertEqual(image.tolist(), [[25, 25, 0], [75, 75, 0]])

    def test_supplemental_cpu_retry_retains_misses_and_adjusts_only_offered_qps(self):
        profile = next(p for p in supplemental.profiles()
                       if p["figure"] == "9" and p["q_rif"] == 1 and not p["hcl_inclusive"])
        qps_values = []

        def trial(args, directory, calibration, qps, seed, measurement, warmup, figure):
            self.assertEqual((args.servers, args.pool_size), (10, 6))
            directory.mkdir(parents=True)
            qps_values.append(qps)
            return {"qps": qps}

        def summarize(manifest):
            return {"work_cpu_in_allocations": next(cpu_values), "offered_qps": manifest["qps"]}, []

        for values, expected_qps, pilot_met in [
                ([.75, .6, .75], [75, 75, 93.75], True),
                ([.6, .6, .6, .6, .75], [75, 93.75, 117.1875, 146.484375, 183.10546875], False)]:
            cpu_values = iter(values)
            qps_values.clear()
            with self.subTest(pilot_met=pilot_met), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "batch"
                with patch.object(supplemental, "profiles", return_value=[profile]), \
                     patch.object(supplemental.runner, "physical_cores",
                                  return_value=[[i] for i in range(65)]), \
                     patch.object(supplemental.runner, "calibrate", return_value={"nominal_qps": 100}), \
                     patch.object(supplemental.runner, "placement", return_value={}), \
                     patch.object(supplemental, "trial", side_effect=trial), \
                     patch.object(supplemental, "summarize", side_effect=summarize), \
                     patch.object(supplemental, "plot"):
                    supplemental.main(["--out", str(output), "--figures", "9", "--seeds", "801"])
                state = json.loads((output / "supplemental.json").read_text())
                cell = next(iter(state["cells"].values()))
                with (output / "attempts.csv").open() as stream:
                    attempts = list(csv.DictReader(stream))
            self.assertEqual(qps_values, expected_qps)
            self.assertEqual(state["status"], "complete")
            self.assertEqual(len(cell["attempts"]), 2)
            self.assertFalse(cell["attempts"][0]["summary"]["cpu_target_met"])
            self.assertTrue(cell["summary"]["cpu_target_met"])
            self.assertEqual(cell["summary"]["pilot_target_met"], pilot_met)
            self.assertEqual(len(attempts), 2)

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

    def test_tie_control_checks_distinguish_forward_and_random_minimum_choices(self):
        row = {"candidate_counts": "0:0;1:0;2:0", "local_rif": 0,
               "minimum_ties": 3, "previous_server": 1, "server": 2}
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded_cyclic", 3)["selection_violations"], 0)
        row["server"] = 0
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded_cyclic", 3)["selection_violations"], 1)
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded_random", 3)["selection_violations"], 0)
        row["candidate_counts"] = "0:1;1:0;2:0"
        row["minimum_ties"] = 2
        self.assertEqual(ll_clients.selection_checks([row], "least_loaded_random", 3)["selection_violations"], 1)

    def test_tie_control_matrix_reuses_frozen_calibration_and_historical_cpu_model(self):
        observed = []
        frozen = {"nominal_qps": 606.3184712146715, "alpha_us": 41097}

        def run(args, calibration):
            observed.append((args.clients, args.client_processes, args.policies[0],
                             args.loads[0], args.repeat_seeds[0], calibration,
                             args.retain_latency, args.work_conserving))
            return {}

        with tempfile.TemporaryDirectory() as directory:
            reference = Path(directory) / "reference.json"
            reference.write_text(json.dumps({"calibration": frozen}))
            with patch.object(ll_clients.runner, "calibrate") as calibrate, \
                 patch.object(ll_clients.runner, "run", side_effect=run), \
                 patch.object(ll_clients, "diagnostics", return_value=({"p99_us": 1000}, [], [], [])), \
                 patch.object(ll_clients, "plot"):
                ll_clients.main(["--out", str(Path(directory) / "controls"),
                                 "--tie-controls", "--calibration-from", str(reference)])
            calibrate.assert_not_called()
        self.assertEqual(len(observed), 72)
        self.assertEqual({row[:5] for row in observed},
                         {(clients, 10, policy, load, seed) for clients in (10, 25, 50, 100)
                          for policy in ("least_loaded_cyclic", "least_loaded_random", "ll_po2c")
                          for load in (.7, .9) for seed in (701, 702, 703)})
        self.assertTrue(all(row[5] == frozen and row[6:] == (False, False) for row in observed))

    def test_logical_client_matrix_reuses_one_calibration_and_fixed_process_count(self):
        observed = []

        def run(args, calibration):
            self.assertEqual((args.servers, args.workers, args.pool_size), (10, 10, 6))
            observed.append((args.clients, args.client_processes, args.policies[0],
                             args.loads[0], args.repeat_seeds[0], calibration))
            return {}

        with tempfile.TemporaryDirectory() as directory:
            calibration = {"nominal_qps": 123}
            with patch.object(ll_clients.runner, "calibrate", return_value=calibration) as calibrate, \
                 patch.object(ll_clients.runner, "physical_cores",
                              return_value=[[i] for i in range(65)]), \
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
        base = vars(sweep.runner.options(["--out", "unused"]))
        groups = antagonist.profiles(base)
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
        original = [(2, 1, .25), (2, 2, 1), (4, 2, 1), (6, 2, .25), (4, 3, 1),
                    (6, 3, 1), (8, 3, .25), (6, 6, 1), (8, 6, 1)]
        self.assertEqual(sweep.pool_options(10), original)
        for size, probes, removal in sweep.pool_options(10):
            self.assertTrue(sweep.valid_pool(
                {"servers": 10, "pool_size": size, "r_probe": probes, "r_remove": removal}
            ))
        self.assertFalse(sweep.valid_pool(
            {"servers": 10, "pool_size": 6, "r_probe": 2, "r_remove": 1}))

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
