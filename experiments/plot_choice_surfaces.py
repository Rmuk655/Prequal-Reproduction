"""Offline choice/staleness surfaces and mean-response curves from saved trials."""

import argparse
import csv
import hashlib
import itertools
import json
import math
from pathlib import Path
import statistics

from experiments.compare_ll_clients import write_table
from experiments.plot_stale_info import server_observations
from metrics import analysis


def request_means(manifest):
    """Keep the original arrival cohort and explicitly penalize every failure."""
    trial = manifest["trials"][0]
    phase = trial["phases"][0]
    start = (phase["start_s"] + trial["warmup_s"]) * 1e6
    end = phase["end_s"] * 1e6
    paths = sorted(Path(trial["path"]).glob("client-*.csv"))
    if not paths:
        raise ValueError(f"no client CSVs in {trial['path']}")
    requests = successes = failures = 0
    capped_total = successful_total = 0.0
    for path in paths:
        with path.open() as stream:
            for row in csv.DictReader(stream):
                if not start <= int(row["scheduled_us"]) < end:
                    continue
                requests += 1
                if int(row["status"]) == 0:
                    latency = float(row["latency_us"])
                    successful_total += latency
                    capped_total += min(latency, manifest["deadline_us"])
                    successes += 1
                else:
                    capped_total += manifest["deadline_us"]
                    failures += 1
    if not requests:
        raise ValueError(f"no measured requests in {trial['path']}")
    return {
        "requests": requests, "failures": failures,
        "capped_mean_us": capped_total / requests,
        "successful_mean_us": successful_total / successes if successes else None,
    }


def load_rows(directory, profile):
    checkpoint = directory / ("stale_info.json" if profile == "yarp" else "comparison.json")
    state = json.loads(checkpoint.read_text())
    if state["status"] != "complete":
        raise ValueError(f"complete measurements required: {checkpoint}")
    rows = []
    for cell in state["cells"]:
        manifest = json.loads(Path(cell["manifest"]).read_text())
        if manifest["status"] != "complete" or manifest["source_commit"] != state["source_commit"]:
            raise ValueError(f"incomplete or mismatched source: {cell['manifest']}")
        means = request_means(manifest)
        if any(means[name] != cell["summary"][name] for name in ("requests", "failures")):
            raise ValueError(f"raw request counts differ from checkpoint: {cell['manifest']}")
        metrics = {**cell["summary"], **means}
        if profile == "ll":
            timeline, _ = server_observations(manifest)
            metrics["rif_variance_mean"] = statistics.mean(r["rif_variance"] for r in timeline)
        key = cell["key"]
        rows.append({
            "profile": profile, "clients": key["clients"], "seed": key["seed"],
            "policy": key["policy"], "candidates": key["candidates"],
            "poll_interval_ms": key.get("poll_interval_ms"),
            "load": manifest["trials"][0]["phases"][0]["load"],
            **{name: metrics[name] for name in (
                "requests", "failures", "timeouts", "p99_us", "capped_mean_us",
                "successful_mean_us", "rif_variance_mean")},
            "deadline_miss_rate": metrics["timeouts"] / metrics["requests"],
        })
    provenance = {
        "checkpoint": str(checkpoint.resolve()),
        "sha256": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
        "source_commit": state["source_commit"], "trials": len(rows),
    }
    return state, rows, provenance


def grouped_values(rows, xfield, xs, yfield, ys, metric, seeds, scale=1):
    """Return seed means in explicit row/column order, rejecting incomplete grids."""
    matrix = []
    for y in ys:
        line = []
        for x in xs:
            group = [r for r in rows if r[xfield] == x and r[yfield] == y]
            if sorted(r["seed"] for r in group) != sorted(seeds):
                raise ValueError(f"missing/duplicate trials at {xfield}={x}, {yfield}={y}")
            values = [r[metric] / scale for r in group if r[metric] is not None]
            line.append(statistics.mean(values) if len(values) == len(group) else float("nan"))
        matrix.append(line)
    return matrix


