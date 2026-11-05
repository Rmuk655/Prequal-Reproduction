import csv
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from experiments import workload_preflight


class WorkloadPreflightTests(unittest.TestCase):
    def test_occupancy_includes_warmup_crossings_but_excludes_dropped_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [
                {"scheduled_us": 250000, "dispatch_us": 250000, "latency_us": 1000000,
                 "status": 0, "server_latency_us": 1000000, "service_time_us": 100000,
                 "local_rif": 0, "minimum_ties": 10},
                {"scheduled_us": 750000, "dispatch_us": 750000, "latency_us": 500000,
                 "status": 0, "server_latency_us": 500000, "service_time_us": 100000,
                 "local_rif": 0, "minimum_ties": 2},
                {"scheduled_us": 1750000, "dispatch_us": 1750000, "latency_us": 750000,
                 "status": 0, "server_latency_us": 750000, "service_time_us": 200000,
                 "local_rif": 1, "minimum_ties": 1},
                {"scheduled_us": 1500000, "dispatch_us": 0, "latency_us": 0,
                 "status": 3, "server_latency_us": 0, "service_time_us": 0,
                 "local_rif": -1, "minimum_ties": 0},
            ]
            for row in rows:
                row["policy"] = "least_loaded_random"
                row["selected_probe_age_us"] = 10000 if row["status"] == 0 else -1
            with gzip.open(root / "client-0.csv.gz", "wt", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            (root / "server-0.csv").write_text(
                "elapsed_us,cpu_us,rif,available\n"
                "0,0,2,.25\n1000000,250000,2,.25\n2000000,500000,0,1\n"
            )
            manifest = {
                "status": "complete", "settings": {
                    "servers": 1, "clients": 2, "client_processes": 1,
                    "workers": 1, "allocation": .25,
                    "antagonist_on_ms": 2000, "antagonist_off_ms": 8000,
                },
                "timing": {"factor": 2}, "deadline_us": 1000000,
                "calibration": {"calibrated_expected_cpu_us": 25000},
                "antagonist_on_capacity": .25,
                "trials": [{
                    "path": str(root), "seed": 201, "warmup_s": .5, "start_us": 0,
                    "server_starts_us": [0], "phases": [{
                        "start_s": 0, "end_s": 2, "policy": "least_loaded_random", "load": .7,
                    }],
                }],
            }
            path = root / "manifest.json"
            path.write_text(json.dumps(manifest))
            report = workload_preflight.assess(path)
            row = report["phases"][0]
            self.assertEqual(row["requests"], 3)
            self.assertEqual(row["failures"], 1)
            self.assertEqual(row["mean_client_outstanding"], .5)
            self.assertEqual(row["mean_server_rif_sampled"], 2)
            self.assertEqual(row["work_cpu_in_allocations"], 1)
            self.assertEqual(row["antagonist_on_fraction"], 1)
            self.assertEqual(row["lambda_mean_server_response"], 1.25)
            self.assertEqual(row["p50_reference_ms"], 375)
            self.assertEqual(row["selected_local_zero_fraction"], .5)
            self.assertEqual(row["minimum_tie_fraction"], .5)
            self.assertEqual(row["mean_minimum_ties"], 1.5)
            self.assertEqual(row["service_norm_mean"], 1.5)
            self.assertEqual(row["service_norm_p90"], 2)
            self.assertEqual(row["queue_norm_p99"], 5.5)
            self.assertEqual(row["selected_probe_age_over_tau_mean"], .1)
            self.assertEqual(row["probe_age_observations"], 2)
            self.assertIn("not established", report["validation"])
            self.assertEqual(json.loads(path.read_text()), manifest)
            manifest["settings"]["client_processes"] = 2
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "incomplete/unexpected client CSV set"):
                workload_preflight.assess(path)
            manifest["settings"]["client_processes"] = 1
            path.write_text(json.dumps(manifest))
            (root / "server-0.csv").write_text(
                "elapsed_us,cpu_us,rif\n0,0,2\n1000000,250000,2\n"
            )
            with self.assertRaisesRegex(ValueError, "do not cover measurement"):
                workload_preflight.assess(path)


if __name__ == "__main__":
    unittest.main()
