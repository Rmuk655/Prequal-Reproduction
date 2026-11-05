import csv
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from experiments import retain_results as retention


class RetentionTests(unittest.TestCase):
    def fixture(self, root, figure="7", status="complete"):
        trial = root / "trial"
        trial.mkdir()
        (trial / "client-0.csv").write_text("status,latency_us\n0,100\n" * 100)
        (trial / "server-0.csv").write_text("elapsed_us,cpu_us,rif\n0,0,0\n")
        (root / "figure7.png").write_bytes(b"existing chart")
        manifest = {"status": status, "figure": figure, "settings": {},
                    "trials": [{"path": str(trial), "repeat": 0,
                                "phases": [{"policy": "random", "load": .7}]}]}
        path = root / "manifest.json"
        path.write_text(json.dumps(manifest))
        with (root / "summary.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=["policy", "load", "repeat", "p99_us"])
            writer.writeheader()
            writer.writerow(dict(policy="random", load=.7, repeat=0, p99_us=100))
        return path, trial

    def test_summary_is_persisted_before_pruning_and_charts_are_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, trial = self.fixture(root)
            (trial / "server-0.log").touch()
            (trial / "client-0.log").write_text("CSV written\n")
            preview = retention.compact(path)
            self.assertEqual(preview["files_deleted"], 3)
            self.assertTrue((trial / "client-0.csv").exists())
            report = retention.compact(path, apply=True)
            self.assertGreater(report["bytes_reclaimed"], 0)
            self.assertEqual([p.name for p in trial.iterdir()], ["client-0.log"])
            bundle = json.loads((root / "figure7-summary-replot.json").read_text())
            self.assertEqual(bundle["summary"][0]["p99_us"], 100)
            self.assertEqual((root / "figure7.png").read_bytes(), b"existing chart")
            self.assertEqual(json.loads(path.read_text())["status"], "complete")
            self.assertEqual(retention.compact(path, apply=True)["files_deleted"], 0)

    def test_unfinished_or_unbundled_figure6_is_losslessly_preserved(self):
        for figure, status in (("6", "complete"), ("7", "failed")):
            with self.subTest(figure=figure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path, trial = self.fixture(root, figure, status)
                original = (trial / "client-0.csv").read_bytes()
                report = retention.compact(path, apply=True, compress_uncertified=True)
                self.assertEqual(report["files_deleted"], 0)
                self.assertEqual(report["files_compressed"], 1)
                self.assertEqual(gzip.decompress((trial / "client-0.csv.gz").read_bytes()), original)

    def test_summary_mismatch_prevents_pruning_and_outside_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "run"
            root.mkdir()
            path, trial = self.fixture(root)
            (root / "summary.csv").write_text("policy,load,repeat,p99_us\nrandom,0.9,0,100\n")
            self.assertEqual(retention.compact(path, apply=True)["files_deleted"], 0)
            self.assertTrue((trial / "client-0.csv").exists())
            outside = Path(directory) / "outside"
            outside.mkdir()
            m = json.loads(path.read_text())
            m["trials"][0]["path"] = str(outside)
            path.write_text(json.dumps(m))
            with self.assertRaisesRegex(ValueError, "outside"):
                retention.compact(path, apply=True)

    def test_figure6_requires_plot_inputs_for_every_trial_before_pruning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, trial = self.fixture(root, figure="6")
            manifest = json.loads(path.read_text())
            second = {**manifest["trials"][0], "repeat": 1}
            manifest["trials"].append(second)
            path.write_text(json.dumps(manifest))
            with (root / "summary.csv").open("a") as stream:
                stream.write("random,0.7,1,100\n")
            for index in (0, 1):
                (root / f"figure6-seed{index}-replot.json").write_text(json.dumps({
                    "version": 1, "manifest": manifest, "options": {"trial_index": index},
                    "latency_points": [{"p99_us": 100}], "cpu_points": [[.5, 50]],
                }))
                report = retention.compact(path)
                self.assertEqual(report["files_deleted"], 0 if index == 0 else 2)


if __name__ == "__main__":
    unittest.main()
