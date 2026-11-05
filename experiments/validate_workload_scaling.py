"""Measure workload similarity before running matched Figure 7 controls."""

import argparse
import copy
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import signal
import time

import numpy as np

from experiments import run_experiment as runner
from metrics import analysis


POINTS = [("current", 100), ("current", 50), ("current", 10),
          ("joint", 50), ("joint", 10)]
CONTROL_POLICIES = [p for p in runner.POLICIES if p not in runner.LL_POLICIES] + [
    "least_loaded_cyclic", "least_loaded_random",
]


class BudgetExpired(TimeoutError):
    pass


def settings_for(baseline, output, profile, servers, anchor_scale):
    values = copy.deepcopy(baseline["reference_settings"])
    values.update(
        config=Path(values["config"]) if values["config"] else None,
        out=Path(output), servers=servers, clients=servers,
        auto_fit=True, server_cores=8, servers_per_core=1, client_cores=None,
        client_processes=None, workers=values.get("workers"), allocation=None, burst=None, pool_size=None,
        phase_seconds=15, warmup_seconds=5, calibration_seconds=6,
        repeats=1, repeat_seeds=[3101], seed=3101, policies=["random"], loads=[.15],
        time_scale="auto", no_plot=True, routing_diagnostics=True,
        network_monitor_seconds=0, q_rif=.75,
        label=f"Workload similarity diagnostic: {profile}, {servers} replicas",
    )
    args = runner.resolve_layout(argparse.Namespace(**values))
    if profile == "joint":
        ratio = args.allocation / baseline["reference_settings"]["allocation"]
        args.cost_mean *= ratio
        args.cost_sd *= ratio
        args.time_scale = str(anchor_scale)
    elif profile != "current":
        raise ValueError(f"unknown similarity profile: {profile}")
    return args


def plan():
    workloads = [
        {"stage": "workload", "profile": profile, "servers": servers,
         "seed": seed, "load": load, "policy": "random"}
        for profile, servers in POINTS for seed in (3101, 3102) for load in (.15, .7, .9)
    ]
    controls = [
        {"stage": "controls", "profile": "current", "servers": 100,
         "seed": seed, "load": load, "policy": policy}
        for seed in (3103, 3104) for load in (.7, .9) for policy in CONTROL_POLICIES
    ]
    random.Random(91003).shuffle(workloads)
    random.Random(91004).shuffle(controls)
    return workloads, controls


def clipped_area(starts, ends, lower, upper):
    starts, ends = np.asarray(starts, dtype=float), np.asarray(ends, dtype=float)
    if starts.shape != ends.shape or np.any(ends < starts) or upper <= lower:
        raise ValueError("invalid occupancy intervals")
    return float(np.maximum(0, np.minimum(ends, upper) - np.maximum(starts, lower)).sum())


def sampled_area(times, values, lower, upper):
    times, values = np.asarray(times, dtype=float), np.asarray(values, dtype=float)
    if (len(times) < 2 or len(times) != len(values) or np.any(np.diff(times) <= 0)
            or upper <= lower or times[0] > lower or times[-1] < upper):
        raise ValueError("sampled state does not cover the measurement interval")
    edges = np.concatenate(([lower], times[(times > lower) & (times < upper)], [upper]))
    indexes = np.searchsorted(times, edges[:-1], side="right") - 1
    return float(np.dot(np.diff(edges), values[indexes]))


def moments(values, prefix):
    values = np.asarray(values, dtype=float)
    if not len(values) or not np.all(np.isfinite(values)):
        raise ValueError(f"no finite observations for {prefix}")
    return {f"{prefix}_mean": float(values.mean()),
            **{f"{prefix}_p{int(q * 100)}": analysis.percentile(values.tolist(), q)
               for q in (.5, .9, .99)}}


