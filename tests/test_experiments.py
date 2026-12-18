import importlib.util
import csv
import json
import math
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest
import subprocess
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "runner", Path(__file__).resolve().parents[1] / "experiments" / "run_experiment.py"
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        topology = patch.object(runner, "physical_cores",
                                return_value=[[2 * i, 2 * i + 1] for i in range(11)])
        topology.start()
        self.addCleanup(topology.stop)

    def test_default_random_ll_ties_and_explicit_legacy_full_comparisons(self):
        default = runner.options(["--out", "unused", "--figure", "7"])
        self.assertIn("least_loaded_random", default.policies)
        self.assertNotIn("least_loaded", default.policies)
        for variant in sorted(runner.LL_POLICIES):
            policies = [variant if p in runner.LL_POLICIES else p for p in default.policies]
            args = runner.options(["--out", "unused", "--figure", "7", "--policies", *policies])
            with patch.object(runner, "experiment_placement",
                              side_effect=RuntimeError("policy profile accepted")):
                with self.assertRaisesRegex(RuntimeError, "policy profile accepted"):
                    runner.run(args)
        args = runner.options(["--out", "unused", "--figure", "7", "--policies",
                               *default.policies, "least_loaded_cyclic"])
        with self.assertRaisesRegex(ValueError, "partial Figure 7"):
            runner.run(args)

    def test_client_exit_grace_is_duration_aware_and_not_reference_scaled(self):
        args = runner.options(["--out", "unused"])
        self.assertEqual(runner.client_exit_grace(args, 30), 120)
        self.assertEqual(runner.client_exit_grace(args, 10000), 500)
        args = runner.options(["--out", "unused", "--time-scale", "8",
                               "--client-exit-grace-seconds", "900"])
        effective, _ = runner.scaled_timings(args, 100)
        self.assertEqual(runner.client_exit_grace(effective, 10000), 900)
        self.assertEqual(effective.request_timeout_ms, 8 * args.request_timeout_ms)
        for value in (-1, float("nan"), float("inf")):
            args.client_exit_grace_seconds = value
            with self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                runner.client_exit_grace(args, 30)

    def test_client_timeout_preserves_budget_and_diagnostics_before_cleanup(self):
        args = runner.options(["--out", "unused", "--clients", "1",
                               "--client-exit-grace-seconds", "900"])
        phases = [{"start_s": 0, "end_s": 10000, "qps": 50, "policy": "wrr", "load": .7}]
        child = unittest.mock.Mock(pid=os.getpid(), args=["generator"])
        child.wait.side_effect = subprocess.TimeoutExpired(["generator"], 1)
        child.poll.return_value = None
        processes = unittest.mock.Mock()
        processes.launch.return_value = (child, [])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "client-0.log").write_text("generator startup\n")
            (path / "client-0.csv").write_text("partial output")
            (path / "client-0.csv.tmp").write_text("unpublished")
            with patch.object(runner.time, "monotonic_ns", return_value=100_000_000_000), \
                    patch.object(runner.time, "monotonic", return_value=101.):
                with self.assertRaisesRegex(RuntimeError, "client-timeout.json"):
                    runner.execute_clients(args, path, {"client_cpus": [0]},
                                           processes, "localhost:19000", phases, 100, 201)
            diagnostic = json.loads((path / "client-timeout.json").read_text())
            budget = json.loads((path / "client-execution.json").read_text())
            epoch = json.loads((path / "antagonist-start-us.json").read_text())
        self.assertEqual(budget["deadline_monotonic_s"], 102 + 10000 + 5 + 900)
        self.assertEqual(epoch, 102_000_000)
        child.wait.assert_called_once_with(timeout=10906)
        self.assertEqual(diagnostic["clients"][0]["csv_bytes"], len("partial output"))
        self.assertEqual(diagnostic["clients"][0]["csv_tmp_bytes"], len("unpublished"))
        self.assertEqual(diagnostic["clients"][0]["log_tail"], "generator startup\n")
        self.assertIsNone(diagnostic["clients"][0]["returncode"])
        child.terminate.assert_not_called()

    def test_ci_fallback_is_explicit_and_preserves_strict_layouts(self):
        for cores in ([[0]], [[0, 1], [2, 3]], [[0], [1], [2], [3]]):
            with self.subTest(cores=cores), patch.object(runner, "physical_cores", return_value=cores):
                args = runner.options([
                    "--out", "unused", "--servers", "3", "--clients", "100",
                    "--client-processes", "100", "--allow-shared-cores",
                    "--allocation", ".019225", "--burst", ".0769", "--time-scale", "1",
                ])
                topology = runner.experiment_placement(args)
                self.assertEqual(len(topology["server_cpus"]), 3)
                self.assertEqual(args.client_processes, 100)
                self.assertEqual(args.time_scale, "1")
                if len(cores) < 4:
                    self.assertTrue(topology["shared_core_fallback"])
                    strict = runner.options(["--out", "unused", "--servers", "3"])
                    with self.assertRaisesRegex(ValueError, "available physical cores"):
                        runner.experiment_placement(strict)
                else:
                    self.assertFalse(topology.get("shared_core_fallback", False))
                    self.assertFalse(set(topology["server_cpus"]) & set(topology["client_cpus"]))
        for extra in (["--auto-fit"], ["--servers-per-core", "2"], ["--client-cores", "2"]):
            with self.assertRaisesRegex(ValueError, "CI-only fallback"):
                runner.options(["--out", "unused", "--allow-shared-cores", *extra])
        with patch.object(runner, "physical_cores", return_value=[]):
            args = runner.options(["--out", "unused", "--allow-shared-cores"])
            with self.assertRaisesRegex(ValueError, "no CPUs"):
                runner.experiment_placement(args)

    def test_zero_arrival_streams_use_process_count_and_preserve_monitor_checks(self):
        args = runner.options([
            "--out", "unused", "--servers", "100", "--auto-fit", "--server-cores", "8",
            "--network-monitor-seconds", "1", "--phase-seconds", "10",
        ])
        phases = [{"start_s": 0, "end_s": 10, "qps": 50, "policy": "prequal", "load": .7}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "client-0.csv").write_text("scheduled_us,policy\n")  # header only: zero arrivals
            (path / "client-1.csv").write_text("scheduled_us,policy\n100000,prequal\n")
            child = unittest.mock.Mock(returncode=0)
            monitor = unittest.mock.Mock(returncode=0)
            processes = unittest.mock.Mock()
            processes.launch.side_effect = [(child, []), (child, []), (monitor, [])]
            runner.execute_clients(args, path, runner.experiment_placement(args),
                                   processes, "localhost:19000", phases, 100, 201)
            monitor.wait.assert_called_once_with(timeout=10)
            monitor.returncode = 1
            processes.launch.side_effect = [(child, []), (child, []), (monitor, [])]
            with self.assertRaisesRegex(RuntimeError, "network capture failed"):
                runner.execute_clients(args, path, runner.experiment_placement(args),
                                       processes, "localhost:19000", phases, 100, 201)
            args.network_monitor_seconds = 0
            (path / "client-1.csv").write_text("")
            processes.launch.side_effect = [(child, []), (child, [])]
            with self.assertRaisesRegex(RuntimeError, "empty metrics file \\(no header\\)"):
                runner.execute_clients(args, path, runner.experiment_placement(args),
                                       processes, "localhost:19000", phases, 100, 201)
            (path / "client-1.csv").write_text("scheduled_us,policy\n")
            processes.launch.side_effect = [(child, []), (child, [])]
            with self.assertRaisesRegex(RuntimeError, "all client generators"):
                runner.execute_clients(args, path, runner.experiment_placement(args),
                                       processes, "localhost:19000", phases, 100, 201)
            (path / "client-1.csv").unlink()
            processes.launch.side_effect = [(child, []), (child, [])]
            with self.assertRaisesRegex(RuntimeError, "did not create"):
                runner.execute_clients(args, path, runner.experiment_placement(args),
                                       processes, "localhost:19000", phases, 100, 201)

    def test_detached_cli_restores_interrupt_and_termination_cleanup_handlers(self):
        script = """
import runpy, signal, sys
path = sys.argv[1]
signal.signal(signal.SIGINT, signal.SIG_IGN)
sys.argv = [path, '--help']
try:
    runpy.run_path(path, run_name='__main__')
except SystemExit as error:
    assert error.code == 0
assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
assert signal.getsignal(signal.SIGTERM) is signal.default_int_handler
"""
        subprocess.run([sys.executable, "-c", script, str(runner.ROOT / "experiments/run_experiment.py")],
                       check=True, stdout=subprocess.DEVNULL, timeout=10)

    def test_shared_core_defaults_pack_ninety_servers_and_reserve_two_client_cores(self):
        args = runner.options(["--out", "unused", "--servers-per-core", "10",
                               "--client-cores", "2"])
        self.assertEqual((args.servers, args.clients, args.workers, args.client_processes),
                         (90, 90, 10, 2))
        self.assertEqual((args.allocation, args.burst), (.025, .1))
        topology = runner.experiment_placement(args)
        self.assertEqual(topology["server_cpus"], [2 * core for core in range(9) for _ in range(10)])
        self.assertEqual(topology["client_cpus"], [18, 19, 20, 21])
        self.assertFalse(topology["clients_share_one_physical_core"])
        with self.assertRaisesRegex(ValueError, "available physical cores"):
            runner.placement(100, 10, 2)

    def test_auto_fit_uses_requested_core_budget_and_fifty_clients_per_logical_cpu(self):
        args = runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                               "--server-cores", "5"])
        self.assertEqual((args.servers_per_core, args.client_cores, args.client_logical_cpus),
                         (20, 1, 2))
        self.assertEqual((args.allocation, args.burst), (.0125, .05))
        self.assertEqual((args.workers, args.client_processes), (10, 2))
        topology = runner.experiment_placement(args)
        self.assertEqual(topology["server_cpus"],
                         [2 * core for core in range(5) for _ in range(20)])
        self.assertEqual(topology["client_cpus"], [20, 21])
        self.assertFalse(topology["exclusive_cores"])
        args = runner.options(["--out", "unused", "--servers", "100", "--clients", "151",
                               "--auto-fit"])
        self.assertEqual((args.client_cores, args.client_logical_cpus, args.server_cores,
                          args.servers_per_core), (1, 2, 9, 12))
        self.assertEqual(len(runner.experiment_placement(args)["client_cpus"]), 2)
        self.assertEqual(len(set(runner.experiment_placement(args)["server_cpus"])), 9)

    def test_auto_fit_keeps_client_core_budget_without_counting_smt_as_backend_cores(self):
        with patch.object(runner, "physical_cores", return_value=[[i] for i in range(6)]):
            args = runner.options(["--out", "unused", "--servers", "100", "--auto-fit"])
            self.assertEqual((args.client_cores, args.server_cores, args.servers_per_core),
                             (1, 4, 25))
            self.assertEqual(runner.experiment_placement(args)["client_cpus"], [5])
        for extra, message in (
            (["--server-cores", "11"], "backend physical cores"),
            (["--client-cores", "10"], "backend physical cores"),
            (["--servers-per-core", "10"], "do not also set"),
            (["--clients-per-cpu", "0"], "clients-per-cpu"),
        ):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                runner.options(["--out", "unused", "--servers", "100", "--auto-fit", *extra])
        with self.assertRaisesRegex(ValueError, "requires --auto-fit"):
            runner.options(["--out", "unused", "--server-cores", "5"])

    def test_auto_fit_packs_user_server_count_and_reserves_client_and_other_cores(self):
        for threads in (1, 2):
            cores = [[threads * i + j for j in range(threads)] for i in range(9)]
            with patch.object(runner, "physical_cores", return_value=cores):
                for servers in (10, 100):
                    args = runner.options(["--out", "unused", "--servers", str(servers),
                                           "--auto-fit"])
                    self.assertEqual((args.servers, args.clients, args.workers),
                                     (servers, servers, 10))
                    self.assertEqual((args.client_cores, args.server_cores), (1, 7))
                    self.assertEqual(args.servers_per_core, math.ceil(servers / 7))
                    topology = runner.experiment_placement(args)
                    self.assertEqual(len(topology["server_cpus"]), servers)
                    used = set(topology["server_cpus"]) | set(topology["client_cpus"])
                    self.assertFalse(used & set(cores[7]))
                    self.assertEqual(topology["client_cpus"], cores[8][:args.client_logical_cpus])
                self.assertEqual(topology["server_cpus"],
                                 [cores[i // 15][0] for i in range(100)])
                monitored = runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                                            "--network-monitor-seconds", "1"])
                self.assertEqual(monitored.server_cores, 7)
                explicit = runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                                           "--workers", "3", "--client-cores", "2"])
                self.assertEqual((explicit.workers, explicit.client_cores, explicit.server_cores),
                                 (3, 2, 6))
                with self.assertRaisesRegex(ValueError, "backend physical cores"):
                    runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                                    "--server-cores", "8"])

    def test_uneven_packing_rounds_quota_down_to_systemd_percentage_precision(self):
        args = runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                               "--server-cores", "8"])
        self.assertEqual(args.servers_per_core, 13)
        self.assertEqual((args.burst, args.allocation), (.0769, .019225))
        quota = runner.backend_cpu_quota(args)
        self.assertLessEqual(quota, 1 / 13)
        self.assertIn("--property=CPUQuota=7.69%", runner.quota_command("test", quota))

    def test_figure6_shared_ramp_starts_lower_without_changing_dedicated_or_figure7(self):
        dedicated = runner.options(["--out", "unused", "--figure", "6"])
        shared = runner.options(["--out", "unused", "--figure", "6", "--servers", "100",
                                 "--auto-fit", "--server-cores", "8"])
        self.assertEqual(dedicated.loads, runner.RAMP_LOADS)
        self.assertEqual(shared.loads, runner.SHARED_RAMP_LOADS)
        self.assertEqual(shared.loads[0], .25)
        self.assertEqual(runner.options(["--out", "unused", "--figure", "7"]).loads, [.7, .9])

    def test_antagonist_divides_the_scaled_backend_share_not_a_whole_core(self):
        for extra, quota in ((["--servers-per-core", "10"], .1),
                             (["--servers", "100", "--auto-fit", "--server-cores", "8"], .0769)):
            args = runner.options(["--out", "unused", "--antagonist-multiplier", "8", *extra])
            self.assertAlmostEqual(runner.constrained_capacity(args), quota / 8)
            dedicated = runner.options(["--out", "unused", "--antagonist-multiplier", "8"])
            self.assertAlmostEqual(runner.expected_capacity(args),
                                   quota * runner.expected_capacity(dedicated))
            args.antagonist_multiplier = 0
            self.assertEqual(runner.constrained_capacity(args), args.allocation)

    def test_explicit_figure6_loads_drive_phases_qps_and_comparisons(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.mkdir()
            args = runner.options(["--out", str(Path(directory) / "run"), "--figure", "6",
                                   "--loads", ".2", ".4", "--repeats", "1", "--no-plot",
                                   "--client-processes", "1"])
            def trial(args, output, topology, phases, alpha, repeat, name):
                with (data / "client-0.csv").open("w") as stream:
                    writer = csv.DictWriter(
                        stream, fieldnames=["scheduled_us", "policy", "latency_us", "status"]
                    )
                    writer.writeheader()
                    for phase in phases:
                        writer.writerow({"scheduled_us": int((phase["start_s"] + 15) * 1e6),
                                         "policy": phase["policy"], "latency_us": 100, "status": 0})
                return {"path": str(data), "warmup_s": 5, "repeat": repeat,
                        "seed": args.seed, "phases": phases}
            with patch.object(runner, "placement", return_value={}), \
                 patch.object(runner, "trial", side_effect=trial):
                manifest = runner.run(args, {"nominal_qps": 100, "alpha_us": 17, "rif1_samples": 20})
            phases = manifest["trials"][0]["phases"]
            self.assertEqual([(p["policy"], p["load"], p["qps"]) for p in phases],
                             [("wrr", .2, 20), ("prequal", .2, 20),
                              ("wrr", .4, 40), ("prequal", .4, 40)])
            comparisons = json.loads((Path(args.out) / "comparison.json").read_text())
            self.assertEqual([r["load"] for r in comparisons], [.2, .4])
        args = runner.options(["--out", "unused", "--figure", "6", "--loads", ".4", ".2"])
        with self.assertRaisesRegex(ValueError, "must be increasing"):
            runner.run(args)

    def test_figure6_defaults_to_three_independent_seeds(self):
        args = runner.options(["--out", "unused", "--figure", "6"])
        self.assertEqual(args.repeats, 3)
        args = runner.options(["--out", "unused", "--figure", "6", "--repeat-seeds", "201", "202", "203"])
        self.assertEqual(args.repeat_seeds, [201, 202, 203])

    def test_auto_time_scale_uses_per_server_throughput_not_fleet_size(self):
        scales = []
        for servers, qps in ((100, 500), (50, 250), (10, 50)):
            args = runner.options(["--out", "unused", "--figure", "7",
                                   "--servers", str(servers), "--auto-fit"])
            effective, timing = runner.scaled_timings(args, qps)
            scales.append(timing["factor"])
            self.assertAlmostEqual(effective.phase_seconds, 30 * timing["factor"])
            self.assertEqual(effective.r_probe, args.r_probe)
            self.assertEqual(effective.pool_size, args.pool_size)
            self.assertEqual(effective.allocation, args.allocation)
            self.assertEqual(effective.wrr_report_ms, 0)
            self.assertEqual(effective.yarp_poll_ms, 0)
            self.assertEqual(args.phase_seconds, 30)
        self.assertTrue(all(math.isclose(scale, scales[0]) for scale in scales))
        self.assertAlmostEqual(scales[0], (5600 / .75 / 100) / 5)

    def test_time_scaling_covers_idle_expiry_deadlines_antagonists_and_fixed_reports_once(self):
        args = runner.options(["--out", "unused", "--figure", "7", "--time-scale", "8",
                               "--yarp-poll-ms", "500", "--wrr-report-ms", "500"])
        effective, _ = runner.scaled_timings(args, 100)
        for key in ("phase_seconds", "warmup_seconds", "calibration_seconds",
                    "probe_max_age_ms", "probe_timeout_ms", "idle_probe_ms",
                    "history_ms", "antagonist_on_ms", "antagonist_off_ms", "request_timeout_ms",
                    "yarp_poll_ms", "wrr_report_ms"):
            self.assertEqual(getattr(effective, key), 8 * getattr(args, key), key)
        self.assertEqual(effective.control_time_scale, 8)

    def test_shared_core_requires_positive_packing_and_explicit_capacities_must_fit(self):
        for flag in ("--servers-per-core", "--client-cores"):
            with self.assertRaisesRegex(ValueError, "must be positive"):
                runner.options(["--out", "unused", flag, "0"])
        args = runner.options(["--out", "unused", "--servers-per-core", "10",
                               "--allocation", ".25"])
        with self.assertRaisesRegex(ValueError, "1/servers-per-core"):
            runner.run(args)

    def test_quota_launcher_limits_only_backend_service_and_stops_owned_units(self):
        with tempfile.TemporaryDirectory() as directory:
            process = runner.Processes()
            child = unittest.mock.Mock()
            child.poll.return_value = None
            with patch.object(runner.subprocess, "Popen", return_value=child) as launch:
                _, command = process.launch(["/bin/sleep", "1"], [0],
                                            Path(directory) / "server-0.log", cpu_quota=.1)
                self.assertIn("--property=CPUQuota=10.00%", command)
                self.assertIn("--property=CPUQuotaPeriodSec=100ms", command)
                self.assertEqual(command[-5:], ["taskset", "-c", "0", "/bin/sleep", "1"])
                self.assertEqual(launch.call_args.args[0], command)
            unit = process.units[0][0]
            with patch.object(process, "quota_snapshot", return_value={"cpu_max": ["10000", "100000"]}), \
                 patch.object(runner.subprocess, "run") as stop:
                process.close()
            self.assertEqual(stop.call_args.args[0], ["systemctl", "--user", "stop", unit])
            self.assertEqual(json.loads((Path(directory) / "server-0.cgroup.json").read_text()),
                             {"cpu_max": ["10000", "100000"]})
            child.terminate.assert_called_once()

    def test_cleanup_allows_clients_to_finish_before_stopping_backends(self):
        with tempfile.TemporaryDirectory() as directory:
            process = runner.Processes()
            client = unittest.mock.Mock()
            backend = unittest.mock.Mock()
            client.poll.return_value = backend.poll.return_value = None
            events = []
            def wait_client(timeout):
                events.append("client waited")
                if timeout != 5:
                    raise subprocess.TimeoutExpired("generator", timeout)
            client.wait.side_effect = wait_client
            backend.terminate.side_effect = lambda: events.append("backend terminated")
            with patch.object(runner.subprocess, "Popen", side_effect=[backend, client]):
                process.launch(["backend_server"], [0], Path(directory) / "server-0.log")
                process.launch(["/build/workload_generator"], [1], Path(directory) / "client-0.log")
            with patch.object(runner.time, "monotonic", return_value=100), \
                    patch.object(runner.sys, "stderr"):
                process.close()
            self.assertEqual(events, ["client waited", "client waited", "backend terminated"])
            self.assertEqual([call.kwargs["timeout"] for call in client.wait.call_args_list], [300, 5])
            backend.wait.assert_called_once_with(timeout=10)
            client.kill.assert_called_once()
            self.assertTrue(all(log.closed for log in process.logs))

    def test_cleanup_error_does_not_mask_original_experiment_failure(self):
        with patch.object(runner.Processes, "close", side_effect=RuntimeError("cleanup failed")), \
                patch.object(runner.sys, "stderr") as errors:
            with self.assertRaisesRegex(RuntimeError, "original client failure"):
                with runner.Processes():
                    raise RuntimeError("original client failure")
            self.assertIn("cleanup also failed", "".join(call.args[0]
                          for call in errors.write.call_args_list))

    def test_quota_failure_is_reported_and_owned_children_are_still_reaped(self):
        with tempfile.TemporaryDirectory() as directory:
            process = runner.Processes()
            child = unittest.mock.Mock()
            child.poll.return_value = None
            with patch.object(runner.subprocess, "Popen", return_value=child):
                process.launch(["/bin/sleep", "1"], [0],
                               Path(directory) / "server-0.log", cpu_quota=.1)
            with patch.object(process, "quota_snapshot", side_effect=RuntimeError("missing quota")), \
                 patch.object(runner.subprocess, "run"):
                with self.assertRaisesRegex(RuntimeError, "missing quota"):
                    process.close()
            child.wait.assert_called_once()
            self.assertTrue(process.logs[0].closed)
        args = runner.options(["--out", "unused", "--servers-per-core", "10"])
        with patch.object(runner.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, "", "CPU controller denied")):
            with self.assertRaisesRegex(RuntimeError, "CPU controller denied"):
                runner.check_cpu_quota(args)
        with patch.object(runner.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, '["max", "100000"]', "")):
            with self.assertRaisesRegex(RuntimeError, "did not enforce"):
                runner.check_cpu_quota(args)
        with patch.object(runner.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, '["10000", "100000"]', "")):
            runner.check_cpu_quota(args)
        with patch.object(runner.Path, "is_file", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "requires cgroup v2"):
                runner.check_cpu_quota(args)

    def test_regular_figures_derive_layout_from_available_physical_cores(self):
        for cores, servers in ((10, 9), (65, 64)):
            with patch.object(runner, "physical_cores",
                              return_value=[[2 * i, 2 * i + 1] for i in range(cores)]):
                for config in ("load_ramp", "selection_rules", "selection_rules_calibrated"):
                    args = runner.options([
                        "--config", str(runner.ROOT / f"experiments/configs/{config}.yaml"),
                        "--out", "unused",
                    ])
                    self.assertEqual((args.servers, args.clients, args.workers),
                                     (servers, servers, 10))
                    self.assertEqual(args.pool_size, 4 if servers == 9 else 10)
                    self.assertGreater((1 - args.pool_size / servers)
                                       * args.r_probe - args.r_remove, 0)
                    topology = runner.placement(args.servers)
                    self.assertEqual(len(topology["server_cpus"]), servers)
                    self.assertFalse(set(topology["server_cpus"]) & set(topology["client_cpus"]))

    def test_server_override_recalculates_dependents_but_preserves_explicit_settings(self):
        config = str(runner.ROOT / "experiments/configs/selection_rules_calibrated.yaml")
        args = runner.options(["--config", config, "--out", "unused", "--servers", "9"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 9, 10, 4))
        args = runner.options(["--config", config, "--out", "unused", "--servers", "9",
                               "--clients", "18", "--workers", "2", "--pool-size", "4"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 18, 2, 4))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.yaml"
            path.write_text("figure: '7'\nservers: 9\n")
            args = runner.options(["--config", str(path), "--out", "unused"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 9, 10, 4))

    def test_paper_pool_is_sixteen_for_a_hundred_servers_in_every_regular_profile(self):
        for config in ("load_ramp", "selection_rules", "selection_rules_calibrated"):
            args = runner.options([
                "--config", str(runner.ROOT / f"experiments/configs/{config}.yaml"),
                "--out", "unused", "--servers", "100", "--auto-fit", "--server-cores", "8",
            ])
            self.assertEqual(args.pool_size, 16)
            self.assertEqual(args.workers, 10)
            self.assertEqual((args.r_probe, args.r_remove), (3, 1))
        args = runner.options(["--out", "unused", "--servers", "200"])
        self.assertEqual(args.pool_size, 32)
        args = runner.options(["--out", "unused", "--servers", "10"])
        self.assertEqual(args.pool_size, 4)
        args = runner.options(["--out", "unused", "--servers", "100", "--pool-fraction", ".4"])
        self.assertEqual(args.pool_size, 40)
        args = runner.options(["--out", "unused", "--servers", "100", "--pool-size", "16"])
        self.assertEqual(args.pool_size, 16)

    def test_automatic_pool_obeys_custom_rates_and_small_fleet_constraints(self):
        args = runner.options(["--out", "unused", "--servers", "9",
                               "--pool-fraction", ".8", "--r-probe", "2", "--r-remove", "1"])
        self.assertEqual(args.pool_size, 4)
        args = runner.options(["--out", "unused", "--servers", "3"])
        self.assertEqual((args.pool_size, args.r_probe, args.r_remove), (2, 3, .5))
        with self.assertRaisesRegex(ValueError, "no valid automatic pool"):
            runner.options(["--out", "unused", "--servers", "3", "--r-remove", "1"])
        with self.assertRaisesRegex(ValueError, "three servers"):
            with patch.object(runner, "physical_cores", return_value=[[0], [1], [2]]):
                runner.options(["--out", "unused"])

    def test_invalid_explicit_pool_is_not_silently_rescaled(self):
        args = runner.options(["--out", "unused", "--servers", "9", "--pool-size", "6"])
        self.assertEqual(args.pool_size, 6)
        with self.assertRaisesRegex(ValueError, "positive reuse denominator"):
            runner.run(args)

    def test_slow_servers_multiply_work_only_for_configured_backends(self):
        args = runner.options(["--out", "unused", "--slow-servers", "5",
                               "--retain-latency", "--work-conserving"])
        commands = []

        class Child:
            def poll(self):
                return None

        class Processes:
            def launch(self, command, cpus, log):
                commands.append(command)
                return Child(), command

        with patch.object(runner.socket, "socket"), \
             patch.object(runner, "rpc", return_value=(struct.pack("!QQQII", 0, 0, 1, 0, 250000), 100)):
            runner.start_servers(args, Path("unused"), {"server_cpus": list(range(10))}, Processes())
        self.assertEqual([c[c.index("--work-multiplier") + 1] for c in commands],
                         [1] * 5 + [2] * 5)
        for command in commands:
            self.assertEqual(command[command.index("--retain-latency") + 1], "true")
            self.assertEqual(command[command.index("--work-conserving") + 1], "true")
            self.assertEqual(command[command.index("--antagonist-start-file") + 1],
                             Path("unused") / "antagonist-start-us.json")

    def test_logical_clients_share_processes_without_multiplying_offered_load(self):
        args = runner.options(["--out", "unused", "--clients", "25", "--client-processes", "10",
                               "--routing-diagnostics"])
        commands = []

        class Child:
            returncode = 0

            def wait(self, timeout):
                pass

        class Processes:
            def launch(self, command, cpus, log):
                commands.append(command)
                out = Path(command[command.index("--out") + 1])
                out.write_text("header\nrecords\n")
                return Child(), command

        with tempfile.TemporaryDirectory() as directory:
            runner.execute_clients(args, Path(directory), {"client_cpus": [20, 21]},
                                   Processes(), "127.0.0.1:19000",
                                   [{"start_s": 0, "end_s": 1, "qps": 1000, "policy": "least_loaded"}],
                                   100, 701)
        logical_ids, rates = [], []
        for command in commands:
            value = lambda key: command[command.index(key) + 1]
            count, offset = value("--logical-clients"), value("--logical-client-offset")
            logical_ids.extend(range(offset, offset + count))
            rate = float(value("--ramp").split(":")[1])
            rates.append(rate)
            self.assertAlmostEqual(rate / count, 40)
        self.assertEqual(len(commands), 10)
        self.assertEqual(logical_ids, list(range(25)))
        self.assertAlmostEqual(sum(rates), 1000)

    def test_invalid_client_process_count_fails_before_launch(self):
        for count in ("0", "-1", "11"):
            args = runner.options(["--out", "unused", "--client-processes", count])
            with self.assertRaisesRegex(ValueError, "client-processes"):
                runner.run(args)

    def test_capacity_metadata_distinguishes_gradual_and_overlapping_bursts(self):
        args = runner.options(["--out", "unused", "--antagonist-multiplier", "8",
                               "--antagonist-on-ms", "2000", "--antagonist-off-ms", "8000"])
        for pattern, expected in [("exponential", .825), ("periodic", .825),
                                  ("taper", .9125), ("ramp", .9125),
                                  ("poisson", 1 - .875 * (1 - math.exp(-.25)))]:
            args.antagonist_pattern = pattern
            self.assertAlmostEqual(runner.expected_capacity(args), expected)

    def test_invalid_yarp_poll_interval_fails_before_process_launch(self):
        for value in ["-1", "nan", "inf", "86400001"]:
            args = runner.options(["--out", "unused", "--yarp-poll-ms", value])
            with self.assertRaises(ValueError):
                runner.run(args)

    def test_scaled_pool_validation_depends_on_actual_probe_and_removal_rates(self):
        for extra in (["--pool-size", "6", "--r-probe", "2"],
                      ["--pool-size", "8", "--r-probe", "3"]):
            with self.assertRaisesRegex(ValueError, "positive reuse denominator"):
                runner.run(runner.options(["--out", "unused", *extra]))
        args = runner.options(["--out", "unused", "--pool-size", "8",
                               "--r-probe", "3", "--r-remove", ".25"])
        with patch.object(runner, "placement", side_effect=RuntimeError("validation passed")):
            with self.assertRaisesRegex(RuntimeError, "validation passed"):
                runner.run(args)

    def test_partial_sweep_requires_explicit_summary_only_mode(self):
        args = runner.options(["--out", "unused", "--figure", "7", "--policies", "prequal"])
        with self.assertRaisesRegex(ValueError, "--no-plot"):
            runner.run(args)

    def test_explicit_repeat_seed_is_shared_by_servers_and_clients(self):
        args = runner.options(["--out", "unused", "--repeat-seeds", "201", "203",
                               "--client-exit-grace-seconds", "900"])
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(runner, "start_servers", return_value=("endpoints", [], [])) as servers, \
                 patch.object(runner, "execute_clients", return_value=(123, [])) as clients, \
                 patch.object(runner, "Processes", wraps=runner.Processes) as processes:
                result = runner.trial(args, Path(directory), {}, [{"end_s": 30}], 17, 1, "trial")
        processes.assert_called_once_with(client_shutdown_seconds=905)
        self.assertEqual(servers.call_args.kwargs["seed"], 203)
        self.assertEqual(clients.call_args.args[-1], 203)
        self.assertEqual(result["seed"], 203)

    def test_invalid_repeat_seed_count_fails_before_launch(self):
        args = runner.options(["--out", "unused", "--figure", "7",
                               "--repeats", "3", "--repeat-seeds", "201", "202"])
        with self.assertRaisesRegex(ValueError, "one nonnegative integer"):
            runner.run(args)

    def test_manifest_capacity_uses_below_allocation_antagonist_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            args = runner.options(["--out", str(Path(directory) / "run"),
                                   "--antagonist-multiplier", "8",
                                   "--antagonist-on-ms", "2000", "--antagonist-off-ms", "8000"])
            calibration = {"nominal_qps": 100, "alpha_us": 17, "rif1_samples": 20}
            with patch.object(runner, "placement", return_value={}), \
                 patch.object(runner, "calibrate", return_value=calibration), \
                 patch.object(runner, "trial", return_value={}):
                runner.run(args)
            manifest = json.loads((Path(args.out) / "manifest.json").read_text())
        self.assertAlmostEqual(manifest["stationary_capacity_in_allocations"], 3.3)

    def test_ten_servers_do_not_take_client_smt_sibling(self):
        cores = [[2 * i, 2 * i + 1] for i in range(11)]
        with patch.object(runner, "physical_cores", return_value=cores):
            topology = runner.placement(10)
        self.assertEqual(topology["server_cpus"], list(range(0, 20, 2)))
        self.assertEqual(topology["client_cpus"], [20, 21])
        self.assertTrue(topology["clients_share_one_physical_core"])

    def test_insufficient_physical_cores_fail_instead_of_oversubscribing(self):
        with patch.object(runner, "physical_cores", return_value=[[0, 1], [2, 3]]):
            with self.assertRaises(ValueError):
                runner.placement(2)

    def test_rpc_accepts_fragmented_header_and_payload(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def serve():
                with listener.accept()[0] as conn:
                    runner.receive_exact(conn, 13)
                    for byte in struct.pack("!BQI", 8, 1, 32) + struct.pack("!QQQII", 2, 100, 200, 1, 250000):
                        conn.sendall(bytes([byte]))

            thread = threading.Thread(target=serve)
            thread.start()
            payload, _ = runner.rpc(listener.getsockname()[1], 7, 8)
            thread.join()
        self.assertEqual(struct.unpack("!QQQII", payload), (2, 100, 200, 1, 250000))

    def test_owned_children_are_reaped_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeError):
                with runner.Processes() as processes:
                    child, _ = processes.launch(
                        ["/bin/sleep", "60"], [min(__import__("os").sched_getaffinity(0))],
                        Path(directory) / "child.log",
                    )
                    raise RuntimeError("intentional failure")
            self.assertIsNotNone(child.poll())


if __name__ == "__main__":
    unittest.main()
