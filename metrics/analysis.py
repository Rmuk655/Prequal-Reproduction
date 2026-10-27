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
            rows = list(csv.DictReader(stream))
        if not rows:
            raise ValueError(f"empty client CSV: {path}")
        records.extend(rows)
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
            "start_s": start, "end_s": end,
            **aggregate(selected, end - start, deadline_us),
        })
    return result


def cpu_samples(trial, allocation):
    """Actual work-thread CPU / nominal allocation; no synthetic antagonist CPU."""
    samples = []
    for path in sorted(Path(trial["path"]).glob("server-*.csv")):
        server = int(path.stem.split("-")[1])
        with path.open() as stream:
            rows = list(csv.DictReader(stream))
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


def plot_figure6(manifest, output):
    import matplotlib.pyplot as plt
    from matplotlib.colors import LogNorm

    fig, axes = plt.subplots(3, 1, figsize=(14, 8), sharex=True, constrained_layout=True)
    trial = manifest["trials"][0]
    records = read_requests(trial["path"])
    bins = {}
    for r in records:
        bins.setdefault(int(r["scheduled_us"]) // 1_000_000, []).append(r)
    times, points = [], []
    for second, rows in sorted(bins.items()):
        times.append(second + .5)
        points.append(aggregate(rows, 1, manifest["deadline_us"]))
    for name in QUANTILES:
        label = "p99.9" if name == "p999" else name
        axes[0].plot(times, [p[name + "_us"] / 1000 for p in points], label=label, linewidth=1)
    axes[0].set(yscale="log", ylim=(1, 5000), ylabel="Latency (ms)")
    axes[0].legend(ncol=4, loc="upper left")
    axes[1].plot(times, [p["errors_per_s"] for p in points], color="firebrick", linewidth=1)
    axes[1].set(ylabel="Errors / second")
    samples = cpu_samples(trial, manifest["settings"]["allocation"])
    if not samples:
        raise ValueError("no backend CPU samples")
    axes[2].hist2d(
        [t for t, _ in samples], [u for _, u in samples],
        bins=(max(1, math.ceil(trial["phases"][-1]["end_s"])), 60),
        range=((0, trial["phases"][-1]["end_s"]), (0, 420)),
        cmap="Blues", norm=LogNorm(vmin=1), rasterized=True,
    )
    axes[2].set(ylabel="Measured CPU (% allocation)", xlabel="Elapsed time (s)")
    for phase in trial["phases"]:
        for ax in axes:
            if phase["policy"] == "wrr":
                ax.axvspan(phase["start_s"], phase["end_s"], color="gray", alpha=.17, zorder=-1)
        if phase["policy"] == "wrr":
            axes[0].text(
                phase["start_s"], 1.02, f'{phase["load"]:.0%}',
                transform=axes[0].get_xaxis_transform(), fontsize=9,
            )
    fig.suptitle("Figure 6 - scaled real-process reproduction (gray: WRR; white: Prequal)")
    fig.savefig(output / "figure6.png", dpi=180)
    fig.savefig(output / "figure6.svg")
    plt.close(fig)


def plot_figure7(summary, output, label=""):
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    fig, axes = plt.subplots(1, 2, figsize=(14, 5), sharey=True, constrained_layout=True)
    for ax, load in zip(axes, (.7, .9)):
        for i, policy in enumerate(POLICIES):
            rows = [r for r in summary if r["policy"] == policy and abs(r["load"] - load) < 1e-6]
            if not rows:
                raise ValueError(f"missing Figure 7 trial: {policy} at {load}")
            # Show each repeat's quantile, not a pooled distribution hiding variability.
            p90 = sum(r["p90_us"] for r in rows) / len(rows) / 1e6
            p99 = sum(r["p99_us"] for r in rows) / len(rows) / 1e6
            ax.bar(i, min(p99, 1.25), color="#b4cfe5")
            ax.bar(i, min(p90, 1.25), color="#315e86")
            if any(r["p99_timeout"] for r in rows):
                ax.text(i, 1.21, "TO", ha="center", fontsize=8)
            elif any(r["p99_censored"] for r in rows):
                ax.text(i, 1.21, "ERR", ha="center", fontsize=8)
            elif p99 > 1.25:
                ax.text(i, 1.21, f"{p99:.2f}s", ha="center", fontsize=7, rotation=90)
        ax.set(xticks=range(9), xticklabels=LABELS, ylim=(0, 1.25), title=f"Load {load:.0%}")
        ax.tick_params(axis="x", rotation=55)
    axes[0].set_ylabel("Latency (s)")
    axes[1].legend(handles=[Patch(color="#315e86", label="p90"), Patch(color="#b4cfe5", label="p99")])
    title = "Figure 7 - scaled real-process reproduction (mean per-repeat quantiles)"
    fig.suptitle(f"{title}\n{label}" if label else title)
    fig.savefig(output / "figure7.png", dpi=180)
    fig.savefig(output / "figure7.svg")
    plt.close(fig)


def analyze(manifest_path):
    manifest_path = Path(manifest_path).resolve()
    with manifest_path.open() as stream:
        manifest = json.load(stream)
    output = manifest_path.parent
    summary = []
    for trial in manifest["trials"]:
        summary.extend(summarize_trial(trial, manifest["deadline_us"]))
    with (output / "summary.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    if manifest["figure"] == "6":
        plot_figure6(manifest, output)
    else:
        plot_figure7(summary, output, manifest["settings"].get("label", ""))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest")
    analyze(parser.parse_args().manifest)