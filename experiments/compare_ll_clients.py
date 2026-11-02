"""Compare independent logical-client counts with a fixed fleet and offered load."""

import argparse
from collections import Counter, defaultdict
import csv
import json
import math
from pathlib import Path
import random
import statistics
import subprocess

from experiments import run_experiment as runner
from metrics import analysis


def selection_checks(rows, policy, servers):
    tied = first = violations = 0
    for row in rows:
        pairs = [tuple(map(int, item.split(":"))) for item in row["candidate_counts"].split(";")]
        candidates = [server for server, _ in pairs]
        minimum = min(count for _, count in pairs)
        ties = [server for server, count in pairs if count == minimum]
        chosen = int(row["server"])
        valid = (chosen in ties and minimum == int(row["local_rif"]) and
                 len(ties) == int(row["minimum_ties"]) and
                 len(candidates) == len(set(candidates)))
        if policy in ("least_loaded", "least_loaded_cyclic"):
            previous = int(row["previous_server"])
            eligible = [s for s in ties if s != previous or len(ties) == 1]
            def distance(server):
                forward = (server - previous) % servers
                return forward if policy == "least_loaded_cyclic" else min(
                    forward, (previous - server) % servers)
            expected = min(eligible, key=distance) if previous >= 0 else ties[0]
            valid &= chosen == expected
        elif policy.startswith("ll_po") and policy.endswith("c"):
            valid &= len(candidates) == min(int(policy[5:-1]), servers)
        violations += not valid
        if len(ties) > 1:
            tied += 1
            first += chosen == ties[0]
    return {"minimum_tie_fraction": tied / len(rows),
            "tie_choose_first_fraction": first / tied if tied else None,
            "selection_violations": violations}


