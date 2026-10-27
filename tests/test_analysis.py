import importlib.util
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    "analysis", Path(__file__).resolve().parents[1] / "metrics" / "analysis.py"
)
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


class AnalysisTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
