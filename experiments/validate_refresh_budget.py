"""Bounded matched refresh-budget sensitivity; no workload or controller retuning."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import re
import signal
import time

from experiments import run_experiment as runner
from experiments.validate_workload_scaling import (
    BudgetExpired, moments, relationship_metrics, settings_for,
)
from metrics import analysis


def plan():
    jobs = [
        {"policy": policy, "budget_multiplier": multiplier, "load": load, "seed": seed}
        for seed in (3201, 3202) for load in (.7, .9)
        for policy in ("yarp_po2c", "wrr", "prequal")
        for multiplier in (1, 2, 4)
    ] + [
        {"policy": policy, "budget_multiplier": 1, "load": load, "seed": seed}
        for seed in (3201, 3202) for load in (.7, .9)
        for policy in ("random", "round_robin")
    ]
    random.Random(93201).shuffle(jobs)
    return jobs


def cell_settings(baseline, output, job):
    args = settings_for(baseline, output, "current", 100, baseline["timing"]["factor"])
    args.phase_seconds, args.warmup_seconds = 10, 3
    args.seed, args.repeat_seeds = job["seed"], [job["seed"]]
    args.policies, args.loads = [job["policy"]], [job["load"]]
    args.r_probe = baseline["reference_settings"]["r_probe"] * job["budget_multiplier"]
    args.wrr_report_ms = args.yarp_poll_ms = 0
    args.label = f"Refresh-budget sensitivity: {job['budget_multiplier']}x"
    return args


def transport_metrics(trial):
    result = dict(probe_sent=0, probe_received=0, probe_failed=0,
                  telemetry_sent=0, telemetry_received=0, telemetry_failed=0,
                  lifetime_sent_queries=0)
    patterns = [
        (r"requests\s+sent=(\d+)", ("lifetime_sent_queries",)),
        (r"probes\s+sent=(\d+)", ("probe_sent",)),
        (r"probe_replies received=(\d+) failed=(\d+)", ("probe_received", "probe_failed")),
        (r"telemetry sent=(\d+) received=(\d+) failed=(\d+)",
         ("telemetry_sent", "telemetry_received", "telemetry_failed")),
    ]
    logs = sorted(Path(trial["path"]).glob("client-*.log"))
    if not logs:
        raise ValueError(f"no client transport logs in {trial['path']}")
    for path in logs:
        for pattern, keys in patterns:
            match = re.search(pattern, path.read_text())
            if not match:
                raise ValueError(f"missing {pattern} in {path}")
            for key, value in zip(keys, match.groups()):
                result[key] += int(value)
    sent = result["probe_sent"] + result["telemetry_sent"]
    result["lifetime_reports_per_sent_query"] = sent / result["lifetime_sent_queries"]
    return result


def report_ages(trial):
    ages = []
    lower = trial["warmup_s"] * 1e6
    upper = trial["phases"][0]["end_s"] * 1e6
    for row in analysis.read_requests(trial["path"]):
        if lower <= int(row["scheduled_us"]) < upper:
            key = "selected_probe_age_us" if row["policy"] == "prequal" else "selected_cache_age_us"
            value = float(row[key])
            if value >= 0:
                ages.append(value / 1000)
    return moments(ages, "selected_report_age_wall_ms") if ages else {}


def write_tables(output, state):
    rows = [
        {**{k: c[k] for k in ("policy", "budget_multiplier", "load", "seed")},
         **c["summary"], **c["relationships"], **c["transport"], **c["ages"]}
        for c in state["cells"] if c["status"] == "complete"
    ]
    if rows:
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with (output / "summary.csv").open("w") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


def plot_results(output, state):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    fig, axes = plt.subplots(2, 2, figsize=(12, 8), constrained_layout=True)
    colors = {"yarp_po2c": "#880088", "wrr": "#ccaa00", "prequal": "#555555"}
    for column, load in enumerate((.7, .9)):
        for policy, color in colors.items():
            groups = [
                [c for c in state["cells"] if c["policy"] == policy
                 and c["load"] == load and c["budget_multiplier"] == multiplier]
                for multiplier in (1, 2, 4)
            ]
            tails = [[c["summary"]["p99_us"] / 1000 for c in group] for group in groups]
            means = np.array([np.mean(values) for values in tails])
            axes[0, column].errorbar(
                [1, 2, 4], means,
                yerr=[means - [min(v) for v in tails], [max(v) for v in tails] - means],
                color=color, marker="o", label=policy,
            )
            overhead = [np.mean([c["transport"]["lifetime_reports_per_sent_query"]
                                for c in group]) for group in groups]
            axes[1, column].plot(overhead, means, marker="o", color=color, label=policy)
            for multiplier, mean, group in zip((1, 2, 4), means, groups):
                failures = sum(c["summary"]["failures"] for c in group)
                if failures:
                    axes[0, column].annotate(f"{failures} failures", (multiplier, mean),
                                             fontsize=8)
        for policy in ("random", "round_robin"):
            cells = [c for c in state["cells"] if c["policy"] == policy and c["load"] == load]
            value = np.mean([c["summary"]["p99_us"] / 1000 for c in cells])
            axes[0, column].axhline(value, linestyle="--", label=policy, alpha=.5)
        axes[0, column].set(title=f"{load:.0%} load", xlabel="Target report-budget multiplier",
                            xticks=[1, 2, 4], ylabel="Mean per-seed p99 (wall ms)")
        axes[1, column].set(xlabel="Actual lifetime reports / sent query",
                            ylabel="Mean per-seed p99 (wall ms)")
        for ax in axes[:, column]:
            ax.set_yscale("log")
            ax.grid(alpha=.3)
            ax.legend(fontsize=8)
    fig.suptitle("Refresh-budget sensitivity: same workload and non-probe timers\n"
                 "Two seeds; whiskers are seed min-max, not confidence intervals. "
                 "Report counts include warmup/drain.")
    for extension in ("png", "svg"):
        fig.savefig(output / f"refresh-budget.{extension}", dpi=160)
    plt.close(fig)


def run(options):
    baseline = json.loads(options.baseline.read_text())
    jobs = plan()
    if options.dry_run:
        for job in jobs:
            args = cell_settings(baseline, options.out / "dry-run", job)
            effective, timing = runner.scaled_timings(args, baseline["calibration"]["nominal_qps"])
            print(f"{job}; probes/query={args.r_probe:g}; "
                  f"phase={effective.phase_seconds:.1f}s; scale={timing['factor']:.3f}")
        return
    output = options.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    deadline = started + options.budget_hours * 3600
    state = {
        "status": "running", "started_epoch": time.time(),
        "deadline_epoch": time.time() + options.budget_hours * 3600,
        "baseline": str(options.baseline.resolve()), "planned_cells": len(jobs),
        "active": "calibration", "cells": [], "workload_hashes": {},
        "driver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "design": "1x/2x/4x baseline probes/query; fresh common calibration; "
                  "matched offered arrivals/costs/clients within each seed/load; "
                  "no non-probe timer changes, controller smoothing or tie-rule changes.",
        "limitations": [
            "Ten reference seconds per cell, three warmup, two seeds; sensitivity, not significance.",
            "Telemetry counters and CPU snapshots cover lifetime, including warmup and drain.",
            "WRR has no selected-report-age field; do not substitute YARP ages.",
            "WRR weight recomputation and backend history stay fixed as report budgets change.",
            "Prequal pool size/removal budget stay fixed while probe insertions increase.",
            "Quota-based pacing is not a physical antagonist competing for a reserved CPU.",
        ],
    }

    def checkpoint():
        state["updated_epoch"] = time.time()
        state["elapsed_seconds"] = time.monotonic() - started
        runner.write_manifest(output / "batch.json", state)
        write_tables(output, state)

    def require_budget(duration):
        if deadline - time.monotonic() < duration + 120:
            raise BudgetExpired("insufficient remaining time for another cell and cleanup")

    def expire(signum, frame):
        raise BudgetExpired("budget reached; cleaning up owned processes")

    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, max(1, options.budget_hours * 3600 - 120))
    checkpoint()
    try:
        directory = output / "calibration"
        args = cell_settings(baseline, directory, jobs[0])
        args.r_probe = baseline["reference_settings"]["r_probe"]
        bootstrap, _ = runner.scaled_timings(args, baseline["calibration"]["nominal_qps"])
        require_budget(bootstrap.calibration_seconds + 90)
        directory.mkdir()
        runner.check_cpu_quota(args)
        print("START fresh common calibration", flush=True)
        calibration = runner.calibrate(bootstrap, directory, runner.experiment_placement(args))
        state["calibration"] = calibration
        checkpoint()
        for job in jobs:
            identity = (f'{job["policy"]}-budget{job["budget_multiplier"]}-'
                        f'{job["load"]:g}-seed{job["seed"]}')
            args = cell_settings(baseline, output / identity, job)
            effective, timing = runner.scaled_timings(args, calibration["nominal_qps"])
            require_budget(effective.phase_seconds + effective.request_timeout_ms / 1000 + 90)
            cell = {**job, "status": "running", "directory": str(args.out)}
            state["cells"].append(cell)
            state["active"] = identity
            state["timing"] = timing
            checkpoint()
            print(f"START {identity}", flush=True)
            try:
                manifest = runner.run(args, calibration=calibration)
                trial = manifest["trials"][0]
                cell["summary"] = analysis.summarize_trial(trial, manifest["deadline_us"])[0]
                cell["relationships"] = relationship_metrics(manifest)
                cell["transport"] = transport_metrics(trial)
                cell["ages"] = report_ages(trial)
                key = f'{job["seed"]}-{job["load"]}'
                fingerprint = cell["relationships"]["scheduled_workload_sha256"]
                if key in state["workload_hashes"] and state["workload_hashes"][key] != fingerprint:
                    raise RuntimeError(f"scheduled workload mismatch in {key}")
                state["workload_hashes"][key] = fingerprint
                cell["status"] = "complete"
            except BaseException as error:
                cell["status"] = "interrupted" if isinstance(error, BudgetExpired) else "failed"
                cell["error"] = f"{type(error).__name__}: {error}"
                raise
            finally:
                checkpoint()
            print(f"FINISH {identity}; p99={cell['summary']['p99_us']/1000:.1f} wall ms; "
                  f"reports/query={cell['transport']['lifetime_reports_per_sent_query']:.2f}", flush=True)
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
    if state["status"] == "complete":
        plot_results(output, state)
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--budget-hours", type=float, default=3)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.budget_hours) or args.budget_hours <= 0:
        parser.error("budget-hours must be finite and positive")
    run(args)
