"""Aggregate raw requests without hiding failures, and draw Figures 6 and 7."""

import argparse
import csv
import json
import math
from pathlib import Path


POLICIES = [
    "random", "round_robin", "wrr", "least_loaded", "ll_po2c",
    "yarp_po2c", "linear", "c3", "prequal",
]
LABELS = ["Random", "RR", "WRR", "LL", "LL-Po2C", "YARP-Po2C", "Linear", "C3", "Prequal"]
QUANTILES = {"p50": .5, "p90": .9, "p99": .99, "p999": .999}


def percentile(values, q):
    if not values:
        raise ValueError("cannot compute a percentile of no requests")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q) - 1)]


def aggregate(records, duration_s, deadline_us=5_000_000):
    """Failure-penalized quantiles; raw statuses remain available separately."""
    if duration_s <= 0 or not records:
        raise ValueError("a measurement must have positive duration and requests")
    failures = sum(int(r["status"]) != 0 for r in records)
    values = [
        min(float(r["latency_us"]), deadline_us) if int(r["status"]) == 0 else deadline_us
        for r in records
    ]
    result = {
        "requests": len(records), "failures": failures,
        "timeouts": sum(int(r["status"]) == 2 for r in records),
        "dropped": sum(int(r["status"]) == 3 for r in records),
        "errors_per_s": failures / duration_s,
    }
    if "dispatch_us" in records[0]:
        result["dispatch_delay_p99_us"] = percentile(
            [max(0, int(r["dispatch_us"]) - int(r["scheduled_us"])) for r in records], .99
        )
    if "server_latency_us" in records[0] and "service_time_us" in records[0]:
        queue = [
            max(0, float(r["server_latency_us"]) - float(r["service_time_us"]))
            for r in records if int(r["status"]) == 0
        ]
        result["successful_mean_queue_us"] = sum(queue) / len(queue) if queue else None
    for name, q in QUANTILES.items():
        result[name + "_us"] = percentile(values, q)
        # A clipped but successful finite observation is not a timeout.
        result[name + "_censored"] = math.ceil(q * len(records)) > len(records) - failures
        result[name + "_timeout"] = (
            math.ceil(q * len(records)) > len(records) - result["timeouts"]
        )
    return result


def read_requests(directory):
    paths = sorted(Path(directory).glob("client-*.csv"))
    if not paths:
        raise ValueError(f"no client CSVs in {directory}")
    records = []
    for path in paths:
        with path.open() as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None:
                raise ValueError(f"client CSV has no header: {path}")
            rows = list(reader)
        # Each client process is an independent Poisson arrival stream. At
        # low per-process rates, a stream can legitimately receive zero
        # arrivals; its header-only CSV must not invalidate the aggregate run.
        records.extend(rows)
    if not records:
        raise ValueError(f"no requests across client CSVs in {directory}")
    return records


def summarize_trial(trial, deadline_us):
    records = read_requests(trial["path"])
    result = []
    for phase in trial["phases"]:
        start = phase["start_s"] + trial["warmup_s"]
        end = phase["end_s"]
        selected = [
            r for r in records
            if start * 1e6 <= int(r["scheduled_us"]) < end * 1e6
            and r["policy"] == phase["policy"]
        ]
        result.append({
            "policy": phase["policy"], "load": phase["load"], "repeat": trial["repeat"],
            "seed": trial.get("seed"),
            "start_s": start, "end_s": end,
            **aggregate(selected, end - start, deadline_us),
        })
    return result