def client_occupancy(records, lower, upper, clients):
    events = {}
    if clients < 1 or upper <= lower:
        raise ValueError("invalid client occupancy window")
    for row in records:
        if int(row["status"]) == 3:
            continue
        client = int(row["logical_client"])
        if not 0 <= client < clients:
            raise ValueError("logical client outside configured fleet")
        start = max(lower, int(row["dispatch_us"]))
        end = min(upper, int(row["scheduled_us"]) + float(row["latency_us"]))
        if end > start:
            events.setdefault(client, []).extend(((start, 1), (end, -1)))
    width = upper - lower
    histogram = {0: width * (clients - len(events))}
    for changes in events.values():
        previous, count = lower, 0
        for at, delta in sorted(changes):
            histogram[count] = histogram.get(count, 0.) + at - previous
            previous, count = at, count + delta
        histogram[count] = histogram.get(count, 0.) + upper - previous
    histogram = {count: duration / (width * clients)
                 for count, duration in histogram.items() if duration > 0}
    result = {
        "client_outstanding_pr_zero": histogram.get(0, 0.),
        "client_outstanding_pr_ge2": sum(p for count, p in histogram.items() if count >= 2),
        "client_outstanding_time_distribution": histogram,
    }
    for q in (.5, .9, .99):
        cumulative = 0.
        for count, probability in sorted(histogram.items()):
            cumulative += probability
            if cumulative >= q:
                result[f"client_outstanding_p{int(q * 100)}"] = count
                break
    return result


def isolated_metrics(directory, calibration, effective):
    records = analysis.read_requests(directory / "calibration")
    selected = [r for r in records if int(r["status"]) == 0
                and int(r["rif_at_admission"]) == 1
                and int(r["scheduled_us"]) >= effective.calibration_seconds / 3 * 1e6]
    if len(selected) < 20:
        raise RuntimeError("insufficient post-lead-in isolated calibration requests")
    tau_off = calibration["calibrated_expected_cpu_us"] / effective.burst
    return {
        "samples": len(selected),
        **moments([float(r["service_time_us"]) for r in selected], "service_wall_us"),
        **moments([float(r["service_time_us"]) / tau_off for r in selected], "service_norm"),
        **moments([max(0, float(r["rpc_us"]) - float(r["server_latency_us"])) / tau_off
                   for r in selected], "transport_over_tau_off"),
    }