def heatmaps(output, rows, xs, xfield, ys, yfield, seeds, name, title, xlabel, ylabel,
             xticklabels=None, baseline=None):
    import matplotlib.pyplot as plt
    from matplotlib.colors import Normalize, SymLogNorm
    import numpy as np

    specs = (
        ("capped_mean_us", "Failure-penalized capped mean (ms)", 1000),
        ("p99_us", "Failure-penalized capped p99 (ms)", 1000),
        ("rif_variance_mean", "Mean cross-replica RIF variance (requests squared)", 1),
        ("deadline_miss_rate", "Deadline-miss rate (%)", .01),
    )
    fig, axes = plt.subplots(2, 2, figsize=(13, 8), layout="constrained")
    for ax, (metric, label, scale) in zip(axes.flat, specs):
        values = np.asarray(grouped_values(rows, xfield, xs, yfield, ys, metric, seeds, scale))
        maximum = float(np.nanmax(values))
        norm = (Normalize(vmin=0, vmax=max(maximum, .1)) if metric == "deadline_miss_rate"
                else SymLogNorm(linthresh=1, vmin=0, vmax=max(maximum, 1)))
        image = ax.imshow(values, origin="lower", aspect="auto", norm=norm, cmap="viridis")
        for iy, ix in itertools.product(range(len(ys)), range(len(xs))):
            value = values[iy, ix]
            text = f"{value:.2f}" if metric == "deadline_miss_rate" else f"{value:.1f}"
            ax.text(ix, iy, text, ha="center", va="center", fontsize=8,
                    color="black" if norm(value) > .55 else "white")
        ax.set(xticks=range(len(xs)), yticks=range(len(ys)), yticklabels=ys,
               xticklabels=xticklabels if xticklabels is not None else xs,
               xlabel=xlabel, ylabel=ylabel, title=label)
        if baseline:
            if sorted(r["seed"] for r in baseline) != sorted(seeds):
                raise ValueError("missing/duplicate LL baseline trials")
            references = [r[metric] / scale for r in baseline]
            ax.set_title(f"{label}\nLL-Po2C reference: {statistics.mean(references):.2f}")
        fig.colorbar(image, ax=ax, shrink=.8)
    fig.suptitle(title + "\nCells: mean across seeds; discrete grid, no interpolation. "
                 "Color: log-like above 1 (deadline rate linear).", fontsize=11)
    analysis.save_plot(fig, output, name)
    plt.close(fig)


def mean_curves(output, state, rows):
    import matplotlib.pyplot as plt

    settings = state["settings"]
    intervals = sorted(settings["poll_intervals_ms"])
    for clients in settings["clients"]:
        subset = [r for r in rows if r["clients"] == clients]
        fig, axes = plt.subplots(1, 2, figsize=(12, 4.5), layout="constrained")
        for ax, metric, label in zip(
                axes, ("capped_mean_us", "successful_mean_us"),
                ("Failure-penalized capped mean (ms)", "Successful-request mean (ms)")):
            for count, marker, color in zip(
                    settings["candidate_counts"], ("o", "s", "^", "D", "v"),
                    ("#777777", "#2266bb", "#33aa66", "#dd8833", "#aa4488")):
                group = [r for r in subset if r["policy"] == f"yarp_po{count}c"]
                means = grouped_values(group, "poll_interval_ms", intervals, "candidates",
                                       [count], metric, settings["seeds"], 1000)[0]
                line, = ax.plot(intervals, means, marker=marker, color=color, label=f"YARP d={count}")
                for interval in intervals:
                    values = [r[metric] / 1000 for r in group
                              if r["poll_interval_ms"] == interval and r[metric] is not None]
                    ax.scatter([interval] * len(values), values, color=line.get_color(), alpha=.3, s=12)
            baselines = [r[metric] / 1000 for r in subset
                         if r["policy"] == "ll_po2c" and r[metric] is not None]
            ax.axhline(statistics.mean(baselines), color="black", linestyle="--", label="LL-Po2C")
            ax.fill_between(intervals, min(baselines), max(baselines), color="black", alpha=.06)
            ax.set(xlabel=f"Requested polling interval (ms; 0* requests "
                          f"{settings['near_instant_ms']:g} ms)",
                   ylabel=label, ylim=(0, None))
            ax.set_xticks([0, 250, 500, 750, 1000],
                          ["0*", "250", "500", "750", "1000"])
            ax.grid(alpha=.25)
            ax.legend(fontsize=8)
        fig.suptitle(f"Measured mean response time: 10 servers, {clients} clients, 85% nominal load\n"
                     "Client-private periodic polling, not the paper's shared-board update models\n"
                     "Lines: seed means; dots: seeds; LL range shaded. Left: every failure costs 5 s.",
                     fontsize=10)
        analysis.save_plot(fig, output, f"stale-mean-response-c{clients}")
        plt.close(fig)