def cpu_samples(trial, allocation, window_s=None):
    """Actual work-thread CPU / nominal allocation; no synthetic antagonist CPU."""
    if not math.isfinite(allocation) or allocation <= 0:
        raise ValueError("CPU allocation must be finite and positive")
    if window_s is not None and (not math.isfinite(window_s) or window_s <= 0):
        raise ValueError("CPU window must be finite and positive")
    samples = []
    for path in sorted(Path(trial["path"]).glob("server-*.csv")):
        server = int(path.stem.split("-")[1])
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
        if window_s is not None:
            import numpy as np

            times = [(trial["server_starts_us"][server] + int(r["elapsed_us"])
                      - trial["start_us"]) / 1e6 for r in rows]
            counters = [int(r["cpu_us"]) for r in rows]
            if len(times) < 2 or any(b <= a for a, b in zip(times, times[1:])) or any(
                b < a for a, b in zip(counters, counters[1:])
            ):
                raise ValueError(f"insufficient/nonmonotonic CPU counters in {path}")
            start = max(0, math.ceil(times[0] / window_s) * window_s)
            end = min(times[-1], trial["phases"][-1]["end_s"])
            edges = np.arange(start, end + 1e-8, window_s)
            # Interpolate cumulative counters, not utilization; never extrapolate
            # uncovered windows or average unequal-duration samples equally.
            cpu = np.interp(edges, times, counters)
            samples.extend(
                (float(t), float(delta / (window_s * 1e6) / allocation * 100))
                for t, delta in zip(edges[:-1] + window_s / 2, np.diff(cpu))
            )
            continue
        previous = None
        for row in rows:
            elapsed = int(row["elapsed_us"])
            cpu = int(row["cpu_us"])
            if previous is not None and elapsed > previous[0]:
                t = (trial["server_starts_us"][server] + elapsed - trial["start_us"]) / 1e6
                utilization = (cpu - previous[1]) / (elapsed - previous[0]) / allocation * 100
                samples.append((t, utilization))
            previous = (elapsed, cpu)
    return samples


def save_plot(figure, output, name):
    figure.savefig(output / f"{name}.png", dpi=180)
    path = output / f"{name}.svg"
    figure.savefig(path)
    path.write_text("\n".join(line.rstrip() for line in path.read_text().splitlines()) + "\n")