def relationship_metrics(manifest):
    trial = manifest["trials"][0]
    settings, calibration = manifest["settings"], manifest["calibration"]
    phase = trial["phases"][0]
    lower, upper = trial["warmup_s"] * 1e6, phase["end_s"] * 1e6
    width = upper - lower
    records = analysis.read_requests(trial["path"])
    selected = [r for r in records if lower <= int(r["scheduled_us"]) < upper]
    successful = [r for r in selected if int(r["status"]) == 0]
    if not successful:
        raise RuntimeError("no successful requests for workload relationship measurements")
    tau_on = calibration["calibrated_expected_cpu_us"] / settings["allocation"]
    client_area = clipped_area(
        [int(r["dispatch_us"]) for r in records if int(r["status"]) != 3],
        [max(int(r["dispatch_us"]), int(r["scheduled_us"]) + float(r["latency_us"]))
         for r in records if int(r["status"]) != 3], lower, upper,
    )
    worker_cpu, server_rif, available, on_area = [], 0., 0., 0.
    backend_cpu, worker_lifetime_cpu, throttled, periods = 0, 0, 0, 0
    core_worker, core_backend_lifetime = {}, {}
    for path in sorted(Path(trial["path"]).glob("server-*.csv")):
        server = int(path.stem.split("-")[1])
        with path.open() as stream:
            samples = list(csv.DictReader(stream))
        times = np.array([trial["server_starts_us"][server] + int(r["elapsed_us"])
                          - trial["start_us"] for r in samples], dtype=float)
        cpu = np.array([int(r["cpu_us"]) for r in samples], dtype=float)
        if np.any(np.diff(cpu) < 0):
            raise RuntimeError(f"nonmonotonic worker CPU counter: {path}")
        server_rif += sampled_area(times, [int(r["rif"]) for r in samples], lower, upper)
        available += sampled_area(times, [float(r["available"]) for r in samples], lower, upper)
        on_area += sampled_area(times, [
            float(r["available"]) <= manifest["antagonist_on_capacity"] * 1.001
            for r in samples], lower, upper)
        used = float(np.diff(np.interp([lower, upper], times, cpu))[0])
        worker_cpu.append(used)
        core = manifest["topology"]["server_cpus"][server]
        core_worker[core] = core_worker.get(core, 0) + used / width
        snapshot_path = path.with_suffix(".cgroup.json")
        if not snapshot_path.exists():
            raise RuntimeError(f"missing whole-process CPU accounting: {snapshot_path}")
        snapshot = json.loads(snapshot_path.read_text())
        stat = snapshot["cpu_stat"]
        backend_cpu += stat["usage_usec"]
        lifetime = snapshot["sample_monotonic_us"] - trial["server_starts_us"][server]
        if lifetime <= 0:
            raise RuntimeError(f"invalid backend accounting lifetime: {snapshot_path}")
        core_backend_lifetime[core] = (
            core_backend_lifetime.get(core, 0) + stat["usage_usec"] / lifetime)
        worker_lifetime_cpu += cpu[-1]
        throttled += stat["nr_throttled"]
        periods += stat["nr_periods"]
    count = settings["servers"]
    if len(worker_cpu) != count:
        raise RuntimeError("backend metrics do not cover the complete fleet")
    qps_per_replica = len(selected) * 1e6 / width / count
    mean_response = float(np.mean([float(r["server_latency_us"]) for r in successful]))
    mean_server_rif = server_rif / width / count
    result = {
        "scheduled_workload_sha256": hashlib.sha256(json.dumps(sorted(
            (int(r["logical_client"]), int(r["id"]), int(r["scheduled_us"]), int(r["cost"]))
            for r in records
        ), separators=(",", ":")).encode()).hexdigest(),
        "tau_on_us": tau_on, "time_scale": manifest["timing"]["factor"],
        "qps_per_replica": qps_per_replica,
        "rho_worker": sum(worker_cpu) / width / count / settings["allocation"],
        "rho_offered": qps_per_replica * tau_on / 1e6,
        "server_rif_mean": mean_server_rif,
        "client_outstanding_mean": client_area / width / settings["clients"],
        "lambda_mean_server_response": qps_per_replica * mean_response / 1e6,
        "server_little_law_residual": mean_server_rif - qps_per_replica * mean_response / 1e6,
        "cpu_util_cv": float(np.std(worker_cpu) / np.mean(worker_cpu)),
        "antagonist_on_fraction": on_area / width / count,
        "available_in_allocations": available / width / count / settings["allocation"],
        "max_core_worker_fraction": max(core_worker.values()),
        "lifetime_cgroup_cpu_us": backend_cpu,
        "lifetime_worker_cpu_us": worker_lifetime_cpu,
        "lifetime_nonworker_cpu_us": backend_cpu - worker_lifetime_cpu,
        "lifetime_nonworker_cpu_fraction": (backend_cpu - worker_lifetime_cpu) / backend_cpu,
        "max_core_backend_lifetime_fraction": max(core_backend_lifetime.values()),
        "lifetime_throttled_period_fraction": throttled / periods if periods else 0.,
        "quota_period_over_tau": 100000 / tau_on,
        "metrics_period_over_tau": 250000 / tau_on,
        "antagonist_on_over_tau": settings["antagonist_on_ms"] * 1000 / tau_on,
        "antagonist_off_over_tau": settings["antagonist_off_ms"] * 1000 / tau_on,
        "deadline_over_tau": manifest["deadline_us"] / tau_on,
        "pool_fraction": settings["pool_size"] / count,
        "probe_fraction": settings["r_probe"] / count,
        **client_occupancy(records, lower, upper, settings["clients"]),
        **moments([float(r["service_time_us"]) for r in successful], "service_wall_us"),
        **moments([float(r["rpc_us"]) for r in successful], "rpc_wall_us"),
        **moments([float(r["service_time_us"]) / tau_on for r in successful], "service_norm"),
        **moments([max(0, float(r["server_latency_us"]) - float(r["service_time_us"])) / tau_on
                   for r in successful], "queue_norm"),
        **moments([int(r["rif_at_admission"]) for r in successful], "admission_rif"),
    }
    ages = [float(r["selected_probe_age_us"]) / tau_on for r in successful
            if float(r["selected_probe_age_us"]) >= 0]
    if ages:
        result.update(moments(ages, "selected_probe_age_over_tau"))
    return result


