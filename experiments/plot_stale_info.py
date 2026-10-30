"""Recompute stale-cache summaries from raw CSVs and plot observed sensitivities."""

import argparse
from bisect import bisect_right
import csv
import json
import math
from pathlib import Path
import statistics

from experiments.compare_ll_clients import selection_checks, write_table
from metrics import analysis


def server_observations(manifest):
    trial = manifest["trials"][0]
    phase = trial["phases"][0]
    start, end = phase["start_s"] + trial["warmup_s"], phase["end_s"]
    servers, cpu = [], []
    for server, began in enumerate(trial["server_starts_us"]):
        with (Path(trial["path"]) / f"server-{server}.csv").open() as stream:
            rows = list(csv.DictReader(stream))
        times = [(began + int(row["elapsed_us"]) - trial["start_us"]) / 1e6 for row in rows]
        if len(times) < 2 or any(b <= a for a, b in zip(times, times[1:])):
            raise ValueError(f"insufficient/nonmonotonic server-{server} telemetry")
        selected = [r for t, r in zip(times, rows) if start <= t < end]
        if len(selected) < 2:
            raise ValueError(f"insufficient measurement telemetry for server {server}")
        cpu.append((int(selected[-1]["cpu_us"]) - int(selected[0]["cpu_us"])) /
                   (int(selected[-1]["elapsed_us"]) - int(selected[0]["elapsed_us"])))
        servers.append((times, [int(row["rif"]) for row in rows]))
    timeline = []
    for step in range(math.ceil((end - start) / .25)):
        at = start + step * .25
        values, ages = [], []
        for times, rifs in servers:
            index = bisect_right(times, at) - 1
            if index < 0 or at - times[index] > .5:
                break
            values.append(rifs[index])
            ages.append(at - times[index])
        if len(values) == len(servers):
            timeline.append({
                "time_s": at, "rif_max": max(values), "rif_min": min(values),
                "rif_mean": statistics.mean(values), "rif_variance": statistics.pvariance(values),
                "max_sample_age_ms": max(ages) * 1000,
                **{f"server_{i}_rif": value for i, value in enumerate(values)},
            })
    if not timeline:
        raise ValueError("no aligned fleet-RIF samples with <=500ms sample age")
    return timeline, statistics.mean(cpu)


