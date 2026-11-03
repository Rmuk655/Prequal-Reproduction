import importlib.util
import csv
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
                analysis.plot_figure7(rows, Path(directory))
                figure = plt.gcf()
        ax = figure.axes[0]
        self.assertEqual(ax.get_xlabel(), "Latency (ms)")
        self.assertEqual(ax.get_xlim(), (0, 1250))
        self.assertIn("2000", [text.get_text() for text in ax.texts])
        self.assertIn("TO", [text.get_text() for text in ax.texts])
        self.assertTrue(all(bar.get_width() <= 1250 for bar in ax.patches))
        plt.close(figure)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(plt, "close"):
                analysis.plot_figure7(rows, Path(directory), display_scale=8)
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
                    "backend_cpu_quota": .0769}
        records = [{"scheduled_us": "1000000", "latency_us": "1000", "status": "0"}]
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(analysis, "read_requests", return_value=records), \
                 patch.object(analysis, "cpu_samples", return_value=[(2.5, 100), (7.5, 360)]) as cpu, \
                 patch.object(analysis, "save_plot"), patch.object(plt, "close"):
                analysis.plot_figure6(manifest, Path(directory))
                figure = plt.gcf()
                self.assertTrue((Path(directory) / "figure6-cpu-windows.csv").is_file())
        cpu.assert_called_once_with(trial, .019225, window_s=5)
        self.assertEqual(figure.axes[2].get_ylim(), (0, 400))
        self.assertIn("1.9225% of one core", figure._suptitle.get_text())
        self.assertIn("5 s", figure.axes[3].get_ylabel())
        self.assertEqual(figure.axes[0].get_ylim()[1], 44000000)
        self.assertIn("8x", figure._suptitle.get_text())
        plt.close(figure)


if __name__ == "__main__":
    unittest.main()
