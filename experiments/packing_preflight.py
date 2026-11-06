"""Matched small-fleet pilots that screen for packing-induced workload distortion."""

import argparse
import copy
import math
from pathlib import Path
import statistics

from experiments import run_experiment as runner
from experiments import workload_preflight
from experiments.validate_workload_scaling import RELATIONSHIP_TOLERANCES


METRIC_NAMES = {
    "rho_worker": "work_cpu_in_allocations",
    "service_norm_mean": "service_norm_mean",
    "service_norm_p90": "service_norm_p90",
    "queue_norm_p99": "queue_norm_p99",
    "server_rif_mean": "mean_server_rif_sampled",
    "client_outstanding_mean": "mean_client_outstanding",
    "cpu_util_cv": "cpu_util_cv",
    "antagonist_on_fraction": "antagonist_on_fraction",
    "lambda_mean_server_response": "lambda_mean_server_response",
    "antagonist_on_over_tau": "antagonist_on_over_tau",
    "deadline_over_tau": "deadline_over_tau",
}
CHECKS = tuple((METRIC_NAMES[metric], relative, absolute)
               for metric, relative, absolute in RELATIONSHIP_TOLERANCES if metric in METRIC_NAMES)
POLICIES = ("random", "prequal")


def pilot_options(args, output, packed):
    pilot = copy.deepcopy(args)
    pilot.servers = min(args.servers, args.server_cores, 10)
    if pilot.servers < 3:
        raise ValueError("packing preflight needs at least three dedicated backend cores")
    share = runner.backend_cpu_quota(args)
    pilot.clients = pilot.servers
    pilot.auto_fit = False
    pilot.server_cores = None
    pilot.servers_per_core = args.servers_per_core if packed else 1
    pilot.allocation = args.allocation if packed else args.allocation / share
    pilot.burst = args.burst if packed else args.burst / share
    pilot.pool_size = None
    pilot.client_logical_cpus = None
    pilot.client_processes = min(pilot.clients, args.client_processes or 1)
    pilot.figure = "7"
    pilot.policies = list(POLICIES)
    pilot.loads = [.7]
    pilot.repeats = 2
    pilot.repeat_seeds = [args.seed, args.seed + 1]
    pilot.phase_seconds = 6
    pilot.warmup_seconds = 2
    pilot.calibration_seconds = 6
    pilot.routing_diagnostics = True
    pilot.network_monitor_seconds = 0
    pilot.no_plot = True
    pilot.skip_workload_preflight = True
    pilot.check_workload_preflight = False
    pilot.preflight_only = False
    pilot.out = Path(output)
    if args.time_scale != "auto" and not packed:
        pilot.time_scale = str(float(args.time_scale) * share)
    return runner.resolve_layout(pilot)


def compare(reports):
    if not all(r.get("antagonist_epoch_aligned") is True
               for kind in ("reference", "packed") for r in reports[kind]):
        raise ValueError("matched pilots require antagonist epochs aligned to scheduled client start")
    checks = []
    for policy in POLICIES:
        reference = [p for r in reports["reference"] for p in r["phases"]
                     if p["policy"] == policy]
        packed = [p for r in reports["packed"] for p in r["phases"]
                  if p["policy"] == policy]
        if len(reference) != 2 or len(packed) != 2:
            raise ValueError("packing preflight requires two matched seeds per policy")
        if {p["seed"] for p in reference} != {p["seed"] for p in packed}:
            raise ValueError("packing preflight seed sets do not match")
        metrics = CHECKS + (("failures", 0., 0.),)
        if policy == "prequal":
            # Freshness uses the same declared normalized-time tolerance as service time.
            tolerance = next((r, a) for m, r, a in CHECKS if m == "service_norm_mean")
            metrics += (("selected_probe_age_over_tau_mean", *tolerance),)
        for metric, relative, absolute in metrics:
            values = [p.get(metric) for p in reference + packed]
            valid = all(v is not None and math.isfinite(v) for v in values)
            expected = statistics.mean(values[:2]) if valid else None
            observed = statistics.mean(values[2:]) if valid else None
            passed = (valid and abs(observed - expected) <= relative * abs(expected) + absolute)
            if metric == "failures":
                passed = valid and expected == observed == 0
            checks.append({
                "policy": policy, "metric": metric, "reference": expected, "packed": observed,
                "relative_tolerance": relative, "absolute_tolerance": absolute,
                "within_tolerance": passed,
            })
    return checks


