import importlib.util
import json
import math
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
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

    def test_regular_figures_derive_layout_from_available_physical_cores(self):
        for cores, servers in ((10, 9), (65, 64)):
            with patch.object(runner, "physical_cores",
                              return_value=[[2 * i, 2 * i + 1] for i in range(cores)]):
                for config, fraction in (("load_ramp", .4), ("selection_rules", .4),
                                         ("selection_rules_calibrated", .6)):
                    args = runner.options([
                        "--config", str(runner.ROOT / f"experiments/configs/{config}.yaml"),
                        "--out", "unused",
                    ])
                    self.assertEqual((args.servers, args.clients, args.workers),
                                     (servers, servers, servers))
                    self.assertEqual(args.pool_size, math.floor(servers * fraction))
                    self.assertGreater((1 - args.pool_size / servers)
                                       * args.r_probe - args.r_remove, 0)
                    topology = runner.placement(args.servers)
                    self.assertEqual(len(topology["server_cpus"]), servers)
                    self.assertFalse(set(topology["server_cpus"]) & set(topology["client_cpus"]))

    def test_server_override_recalculates_dependents_but_preserves_explicit_settings(self):
        config = str(runner.ROOT / "experiments/configs/selection_rules_calibrated.yaml")
        args = runner.options(["--config", config, "--out", "unused", "--servers", "9"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 9, 9, 5))
        args = runner.options(["--config", config, "--out", "unused", "--servers", "9",
                               "--clients", "18", "--workers", "2", "--pool-size", "4"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 18, 2, 4))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.yaml"
            path.write_text("figure: '7'\nservers: 9\n")
            args = runner.options(["--config", str(path), "--out", "unused"])
        self.assertEqual((args.servers, args.clients, args.workers, args.pool_size), (9, 9, 9, 3))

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
                out.write_text("records\n")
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
        args = runner.options(["--out", "unused", "--repeat-seeds", "201", "203"])
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(runner, "start_servers", return_value=("endpoints", [], [])) as servers, \
                 patch.object(runner, "execute_clients", return_value=(123, [])) as clients:
                result = runner.trial(args, Path(directory), {}, [], 17, 1, "trial")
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
