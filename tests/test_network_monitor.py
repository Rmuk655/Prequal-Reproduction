import csv
import json
from pathlib import Path
import shutil
import socket
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from experiments import analyze_network, reproduce_scaled
from experiments import run_experiment as runner


class NetworkMonitorTests(unittest.TestCase):
    def setUp(self):
        topology = patch.object(runner, "physical_cores",
                                return_value=[[2*i, 2*i+1] for i in range(11)])
        topology.start()
        self.addCleanup(topology.stop)

    def test_captures_only_seventy_percent_inside_middle_post_warmup_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            args = runner.options(["--out", directory, "--servers", "100", "--auto-fit",
                                   "--server-cores", "8", "--network-monitor-seconds", "2",
                                   "--warmup-seconds", "4", "--phase-seconds", "20"])
            for i in range(args.client_processes):
                (path / f"client-{i}.csv").write_text("nonempty\n")
            child = Mock(returncode=0)
            processes = Mock()
            processes.launch.return_value = (child, [])
            phases = [{"start_s": i*20, "end_s": (i+1)*20, "qps": 50,
                       "policy": policy, "load": load} for i, (policy, load) in enumerate(
                           [("wrr", .7), ("prequal", .7), ("wrr", .9)])]
            start, _ = runner.execute_clients(
                args, path, runner.experiment_placement(args), processes, "localhost:19000",
                phases, 100, 201)
            plans = list(path.glob("*.plan.json"))
            self.assertEqual(len(plans), 2)
            for filename in plans:
                plan = json.loads(filename.read_text())
                phase = next(p for p in phases if p["policy"] == plan["policy"] and p["load"] == .7)
                relative = (plan["start_monotonic_us"] - start) / 1e6
                self.assertGreaterEqual(relative, phase["start_s"] + 4 + .25*16 - 1e-6)
                self.assertLessEqual(relative + plan["seconds"], phase["start_s"] + 4 + .75*16 + 1e-6)
                self.assertEqual(plan["cpu"], 16)
                self.assertEqual(plan["max_packets"], 100000)
            args.network_monitor_seconds = 9
            with self.assertRaisesRegex(ValueError, "middle half"):
                runner.execute_clients(args, path, runner.experiment_placement(args),
                                       processes, "localhost:19000", phases, 100, 201)

    def test_monitor_reservation_and_missing_seventy_percent_are_explicit(self):
        args = runner.options(["--out", "unused", "--servers", "100", "--auto-fit",
                               "--network-monitor-seconds", "1"])
        self.assertEqual(args.server_cores, 9)
        with self.assertRaisesRegex(ValueError, "70%"):
            runner.run(args)

    def test_batch_keeps_paper_cohorts_and_three_seeds_for_both_figures(self):
        args = reproduce_scaled.options(["--out", "unused", "--server-cores", "8"])
        for figure in ("6", "7"):
            options = reproduce_scaled.figure_options(args, figure, Path("unused") / figure)
            self.assertEqual((options.servers, options.clients, options.slow_servers), (100, 100, 0))
            self.assertEqual(options.repeat_seeds, [201, 202, 203])
            self.assertEqual(options.repeats, 3)
            self.assertEqual(options.pool_size, 16)
            self.assertEqual(options.time_scale, "auto")
            self.assertEqual((options.wrr_report_ms, options.yarp_poll_ms), (0, 0))
            self.assertIn(.7, options.loads)
            self.assertEqual(options.warmup_seconds, 10 if figure == "6" else 5)
        events = []
        with tempfile.TemporaryDirectory() as directory:
            args.out = Path(directory) / "batch"
            with patch.object(runner, "run", side_effect=lambda a: events.append(a.figure)), \
                 patch.object(analyze_network, "analyze", side_effect=lambda p: events.append(p.parent.name)):
                batch = reproduce_scaled.run(args)
            self.assertEqual(events, ["6", "7", "figure6", "figure7"])
            self.assertEqual(batch["status"], "complete")

    @unittest.skipUnless(shutil.which("tshark"), "optional native TShark is not installed")
    def test_decoder_reassembles_all_rpc_types_and_handles_duplicate_segments_and_custom_ports(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            pcap = path / "synthetic.pcap"
            def rpc(kind, identifier, payload=b""):
                return struct.pack("!BQI", kind, identifier, len(payload)) + payload
            requests = rpc(1, 1, bytes(8)) + rpc(3, 2) + rpc(5, 3) + rpc(7, 4)
            responses = (rpc(2, 1, bytes(21)) + rpc(4, 2, bytes(13)) +
                         rpc(6, 3, bytes(1)) + rpc(8, 4, bytes(32)))
            packets = [
                (28001, 28000, 100, 0, 2, b""),
                (28000, 28001, 200, 101, 18, b""),
                (28001, 28000, 101, 201, 16, b""),
                (28001, 28000, 101, 201, 24, requests[:5]),
                (28001, 28000, 106, 201, 24, requests[5:]),
                (28001, 28000, 106, 201, 24, requests[5:]),
                (28000, 28001, 201, 161, 24, responses[:19]),
                (28000, 28001, 220, 161, 24, responses[19:]),
            ]
            with pcap.open("wb") as stream:
                stream.write(struct.pack("<IHHIIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1))
                for index, (src, dst, seq, ack, flags, payload) in enumerate(packets):
                    ethernet = bytes(12) + b"\x08\x00"
                    ip = struct.pack("!BBHHHBBH4s4s", 69, 0, 40+len(payload), index,
                                     0, 64, 6, 0, socket.inet_aton("127.0.0.1"),
                                     socket.inet_aton("127.0.0.1"))
                    tcp = struct.pack("!HHIIBBHHH", src, dst, seq, ack, 80, flags, 65535, 0, 0)
                    frame = ethernet + ip + tcp + payload
                    stream.write(struct.pack("<IIII", 1700000000, index*1000, len(frame), len(frame)))
                    stream.write(frame)
            result = analyze_network.decode_capture(
                {"pcap": str(pcap), "first_port": 28000, "servers": 2,
                 "policy": "prequal", "load": .7, "seed": 201}, path / "decoded")
            self.assertEqual(result["decoded_unique_rpc_counts"],
                             {name: 1 for name in analyze_network.NAMES.values()})
            self.assertEqual(result["bad_frames"], 0)
            with (path / "decoded.csv").open() as stream:
                self.assertEqual({row["backend"] for row in csv.DictReader(stream)}, {"0"})


if __name__ == "__main__":
    unittest.main()
