import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiments import packing_preflight as preflight
from experiments import packing_mini_run
from experiments import run_experiment as runner
from experiments import reproduce_scaled


class PackingPreflightTests(unittest.TestCase):
    def setUp(self):
        cores = patch.object(runner, "physical_cores",
                             return_value=[[2 * i, 2 * i + 1] for i in range(9)])
        cores.start()
        self.addCleanup(cores.stop)

    def reports(self):
        phases = []
        for policy in preflight.POLICIES:
            for seed in (201, 202):
                row = {metric: 1. for metric, _, _ in preflight.CHECKS}
                row.update(policy=policy, seed=seed, failures=0,
                           selected_probe_age_over_tau_mean=.2)
                phases.append({"phases": [row], "antagonist_epoch_aligned": True})
        return {"reference": phases, "packed": copy.deepcopy(phases)}

    def test_matched_pilots_preserve_model_and_only_change_packing_and_clock(self):
        args = runner.options(["--servers", "100", "--auto-fit", "--check-workload-preflight", "--workers", "10",
                               "--out", "unused"])
        before = copy.deepcopy(vars(args))
        reference = preflight.pilot_options(args, Path("reference"), False)
        packed = preflight.pilot_options(args, Path("packed"), True)
        self.assertEqual((reference.servers, packed.servers), (7, 7))
        self.assertEqual((reference.clients, packed.clients), (7, 7))
        self.assertEqual((reference.workers, packed.workers), (10, 10))
        self.assertEqual((reference.servers_per_core, packed.servers_per_core), (1, 15))
        self.assertEqual(reference.repeat_seeds, packed.repeat_seeds)
        self.assertEqual(reference.client_processes, packed.client_processes)
        self.assertEqual(reference.cost_mean, packed.cost_mean)
        self.assertEqual(reference.antagonist_on_ms, packed.antagonist_on_ms)
        self.assertAlmostEqual(reference.allocation, packed.allocation / packed.burst)
        self.assertFalse(reference.auto_fit)
        self.assertFalse(packed.auto_fit)
        self.assertTrue(packed.skip_workload_preflight)
        self.assertFalse(packed.check_workload_preflight)
        self.assertFalse(reference.check_workload_preflight)
        self.assertEqual(vars(args), before)
        args.time_scale = "30"
        reference = preflight.pilot_options(args, Path("reference"), False)
        self.assertAlmostEqual(float(reference.time_scale), 30 * runner.backend_cpu_quota(args))

    def test_screen_rejects_occupancy_drift_and_missing_freshness_not_policy_rankings(self):
        reports = self.reports()
        self.assertTrue(all(c["within_tolerance"] for c in preflight.compare(reports)))
        for report in reports["packed"]:
            row = report["phases"][0]
            row["mean_client_outstanding"] = .01
            row["selected_probe_age_over_tau_mean"] = None
        checks = preflight.compare(reports)
        self.assertTrue(any(not c["within_tolerance"] and c["metric"] == "mean_client_outstanding"
                            for c in checks))
        self.assertTrue(any(not c["within_tolerance"]
                            and c["metric"] == "selected_probe_age_over_tau_mean" for c in checks))
        reports["packed"][0]["phases"][0]["seed"] = 999
        with self.assertRaisesRegex(ValueError, "seed sets"):
            preflight.compare(reports)
        reports = self.reports()
        reports["packed"][0]["antagonist_epoch_aligned"] = False
        with self.assertRaisesRegex(ValueError, "antagonist epochs"):
            preflight.compare(reports)

    def test_preflight_only_and_rejection_never_start_full_measurement(self):
        for rejected in (False, True):
            with self.subTest(rejected=rejected), tempfile.TemporaryDirectory() as root:
                output = Path(root) / "run"
                args = runner.options(["--servers", "100", "--auto-fit", "--preflight-only",
                                       "--out", str(output)])
                with patch.object(runner, "check_cpu_quota"), \
                        patch.object(preflight, "run", return_value={"status": "passed"}) as gate, \
                        patch.object(runner, "calibrate") as calibration, \
                        patch.object(runner, "trial") as trial:
                    if rejected:
                        gate.side_effect = RuntimeError("packing preflight rejected")
                        with self.assertRaisesRegex(RuntimeError, "preflight rejected"):
                            runner.run(args)
                    else:
                        manifest = runner.run(args)
                        self.assertEqual(manifest["status"], "preflight_complete")
                    calibration.assert_not_called()
                    trial.assert_not_called()
                saved = json.loads((output / "manifest.json").read_text())
                self.assertEqual(saved["trials"], [])
                self.assertEqual(saved["status"], "failed" if rejected else "preflight_complete")

    def test_packing_gate_is_opt_in_and_explicit_check_is_forwarded_by_batch(self):
        for flags, checked in (([], False), (["--check-workload-preflight"], True),
                               (["--skip-workload-preflight"], False)):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as root:
                args = runner.options(["--servers", "100", "--auto-fit",
                                       "--out", str(Path(root) / "run"), *flags])
                with patch.object(runner, "check_cpu_quota"), \
                        patch.object(preflight, "run", return_value={"status": "passed"}) as gate, \
                        patch.object(runner, "calibrate", side_effect=RuntimeError("reached calibration")):
                    with self.assertRaisesRegex(RuntimeError, "reached calibration"):
                        runner.run(args)
                self.assertEqual(gate.call_count, int(checked))
                manifest = json.loads((Path(root) / "run/manifest.json").read_text())
                self.assertEqual(manifest["packing_preflight"]["status"],
                                 "passed" if checked else "skipped")
                batch = reproduce_scaled.options(["--out", root, *flags])
                for figure in ("6", "7"):
                    settings = reproduce_scaled.figure_options(batch, figure, Path(root) / figure)
                    self.assertEqual(settings.check_workload_preflight, checked)

    def test_explicit_packing_check_requires_auto_fit(self):
        args = runner.options(["--servers", "3", "--check-workload-preflight", "--out", "unused"])
        with self.assertRaisesRegex(ValueError, "--check-workload-preflight requires --auto-fit"):
            runner.run(args)

    def test_rejected_screen_persists_report_and_trial_evidence(self):
        args = runner.options(["--servers", "100", "--auto-fit", "--out", "unused"])
        reports = self.reports()["reference"]
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "screen"
            assessments = copy.deepcopy(reports) + copy.deepcopy(reports)
            for report in assessments[4:]:
                report["phases"][0]["mean_client_outstanding"] = .01
            with patch.object(runner, "run", return_value={"trials": [0] * 4}), \
                    patch("experiments.retain_results.compact") as prune, \
                    patch.object(preflight.workload_preflight, "assess", side_effect=assessments):
                with self.assertRaisesRegex(RuntimeError, "long measurement not started"):
                    preflight.run(args, output)
                self.assertEqual(prune.call_count, 2)
            state = json.loads((output / "packing-preflight.json").read_text())
            self.assertEqual(state["status"], "rejected")
            self.assertEqual(len(state["reports"]["packed"]), 4)
            self.assertTrue(state["checks"])
            self.assertEqual(state["dedicated_fallback"]["servers"], 7)
            self.assertIn("--servers 7 --clients 7", state["error"])
            self.assertIn("Maximum validated packed fleet is unknown", state["error"])
            self.assertEqual(args.servers, 100)

    def test_rejection_fallback_respects_explicit_backend_core_budget(self):
        args = runner.options(["--servers", "100", "--auto-fit", "--server-cores", "5",
                               "--out", "unused"])
        before = copy.deepcopy(vars(args))
        assessments = self.reports()["reference"] + self.reports()["packed"]
        for report in assessments[4:]:
            report["phases"][0]["mean_client_outstanding"] = .01
        with tempfile.TemporaryDirectory() as root:
            with patch.object(runner, "run", return_value={"trials": [0] * 4}), \
                    patch("experiments.retain_results.compact"), \
                    patch.object(preflight.workload_preflight, "assess", side_effect=assessments):
                with self.assertRaisesRegex(RuntimeError, "5 servers / 5 clients"):
                    preflight.run(args, Path(root) / "screen")
            state = json.loads((Path(root) / "screen/packing-preflight.json").read_text())
            self.assertEqual(state["dedicated_fallback"]["servers"], 5)
            self.assertEqual(state["dedicated_fallback"]["client_cores"], args.client_cores)
        self.assertEqual(vars(args), before)

    def test_mini_run_reuse_rejects_incomplete_or_different_workload(self):
        args = runner.options(["--servers", "9", "--workers", "10", "--out", "unused"])
        manifest = {"status": "complete", "reference_settings": {
            key: str(value) if isinstance(value, Path) else value
            for key, value in vars(args).items()
        }}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "manifest.json"
            path.write_text(json.dumps(manifest))
            self.assertEqual(packing_mini_run.completed_measurement(path, args), manifest)
            manifest["reference_settings"]["workers"] = 1
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "different settings"):
                packing_mini_run.completed_measurement(path, args)
            manifest["reference_settings"]["workers"] = 10
            manifest["reference_settings"]["linear_lambda"] = .1
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "different settings"):
                packing_mini_run.completed_measurement(path, args)
            manifest["reference_settings"]["linear_lambda"] = args.linear_lambda
            manifest["status"] = "failed"
            path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, "incomplete"):
                packing_mini_run.completed_measurement(path, args)

    def test_mini_comparison_keeps_loads_and_requested_policies_separate(self):
        import matplotlib.pyplot as plt
        rows = [{
            "layout": layout, "load": load, "policy": policy,
            "p99_reference_ms": value + index,
            "mean_client_outstanding": value / 10 + index,
        } for load, value in ((.7, 10), (.9, 100))
          for layout in ("dedicated", "packed")
          for index, policy in enumerate(("least_loaded", "ll_po2c"))]
        with tempfile.TemporaryDirectory() as root:
            with patch("matplotlib.figure.Figure.savefig"), patch.object(plt, "close"):
                packing_mini_run.plot_comparison(rows, Path(root))
                figure = plt.gcf()
        self.assertEqual(len(figure.axes), 4)
        self.assertEqual([bar.get_height() for bar in figure.axes[0].patches], [10, 11, 10, 11])
        self.assertEqual([bar.get_height() for bar in figure.axes[1].patches], [100, 101, 100, 101])
        self.assertEqual([tick.get_text() for tick in figure.axes[0].get_xticklabels()],
                         ["least_loaded", "ll_po2c"])
        plt.close(figure)


if __name__ == "__main__":
    unittest.main()