def plot_figure6(manifest, output, trial_index=0, plot_name="figure6"):
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.ticker import FixedLocator, FuncFormatter, MultipleLocator

    fig, axes = plt.subplots(3, 1, figsize=(8, 10), sharex=True)
    fig.subplots_adjust(left=.14, right=.88, top=.85, bottom=.11, hspace=.65)
    trial = manifest["trials"][trial_index]
    records = read_requests(trial["path"])
    bins = {}
    for r in records:
        bins.setdefault(int(r["scheduled_us"]) // 1_000_000, []).append(r)
    times, points = [], []
    for second, rows in sorted(bins.items()):
        times.append(second + .5)
        points.append(aggregate(rows, 1, manifest["deadline_us"]))
    for name, color in zip(QUANTILES, ("#ff4444", "#66bb44", "#4488ff", "#aa44ff")):
        label = "p99.9" if name == "p999" else name
        axes[0].plot(times, [p[name + "_us"] for p in points],
                     label=label, color=color, linewidth=.8)
    minimum = min(p["p50_us"] for p in points)
    axes[0].set(yscale="log", ylim=(max(1, minimum * .8), manifest["deadline_us"] * 1.1),
                ylabel="Latency (us)")
    axes[0].yaxis.set_major_locator(FixedLocator(
        [scale * 10 ** exponent for exponent in range(3, 12) for scale in (1, 2, 5)]
    ))
    axes[0].yaxis.set_major_formatter(FuncFormatter(
        lambda value, _: f"{value / 1e6:g}M" if value >= 1e6 else f"{value / 1000:g}k"
    ))
    axes[0].legend(ncol=4, loc="lower center", bbox_to_anchor=(.5, 1), frameon=False, fontsize=8)
    axes[1].plot(times, [p["errors_per_s"] for p in points], color="#ff4444", linewidth=.8)
    axes[1].set(ylabel="Errors / second")
    axes[1].set_ylim(bottom=0)
    settings = manifest["settings"]
    shared = settings.get("servers_per_core", 1) > 1
    window_s = 5 if shared else 1
    samples = cpu_samples(trial, settings["allocation"], window_s=window_s)
    if not samples:
        raise ValueError("no backend CPU samples")
    duration = trial["phases"][-1]["end_s"]
    # Keep the real burst range, even when it exceeds the paper's 250% axis.
    upper_cpu = max(250, math.ceil(max(u for _, u in samples) / 50) * 50)
    colors = LinearSegmentedColormap.from_list(
        "cpu_counts", ["#ffdd00", "#ff9900", "#ee3300", "#990000"]
    )
    heatmap = axes[2].hist2d(
        [t for t, _ in samples], [u for _, u in samples],
        bins=([i * window_s for i in range(math.ceil(duration / window_s) + 1)],
              range(0, upper_cpu + 5, 5)),
        cmap=colors, cmin=1, vmin=0, rasterized=True,
    )
    axes[2].set(ylabel="CPU (% of allocation)")
    axes[2].axhline(100, color="black", linestyle="--", linewidth=.7, alpha=.6)
    axes[2].yaxis.set_major_locator(MultipleLocator(50))
    bounds = axes[2].get_position()
    colorbar = fig.add_axes([bounds.x1 + .015, bounds.y0, .018, bounds.height])
    fig.colorbar(heatmap[3], cax=colorbar,
                 label=f"Backend windows / bin ({window_s:g} s x 5% allocation)")
    with (output / f"{plot_name}-cpu-windows.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["window_center_s", "cpu_percent_of_allocation"])
        writer.writerows(samples)
    for ax, caption in zip(axes, ("(a) Tail Latency", "(b) Errors",
                                  "(c) Distribution of CPU Utilization")):
        ax.set_xlim(0, duration)
        ax.grid(linestyle=(0, (2, 3)), alpha=.4)
        ax.set_axisbelow(True)
        ax.tick_params(labelbottom=True, labelsize=8)
        ax.xaxis.set_major_formatter(FuncFormatter(
            lambda seconds, _: f"{int(seconds) // 60:02d}:{int(seconds) % 60:02d}"
        ))
        ax.text(.5, -.28, caption, transform=ax.transAxes,
                ha="center", fontfamily="serif", fontsize=13)
    for phase in trial["phases"]:
        for ax in axes:
            if phase["policy"] == "wrr":
                ax.axvspan(phase["start_s"], phase["end_s"], color="gray", alpha=.17, zorder=-1)
        if phase["policy"] == "wrr":
            axes[0].text(
                phase["end_s"],
                1.18, f'{phase["load"]:.0%}',
                transform=axes[0].get_xaxis_transform(), fontsize=9,
                ha="center", fontfamily="serif",
            )
    above = next((p["start_s"] for p in trial["phases"] if p["load"] >= 1), None)
    if above is not None:
        for ax in axes:
            ax.axvline(above, color="gray", linestyle="--", linewidth=2, alpha=.5)
        axes[0].text(above / 2, 1.32, "Below Allocation", ha="center",
                     transform=axes[0].get_xaxis_transform(), fontfamily="serif", fontweight="bold")
        axes[0].text((above + duration) / 2, 1.32, "Above Allocation", ha="center",
                     transform=axes[0].get_xaxis_transform(), fontfamily="serif", fontweight="bold")
    title = "Scaled real-process measurements (gray: WRR; white: Prequal)"
    if "seed" in trial:
        title += f'; seed {trial["seed"]}'
    if shared:
        title += (f'\nPer backend: allocation {100 * settings["allocation"]:g}% of one core; '
                  f'whole-process cap {100 * manifest["backend_cpu_quota"]:g}%')
    if "timing" in manifest:
        title += f'\nTime-scaled variant: {manifest["timing"]["factor"]:.3g}x; actual wall-clock latency'
    fig.suptitle(title, fontsize=10)
    fig.text(.51, .02, "Elapsed time (mm:ss)", ha="center", fontsize=9)
    save_plot(fig, output, plot_name)
    plt.close(fig)


def plot_figure7(summary, output, label="", display_scale=1):
    import matplotlib.pyplot as plt
    from matplotlib.colors import to_rgb
    from matplotlib.patches import Patch

    policies = ["round_robin", "random", *POLICIES[2:]]
    labels = ["RoundRobin", "Random", "WeightedRR", "LeastLoaded", "LL-Po2C",
              "YARP-Po2C", "Linear", "C3", "Prequal"]
    colors = ["#990000", "#995000", "#ccaa00", "#339900", "#3366cc",
              "#880088", "#666699", "#338888", "#888888"]
    limit = 1250 * display_scale
    fig, ax = plt.subplots(figsize=(7, 9))
    fig.subplots_adjust(left=.16, right=.83, top=.89, bottom=.19)
    for group, load in enumerate((.7, .9)):
        for i, (policy, color) in enumerate(zip(policies, colors)):
            rows = [r for r in summary if r["policy"] == policy and abs(r["load"] - load) < 1e-6]
            if not rows:
                raise ValueError(f"missing Figure 7 trial: {policy} at {load}")
            # Show each repeat's quantile, not a pooled distribution hiding variability.
            p90 = sum(r["p90_us"] for r in rows) / len(rows) / 1000
            p99 = sum(r["p99_us"] for r in rows) / len(rows) / 1000
            y = group * 10 + i
            light = tuple(.75 + .25 * component for component in to_rgb(color))
            ax.barh(y, min(p99, limit), color=light, height=1, zorder=2)
            ax.barh(y, min(p90, limit), color=color, height=1, zorder=3)
            for name, value in (("p90", p90), ("p99", p99)):
                text = f"{value:.0f}"
                if any(r[name + "_timeout"] for r in rows):
                    text = "TO"
                elif any(r[name + "_censored"] for r in rows):
                    text = "ERR"
                inside = name == "p90" and value >= 60 * display_scale
                x = (min(value, limit) - 12 * display_scale if inside
                     else min(value, limit) + 10 * display_scale)
                ax.text(x, y, text, va="center", ha="right" if inside else "left",
                        color="white" if inside else "black", fontsize=9, fontweight="bold")
    ax.set(xlim=(0, limit), ylim=(18.8, -.8),
           xticks=[value * display_scale for value in range(200, 1250, 200)],
           yticks=(4, 14), yticklabels=("70%", "90%"),
           xlabel="Latency (ms)", ylabel="Load (% of allocation)")
    ax.xaxis.set_label_position("top")
    ax.xaxis.tick_top()
    ax.grid(axis="x", linestyle=(0, (4, 4)), color="black", alpha=.6, zorder=0)
    ax.spines[["right", "bottom"]].set_visible(False)
    ax.tick_params(axis="y", length=0, labelsize=13)
    ax.legend(handles=[Patch(color=c, label=n) for c, n in zip(colors, labels)],
              loc="upper center", bbox_to_anchor=(.5, -.035), ncol=3, frameon=False,
              columnspacing=.8, handlelength=1.5, fontsize=10)
    fig.suptitle(label or "Scaled real-process measurements", fontsize=10)
    fig.text(.5, .025, "Dark: p90; light: p99. Mean per-repeat percentiles.\n"
             f"Bars truncate at {limit:g} ms; TO/ERR marks a censored repeat.",
             ha="center", fontsize=9)
    save_plot(fig, output, "figure7")
    plt.close(fig)


def analyze(manifest_path, plots=True, output=None):
    manifest_path = Path(manifest_path).resolve()
    with manifest_path.open() as stream:
        manifest = json.load(stream)
    if output is None:
        output = manifest_path.parent
    else:
        output = Path(output).resolve()
        output.mkdir(parents=True, exist_ok=False)
    summary = []
    for trial in manifest["trials"]:
        summary.extend(summarize_trial(trial, manifest["deadline_us"]))
    with (output / "summary.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    if not plots:
        return summary
    if manifest["figure"] == "6":
        plot_figure6(manifest, output)
        if len(manifest["trials"]) > 1:
            for index, trial in enumerate(manifest["trials"]):
                plot_figure6(manifest, output, index, f'figure6-seed{trial["seed"]}')
    else:
        factor = manifest.get("timing", {}).get("factor", 1)
        label = manifest["settings"].get("label", "")
        if "timing" in manifest:
            label = (label + f"\nTime-scaled variant: {factor:.3g}x; actual wall-clock latency").strip()
        plot_figure7(summary, output, label, factor)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest")
    parser.add_argument("--out", type=Path, help="new directory for analysis; preserve original plots")
    args = parser.parse_args()
    analyze(args.manifest, output=args.out)