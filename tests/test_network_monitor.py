import csv
import gzip
import json
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from experiments import analyze_network, live_antagonist_demo, network_monitor, reproduce_scaled
from experiments import run_experiment as runner


class NetworkMonitorTests(unittest.TestCase):
    def setUp(self):
        topology = patch.object(runner, "physical_cores",
                                return_value=[[2*i, 2*i+1] for i in range(11)])
        topology.start()
        self.addCleanup(topology.stop)

    def test_routing_rates_normalize_counts_and_include_zero_bins_in_median(self):
        means, medians = analyze_network.routing_rates([
            {"server": "0", "scheduled_us": str(t)}
            for t in (100000, 200000, 2100000, 2200000, 3100000)
        ], 0, 3.5, 2)
        self.assertAlmostEqual(means[0], 5 / 3.5)
        self.assertEqual(list(medians), [2, 0])
        self.assertEqual(means[1], 0)
        with self.assertRaisesRegex(ValueError, "outside fleet"):
            analyze_network.routing_rates([{"server": "2", "scheduled_us": "100"}], 0, 1, 2)

    def test_captures_only_seventy_percent_inside_middle_post_warmup_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            args = runner.options(["--out", directory, "--servers", "100", "--auto-fit",
                                   "--server-cores", "8", "--network-monitor-seconds", "2",
                                   "--warmup-seconds", "4", "--phase-seconds", "20"])
            for i in range(args.client_processes):
                (path / f"client-{i}.csv").write_text("header\nnonempty\n")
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

    def test_post_warmup_capture_can_cover_more_than_middle_half(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            args = runner.options([
                "--out", directory, "--servers", "100", "--auto-fit", "--server-cores", "8",
                "--network-monitor-seconds", "14", "--network-monitor-window", "post-warmup",
                "--warmup-seconds", "4", "--phase-seconds", "20",
            ])
            for i in range(args.client_processes):
                (path / f"client-{i}.csv").write_text("header\nnonempty\n")
            processes = Mock()
            processes.launch.return_value = (Mock(returncode=0), [])
            start, _ = runner.execute_clients(
                args, path, runner.experiment_placement(args), processes, "localhost:19000",
                [{"start_s": 0, "end_s": 20, "qps": 50, "policy": "prequal", "load": .7}],
                100, 201)
            plan = json.loads(next(path.glob("*.plan.json")).read_text())
            offset = (plan["start_monotonic_us"] - start) / 1e6
            self.assertGreaterEqual(offset, 4)
            self.assertLessEqual(offset + plan["seconds"], 20)

    def test_capture_records_actual_paired_clock_anchors_not_planned_start(self):
        child = Mock(returncode=0)
        child.communicate.return_value = ("", "0 packets dropped by kernel")
        with patch.object(network_monitor, "executable", return_value="tcpdump"), \
                patch.object(network_monitor.subprocess, "Popen", return_value=child), \
                patch.object(network_monitor, "wait_until_listening", return_value="listening on lo\n"), \
                patch.object(network_monitor.time, "monotonic_ns",
                             side_effect=[1000000, 1004000, 2000000, 2004000]), \
                patch.object(network_monitor.time, "time", side_effect=[1000., 1000.001]):
            result = network_monitor.capture(Path("unused.pcap"), 1, 100, 19000, 2, "lo")
        self.assertEqual(result["clock_anchor_monotonic_us"], 1002)
        self.assertEqual(result["clock_anchor_bracket_us"], 4)
        self.assertEqual(result["end_clock_anchor_monotonic_us"], 2002)

    def test_capture_waits_for_slow_startup_before_short_sample_timer(self):
        script = """
import signal, sys, time
time.sleep(.3)
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
print('tcpdump: listening on lo, link-type EN10MB', file=sys.stderr, flush=True)
time.sleep(10)
"""
        popen = subprocess.Popen
        with patch.object(network_monitor, "executable", return_value="tcpdump"), \
                patch.object(network_monitor.subprocess, "Popen",
                             side_effect=lambda command, **kw: popen(
                                 [sys.executable, "-u", "-c", script], **kw)):
            result = network_monitor.capture(Path("unused.pcap"), .05, 100, 19000, 2, "lo")
        self.assertIn("listening on lo", result["capture_log"])

    def test_capture_reports_startup_failure_and_startup_timeout(self):
        popen = subprocess.Popen
        for script, expected in (
            ("import sys; sys.stderr.write('permission denied\\n'); sys.exit(1)",
             "permission denied"),
            ("import time; time.sleep(10)", "did not become ready"),
        ):
            children = []
            def launch(command, **kw):
                child = popen([sys.executable, "-u", "-c", script], **kw)
                children.append(child)
                return child
            ready = network_monitor.wait_until_listening
            with self.subTest(script=script), \
                    patch.object(network_monitor, "executable", return_value="tcpdump"), \
                    patch.object(network_monitor.subprocess, "Popen", side_effect=launch), \
                    patch.object(network_monitor, "wait_until_listening",
                                 side_effect=lambda child: ready(child, timeout=.5)):
                with self.assertRaisesRegex(RuntimeError, expected):
                    network_monitor.capture(Path("unused.pcap"), .05, 100, 19000, 2, "lo")
            self.assertIsNotNone(children[0].poll())
            children[0].stderr.close()

    def test_antagonist_overlay_joins_packet_times_and_normalizes_partial_bins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for backend, available in enumerate(((.1, .8, .8, .8, .8), (.8, .8, .1, .1, .1))):
                with (path / f"server-{backend}.csv").open("w") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["elapsed_us", "available"])
                    writer.writerows((i * 1000000, value) for i, value in enumerate(available))
            query_path = path / "decoded.queries.csv"
            with query_path.open("w") as stream:
                writer = csv.writer(stream)
                writer.writerow(["epoch", "backend"])
                writer.writerows([(1000.2, 0), (1000.3, 1), (1001.2, 0),
                                  (1002.4, 1), (1003.4, 0)])
            capture = {
                "servers": 2, "policy": "prequal", "start_epoch": 1000., "seconds": 3.5,
                "clock_anchor_epoch": 1000., "clock_anchor_monotonic_us": 1000000000,
                "end_clock_anchor_epoch": 1003.5,
                "end_clock_anchor_monotonic_us": 1003500000,
            }
            decoded = {"capture": capture, "capture_duration_s": 3.5,
                       "query_events_csv": str(query_path)}
            trial = {"path": directory, "server_starts_us": [1000000000, 1000000000]}
            result = live_antagonist_demo.capacity_overlay(
                {"antagonist_on_capacity": .1}, trial, decoded, 2)
            self.assertEqual(result["report"]["queries"], 5)
            self.assertEqual(result["report"]["queries_to_constrained_servers"], 2)
            self.assertAlmostEqual(result["report"]["constrained_routing_ratio_to_uniform"], 2/1.75)
            self.assertEqual(result["report"]["per_server"][0]["on_seconds"], 1)
            self.assertAlmostEqual(result["qps"][0, 1], 1/1.5)
            self.assertEqual(result["intervals"][1], [(2., 1.5)])
            live_antagonist_demo.plot_overlays({"prequal": result, "wrr": result}, path, 2)
            self.assertTrue((path / "antagonist-overlay.png").is_file())
            self.assertEqual(json.loads((path / "antagonist-overlay.json").read_text())[
                "prequal"]["queries"], 5)
            capture["end_clock_anchor_epoch"] += .1
            with self.assertRaisesRegex(ValueError, "clock mapping changed"):
                live_antagonist_demo.capacity_overlay(
                    {"antagonist_on_capacity": .1}, trial, decoded, 2)
            del capture["clock_anchor_epoch"]
            with self.assertRaisesRegex(ValueError, "no paired clock anchors"):
                live_antagonist_demo.capacity_overlay(
                    {"antagonist_on_capacity": .1}, trial, decoded, 2)

    def test_live_demo_runs_policies_sequentially_with_one_shared_calibration(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "demo"
            args = live_antagonist_demo.options(["--out", str(output)])
            calibration = {"nominal_qps": 500}
            measured = []

            def measure(cell, calibration):
                measured.append(cell)
                path = Path(cell.out) / "trial"
                path.mkdir(parents=True)
                (path / "network.capture.json").write_text(json.dumps({
                    "capture_log": "0 packets dropped by kernel"}))
                return {"trials": [{"path": str(path)}]}

            with patch.object(live_antagonist_demo, "require_idle"), \
                    patch.object(live_antagonist_demo.subprocess, "run"), \
                    patch.object(runner, "check_cpu_quota"), \
                    patch.object(runner, "calibrate", return_value=calibration) as calibrate, \
                    patch.object(runner, "run", side_effect=measure) as run, \
                    patch.object(analyze_network, "decode_capture",
                                 return_value={"bad_frames": 0}) as decode, \
                    patch.object(live_antagonist_demo, "capacity_overlay", return_value={}), \
                    patch.object(live_antagonist_demo, "plot_overlays"):
                live_antagonist_demo.run(args)
            self.assertEqual(calibrate.call_count, 1)
            self.assertEqual([cell.policies for cell in measured], [["prequal"], ["wrr"]])
            self.assertEqual(measured[0].network_monitor_seconds, 30 * (7466.666666666667 / 500))
            self.assertTrue(all(call.kwargs["calibration"] is calibration for call in run.call_args_list))
            self.assertTrue(all(call.kwargs["query_events"] for call in decode.call_args_list))
            self.assertEqual(json.loads((output / "demo.json").read_text())["status"], "complete")

    def test_live_demo_refuses_active_experiment_before_creating_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "new-demo"
            args = live_antagonist_demo.options(["--out", str(output)])
            settings = live_antagonist_demo.demo_settings(args, output)
            self.assertEqual(settings.policies, ["prequal", "wrr"])
            self.assertEqual(settings.repeat_seeds, [3301])
            self.assertEqual(settings.q_rif, .75)
            self.assertEqual(settings.antagonist_pattern, "periodic")
            with patch.object(live_antagonist_demo, "require_idle",
                              side_effect=RuntimeError("experiment process 123 is active")):
                with self.assertRaisesRegex(RuntimeError, "is active"):
                    live_antagonist_demo.run(args)
            self.assertFalse(output.exists())

    def test_batch_keeps_paper_cohorts_and_three_seeds_for_both_figures(self):
        args = reproduce_scaled.options(["--out", "unused", "--server-cores", "8",
                                         "--client-exit-grace-seconds", "900"])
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
            self.assertEqual(options.client_exit_grace_seconds, 900)
            self.assertEqual(options.workers, 10)
        override = reproduce_scaled.options(["--out", "unused", "--server-cores", "8",
                                             "--workers", "3"])
        self.assertEqual(reproduce_scaled.figure_options(override, "7", Path("unused")).workers, 3)
        resized = reproduce_scaled.options(["--out", "unused", "--servers", "10"])
        options = reproduce_scaled.figure_options(resized, "7", Path("unused"))
        self.assertEqual((options.servers, options.clients, options.workers), (10, 10, 10))
        with self.assertRaises(SystemExit):
            reproduce_scaled.options(["--out", "unused", "--workers", "0"])
        events = []
        with tempfile.TemporaryDirectory() as directory:
            args.out = Path(directory) / "batch"
            with patch.object(runner, "run", side_effect=lambda a: events.append(a.figure)), \
                 patch.object(analyze_network, "analyze", side_effect=lambda p: events.append(p.parent.name)), \
                 patch("experiments.retain_results.compact",
                       side_effect=lambda p, **kw: events.append("prune-" + p.parent.name)):
                batch = reproduce_scaled.run(args)
            self.assertEqual(events, ["6", "7", "figure6", "figure7",
                                      "prune-figure6", "prune-figure7"])
            self.assertEqual(batch["status"], "complete")

    def test_pool_diagnostics_use_absolute_consistent_axes_and_mark_missing_metrics(self):
        import matplotlib.pyplot as plt
        fields = ["policy", "scheduled_us", "dispatch_us", "server", "logical_client",
                  "pool_occupancy", "selected_probe_age_us", "selected_cache_age_us",
                  "selected_probe_uses", "pool_fallback", "pool_expired_total"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "client-0.log").write_text(
                "probes sent=3\nprobe_replies received=3 failed=0\n"
                "telemetry sent=0 received=0 failed=0\n")
            for policy in ("linear", "prequal", "least_loaded_cyclic", "wrr"):
                with (path / "client-0.csv").open("w") as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows([
                        dict(zip(fields, [policy, t, t, 0, 0, 16, 100 if policy in
                                          ("linear", "prequal") else -1, -1, 0, 0, 0]))
                        for t in (1000000, 2000000)
                    ])
                trial = {"path": str(path), "seed": 1, "warmup_s": 0, "phases": [
                    {"policy": policy, "load": .7, "start_s": 0, "end_s": 3}]}
                with patch.object(plt, "close"), patch.object(plt.Figure, "savefig"):
                    analyze_network.analyze_trial(trial, path, pool_size=16)
                    figure = plt.gcf()
                if policy in ("linear", "prequal"):
                    ax = figure.axes[2]
                    self.assertEqual(ax.get_ylim(), (0, 16.8))
                    self.assertEqual(list(ax.get_yticks()), [0, 4, 8, 12, 16])
                    self.assertFalse(ax.yaxis.get_major_formatter().get_useOffset())
                    self.assertEqual(figure.axes[3].get_ylim(), (0, 1))
                    self.assertEqual(figure.axes[4].get_ylim()[0], 0)
                else:
                    self.assertIn("not recorded" if policy == "wrr" else "no probe pool",
                                  figure.axes[2].texts[0].get_text())
                    self.assertTrue(figure.axes[1].texts)
                plt.close(figure)

    def test_wrr_diagnostics_plot_recorded_weights_and_used_report_age(self):
        import matplotlib.pyplot as plt
        rows = [{
            "policy": "wrr", "scheduled_us": str(t), "dispatch_us": str(t),
            "server": "0", "wrr_selected_weight": "1.5", "wrr_selected_weight_share": ".75",
            "wrr_weights_cv": ".5", "wrr_weight_report_age_us": "200000",
            "wrr_telemetry_age_us": "100000", "wrr_static_fallback": "0",
        } for t in (1000000, 2000000)]
        trial = {"seed": 1, "warmup_s": 0, "phases": [
            {"policy": "wrr", "load": .7, "start_s": 0, "end_s": 3}]}
        with tempfile.TemporaryDirectory() as directory:
            trial["path"] = directory
            path = Path(directory)
            (path / "client-0.log").write_text(
                "probes sent=0\nprobe_replies received=0 failed=0\n"
                "telemetry sent=10 received=10 failed=0\n")
            with (path / "client-0.csv").open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with patch.object(plt, "close"), patch.object(plt.Figure, "savefig"):
                result = analyze_network.analyze_trial(trial, path)
                figure = plt.gcf()
        self.assertEqual(list(figure.axes[2].lines[0].get_ydata()), [1.5, 1.5])
        self.assertEqual(list(figure.axes[3].lines[0].get_ydata()), [.5, .5])
        phase = result["phases"][0]
        self.assertTrue(phase["wrr_diagnostics_recorded"])
        self.assertEqual(phase["selected_age_p50_ms"], 200)
        self.assertEqual(phase["static_fallback_fraction"], 0)
        plt.close(figure)

    def test_compact_expiry_sort_preserves_client_boundaries_and_dispatch_ties(self):
        phase = analyze_network.DiagnosticPhase("prequal")
        observations = [(0, 2000000, 5), (1, 2100000, 12), (0, 1000000, 1),
                        (1, 1100000, 10), (0, 2000000, 3)]
        for client, dispatch, total in observations:
            phase.add({
                "scheduled_us": dispatch, "server": 0, "logical_client": client,
                "dispatch_us": dispatch, "pool_occupancy": 16, "pool_fallback": 0,
                "selected_probe_uses": 1, "pool_expired_total": total,
            })
        phase.add({  # unrouted (past deadline): counter reads 0 and must be ignored
            "scheduled_us": 3000000, "server": -1, "logical_client": 0,
            "dispatch_us": 1500000, "pool_occupancy": 0, "pool_fallback": 0,
            "selected_probe_uses": -1, "pool_expired_total": 0,
        })
        rows = phase.arrays()
        self.assertEqual(analyze_network.expiry_counts(rows), {2: 6})
        groups = analyze_network.second_groups(rows["scheduled_us"])
        self.assertEqual(list(groups[2]), [0, 1, 4])
        del rows
        phase.add({
            "scheduled_us": 3000000, "server": 0, "logical_client": 0,
            "dispatch_us": 3000000, "pool_occupancy": 16, "pool_fallback": 0,
            "pool_expired_total": 0,
        })
        with self.assertRaisesRegex(ValueError, "counter decreased"):
            analyze_network.expiry_counts(phase.arrays())

    def test_network_recovery_uses_fresh_output_and_streams_compressed_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trial_path = root / "ramp-r0"
            trial_path.mkdir()
            (trial_path / "client-0.log").write_text(
                "probes sent=3\nprobe_replies received=2 failed=1\n"
                "telemetry sent=4 received=4 failed=0\n")
            fields = ["policy", "scheduled_us", "server", "selected_cache_age_us"]
            with gzip.open(trial_path / "client-0.csv.gz", "wt", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(fields)
                writer.writerows([
                    ["random", 250000, 0, 9000000],  # Warmup is excluded.
                    ["random", 1750000, 0, 100000],
                    ["random", 750000, -1, -1],
                    ["random", 2750000, 1, 300000],
                ])
            manifest = {
                "status": "complete", "settings": {"pool_size": 16},
                "trials": [{
                    "path": str(trial_path), "seed": 201, "warmup_s": .5,
                    "server_starts_us": [0, 0, 0], "phases": [{
                        "policy": "random", "load": .7, "start_s": 0, "end_s": 3,
                    }],
                }],
            }
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest))
            old_output = root / "network-analysis"
            old_output.mkdir()
            sentinel = old_output / "partial.txt"
            sentinel.write_text("preserve previous output")
            with self.assertRaises(FileExistsError):
                analyze_network.analyze(path)
            with patch.object(analyze_network.plt.Figure, "savefig"):
                analyze_network.analyze(path, output=root / "recovered")
            report = json.loads((root / "recovered/ramp-r0/transport-pool-summary.json").read_text())
            phase = report["phases"][0]
            self.assertEqual(phase["requests"], 3)
            self.assertEqual(phase["routing_counts"], {"0": 1, "1": 1})
            self.assertEqual(phase["routing_mean_qps"], [.4, .4, 0])
            self.assertEqual(phase["routing_median_1s_qps"], [.5, 0, 0])
            self.assertEqual(phase["selected_age_p50_ms"], 200)
            self.assertEqual(phase["selected_age_p99_ms"], 298)
            self.assertEqual(report["lifetime_transport_counters"]["probe_failed"], 1)
            self.assertEqual(sentinel.read_text(), "preserve previous output")
            self.assertEqual(json.loads(path.read_text()), manifest)
            manifest["status"] = "failed"
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "completed measurements"):
                analyze_network.analyze(path, output=root / "incomplete")
            self.assertFalse((root / "incomplete").exists())

    def test_recorded_wrr_diagnostics_do_not_hide_missing_fields(self):
        phase = analyze_network.DiagnosticPhase("wrr")
        phase.add({"scheduled_us": 1, "server": 0, "wrr_selected_weight": 1})
        with self.assertRaisesRegex(ValueError, "missing fields"):
            phase.arrays()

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
                 "policy": "prequal", "load": .7, "seed": 201}, path / "decoded", query_events=True)
            self.assertEqual(result["decoded_unique_rpc_counts"],
                             {name: 1 for name in analyze_network.NAMES.values()})
            self.assertEqual(result["bad_frames"], 0)
            self.assertEqual(result["data_source"],
                             "Lua-decoded packet capture only; no client CSV metrics")
            self.assertIn(f"lua_script:{analyze_network.ROOT / 'metrics/prequal_rpc.lua'}",
                          result["decoder_command"])
            self.assertEqual(len(result["pcap_sha256"]), 64)
            with (path / "decoded.csv").open() as stream:
                self.assertEqual({row["backend"] for row in csv.DictReader(stream)}, {"0"})
            with (path / "decoded.queries.csv").open() as stream:
                queries = list(csv.DictReader(stream))
            self.assertEqual(len(queries), 1)
            self.assertEqual(queries[0]["backend"], "0")
            self.assertEqual(queries[0]["request_id"], "1")


if __name__ == "__main__":
    unittest.main()