def similarity_checks(state):
    checks = []
    cells = [c for c in state["cells"] if c["stage"] == "workload" and c["status"] == "complete"]
    for profile, servers in POINTS[1:]:
        point = state["points"][f"{profile}-{servers}"]
        reference = state["points"]["current-100"]
        isolated = ["service_norm_mean", "service_norm_p50", "service_norm_p90", "service_norm_p99"]
        if profile == "joint":
            isolated += ["service_wall_us_p50", "service_wall_us_p90"]
        for metric in isolated:
            observed = point["isolated"][metric]
            expected = reference["isolated"][metric]
            checks.append({"point": f"{profile}-{servers}", "load": "isolated",
                           "metric": metric, "observed": observed, "reference": expected,
                           "relative_tolerance": .25, "absolute_tolerance": .05,
                           "within_tolerance": abs(observed - expected) <= .25 * abs(expected) + .05})
        for load in (.15, .7, .9):
            a = [c["relationships"] for c in cells if c["profile"] == profile
                 and c["servers"] == servers and c["load"] == load]
            b = [c["relationships"] for c in cells if c["profile"] == "current"
                 and c["servers"] == 100 and c["load"] == load]
            if len(a) != 2 or len(b) != 2:
                raise RuntimeError("similarity checks require both seeds at every workload point")
            for metric, relative, absolute in (
                ("rho_worker", .2, .03), ("service_norm_mean", .25, .05),
                ("service_norm_p90", .25, .05), ("queue_norm_p99", .3, .25),
                ("server_rif_mean", .25, .2), ("client_outstanding_mean", .25, .2),
                ("cpu_util_cv", .3, .05), ("antagonist_on_fraction", 0., .1),
                ("lambda_mean_server_response", .25, .2),
                ("client_outstanding_pr_zero", 0., .1),
                ("client_outstanding_p90", 0., 1.),
                ("admission_rif_p90", .25, 1.), ("admission_rif_p99", .3, 1.),
                ("quota_period_over_tau", .2, .02),
                ("antagonist_on_over_tau", .1, .01),
                ("deadline_over_tau", .1, .01),
            ):
                observed = float(np.mean([r[metric] for r in a]))
                expected = float(np.mean([r[metric] for r in b]))
                checks.append({"point": f"{profile}-{servers}", "load": load, "metric": metric,
                               "observed": observed, "reference": expected,
                               "relative_tolerance": relative, "absolute_tolerance": absolute,
                               "within_tolerance": abs(observed - expected)
                               <= relative * abs(expected) + absolute})
    return checks


