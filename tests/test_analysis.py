import importlib.util
import csv
import gzip
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "analysis", Path(__file__).resolve().parents[1] / "metrics" / "analysis.py"
)
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


class AnalysisTests(unittest.TestCase):
    def test_server_queue_metric_excludes_failed_requests(self):
        result = analysis.aggregate([
            {"status": "0", "latency_us": "100", "server_latency_us": "80", "service_time_us": "30"},
            {"status": "2", "latency_us": "5000000", "server_latency_us": "0", "service_time_us": "0"},
        ], 1)
        self.assertEqual(result["successful_mean_queue_us"], 50)
        self.assertEqual(result["timeouts"], 1)

    def test_horizontal_chart_preserves_finite_values_beyond_display_limit(self):
        import matplotlib.pyplot as plt
        rows = []
        for load in (.7, .9):
            for policy in analysis.POLICIES:
                rows.append({
                    "policy": policy, "load": load, "p90_us": 100000, "p99_us": 2000000,
                    "p90_timeout": False, "p90_censored": False,
                    "p99_timeout": policy == "random", "p99_censored": policy == "random",
                })
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory), reference_time=False,
                                      display_limit_ms=1250)
                figure = plt.gcf()
                bundle = Path(directory) / "figure7-replot.json"
                saved = json.loads(bundle.read_text())
                self.assertEqual(saved["options"]["display_limit_ms"], 1250)
                self.assertEqual(saved["summary"], rows)
                replay = Path(directory) / "replay"
                analysis.replot_saved(bundle, replay)
                self.assertEqual((Path(directory) / "figure7.png").read_bytes(),
                                 (replay / "figure7.png").read_bytes())
                auto_replay = Path(directory) / "auto-replay"
                analysis.replot_saved(bundle, auto_replay, figure7_max_ms=None)
                self.assertIsNone(json.loads(
                    (auto_replay / "figure7-replot.json").read_text()
                )["options"]["display_limit_ms"])
        ax = figure.axes[0]
        self.assertEqual(figure.axes[-1].get_xlabel(), "Latency (ms)")
        self.assertEqual(ax.get_xlim(), (0, 1250))
        self.assertIn("2000>", [text.get_text() for text in ax.texts])
        self.assertIn("TO", [text.get_text() for text in ax.texts])
        self.assertTrue(all(bar.get_width() <= 1250 for bar in ax.patches))
        plt.close(figure)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory), display_scale=8,
                                      reference_time=False, display_limit_ms=10000)
                scaled = plt.gcf()
        self.assertEqual(scaled.axes[0].get_xlim(), (0, 10000))
        self.assertIn("2000", [text.get_text() for text in scaled.axes[0].texts])
        plt.close(scaled)

    def test_timeouts_are_not_removed_from_tail(self):
        rows = [{"status": "0", "latency_us": "100"}] * 98 + [
            {"status": "2", "latency_us": "5000100"},
            {"status": "3", "latency_us": "0"},
        ]
        result = analysis.aggregate(rows, 2)
        self.assertEqual(result["p90_us"], 100)
        self.assertEqual(result["p99_us"], 5_000_000)
        self.assertTrue(result["p99_censored"])
        self.assertEqual(result["errors_per_s"], 1)

    def test_figure7_export_keeps_both_loads_caption_and_per_policy_failure_counts(self):
        import matplotlib.pyplot as plt
        for mixed_errors in (False, True):
            with self.subTest(mixed_errors=mixed_errors), tempfile.TemporaryDirectory() as directory:
                rows = []
                for load in (.7, .9):
                    for policy in analysis.POLICIES:
                        failures = {"round_robin": 408, "random": 269, "wrr": 219}.get(policy, 0)
                        failures = failures if load == .9 else 0
                        rows.append({
                            "policy": policy, "load": load, "failures": failures,
                            "timeouts": failures - (1 if mixed_errors and policy == "random"
                                                   and load == .9 else 0),
                            "p90_us": 100000, "p99_us": 6000000 if failures else 500000,
                            "p90_timeout": False, "p90_censored": False,
                            "p99_timeout": False, "p99_censored": False,
                        })
                with patch.object(plt, "close"):
                    analysis.plot_figure7(rows, Path(directory), display_scale=2,
                                          display_limit_ms=2000, deadline_us=10_000_000)
                    figure = plt.gcf()
                self.assertEqual([ax.get_title() for ax in figure.axes], ["70% load", "90% load"])
                kind = "failures" if mixed_errors else "timeouts"
                names = [tick.get_text() for tick in figure.axes[1].get_yticklabels()]
                for policy, count in (("RoundRobin", 408), ("Random", 269), ("WeightedRR", 219)):
                    self.assertIn(f"{policy}\n{count} {kind}", names)
                self.assertIn("Prequal", names)
                self.assertFalse(any("\n0 " in name for name in names))
                self.assertFalse(any("\n" in tick.get_text()
                                     for tick in figure.axes[0].get_yticklabels()))
                self.assertEqual(len(figure.legends), 1)
                self.assertTrue(all(ax.get_legend() is None for ax in figure.axes))
                caption = figure.texts[-1]
                self.assertIn("Bars exceeding 2 s are truncated", caption.get_text())
                self.assertIn("5 s (reference time)", caption.get_text())
                self.assertEqual("other request errors" in caption.get_text(), mixed_errors)
                figure.canvas.draw()
                renderer = figure.canvas.get_renderer()
                caption_bounds = caption.get_window_extent(renderer)
                self.assertGreaterEqual(caption_bounds.x0, 0)
                self.assertLessEqual(caption_bounds.x1, figure.bbox.x1)
                self.assertGreaterEqual(caption_bounds.y0, 0)
                self.assertLess(caption_bounds.y1,
                                figure.axes[-1].xaxis.label.get_window_extent(renderer).y0)
                for ax in figure.axes:
                    self.assertGreaterEqual(ax.get_window_extent(renderer).y0, 0)
                    self.assertLessEqual(ax.title.get_window_extent(renderer).y1, figure.bbox.y1)
                legend_bounds = figure.legends[0].get_window_extent(renderer)
                self.assertGreater(legend_bounds.y0,
                                   figure.axes[0].title.get_window_extent(renderer).y1)
                self.assertLess(legend_bounds.y1, figure._suptitle.get_window_extent(renderer).y0)
                self.assertTrue((Path(directory) / "figure7.png").is_file())
                self.assertFalse((Path(directory) / "figure7.png.tmp").exists())
                plt.close(figure)

    def test_reference_chart_scales_values_and_keeps_labels_separate(self):
        import matplotlib.pyplot as plt
        rows = [{
            "policy": policy, "load": load, "p90_us": 144000, "p99_us": 576000,
            "p90_timeout": False, "p90_censored": False,
            "p99_timeout": False, "p99_censored": False,
        } for load in (.7, .9) for policy in analysis.POLICIES]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory), display_scale=14.4,
                                      reference_time=True,
                                      label="Archived calibration\nScaling UNVALIDATED\nTime-scaled variant")
                figure = plt.gcf()
        ax = figure.axes[0]
        self.assertEqual(ax.get_xlim(), (0, 100))
        self.assertEqual(figure._suptitle.get_text(), "Figure 7")
        self.assertIn("reference time", figure.axes[-1].get_xlabel())
        self.assertEqual({text.get_text() for text in ax.texts}, {"10", "40"})
        self.assertAlmostEqual(ax.patches[0].get_width(), 40)
        figure.canvas.draw()
        bounds = [text.get_window_extent(figure.canvas.get_renderer()) for text in ax.texts]
        self.assertFalse(any(a.overlaps(b) for i, a in enumerate(bounds) for b in bounds[i + 1:]))
        plt.close(figure)

    def test_auto_axis_includes_largest_seed_tail_in_displayed_units(self):
        import matplotlib.pyplot as plt
        rows = [{
            "policy": policy, "load": load, "p90_us": 700000,
            "p99_us": 3400000 if seed == 0 else 6000000,
            "p90_timeout": False, "p90_censored": False,
            "p99_timeout": False, "p99_censored": False,
        } for load in (.7, .9) for policy in analysis.POLICIES for seed in (0, 1)]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory), display_scale=2, display_limit_ms=None)
                figure = plt.gcf()
        for ax in figure.axes:
            self.assertAlmostEqual(ax.get_xlim()[1], 3300)
            self.assertTrue(all(bar.get_width() < 3300 for bar in ax.patches))
            self.assertFalse(any(">" in text.get_text() for text in ax.texts))
            self.assertEqual(max(max(line.get_xdata()) for line in ax.lines), 3000)
            self.assertEqual(list(ax.collections[0].get_offsets()[:, 0]), [1700, 3000])
            self.assertEqual(ax.lines[0].get_marker(), "|")
        plt.close(figure)

    def test_default_focus_ignores_simple_baseline_tails_but_retains_their_labels(self):
        import matplotlib.pyplot as plt
        simple = {"random", "round_robin", "wrr"}
        rows = [{
            "policy": policy, "load": load,
            "p90_us": 1000000 if policy in simple else 100000,
            "p99_us": 6000000 if policy in simple else 500000,
            "p90_timeout": False, "p90_censored": False,
            "p99_timeout": False, "p99_censored": False,
        } for load in (.7, .9) for policy in analysis.POLICIES]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory))
                figure = plt.gcf()
        for ax in figure.axes:
            self.assertAlmostEqual(ax.get_xlim()[1], 1000)
            self.assertIn("6000>", [text.get_text() for text in ax.texts])
            self.assertIn("500", [text.get_text() for text in ax.texts])
            self.assertEqual(ax.patches[0].get_width(), 1000)
        plt.close(figure)

    def test_focus_axis_adapts_to_focused_seed_tails_and_display_units(self):
        import matplotlib.pyplot as plt
        for reference_time, tail_ms, expected in (
            (True, 655, 2000), (True, 120, 500), (True, 1800, 5000),
            (False, 655, 5000),
        ):
            with self.subTest(reference_time=reference_time, tail_ms=tail_ms):
                rows = [{
                    "policy": policy, "load": load,
                    "p90_us": 50000,
                    "p99_us": (100_000_000 if policy in {"random", "round_robin", "wrr"}
                               else tail_ms * 2000 if policy == "least_loaded_random" and seed == 1
                               else tail_ms * 1000),
                    "p90_timeout": False, "p90_censored": False,
                    "p99_timeout": False, "p99_censored": False,
                } for load in (.7, .9)
                  for policy in (*analysis.POLICIES, "least_loaded_random")
                  for seed in (0, 1)]
                with tempfile.TemporaryDirectory() as directory:
                    with patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                        analysis.plot_figure7(rows, Path(directory), display_scale=2,
                                              reference_time=reference_time)
                        figure = plt.gcf()
                for ax in figure.axes:
                    self.assertEqual(ax.get_xlim()[1], expected)
                    self.assertIn(">", "".join(text.get_text() for text in ax.texts))
                    self.assertLess(max(ax.lines[-1].get_xdata()), expected)
                plt.close(figure)

    def test_figure7_replots_from_manifest_and_csv_without_raw_files(self):
        rows = [{
            "policy": policy, "load": load, "repeat": 0, "p90_us": 700000, "p99_us": 3400000,
            "p90_timeout": False, "p90_censored": False,
            "p99_timeout": False, "p99_censored": False,
        } for load in (.7, .9) for policy in analysis.POLICIES]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = {
                "figure": "7", "status": "complete", "settings": {},
                "timing": {"factor": 1.1}, "packing_preflight": {"status": "skipped"},
                "trials": [{"repeat": 0, "path": str(root / "absent-raw"),
                            "phases": [{"policy": row["policy"], "load": row["load"]}]}
                           for row in rows],
            }
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest))
            with (root / "summary.csv").open("w") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with patch.object(analysis, "save_plot"):
                analysis.replot_saved(path, root / "redraw", figure7_max_ms=None)
            saved = json.loads((root / "redraw/figure7-replot.json").read_text())
            self.assertEqual(saved["options"]["display_scale"], 1.1)
            self.assertIsNone(saved["options"]["display_limit_ms"])
            self.assertEqual(saved["summary"][0]["p99_us"], 3400000)
            self.assertIn("Scaling UNVALIDATED", saved["options"]["label"])

    def test_figure7_defaults_show_tie_controls_and_seed_ranges(self):
        import matplotlib.pyplot as plt
        policies = [p for p in analysis.POLICIES if p not in {
            "least_loaded", "least_loaded_cyclic", "least_loaded_random"}] + [
            "least_loaded_cyclic", "least_loaded_random"]
        rows = [{
            "policy": policy, "load": load, "p90_us": 144000, "p99_us": tail,
            "p90_timeout": False, "p90_censored": False,
            "p99_timeout": False, "p99_censored": False,
        } for load in (.7, .9) for policy in policies for tail in (288000, 576000)]
        manifest = {"figure": "7", "settings": {}, "timing": {"factor": 14.4},
                    "deadline_us": 72000000, "trials": [{}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with patch.object(analysis, "summarize_trial", return_value=rows), \
                 patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.analyze(path)
                figure = plt.gcf()
        self.assertEqual(len(figure.axes), 2)
        for ax in figure.axes:
            self.assertEqual(ax.get_xlim(), (0, 100))
            self.assertEqual(list(ax.lines[0].get_xdata()), [20, 40])
            names = [tick.get_text() for tick in ax.get_yticklabels()]
            self.assertIn("LL-random", names)
            self.assertIn("LL-cyclic", names)
            self.assertNotIn("LeastLoaded", names)
            self.assertAlmostEqual(ax.patches[0].get_width(), 30)
        self.assertIn("reference time", figure.axes[-1].get_xlabel())
        plt.close(figure)

    def test_latency_windows_align_phases_and_average_quantiles_not_requests(self):
        phases = [
            {"start_s": 0, "end_s": 2.5, "policy": "wrr", "load": .7},
            {"start_s": 2.5, "end_s": 4.5, "policy": "prequal", "load": .7},
        ]
        def record(time, latency, policy="wrr", status="0"):
            return {"scheduled_us": str(int(time * 1e6)), "latency_us": str(latency),
                    "policy": policy, "status": status}
        records = {
            "a": [record(0, 100), record(1, 900), record(2.25, 100, status="2"),
                  record(2.5, 200, "prequal")],
            "b": [record(0, 500), record(2.25, 300), record(2.5, 400, "prequal")],
        }
        manifest = {"trials": [{"path": p, "phases": phases} for p in records],
                    "deadline_us": 1000}
        with patch.object(analysis, "iter_requests", side_effect=lambda path: iter(records[path])):
            points = analysis.figure6_latency_windows(manifest, [0, 1], 2)
        self.assertEqual([(p["start_s"], p["end_s"]) for p in points],
                         [(0, 2), (2, 2.5), (2.5, 4.5)])
        self.assertEqual(points[0]["p50_us"], 300)
        self.assertEqual(points[0]["p99_us"], 700)
        self.assertEqual(points[0]["p99_us_min"], 500)
        self.assertEqual(points[0]["p99_us_max"], 900)
        self.assertEqual(points[0]["requests"], 3)
        self.assertEqual(points[1]["errors_per_s"], 1)
        self.assertTrue(points[1]["p99_timeout"])
        self.assertEqual(points[2]["policy"], "prequal")

    def test_latency_windows_reject_invalid_width_or_missing_seed_windows(self):
        manifest = {"trials": [{"path": p, "phases": [
            {"start_s": 0, "end_s": 2, "policy": "wrr", "load": .7},
        ]} for p in ("a", "b")], "deadline_us": 1000}
        for width in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                analysis.figure6_latency_windows(manifest, [0, 1], width)
        record = {"scheduled_us": "0", "latency_us": "100", "status": "0"}
        with patch.object(analysis, "iter_requests", side_effect=[iter([record]), iter([])]):
            with self.assertRaisesRegex(ValueError, "same latency windows"):
                analysis.figure6_latency_windows(manifest, [0, 1], 1)

    def test_non_timeout_failure_is_not_labelled_timeout(self):
        result = analysis.aggregate([{"status": "1", "latency_us": "100"}], 1)
        self.assertTrue(result["p99_censored"])
        self.assertFalse(result["p99_timeout"])

    def test_finite_latency_beyond_plot_limit_is_not_timeout(self):
        result = analysis.aggregate([{"status": "0", "latency_us": "2000000"}], 1)
        self.assertEqual(result["p99_us"], 2_000_000)
        self.assertFalse(result["p99_censored"])

    def test_empty_measurement_is_an_error(self):
        with self.assertRaises(ValueError):
            analysis.aggregate([], 1)

    def test_header_only_client_stream_is_valid_when_aggregate_has_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "client-0.csv"
            active = Path(directory) / "client-1.csv"
            header = "scheduled_us,policy,status,latency_us\n"
            empty.write_text(header)
            active.write_text(header + "100000,wrr,0,250\n")
            records = analysis.read_requests(directory)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["latency_us"], "250")

    def test_all_header_only_client_streams_remain_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            for i in range(3):
                (Path(directory) / f"client-{i}.csv").write_text(
                    "scheduled_us,policy,status,latency_us\n"
                )
            with self.assertRaisesRegex(ValueError, "no requests across client CSVs"):
                analysis.read_requests(directory)

    def test_request_reader_rejects_truncation_and_malformed_rows_anywhere(self):
        header = "scheduled_us,policy,status,latency_us\n"
        for contents, error in (
            (header + "1,wrr,0,20", "no trailing newline"),
            (header + "1,wrr,0\n2,wrr,0,30\n", "wrong column count"),
            (header + "1,wrr,0,20,extra\n2,wrr,0,30\n", "wrong column count"),
            (header + '1,"wrr,0,20\n', "malformed client CSV"),
            ("", "no header"),
            ("scheduled_us,policy,policy\n1,wrr,wrr\n", "invalid header"),
        ):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "client-0.csv"
                path.write_text(contents)
                with self.assertRaisesRegex(ValueError, error):
                    analysis.read_requests(directory)

    def test_request_reader_rejects_unfinished_atomic_writes_even_with_valid_final_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "client-0.csv").write_text(
                "scheduled_us,policy,status,latency_us\n1,wrr,0,20\n")
            (path / "client-1.csv.tmp").write_text("scheduled_us,policy\n1,wrr")
            with self.assertRaisesRegex(ValueError, "unfinished client CSV writes"):
                analysis.read_requests(directory)

    def test_compressed_requests_preserve_values_and_strict_validation(self):
        header = "scheduled_us,policy,status,latency_us\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client-0.csv.gz"
            with gzip.open(path, "wt") as stream:
                stream.write(header + "1,wrr,0,20\n")
            self.assertEqual(list(analysis.iter_requests(directory)), [
                {"scheduled_us": "1", "policy": "wrr", "status": "0", "latency_us": "20"},
            ])
            (Path(directory) / "client-0.csv").write_text(header + "1,wrr,0,20\n")
            with self.assertRaisesRegex(ValueError, "duplicate plain/compressed"):
                list(analysis.iter_requests(directory))
        for contents, error in (
            (header + "1,wrr,0,20", "no trailing newline"),
            (header + "1,wrr,0\n", "wrong column count"),
        ):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                with gzip.open(Path(directory) / "client-0.csv.gz", "wt") as stream:
                    stream.write(contents)
                with self.assertRaisesRegex(ValueError, error):
                    list(analysis.iter_requests(directory))

    def test_compact_samples_match_original_exact_statistics_for_one_pass_input(self):
        rows = [{
            "status": str(i % 4), "latency_us": str((i * 13.25) % 1200),
            "scheduled_us": str(i * 1000), "dispatch_us": str(i * 1000 + 2**53 + i % 17),
            "server_latency_us": str(i * .75), "service_time_us": str(i * .25),
        } for i in range(1001)]
        failures = sum(int(r["status"]) != 0 for r in rows)
        timeouts = sum(int(r["status"]) == 2 for r in rows)
        expected = {
            "requests": len(rows), "failures": failures, "timeouts": timeouts,
            "dropped": sum(int(r["status"]) == 3 for r in rows),
            "errors_per_s": failures / 3,
            "dispatch_delay_p99_us": analysis.percentile(
                [int(r["dispatch_us"]) - int(r["scheduled_us"]) for r in rows], .99),
        }
        queue = [float(r["server_latency_us"]) - float(r["service_time_us"])
                 for r in rows if r["status"] == "0"]
        expected["successful_mean_queue_us"] = sum(queue) / len(queue)
        values = [min(float(r["latency_us"]), 1000) if r["status"] == "0" else 1000
                  for r in rows]
        for name, q in analysis.QUANTILES.items():
            expected[name + "_us"] = analysis.percentile(values, q)
            expected[name + "_censored"] = math.ceil(q * len(rows)) > len(rows) - failures
            expected[name + "_timeout"] = math.ceil(q * len(rows)) > len(rows) - timeouts
        self.assertEqual(analysis.aggregate(iter(rows), 3, 1000), expected)

    def test_regenerate_after_analysis_failure_and_replot_without_raw_files(self):
        phases = [
            {"start_s": 0, "end_s": 2, "policy": "wrr", "load": .7},
            {"start_s": 2, "end_s": 4, "policy": "prequal", "load": .7},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trials = []
            for repeat in range(2):
                trial_path = root / f"ramp-r{repeat}"
                trial_path.mkdir()
                (trial_path / "client-0.csv").write_text(
                    "scheduled_us,policy,status,latency_us,dispatch_us\n"
                    "0,wrr,0,10,5\n500000,wrr,0,20,500001\n"
                    "1500000,wrr,2,5000000,1500002\n"
                    "2000000,prequal,0,30,2000005\n2500000,prequal,0,40,2500001\n"
                    "3500000,prequal,0,50,3500002\n"
                )
                (trial_path / "server-0.csv").write_text(
                    "elapsed_us,cpu_us\n0,0\n1000000,250000\n2000000,500000\n"
                    "3000000,750000\n4000000,1000000\n"
                )
                trials.append({
                    "path": str(trial_path), "phases": phases, "warmup_s": .5,
                    "repeat": repeat, "seed": 201 + repeat,
                    "server_starts_us": [0], "start_us": 0,
                })
            manifest = {
                "figure": "6", "status": "failed", "error": "analysis was killed",
                "settings": {"allocation": .25, "repeats": 2, "clients": 100,
                             "client_processes": 1},
                "deadline_us": 5000000, "trials": trials,
            }
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest))
            output = root / "recovered"
            with patch.object(analysis, "read_requests", side_effect=AssertionError("not streaming")):
                summary = analysis.analyze(path, output=output, cpu_window_s=1)
            self.assertEqual([r["requests"] for r in summary], [2, 2, 2, 2])
            self.assertEqual(summary[0]["p99_us"], 5000000)
            self.assertEqual(json.loads(path.read_text()), manifest)
            redraw = root / "redraw"
            with patch.object(analysis, "iter_requests", side_effect=AssertionError("raw read")), \
                 patch.object(analysis, "cpu_samples", side_effect=AssertionError("raw read")):
                analysis.replot_figure6(output / "figure6-replot.json", redraw)
            for name in ("figure6-latency-windows.csv", "figure6-cpu-windows.csv",
                         "figure6-plot-settings.json"):
                self.assertEqual((output / name).read_text(), (redraw / name).read_text())
            self.assertTrue((redraw / "figure6.png").is_file())
            self.assertEqual((output / "figure6.png").read_bytes(),
                             (redraw / "figure6.png").read_bytes())
            manifest["settings"]["client_processes"] = 2
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "missing=.*client-1.csv"):
                analysis.analyze(path, output=root / "missing-client")
            manifest["trials"].pop()
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "1 of 2 trials"):
                analysis.analyze(path, output=root / "incomplete")
            self.assertFalse((root / "incomplete").exists())

    def test_phase_uses_dispatch_policy_not_reply_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "client-0.csv"
            with path.open("w") as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=["scheduled_us", "policy", "status", "latency_us"]
                )
                writer.writeheader()
                writer.writerows([
                    {"scheduled_us": 100000, "policy": "wrr", "status": 0, "latency_us": 10},
                    {"scheduled_us": 750000, "policy": "wrr", "status": 0, "latency_us": 2000000},
                    {"scheduled_us": 1750000, "policy": "prequal", "status": 0, "latency_us": 20},
                ])
            rows = analysis.summarize_trial({
                "path": directory, "warmup_s": .5, "repeat": 0,
                "phases": [
                    {"start_s": 0, "end_s": 1, "policy": "wrr", "load": 1.03},
                    {"start_s": 1, "end_s": 2, "policy": "prequal", "load": 1.03},
                ],
            }, 5000000)
            self.assertEqual([row["requests"] for row in rows], [1, 1])
            self.assertEqual(rows[0]["p99_us"], 2000000)
            self.assertEqual(rows[1]["p99_us"], 20)

    def test_cpu_uses_cumulative_differences_and_shared_start(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "server-0.csv"
            path.write_text("elapsed_us,cpu_us\n250000,20000\n500000,70000\n")
            samples = analysis.cpu_samples({
                "path": directory, "start_us": 1000000, "server_starts_us": [750000],
            }, .25)
            self.assertEqual(samples, [(.25, 80)])

    def test_cpu_windows_preserve_work_and_use_each_shared_backends_allocation(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "server-0.csv").write_text(
                "elapsed_us,cpu_us\n0,0\n4990000,0\n5000000,125000\n10000000,250000\n"
            )
            trial = {"path": directory, "start_us": 0, "server_starts_us": [0],
                     "phases": [{"end_s": 10}]}
            raw = analysis.cpu_samples(trial, .025)
            self.assertGreater(max(u for _, u in raw), 10000)
            self.assertEqual(analysis.cpu_samples(trial, .025, window_s=5),
                             [(2.5, 100), (7.5, 100)])

    def test_cpu_windows_exclude_uncovered_edges_and_interpolate_counters(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "server-0.csv").write_text(
                "elapsed_us,cpu_us\n250000,20000\n500000,70000\n1500000,120000\n2500000,170000\n"
            )
            trial = {"path": directory, "start_us": 0, "server_starts_us": [0],
                     "phases": [{"end_s": 2}]}
            self.assertEqual(analysis.cpu_samples(trial, .25, window_s=1), [(1.5, 20)])

    def test_shared_cpu_plot_labels_normalization_and_keeps_real_range(self):
        import matplotlib.pyplot as plt
        trial = {"path": "unused", "phases": [
            {"start_s": 0, "end_s": 5, "policy": "wrr", "load": .25},
            {"start_s": 5, "end_s": 10, "policy": "prequal", "load": .25},
        ]}
        manifest = {"trials": [trial], "deadline_us": 40000000, "timing": {"factor": 8},
                    "settings": {"allocation": .019225, "servers_per_core": 13},
                    "backend_cpu_quota": .0769, "packing_preflight": {"status": "skipped"}}
        records = [{"scheduled_us": "1000000", "latency_us": "1000", "status": "0"}]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "iter_requests", return_value=records), \
                 patch.object(analysis, "cpu_samples", return_value=[(2.5, 100), (7.5, 360)]) as cpu, \
                 patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure6(manifest, Path(directory))
                figure = plt.gcf()
                self.assertTrue((Path(directory) / "figure6-cpu-windows.csv").is_file())
        cpu.assert_called_once_with(trial, .019225, window_s=1)
        self.assertEqual(figure.axes[2].get_ylim(), (0, 400))
        self.assertIn("1.9225% of one core", figure._suptitle.get_text())
        self.assertIn("1 s", figure.axes[3].get_ylabel())
        self.assertEqual(figure.axes[0].get_ylim()[1], 44000000)
        self.assertIn("8x", figure._suptitle.get_text())
        self.assertIn("Scaling UNVALIDATED", figure._suptitle.get_text())
        plt.close(figure)

    def test_combined_reference_plot_scales_time_latency_and_error_rate(self):
        import matplotlib.pyplot as plt
        phases = [{"start_s": 0, "end_s": 40, "policy": "wrr", "load": .7}]
        manifest = {
            "trials": [{"path": p, "phases": phases} for p in ("a", "b")],
            "deadline_us": 40000000, "timing": {"factor": 8},
            "settings": {"allocation": .25},
        }
        records = [{"scheduled_us": "1000000", "latency_us": "1000", "status": "0"},
                   {"scheduled_us": "2000000", "latency_us": "40000000", "status": "2"}]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "iter_requests", return_value=records), \
                 patch.object(analysis, "cpu_samples", return_value=[(20, 100)]) as cpu, \
                 patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure6(manifest, Path(directory), combine_seeds=True,
                                      latency_window_s=8, reference_time=True, cpu_window_s=40)
                figure = plt.gcf()
                with (Path(directory) / "figure6-latency-windows.csv").open() as stream:
                    windows = list(csv.DictReader(stream))
        self.assertEqual(list(figure.axes[0].lines[0].get_xdata()), [.5])
        self.assertEqual(cpu.call_count, 2)
        for call in cpu.call_args_list:
            self.assertEqual(call.kwargs["window_s"], 40)
        self.assertIn("40 s wall-clock", figure.axes[3].get_ylabel())
        self.assertEqual(list(figure.axes[0].lines[0].get_ydata()), [125])
        self.assertEqual(list(figure.axes[1].lines[0].get_ydata()), [1])
        self.assertEqual(figure.axes[0].get_xlim(), (0, 5))
        self.assertIn("mean of 2 seeds", figure._suptitle.get_text())
        self.assertEqual(float(windows[0]["p50_us"]), 1000)
        self.assertEqual(windows[0]["p99_timeout"], "True")
        plt.close(figure)

    def test_figure6_defaults_follow_each_fleets_scale_and_preserve_lead_ins(self):
        import matplotlib.pyplot as plt
        for servers, factor in ((10, 1), (50, 3.5), (100, 14.28084061371768)):
            with self.subTest(servers=servers), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                phases = [
                    {"start_s": i * 30 * factor, "end_s": (i + 1) * 30 * factor,
                     "policy": policy, "load": load}
                    for i, (policy, load) in enumerate(
                        (("wrr", .25), ("prequal", .25), ("wrr", .5), ("prequal", .5)))
                ]
                manifest = {
                    "figure": "6", "trials": [
                        {"path": str(root / str(seed)), "phases": phases, "seed": seed}
                        for seed in (201, 202)
                    ],
                    "deadline_us": 5_000_000 * factor, "timing": {"factor": factor},
                    "settings": {"allocation": .25, "servers": servers},
                }
                path = root / "manifest.json"
                path.write_text(json.dumps(manifest))
                records = [
                    {"scheduled_us": str(round((p["start_s"] + .5 * factor) * 1e6)),
                     "latency_us": str(1000 * factor), "policy": p["policy"], "status": "0"}
                    for p in phases
                ]
                samples = [((62.5 + i * 5) * factor, 50) for i in range(12)]
                with patch.object(analysis, "summarize_trial", return_value=[{"policy": "wrr"}]), \
                     patch.object(analysis, "iter_requests", return_value=records), \
                     patch.object(analysis, "cpu_samples", return_value=samples) as cpu, \
                     patch.object(analysis, "save_plot") as save, patch.object(plt, "close"):
                    analysis.analyze(path)
                    figure = plt.gcf()
                settings = json.loads((root / "figure6-plot-settings.json").read_text())
                self.assertEqual(settings["omitted_loads"], [.25])
                self.assertEqual(settings["latency_window_wall_s"], factor)
                self.assertEqual(settings["cpu_window_wall_s"], factor)
                self.assertEqual(settings["display_start_wall_s"], 60 * factor)
                self.assertTrue(settings["combine_seeds"])
                self.assertTrue(settings["reference_time"])
                self.assertEqual(cpu.call_count, 2)
                for call in cpu.call_args_list:
                    self.assertEqual(call.kwargs["window_s"], factor)
                self.assertEqual(save.call_count, 1)
                self.assertEqual(figure.axes[0].get_xlim(), (0, 60))
                self.assertEqual(list(figure.axes[0].lines[0].get_ydata()), [1000, 1000])
                self.assertEqual(figure.axes[0].get_yscale(), "log")
                self.assertIn("mean of 2 seeds", figure._suptitle.get_text())
                self.assertNotIn("25%", [text.get_text() for text in figure.axes[0].texts])
                self.assertEqual(json.loads(path.read_text()), manifest)
                plt.close(figure)

    def test_figure6_explicit_plot_overrides_retain_full_wall_clock_view(self):
        manifest = {
            "figure": "6", "settings": {}, "timing": {"factor": 8}, "deadline_us": 40000000,
            "trials": [{"path": "unused", "seed": 201, "phases": [
                {"start_s": 0, "end_s": 80, "policy": "wrr", "load": .25},
                {"start_s": 80, "end_s": 160, "policy": "prequal", "load": .5},
            ]}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(manifest))
            with patch.object(analysis, "summarize_trial", return_value=[{"policy": "wrr"}]), \
                 patch.object(analysis, "plot_figure6") as plot:
                analysis.analyze(path, combine_seeds=False, reference_time=False,
                                 latency_window_s=2, cpu_window_s=10, minimum_load=0)
        plot.assert_called_once_with(manifest, path.parent, combine_seeds=False,
                                     latency_window_s=2, reference_time=False,
                                     cpu_window_s=10, minimum_load=0, smooth_windows=1)


if __name__ == "__main__":
    unittest.main()