def summarize(manifest):
    trial = manifest["trials"][0]
    phase = trial["phases"][0]
    start, end = phase["start_s"] + trial["warmup_s"], phase["end_s"]
    all_rows = analysis.read_requests(trial["path"])
    rows = [r for r in all_rows if start * 1e6 <= int(r["scheduled_us"]) < end * 1e6]
    result = analysis.aggregate(rows, end - start, manifest["deadline_us"])
    successes = [float(r["latency_us"]) for r in rows if int(r["status"]) == 0]
    result["successful_p99_us"] = analysis.percentile(successes, .99) if successes else None
    result["deadline_miss_rate"] = result["timeouts"] / len(rows)
    result["failure_rate"] = result["failures"] / len(rows)
    result["observed_arrival_qps"] = len(rows) / (end - start)
    result["offered_qps"] = phase["qps"]
    result["successful_completion_qps"] = sum(
        int(r["status"]) == 0 and
        start * 1e6 <= int(r["scheduled_us"]) + float(r["latency_us"]) < end * 1e6
        for r in all_rows
    ) / (end - start)
    result["client_cpu_cores"] = trial["client_cpu_seconds"] / trial["client_wall_seconds"]
    policy = phase["policy"]
    decisions = [r for r in rows if int(r["local_rif"]) >= 0]
    if not decisions:
        raise ValueError("no instrumented decisions in measurement window")
    if policy == "ll_po2c":
        violations = selection_checks(decisions, policy, manifest["settings"]["servers"])[
            "selection_violations"]
        result.update(cache_fallback_fraction=0, sampled_cache_unavailable_fraction=0)
        for kind in ("sampled_cache_age", "selected_cache_age", "selected_cache_age_upper"):
            for label in ("p50", "p99"):
                result[f"{kind}_{label}_us"] = None
    else:
        count = int(policy[7:-1])
        violations, cache_ages, cache_unavailable = 0, [], 0
        selected_ages, selected_upper_ages = [], []
        for row in decisions:
            candidates = [int(item.split(":")[0]) for item in row["candidate_counts"].split(";")]
            rifs = [int(value) for value in row["candidate_cache_rifs"].split(";")]
            ages = [int(value) for value in row["candidate_cache_age_us"].split(";")]
            upper = [int(value) for value in row["candidate_cache_age_upper_us"].split(";")]
            valid = (len(candidates) == count and len(set(candidates)) == count and
                     len(rifs) == len(ages) == len(upper) == count)
            if not valid:
                raise ValueError(f"invalid cached-candidate diagnostics for {policy}")
            cache_unavailable += sum(value < 0 for value in ages)
            cache_ages.extend(value for value in ages if value >= 0)
            for lower, higher in zip(ages, upper):
                if lower >= 0 and higher < lower:
                    raise ValueError("cache-age upper bound precedes receipt-age lower bound")
            if not int(row["cache_fallback"]):
                chosen = int(row["server"])
                valid &= chosen in candidates and all(0 <= age <= 2_000_000 for age in ages)
                if chosen in candidates:
                    index = candidates.index(chosen)
                    valid &= (rifs[index] == min(rifs) == int(row["selected_cache_rif"])
                              and ages[index] == int(row["selected_cache_age_us"])
                              and upper[index] == int(row["selected_cache_age_upper_us"]))
            violations += not valid
            age, higher = int(row["selected_cache_age_us"]), int(row["selected_cache_age_upper_us"])
            if age >= 0:
                if higher < age:
                    raise ValueError("selected cache age has invalid bounds")
                selected_ages.append(age)
                selected_upper_ages.append(higher)
        result["cache_fallback_fraction"] = statistics.mean(int(r["cache_fallback"]) for r in decisions)
        result["sampled_cache_unavailable_fraction"] = cache_unavailable / (count * len(decisions))
        for kind, values in (("sampled_cache_age", cache_ages),
                             ("selected_cache_age", selected_ages),
                             ("selected_cache_age_upper", selected_upper_ages)):
            for label, q in (("p50", .5), ("p99", .99)):
                result[f"{kind}_{label}_us"] = analysis.percentile(values, q) if values else None
    result["selection_violations"] = violations
    if violations:
        raise ValueError(f"{violations} invalid {policy} routing decisions")
    timeline, cpu = server_observations(manifest)
    maxima = [row["rif_max"] for row in timeline]
    variances = [row["rif_variance"] for row in timeline]
    result.update(
        work_cpu_fraction=cpu,
        rif_snapshot_count=len(timeline),
        rif_max_observed=max(maxima),
        rif_fleet_max_p99=analysis.percentile(maxima, .99),
        rif_variance_mean=statistics.mean(variances),
        rif_variance_p99=analysis.percentile(variances, .99),
        rif_variance_max=max(variances),
    )
    return result, timeline