def run(args, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    path = output / "packing-preflight.json"
    state = {
        "status": "running", "requested_servers": args.servers,
        "requested_clients": args.clients, "packing": args.servers_per_core,
        "workers_per_backend": args.workers, "reports": {}, "checks": [],
        "criteria": CHECKS,
        "limitations": [
            "This is a matched small-fleet packing screen, not paper-fidelity validation.",
            "Fleet-size effects and full-fleet generator capacity are not validated.",
            "A pilot smaller than the packing factor underfills its packed core; "
            "full-core contention is not validated.",
            "Physical quota periods and metrics cadence do not stretch.",
            "Freshness is measured for Prequal; WRR report freshness is not directly measured.",
            "Two short seeds cannot establish statistical equivalence or policy rankings.",
        ],
    }
    runner.write_manifest(path, state)
    try:
        for kind in ("reference", "packed"):
            pilot = pilot_options(args, output / kind, kind == "packed")
            state["pilot_servers"] = pilot.servers
            state["packed_core_fill_fraction"] = min(1., pilot.servers / args.servers_per_core)
            print(f"Packing preflight {kind}: {pilot.servers} servers, "
                  f"{pilot.workers} workers/backend, {pilot.servers_per_core} servers/core",
                  flush=True)
            manifest = runner.run(pilot)
            reports = [workload_preflight.assess(pilot.out / "manifest.json", i)
                       for i in range(len(manifest["trials"]))]
            state["reports"][kind] = reports
            runner.write_manifest(path, state)
        state["checks"] = compare(state["reports"])
        state["status"] = ("passed" if all(c["within_tolerance"] for c in state["checks"])
                           else "rejected")
        if state["status"] == "rejected":
            state["dedicated_fallback"] = {
                "servers": args.server_cores, "clients": args.server_cores,
                "workers_per_backend": args.workers, "client_cores": args.client_cores,
                "basis": "Maximum dedicated fleet within the resolved backend-core budget.",
                "limitation": "Resource-based fallback, not a validated maximum packed fleet.",
            }
        runner.write_manifest(path, state)
        if not getattr(args, "keep_raw", False):
            from experiments.retain_results import compact
            for kind in ("reference", "packed"):
                compact(output / kind / "manifest.json", apply=True)
        if state["status"] != "passed":
            failed = [f'{c["policy"]}:{c["metric"]}' for c in state["checks"]
                      if not c["within_tolerance"]]
            count = state["dedicated_fallback"]["servers"]
            raise RuntimeError(f"packing preflight rejected ({', '.join(failed)}); "
                               "long measurement not started. "
                               f"Maximum dedicated fleet under the current core budget: "
                               f"{count} servers / {count} clients, {args.workers} workers/backend. "
                               f"Retry the same configuration with --servers {count} --clients {count} "
                               "--servers-per-core 1 --allocation auto --burst auto --pool-size auto "
                               "--time-scale auto, removing --auto-fit and --server-cores. "
                               "Maximum validated packed fleet is unknown; "
                               f"see {path}")
    except BaseException as error:
        if state["status"] == "running":
            state["status"] = "failed"
        state["error"] = f"{type(error).__name__}: {error}"
        runner.write_manifest(path, state)
        raise
    print(f"Packing screen passed: {path}; paper fidelity remains unvalidated", flush=True)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--servers", type=int, required=True)
    parser.add_argument("--server-cores", type=int)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    command = ["--config", str(runner.ROOT / "experiments/configs/selection_rules.yaml"),
               "--servers", str(options.servers), "--auto-fit", "--out", str(options.out),
               "--preflight-only"]
    if options.server_cores is not None:
        command += ["--server-cores", str(options.server_cores)]
    runner.run(runner.options(command))


if __name__ == "__main__":
    main()