def ll_curves(output, state, rows):
    import matplotlib.pyplot as plt

    settings = state["settings"]
    counts = sorted(settings["candidate_counts"])
    for load in settings["loads"]:
        columns = min(2, len(settings["clients"]))
        nrows = math.ceil(len(settings["clients"]) / columns)
        fig, axes = plt.subplots(nrows, columns, figsize=(6 * columns, 4 * nrows),
                                 layout="constrained", squeeze=False)
        for ax, clients in zip(axes.flat, settings["clients"]):
            group = [r for r in rows if r["clients"] == clients and r["load"] == load]
            for metric, label, style in (
                    ("capped_mean_us", "Capped failure-penalized mean", "-"),
                    ("successful_mean_us", "Successful-only mean", "--")):
                means = grouped_values(group, "candidates", counts, "clients", [clients],
                                       metric, settings["seeds"], 1000)[0]
                ax.plot(counts, means, marker="o", linestyle=style, label=label)
            for count in counts:
                values = [r["capped_mean_us"] / 1000 for r in group if r["candidates"] == count]
                ax.scatter([count] * len(values), values, color="black", alpha=.3, s=12)
            ax.set(title=f"{clients} logical clients", xlabel="Distinct sampled candidates (d)",
                   ylabel="Mean response time (ms)", xticks=counts, ylim=(0, None))
            ax.grid(alpha=.25)
            ax.legend(fontsize=8)
        for ax in list(axes.flat)[len(settings["clients"]):]:
            ax.set_visible(False)
        fig.suptitle(f"Client-local LL choices: 10 servers; {load:.0%} nominal load\n"
                     "Separate quarter-core, ten-worker profile; not a matched YARP comparison\n"
                     "Lines: mean across seeds; dots: capped per-seed means", fontsize=11)
        analysis.save_plot(fig, output, f"ll-mean-response-load{load:g}")
        plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stale-out", type=Path, default=Path("results/stale_info_sweep"))
    parser.add_argument("--ll-out", type=Path, default=Path("results/ll-candidates"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    stale, yarp_rows, yarp_provenance = load_rows(args.stale_out, "yarp")
    ll, ll_rows, ll_provenance = load_rows(args.ll_out, "ll")
    args.out.mkdir(parents=True, exist_ok=True)
    write_table(args.out / "surface-summary.csv", yarp_rows + ll_rows)
    (args.out / "provenance.json").write_text(json.dumps({
        "inputs": [yarp_provenance, ll_provenance],
        "mean_definition": "Success: min(latency, deadline); any failure: deadline.",
        "successful_mean_definition": "Mean recorded latency conditional on successful status.",
        "rif_variance_definition": "Time mean of cross-replica population variance at aligned "
                                   "250 ms samples; maximum sample age 500 ms.",
        "profiles_matched": False,
    }, indent=2) + "\n")
    settings = stale["settings"]
    for clients in settings["clients"]:
        subset = [r for r in yarp_rows if r["clients"] == clients]
        intervals = sorted(settings["poll_intervals_ms"])
        heatmaps(
            args.out, [r for r in subset if r["policy"] != "ll_po2c"],
            intervals, "poll_interval_ms", sorted(settings["candidate_counts"]), "candidates",
            settings["seeds"], f"stale-choice-surfaces-c{clients}",
            f"YARP: 10 servers, {clients} clients, 85% nominal load",
            "Requested polling interval (ms; 0* is near-instant, not an oracle)",
            "Distinct routing candidates (d)",
            xticklabels=[f"0*\n({settings['near_instant_ms']:g} ms)" if p == 0 else str(p)
                         for p in intervals],
            baseline=[r for r in subset if r["policy"] == "ll_po2c"])
    mean_curves(args.out, stale, yarp_rows)
    for load in ll["settings"]["loads"]:
        heatmaps(args.out, [r for r in ll_rows if r["load"] == load],
                 sorted(ll["settings"]["candidate_counts"]), "candidates",
                 ll["settings"]["clients"], "clients", ll["settings"]["seeds"],
                 f"ll-choice-surfaces-load{load:g}",
                 f"Client-local LL: 10 servers, {load:.0%} nominal load; separate quarter-core profile",
                 "Distinct routing candidates (d)", "Logical clients (10 client processes)")
    ll_curves(args.out, ll, ll_rows)
    print(f"Saved {len(yarp_rows) + len(ll_rows)} derived trial rows and plots in {args.out}")


if __name__ == "__main__":
    main()