def plot(output, state):
    import matplotlib.pyplot as plt
    intervals = sorted(state["settings"]["poll_intervals_ms"])
    colors = ("#777777", "#2266bb", "#33aa66", "#dd8833", "#aa4488")
    markers = ("o", "s", "^", "D", "v")
    specifications = (
        ("p99_us", "Deadline-capped, failure-penalized p99 (ms)", "stale-info-p99", 1000, True),
        ("successful_p99_us", "Successful-request p99 (ms)", "stale-info-successful-p99", 1000, True),
        ("p50_us", "Deadline-capped, failure-penalized p50 (ms)", "stale-info-p50", 1000, True),
        ("p90_us", "Deadline-capped, failure-penalized p90 (ms)", "stale-info-p90", 1000, True),
        ("p999_us", "Deadline-capped, failure-penalized p99.9 (ms)", "stale-info-p999", 1000, True),
        ("rif_fleet_max_p99", "p99 of sampled fleet-maximum RIF", "stale-info-rif", 1, False),
        ("rif_variance_mean", "Mean cross-replica RIF variance", "stale-info-rif-variance", 1, False),
        ("deadline_miss_rate", "Deadline-miss rate (%)", "stale-info-deadlines", .01, False),
        ("failure_rate", "All-failure rate (%)", "stale-info-failures", .01, False),
        ("selected_cache_age_p99_us", "Selected cache receipt age p99 (ms; lower bound)",
         "stale-info-age", 1000, False),
    )
    clients = state["settings"]["clients"]
    for metric, ylabel, name, scale, log in specifications:
        columns = min(2, len(clients))
        fig, axes = plt.subplots(math.ceil(len(clients) / columns), columns,
                                 figsize=(7 * columns, 4.5 * math.ceil(len(clients) / columns)),
                                 squeeze=False)
        for ax, client_count in zip(axes.flat, clients):
            cells = [c for c in state["cells"] if c["key"]["clients"] == client_count]
            for count, color, marker in zip(state["settings"]["candidate_counts"], colors, markers):
                groups = [[c["summary"] for c in cells if c["key"]["policy"] == f"yarp_po{count}c"
                           and c["key"]["poll_interval_ms"] == interval] for interval in intervals]
                means = []
                for interval, group in zip(intervals, groups):
                    values = [r[metric] / scale for r in group if r[metric] is not None]
                    means.append(statistics.mean(values) if values else math.nan)
                    ax.scatter([interval] * len(values), values, color=color, alpha=.3, s=12)
                    censored_key = metric.removesuffix("_us") + "_censored"
                    if any(r.get(censored_key, False) for r in group):
                        ax.scatter([interval], [means[-1]], marker="x", color=color, s=70)
                ax.plot(intervals, means, marker=marker, color=color, label=f"YARP d={count}")
            baselines = [c["summary"][metric] / scale for c in cells
                         if c["key"]["policy"] == "ll_po2c" and c["summary"][metric] is not None]
            if baselines:
                ax.axhline(statistics.mean(baselines), color="black", linestyle="--",
                           label="LL-Po2C (once/seed)")
                ax.fill_between(intervals, min(baselines), max(baselines), color="black", alpha=.06)
            expected = (1 + len(state["settings"]["candidate_counts"]) * len(intervals)) * len(
                state["settings"]["seeds"])
            ax.set(xlabel="Requested polling interval (ms; not measured state age)", ylabel=ylabel,
                   title=f"{client_count} logical clients; {len(cells)}/{expected} trials",
                   xscale="symlog", xticks=intervals)
            ax.set_xticklabels([f"0*\n({state['settings']['near_instant_ms']:g}ms)"
                                if value == 0 else f"{value:g}" for value in intervals])
            if log:
                ax.set_yscale("log")
            else:
                ax.set_ylim(bottom=0)
            ax.grid(True, which="both", alpha=.25)
            ax.legend(fontsize=8, loc="best")
        for ax in list(axes.flat)[len(clients):]:
            ax.set_visible(False)
        fig.suptitle(f"Stale server-RIF cache sensitivity ({state['status']})\n"
                     "10 servers; 85% nominal work load; *near-instant, not an oracle\n"
                     "Lines: seed means; dots: seeds; LL shading: seed range\n"
                     "Crosses: failure-limited quantiles", fontsize=10)
        fig.tight_layout()
        analysis.save_plot(fig, output, name)
        plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args(argv)
    state = json.loads((args.out / "stale_info.json").read_text())
    if state["status"] != "complete" and not args.allow_partial:
        raise ValueError("partial checkpoint: use --allow-partial to label incomplete coverage")
    cells = []
    for cell in state["cells"]:
        manifest = json.loads(Path(cell["manifest"]).read_text())
        if manifest["status"] != "complete":
            raise ValueError(f"incomplete raw trial: {cell['manifest']}")
        summary, timeline = summarize(manifest)
        write_table(Path(cell["manifest"]).parent / "rif-timeline.csv", timeline)
        cells.append({**cell, "summary": summary})
    if not cells:
        raise ValueError("no saved measurements to plot")
    view = {**state, "cells": cells}
    write_table(args.out / "summary.csv", [
        {**c["key"], "effective_poll_ms": c["effective_poll_ms"], **c["summary"]} for c in cells
    ])
    plot(args.out, view)


if __name__ == "__main__":
    main()