def write_tables(output, state):
    rows = [{**{k: c[k] for k in ("stage", "profile", "servers", "seed", "load", "policy")},
             **c["summary"], **c["relationships"]}
            for c in state["cells"] if c["status"] == "complete"]
    if rows:
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with (output / "relationships.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    controls = [r for r in rows if r["stage"] == "controls"]
    if controls:
        ranking = []
        for load in (.7, .9):
            for policy in CONTROL_POLICIES:
                group = [r for r in controls if r["load"] == load and r["policy"] == policy]
                if not group:
                    continue
                ranking.append({
                    "policy": policy, "load": load, "seeds": len(group),
                    "complete_seed_pair": len(group) == 2,
                    "mean_p90_wall_ms": float(np.mean([r["p90_us"] / 1000 for r in group])),
                    "mean_p99_wall_ms": float(np.mean([r["p99_us"] / 1000 for r in group])),
                    "min_p99_wall_ms": min(r["p99_us"] / 1000 for r in group),
                    "max_p99_wall_ms": max(r["p99_us"] / 1000 for r in group),
                    "failures": sum(r["failures"] for r in group),
                    "requests": sum(r["requests"] for r in group),
                })
        with (output / "ranking.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(ranking[0]))
            writer.writeheader()
            writer.writerows(sorted(ranking, key=lambda r: (r["load"], r["mean_p99_wall_ms"])))


def run(options):
    baseline = json.loads(options.baseline.read_text())
    workloads, controls = plan()
    if options.dry_run:
        for profile, servers in POINTS:
            args = settings_for(baseline, options.out, profile, servers, baseline["timing"]["factor"])
            expected = args.servers * args.allocation * 1e6 / runner.expected_work_cost(args)
            effective, timing = runner.scaled_timings(args, expected)
            print(f"{profile}-{servers}: allocation={args.allocation:g}; "
                  f"cost={args.cost_mean:.3f}; expected nominal={expected:.2f}qps; "
                  f"scale={timing['factor']:.4f}; phase={effective.phase_seconds:.1f}s")
        print(f"5 fresh calibrations; {len(workloads)} workload cells; "
              f"up to {len(controls)} held-out matched controls; budget={options.budget_hours:g}h")
        return
    output = options.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    deadline = started + options.budget_hours * 3600
    state = {
        "status": "running", "budget_hours": options.budget_hours,
        "started_epoch": time.time(), "deadline_epoch": time.time() + options.budget_hours * 3600,
        "baseline_manifest": str(options.baseline.resolve()), "points": {}, "cells": [],
        "planned_workload_cells": len(workloads), "planned_control_cells": len(controls),
        "profiles": {
            "current": "Unchanged work cost; per-server-throughput auto timing.",
            "joint": "Scale work cost and CPU allocation together; hold all time settings "
                     "at the newly calibrated 100-replica anchor. No probe-only acceleration.",
        },
        "invariants": ["same normalized work-cost distribution and allocation/burst ratio",
                       "one worker/backend; equal client/server counts; 3 probes/query",
                       "Q_RIF=.75; no policy tuning or legacy LL substitution",
                       "predeclared workload checks; held-out seeds 3103/3104 for controls"],
        "limitations": [
            "Internal similarity checks are not proof of similarity to the paper.",
            "Paper does not publish isolated service CDF, joint RIF traces or antagonist time series.",
            "Cgroup ceilings are not reservations; antagonists pace work rather than burn host CPU.",
            "CPU snapshots and throttling are backend lifetime totals, not post-warmup-only counts.",
            "Little's law residuals include finite-window boundaries and sampled backend occupancy.",
            "Fleet reduction cannot retain both pool size 16 and its fleet fraction at 10 replicas.",
            "Only Random is compared across fleet sizes; ranking controls are all 100 replicas.",
            "Two workload seeds and short cells are diagnostics, not a significance claim.",
        ],
        "driver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "matched_control_workloads": {},
    }

    def checkpoint():
        state["elapsed_seconds"] = time.monotonic() - started
        state["updated_epoch"] = time.time()
        runner.write_manifest(output / "batch.json", state)
        write_tables(output, state)

    def require_budget(duration):
        if deadline - time.monotonic() < duration + 120:
            raise BudgetExpired("insufficient time for another bounded cell plus cleanup reserve")

    def expire(signum, frame):
        raise BudgetExpired("budget reached; stopping owned work with cleanup reserve")

    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, max(1, options.budget_hours * 3600 - 120))
    checkpoint()
    anchor_scale = baseline["timing"]["factor"]
    try:
        for profile, servers in POINTS:
            key = f"{profile}-{servers}"
            directory = output / key
            args = settings_for(baseline, directory, profile, servers, anchor_scale)
            estimated_qps = args.servers * args.allocation * 1e6 / runner.expected_work_cost(args)
            bootstrap, _ = runner.scaled_timings(args, estimated_qps)
            require_budget(bootstrap.calibration_seconds + bootstrap.request_timeout_ms / 1000 + 90)
            state["active"] = f"calibration-{key}"
            state["points"][key] = {"status": "calibrating"}
            checkpoint()
            directory.mkdir()
            runner.check_cpu_quota(args)
            print(f"CALIBRATE {key}", flush=True)
            calibration = runner.calibrate(bootstrap, directory, runner.experiment_placement(args))
            effective, timing = runner.scaled_timings(args, calibration["nominal_qps"])
            if key == "current-100":
                anchor_scale = timing["factor"]
            state["points"][key] = {
                "status": "calibrated", "calibration": calibration, "timing": timing,
                "settings": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
                "isolated": isolated_metrics(directory, calibration, bootstrap),
            }
            checkpoint()

        def execute(job):
            key = f'{job["profile"]}-{job["servers"]}'
            point = state["points"][key]
            identity = (f'{job["stage"]}-{job["policy"]}-{job["load"]:g}-seed{job["seed"]}')
            args = settings_for(baseline, output / key / identity, job["profile"],
                                job["servers"], anchor_scale)
            args.seed = job["seed"]
            args.repeat_seeds = [job["seed"]]
            args.loads, args.policies = [job["load"]], [job["policy"]]
            if job["stage"] == "controls":
                args.phase_seconds, args.warmup_seconds = 10, 3
                args.network_monitor_seconds = 10 if job["load"] == .7 else 0
            effective, _ = runner.scaled_timings(args, point["calibration"]["nominal_qps"])
            require_budget(effective.phase_seconds + effective.request_timeout_ms / 1000 + 90)
            cell = {**job, "status": "running", "directory": str(args.out)}
            state["cells"].append(cell)
            state["active"] = f"{key}/{identity}"
            checkpoint()
            print(f"START {state['active']}", flush=True)
            try:
                manifest = runner.run(args, calibration=point["calibration"])
                cell["summary"] = analysis.summarize_trial(
                    manifest["trials"][0], manifest["deadline_us"])[0]
                cell["relationships"] = relationship_metrics(manifest)
                if job["stage"] == "controls":
                    block = f'{job["seed"]}-{job["load"]}'
                    fingerprint = cell["relationships"]["scheduled_workload_sha256"]
                    previous = state["matched_control_workloads"].get(block)
                    if previous is not None and previous != fingerprint:
                        raise RuntimeError(f"scheduled arrival/cost/client mismatch in block {block}")
                    state["matched_control_workloads"][block] = fingerprint
                cell["status"] = "complete"
            except BaseException as error:
                cell["status"] = "interrupted" if isinstance(error, BudgetExpired) else "failed"
                cell["error"] = f"{type(error).__name__}: {error}"
                raise
            finally:
                checkpoint()
            print(f"FINISH {state['active']}; "
                  f"p99={cell['summary']['p99_us']/1000:.1f} wall ms; "
                  f"failures={cell['summary']['failures']}", flush=True)

        for job in workloads:
            execute(job)
        checks = similarity_checks(state)
        runner.write_manifest(output / "similarity-checks.json", {"checks": checks})
        state["workload_check_failures"] = sum(not c["within_tolerance"] for c in checks)
        state["scaleout_status"] = ("screening_checks_within_tolerance"
                                   if not state["workload_check_failures"] else "not_demonstrated")
        state["control_interpretation"] = (
            "Fresh, matched 100-server reference controls, not a validated paper ranking. "
            "Failed scaleout checks are retained; they do not trigger policy/timer retuning."
        )
        checkpoint()
        print(f"WORKLOAD CHECKS: {state['workload_check_failures']}/{len(checks)} "
              "outside predeclared tolerances; starting held-out 100-server controls.", flush=True)
        for job in controls:
            execute(job)
        state["status"] = "complete"
    except BudgetExpired as error:
        state["status"], state["budget_note"] = "budget_exhausted", str(error)
        print(f"BUDGET STOP: {error}", flush=True)
    except BaseException as error:
        state["status"], state["error"] = "failed", f"{type(error).__name__}: {error}"
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        state["active"] = None
        checkpoint()
    print(f"Saved {output / 'batch.json'}; status={state['status']}", flush=True)
    return state


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-hours", type=float, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.budget_hours) or args.budget_hours <= 0:
        parser.error("budget-hours must be finite and positive")
    return args


if __name__ == "__main__":
    run(options())