def coincidence_histogram(rows, servers, start_us, end_us):
    result = []
    for width in (1000, 5000, 10000):
        windows = math.ceil((end_us - start_us) / width)
        groups = defaultdict(set)
        for row in rows:
            at = int(row["dispatch_us"])
            if start_us <= at < end_us:
                groups[(int(row["server"]), (at - start_us) // width)].add(int(row["logical_client"]))
        for server in range(servers):
            histogram = Counter(len(clients) for (s, _), clients in groups.items() if s == server)
            histogram[0] = windows - sum(histogram.values())
            for clients, count in sorted(histogram.items()):
                result.append({"bin_ms": width // 1000, "server": server,
                               "distinct_clients": clients, "windows": count})
    return result


def diagnostics(manifest):
    trial = manifest["trials"][0]
    settings = manifest["settings"]
    phase = trial["phases"][0]
    start = phase["start_s"] + trial["warmup_s"]
    end = phase["end_s"]
    duration = end - start
    all_rows = analysis.read_requests(trial["path"])
    rows = [r for r in all_rows if start * 1e6 <= int(r["scheduled_us"]) < end * 1e6]
    choices = [r for r in rows if int(r["server"]) >= 0 and int(r["local_rif"]) >= 0]
    if not choices:
        raise RuntimeError("no instrumented routing decisions")
    checks = selection_checks(choices, phase["policy"], settings["servers"])
    if checks["selection_violations"]:
        raise RuntimeError(f"invalid selection diagnostics: {checks}")
    admitted = [r for r in choices if int(r["rif_at_admission"]) > 0]
    if not admitted:
        raise RuntimeError("no server admission feedback")
    local = [int(r["local_rif"]) for r in choices]
    actual = [int(r["rif_at_admission"]) for r in admitted]
    # Admission RIF includes this query; selection's local count does not.
    gap = [int(r["rif_at_admission"]) - int(r["local_rif"]) - 1 for r in admitted]
    cpu = [u / 100 for t, u in analysis.cpu_samples(trial, settings["allocation"]) if start <= t < end]
    if not cpu:
        raise RuntimeError("no backend CPU samples in measurement interval")
    completed = sum(int(r["status"]) == 0 and
                    start * 1e6 <= int(r["scheduled_us"]) + float(r["latency_us"]) < end * 1e6
                    for r in all_rows)
    summary = {
        **analysis.aggregate(rows, duration, manifest["deadline_us"]), **checks,
        "offered_qps": phase["qps"], "observed_arrival_qps": len(rows) / duration,
        "successful_completion_qps": completed / duration,
        "client_cpu_seconds": trial["client_cpu_seconds"],
        "client_wall_seconds": trial["client_wall_seconds"],
        "work_cpu_in_allocations": statistics.mean(cpu),
        "selected_zero_fraction": local.count(0) / len(local),
        "local_rif_p50": analysis.percentile(local, .5),
        "local_rif_p99": analysis.percentile(local, .99),
        "admission_rif_p50": analysis.percentile(actual, .5),
        "admission_rif_p99": analysis.percentile(actual, .99),
        "rif_gap_p50": analysis.percentile(gap, .5),
        "rif_gap_p99": analysis.percentile(gap, .99),
    }
    server_rows = []
    for server in range(settings["servers"]):
        selected = [r for r in choices if int(r["server"]) == server]
        server_rows.append({
            "server": server, "choices": len(selected), "share": len(selected) / len(choices),
            "successful_requests": sum(int(r["status"]) == 0 for r in selected),
        })
    logical_rows = []
    for client in range(settings["clients"]):
        full = [r for r in all_rows if int(r["logical_client"]) == client]
        selected = [r for r in rows if int(r["logical_client"]) == client]
        logical_rows.append({
            "logical_client": client, "requests": len(selected),
            "first_server": int(min(full, key=lambda r: int(r["scheduled_us"]))["server"]) if full else None,
            "initial_previous_server": int(min(full, key=lambda r: int(r["scheduled_us"]))["previous_server"]) if full else None,
            "successful_requests": sum(int(r["status"]) == 0 for r in selected),
        })
    # Coincidences use dispatch time, unlike arrival-cohort latency percentiles.
    dispatches = [r for r in all_rows if int(r["server"]) >= 0 and int(r["local_rif"]) >= 0]
    return summary, server_rows, logical_rows, coincidence_histogram(
        dispatches, settings["servers"], round(start * 1e6), round(end * 1e6))


def write_table(path, rows):
    if not rows:
        raise RuntimeError(f"no rows for {path}")
    with path.open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def save_reports(output, state):
    for name in ("summary", "server-distribution", "logical-clients", "coincidences"):
        rows = [{**cell["key"], **row} for cell in state["cells"]
                for row in ([cell[name]] if name == "summary" else cell[name])]
        if rows:
            write_table(output / f"{name}.csv", rows)
    runner.write_manifest(output / "comparison.json", state)


def plot(output, state):
    if state["settings"].get("candidate_counts") is not None:
        return plot_candidates(output, state)
    import matplotlib.pyplot as plt
    loads = state["settings"]["loads"]
    fig, axes = plt.subplots(1, len(loads), figsize=(5 * len(loads), 4), squeeze=False)
    for ax, load in zip(axes[0], loads):
        variants = ([("least_loaded_cyclic", "LL forward cyclic", "#4488cc"),
                     ("least_loaded_random", "LL random ties", "#55aa44"),
                     ("ll_po2c", "LL-Po2C", "#ee8833")] if state["settings"].get("tie_controls") else
                    [("least_loaded", "LL", "#4488cc"), ("ll_po2c", "LL-Po2C", "#ee8833")])
        for policy, label, color in variants:
            values = []
            for clients in state["settings"]["clients"]:
                tails = [cell["summary"]["p99_us"] / 1000 for cell in state["cells"]
                         if cell["key"]["policy"] == policy and cell["key"]["load"] == load
                         and cell["key"]["clients"] == clients]
                values.append(statistics.mean(tails))
                ax.scatter([clients] * len(tails), tails, s=12, alpha=.4, color=color)
            ax.plot(state["settings"]["clients"], values, marker="o", label=label, color=color)
        ax.set(xlabel="Logical clients (10 client processes)", ylabel="p99 latency (ms)",
               title=f"{load:.0%} offered load", xticks=state["settings"]["clients"])
        ax.set_ylim(bottom=0)
        ax.legend()
    fig.tight_layout()
    analysis.save_plot(fig, output, "ll-tie-controls" if state["settings"].get("tie_controls") else "ll-client-count")
    plt.close(fig)


def plot_candidates(output, state):
    import matplotlib.pyplot as plt
    counts = state["settings"]["candidate_counts"]
    clients = state["settings"]["clients"]
    for load in state["settings"]["loads"]:
        columns = min(2, len(clients))
        fig, axes = plt.subplots(math.ceil(len(clients) / columns), columns,
                                 figsize=(6 * columns, 4 * math.ceil(len(clients) / columns)),
                                 squeeze=False)
        for ax, client_count in zip(axes.flat, clients):
            groups = [[c for c in state["cells"] if c["key"]["clients"] == client_count
                       and c["key"]["load"] == load and c["key"]["candidates"] == d]
                      for d in counts]
            for label, color in zip(analysis.QUANTILES, ("#4488cc", "#55aa44", "#ee8833", "#aa4488")):
                means = []
                for d, group in zip(counts, groups):
                    values = [c["summary"][label + "_us"] / 1000 for c in group]
                    means.append(statistics.mean(values) if values else math.nan)
                    ax.scatter([d] * len(values), values, color=color, alpha=.3, s=12)
                    if any(c["summary"][label + "_censored"] for c in group):
                        ax.scatter([d], [means[-1]], marker="x", color=color, s=60)
                ax.plot(counts, means, marker="o", color=color,
                        label="p99.9" if label == "p999" else label)
            covered = sum(len(group) for group in groups)
            ax.set(title=f"{client_count} logical clients ({covered}/"
                         f"{len(counts) * len(state['settings']['seeds'])} trials)",
                   xlabel="Distinct sampled candidates (d)",
                   ylabel="Deadline-penalized latency (ms)", xticks=counts)
            ax.set_ylim(bottom=0)
            ax.grid(alpha=.2)
            ax.legend()
        for ax in list(axes.flat)[len(clients):]:
            ax.set_visible(False)
        fig.suptitle(f"Local LL power-of-d choices: 10 servers, 10 client processes, {load:.0%} load\n"
                     "Lines: mean per-seed quantiles; dots: individual seeds; "
                     "x: at least one timeout-limited quantile")
        fig.tight_layout()
        analysis.save_plot(fig, output, f"ll-candidates-load{load:g}")
        plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--clients", nargs="+", type=int)
    parser.add_argument("--seeds", nargs="+", type=int, default=[701, 702, 703])
    parser.add_argument("--loads", nargs="+", type=float, default=[.7, .9])
    parser.add_argument("--measurement-seconds", type=float, default=90)
    parser.add_argument("--warmup-seconds", type=float, default=10)
    parser.add_argument("--resume", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tie-controls", action="store_true")
    mode.add_argument("--candidate-counts", nargs="+", type=int, choices=range(1, 11))
    parser.add_argument("--calibration-from", type=Path)
    args = parser.parse_args(argv)
    if args.clients is None:
        args.clients = [10, 20, 50, 100] if args.candidate_counts else [10, 25, 50, 100]
    if (args.tie_controls or args.candidate_counts) and args.calibration_from is None:
        args.calibration_from = runner.ROOT / "results/ll-client-count/comparison.json"
    if (any(c < 10 or c > 1000 for c in args.clients) or len(set(args.clients)) != len(args.clients)
            or any(s < 0 for s in args.seeds) or len(set(args.seeds)) != len(args.seeds)
            or any(not math.isfinite(x) or x <= 0 for x in args.loads)
            or len(set(args.loads)) != len(args.loads)
            or (args.candidate_counts is not None
                and len(set(args.candidate_counts)) != len(args.candidate_counts))
            or not math.isfinite(args.measurement_seconds) or args.measurement_seconds <= 0
            or not math.isfinite(args.warmup_seconds) or args.warmup_seconds < 0):
        parser.error("invalid client counts, seeds, loads or measurement windows")
    output = args.out.resolve()
    path = output / "comparison.json"
    settings = {k: str(v.resolve()) if isinstance(v, Path) else v
                for k, v in vars(args).items() if k not in ("out", "resume")
                and (k != "candidate_counts" or v is not None)}
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=runner.ROOT, text=True).strip()
    if args.resume:
        state = json.loads(path.read_text())
        if state["source_commit"] != commit or state["settings"] != settings:
            raise ValueError("resume requires the same source commit and experiment settings")
    else:
        output.mkdir(parents=True, exist_ok=False)
        state = {"source_commit": commit, "settings": settings, "cells": [], "status": "calibrating"}
    runner.write_manifest(path, state)
    base = runner.options([
        "--config", str(runner.ROOT / "experiments/configs/selection_rules_calibrated.yaml"),
        "--servers", "10", "--pool-size", "6",
        "--out", str(output), "--figure", "7", "--client-processes", "10",
        "--routing-diagnostics", "--no-plot",
    ])
    base.clients = base.servers = base.workers = 10
    base.retain_latency = base.work_conserving = False
    base.antagonist_pattern, base.antagonist_multiplier = "exponential", 8
    base.antagonist_on_ms, base.antagonist_off_ms = 2000, 8000
    base.repeats = 1
    base.phase_seconds = args.measurement_seconds + args.warmup_seconds
    base.warmup_seconds = args.warmup_seconds
    try:
        state.pop("error", None)
        if args.calibration_from:
            frozen = json.loads(args.calibration_from.read_text())["calibration"]
            if "calibration" in state and state["calibration"] != frozen:
                raise ValueError("saved calibration differs from the requested frozen reference")
            state["calibration"] = frozen
            state["calibration_source"] = str(args.calibration_from.resolve())
        if "calibration" not in state:
            state["calibration"] = runner.calibrate(base, output, runner.placement(10))
            runner.write_manifest(path, state)
        state["status"] = "running"
        policies = ([f"ll_po{d}c" for d in args.candidate_counts] if args.candidate_counts else
                    ("least_loaded_cyclic", "least_loaded_random", "ll_po2c") if args.tie_controls else
                    ("least_loaded", "ll_po2c"))
        jobs = [(clients, policy, load, seed) for clients in args.clients
                for policy in policies for load in args.loads for seed in args.seeds]
        random.Random(709).shuffle(jobs)
        for clients, policy, load, seed in jobs:
            key = {"clients": clients, "policy": policy, "load": load, "seed": seed}
            if args.candidate_counts:
                key["candidates"] = int(policy[5:-1])
            if any(cell["key"] == key for cell in state["cells"]):
                continue
            base.clients, base.policies, base.loads, base.repeat_seeds = clients, [policy], [load], [seed]
            directory = output / "cells" / f"c{clients}-{policy}-{load:g}-s{seed}"
            directory.parent.mkdir(exist_ok=True)
            base.out = str(directory)
            print(f"LL comparison: {key}", flush=True)
            if (directory / "manifest.json").exists():
                manifest = json.loads((directory / "manifest.json").read_text())
                if manifest["status"] != "complete":
                    raise RuntimeError(f"incomplete cell retained at {directory}; move it before resuming")
            else:
                manifest = runner.run(base, state["calibration"])
            summary, servers, logical, coincidences = diagnostics(manifest)
            state["cells"].append({"key": key, "manifest": str(directory / "manifest.json"),
                                   "summary": summary, "server-distribution": servers,
                                   "logical-clients": logical, "coincidences": coincidences})
            save_reports(output, state)
        plot(output, state)
        state["status"] = "complete"
    except BaseException as error:
        state["status"], state["error"] = "failed", str(error)
        raise
    finally:
        save_reports(output, state)
    print(f"Saved {path}; status={state['status']}", flush=True)


if __name__ == "__main__":
    main()
