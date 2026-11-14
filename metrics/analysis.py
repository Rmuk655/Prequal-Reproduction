"""Aggregate raw requests without hiding failures, and draw Figures 6 and 7."""

import argparse
from array import array
from bisect import bisect_right
import csv
import gzip
import json
import math
from pathlib import Path


POLICIES = [
    "random", "round_robin", "wrr", "least_loaded_random", "ll_po2c",
    "yarp_po2c", "linear", "c3", "prequal",
]
LABELS = ["Random", "RR", "WRR", "LL-random", "LL-Po2C", "YARP-Po2C", "Linear", "C3", "Prequal"]
QUANTILES = {"p50": .5, "p90": .9, "p99": .99, "p999": .999}


def percentile(values, q):
    if not values:
        raise ValueError("cannot compute a percentile of no requests")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q) - 1)]


def aggregate(records, duration_s, deadline_us=5_000_000):
    """Failure-penalized quantiles; raw statuses remain available separately."""
    samples = RequestSamples(deadline_us)
    for record in records:
        samples.add(record)
    return samples.summarize(duration_s)


class RequestSamples:
    """Keep 8-byte numeric samples, not request dictionaries or sorted copies."""

    def __init__(self, deadline_us):
        self.deadline_us = deadline_us
        self.latencies = array("d")
        self.delays = None
        self.queues = None
        self.failures = self.timeouts = self.dropped = 0

    def add(self, record):
        if not self.latencies:
            if "dispatch_us" in record:
                self.delays = array("Q")
            if "server_latency_us" in record and "service_time_us" in record:
                self.queues = array("d")
        status = int(record["status"])
        self.latencies.append(
            min(float(record["latency_us"]), self.deadline_us) if status == 0
            else self.deadline_us
        )
        self.failures += status != 0
        self.timeouts += status == 2
        self.dropped += status == 3
        if self.delays is not None:
            self.delays.append(max(0, int(record["dispatch_us"]) - int(record["scheduled_us"])))
        if self.queues is not None and status == 0:
            self.queues.append(
                max(0, float(record["server_latency_us"]) - float(record["service_time_us"]))
            )

    def summarize(self, duration_s):
        import numpy as np

        count = len(self.latencies)
        if duration_s <= 0 or not count:
            raise ValueError("a measurement must have positive duration and requests")
        result = {
            "requests": count, "failures": self.failures, "timeouts": self.timeouts,
            "dropped": self.dropped, "errors_per_s": self.failures / duration_s,
        }
        if self.delays is not None:
            index = max(0, math.ceil(count * .99) - 1)
            delays = np.frombuffer(self.delays, dtype=np.uint64)
            delays.partition(index)
            result["dispatch_delay_p99_us"] = int(delays[index])
        if self.queues is not None:
            result["successful_mean_queue_us"] = (
                sum(self.queues) / len(self.queues) if self.queues else None
            )
        indices = [max(0, math.ceil(count * q) - 1) for q in QUANTILES.values()]
        latencies = np.frombuffer(self.latencies, dtype=np.float64)
        latencies.partition(indices)
        for (name, q), index in zip(QUANTILES.items(), indices):
            result[name + "_us"] = float(latencies[index])
            result[name + "_censored"] = math.ceil(q * count) > count - self.failures
            result[name + "_timeout"] = math.ceil(q * count) > count - self.timeouts
        return result


def request_paths(directory):
    unfinished = sorted(Path(directory).glob("client-*.csv.tmp"))
    if unfinished:
        raise ValueError(f"unfinished client CSV writes: {', '.join(map(str, unfinished))}")
    paths = sorted([*Path(directory).glob("client-*.csv"),
                    *Path(directory).glob("client-*.csv.gz")])
    if not paths:
        raise ValueError(f"no client CSVs in {directory}")
    names = [p.name.removesuffix(".gz") for p in paths]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate plain/compressed client CSVs in {directory}")
    return paths


def validate_client_files(directory, expected_clients):
    expected = {f"client-{i}.csv" for i in range(expected_clients)}
    actual = {p.name.removesuffix(".gz") for p in request_paths(directory)}
    if actual != expected:
        raise ValueError(
            f"incomplete/unexpected client CSV set in {directory}: "
            f"missing={sorted(expected - actual)}, unexpected={sorted(actual - expected)}"
        )


def iter_requests(directory):
    """Validate and stream plain or losslessly compressed client CSVs."""
    found = False
    for path in request_paths(directory):
        def lines(stream):
            last = None
            for line in stream:
                last = line
                yield line
            if last is None:
                raise ValueError(f"client CSV has no header: {path}")
            if not last.endswith("\n"):
                raise ValueError(f"client CSV has no trailing newline (possibly truncated): {path}")

        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", newline="") as stream:
            reader = csv.DictReader(lines(stream), strict=True)
            try:
                fields = reader.fieldnames
                if not fields or any(not name for name in fields) or len(fields) != len(set(fields)):
                    raise ValueError(f"client CSV has invalid header: {path}")
                for row in reader:
                    if None in row or any(value is None for value in row.values()):
                        raise ValueError(f"client CSV has wrong column count: {path}:{reader.line_num}")
                    found = True
                    yield row
            except csv.Error as error:
                raise ValueError(f"malformed client CSV: {path}:{reader.line_num}: {error}") from error
    if not found:
        raise ValueError(f"no requests across client CSVs in {directory}")


def read_requests(directory):
    """Compatibility reader for diagnostics that need individual request fields."""
    return list(iter_requests(directory))


def summarize_trial(trial, deadline_us):
    samples = [RequestSamples(deadline_us) for _ in trial["phases"]]
    intervals = [(p["start_s"] + trial["warmup_s"], p["end_s"], p["policy"])
                 for p in trial["phases"]]
    for record in iter_requests(trial["path"]):
        scheduled_us = int(record["scheduled_us"])
        for (start, end, policy), measured in zip(intervals, samples):
            if start * 1e6 <= scheduled_us < end * 1e6 and record["policy"] == policy:
                measured.add(record)
    result = []
    for phase, measured in zip(trial["phases"], samples):
        start = phase["start_s"] + trial["warmup_s"]
        end = phase["end_s"]
        result.append({
            "policy": phase["policy"], "load": phase["load"], "repeat": trial["repeat"],
            "seed": trial.get("seed"),
            "start_s": start, "end_s": end,
            **measured.summarize(end - start),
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
    png = output / f"{name}.png"
    temporary_png = output / f"{name}.png.tmp"
    figure.savefig(temporary_png, format="png", dpi=180)
    temporary_png.replace(png)
    path = output / f"{name}.svg"
    figure.savefig(path)
    path.write_text("\n".join(line.rstrip() for line in path.read_text().splitlines()) + "\n")


def figure6_latency_windows(manifest, trial_indices, window_s):
    """Aggregate requests within phases, then equally weight independent runs."""
    if not math.isfinite(window_s) or window_s <= 0:
        raise ValueError("latency window must be finite and positive")
    phases = manifest["trials"][trial_indices[0]]["phases"]
    starts = [p["start_s"] for p in phases]
    repeats = []
    for index in trial_indices:
        trial = manifest["trials"][index]
        if trial["phases"] != phases:
            raise ValueError("combined Figure 6 runs must have identical phases")
        bins = {}
        for record in iter_requests(trial["path"]):
            time = int(record["scheduled_us"]) / 1e6
            phase_index = bisect_right(starts, time) - 1
            if phase_index < 0 or time >= phases[phase_index]["end_s"]:
                raise ValueError("request scheduled outside Figure 6 phases")
            phase = phases[phase_index]
            if record.get("policy", phase["policy"]) != phase["policy"]:
                raise ValueError("request policy does not match Figure 6 phase")
            key = (phase_index, int((time - phase["start_s"]) / window_s))
            if key not in bins:
                bins[key] = RequestSamples(manifest["deadline_us"])
            bins[key].add(record)
        points = {}
        for (phase_index, number), samples in sorted(bins.items()):
            phase = phases[phase_index]
            start = phase["start_s"] + number * window_s
            end = min(start + window_s, phase["end_s"])
            points[(phase_index, number)] = {
                "start_s": start, "end_s": end,
                "policy": phase["policy"], "load": phase["load"],
                **samples.summarize(end - start),
            }
        repeats.append(points)
    if not repeats[0] or any(points.keys() != repeats[0].keys() for points in repeats):
        raise ValueError("combined Figure 6 runs must cover the same latency windows")
    result = []
    for key, first in repeats[0].items():
        rows = [points[key] for points in repeats]
        point = {k: first[k] for k in ("start_s", "end_s", "policy", "load")}
        point["repeats"] = len(rows)
        point["requests"] = sum(row["requests"] for row in rows)
        for metric in ("errors_per_s", *(name + "_us" for name in QUANTILES)):
            values = [row[metric] for row in rows]
            point[metric] = sum(values) / len(values)
            point[metric + "_min"] = min(values)
            point[metric + "_max"] = max(values)
        for name in QUANTILES:
            for flag in ("_timeout", "_censored"):
                point[name + flag] = any(row[name + flag] for row in rows)
        result.append(point)
    return result


def coarsen_points(points, k):
    """Display smoothing: average each run of k consecutive windows of the same phase."""
    if k <= 1:
        return points
    groups, current = [], []
    for point in points:
        if current and (len(current) == k or point["policy"] != current[0]["policy"]
                        or point["load"] != current[0]["load"]
                        or abs(point["start_s"] - current[-1]["end_s"]) > 1e-6):
            groups.append(current)
            current = []
        current.append(point)
    if current:
        groups.append(current)
    result = []
    for rows in groups:
        point = {**rows[0], "end_s": rows[-1]["end_s"],
                 "requests": sum(row["requests"] for row in rows)}
        for key, value in rows[0].items():
            if isinstance(value, bool):
                point[key] = any(row[key] for row in rows)
            elif key.endswith(("_us", "_us_min", "_us_max", "errors_per_s",
                               "errors_per_s_min", "errors_per_s_max")):
                point[key] = sum(row[key] for row in rows) / len(rows)
        result.append(point)
    return result


def packing_validation_note(manifest):
    return ("Scaling UNVALIDATED: packing preflight not run"
            if manifest.get("packing_preflight", {}).get("status") == "skipped" else "")


def plot_figure6(manifest, output, trial_index=0, plot_name="figure6",
                 combine_seeds=False, latency_window_s=1, reference_time=False,
                 cpu_window_s=None, minimum_load=0, latency_points=None, cpu_points=None,
                 smooth_windows=1):
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.ticker import FixedLocator, FuncFormatter, MultipleLocator

    trial = manifest["trials"][trial_index]
    if not math.isfinite(minimum_load) or minimum_load < 0:
        raise ValueError("minimum displayed load must be finite and nonnegative")
    phases = [p for p in trial["phases"] if p["load"] >= minimum_load]
    if not phases:
        raise ValueError("no Figure 6 phases at the requested minimum load")
    start_s, end_s = phases[0]["start_s"], phases[-1]["end_s"]
    indices = list(range(len(manifest["trials"]))) if combine_seeds else [trial_index]
    points = (figure6_latency_windows(manifest, indices, latency_window_s)
              if latency_points is None else latency_points)
    points = [p for p in points if p["start_s"] >= start_s and p["end_s"] <= end_s]
    factor = manifest.get("timing", {}).get("factor", 1) if reference_time else 1
    with (output / f"{plot_name}-latency-windows.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(points[0]))
        writer.writeheader()
        writer.writerows(points)
    raw_points, points = points, coarsen_points(points, smooth_windows)
    times = [(p["start_s"] + p["end_s"] - 2 * start_s) / 2 / factor for p in points]
    fig, axes = plt.subplots(3, 1, figsize=(8, 10), sharex=True)
    fig.subplots_adjust(left=.14, right=.88, top=.82, bottom=.11, hspace=.65)
    for name, color in zip(QUANTILES, ("#ff4444", "#66bb44", "#4488ff", "#aa44ff")):
        label = "p99.9" if name == "p999" else name
        axes[0].plot(times, [p[name + "_us"] / factor for p in points],
                     label=label, color=color, linewidth=.8)
        if combine_seeds:
            axes[0].fill_between(
                times, [p[name + "_us_min"] / factor for p in points],
                [p[name + "_us_max"] / factor for p in points], color=color, alpha=.15,
            )
    minimum = min(p["p50_us"] / factor for p in points)
    axes[0].set(yscale="log",
                ylim=(max(1, minimum * .8), manifest["deadline_us"] / factor * 1.1),
                ylabel="Latency (us; reference time)" if reference_time else "Latency (us)")
    axes[0].yaxis.set_major_locator(FixedLocator(
        [scale * 10 ** exponent for exponent in range(3, 12) for scale in (1, 2, 5)]
    ))
    axes[0].yaxis.set_major_formatter(FuncFormatter(
        lambda value, _: f"{value / 1e6:g}M" if value >= 1e6 else f"{value / 1000:g}k"
    ))
    axes[0].legend(ncol=4, loc="lower center", bbox_to_anchor=(.5, 1), frameon=False, fontsize=8)
    axes[1].plot(times, [p["errors_per_s"] * factor for p in points],
                 color="#ff4444", linewidth=.8)
    if combine_seeds:
        axes[1].fill_between(
            times, [p["errors_per_s_min"] * factor for p in points],
            [p["errors_per_s_max"] * factor for p in points], color="#ff4444", alpha=.15,
        )
    axes[1].set(ylabel="Errors / reference second" if reference_time else "Errors / second")
    axes[1].set_ylim(bottom=0)
    settings = manifest["settings"]
    shared = settings.get("servers_per_core", 1) > 1
    window_s = cpu_window_s if cpu_window_s is not None else factor
    samples = [] if cpu_points is None else cpu_points
    if cpu_points is None:
        for index in indices:
            samples.extend(cpu_samples(manifest["trials"][index], settings["allocation"],
                                       window_s=window_s))
    if not samples:
        raise ValueError("no backend CPU samples")
    samples = [(t, u) for t, u in samples
               if t - window_s / 2 >= start_s - 1e-8
               and t + window_s / 2 <= end_s + 1e-8]
    if not samples:
        raise ValueError("no complete CPU windows in the displayed Figure 6 range")
    duration = (end_s - start_s) / factor
    # Keep the real burst range, even when it exceeds the paper's 250% axis.
    upper_cpu = max(250, math.ceil(max(u for _, u in samples) / 50) * 50)
    colors = LinearSegmentedColormap.from_list(
        "cpu_counts", ["#ffdd00", "#ff9900", "#ee3300", "#990000"]
    )
    heatmap = axes[2].hist2d(
        [(t - start_s) / factor for t, _ in samples], [u for _, u in samples],
        bins=([i * window_s / factor
               for i in range(math.ceil(duration * factor / window_s) + 1)],
              range(0, upper_cpu + 5, 5)),
        cmap=colors, cmin=1, vmin=0, rasterized=True,
    )
    axes[2].set(ylabel="CPU (% of allocation)")
    axes[2].axhline(100, color="black", linestyle="--", linewidth=.7, alpha=.6)
    axes[2].yaxis.set_major_locator(MultipleLocator(50))
    bounds = axes[2].get_position()
    colorbar = fig.add_axes([bounds.x1 + .015, bounds.y0, .018, bounds.height])
    fig.colorbar(heatmap[3], cax=colorbar,
                 label=f"Backend windows / bin ({window_s:.4g} s wall-clock x 5% allocation)")
    colorbar.yaxis.label.set_size(8)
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
    for phase in phases:
        for ax in axes:
            if phase["policy"] == "wrr":
                ax.axvspan((phase["start_s"] - start_s) / factor,
                           (phase["end_s"] - start_s) / factor,
                           color="gray", alpha=.17, zorder=-1)
        if phase["policy"] == "wrr":
            axes[0].text(
                (phase["end_s"] - start_s) / factor,
                1.18, f'{phase["load"]:.0%}',
                transform=axes[0].get_xaxis_transform(), fontsize=9,
                ha="center", fontfamily="serif",
            )
    above = next((p["start_s"] for p in phases if p["load"] >= 1), None)
    if above is not None:
        above = (above - start_s) / factor
        for ax in axes:
            ax.axvline(above, color="gray", linestyle="--", linewidth=2, alpha=.5)
        if above > 0:
            axes[0].text(above / 2, 1.32, "Below Allocation", ha="center",
                         transform=axes[0].get_xaxis_transform(), fontfamily="serif", fontweight="bold")
        axes[0].text((above + duration) / 2, 1.32, "Above Allocation", ha="center",
                     transform=axes[0].get_xaxis_transform(), fontfamily="serif", fontweight="bold")
    title = (f'Figure 6: {phases[0]["load"]:.0%}-{phases[-1]["load"]:.0%} '
             "(gray: WRR; white: Prequal)")
    if combine_seeds:
        title += f'; mean of {len(indices)} seeds; shading: min-max'
    elif "seed" in trial:
        title += f'; seed {trial["seed"]}'
    if shared:
        title += (f'\nPer backend: allocation {100 * settings["allocation"]:g}% of one core; '
                  f'whole-process cap {100 * manifest["backend_cpu_quota"]:g}%')
    if "timing" in manifest:
        units = "reference time (wall-clock / scale)" if reference_time else "actual wall-clock latency"
        title += f'\nTime-scaled variant: {manifest["timing"]["factor"]:.3g}x; {units}'
    title += (f'\nLatency windows: {latency_window_s / factor:g} displayed s'
              + (f' (plotted as means of {smooth_windows})' if smooth_windows > 1 else '')
              + f'; CPU windows: {window_s / factor:g} displayed s')
    validation_note = packing_validation_note(manifest)
    if validation_note:
        title += "\n" + validation_note
    fig.suptitle(title, fontsize=10)
    clock = "Reference time" if reference_time else "Wall-clock time"
    fig.text(.51, .02, f'{clock} since start of {phases[0]["load"]:.0%} step (mm:ss)',
             ha="center", fontsize=9)
    with (output / f"{plot_name}-plot-settings.json").open("w") as stream:
        json.dump({
            "reference_time": reference_time, "display_time_divisor": factor,
            "combine_seeds": combine_seeds, "trial_indices": indices,
            "latency_window_wall_s": latency_window_s, "cpu_window_wall_s": window_s,
            "minimum_load": minimum_load, "display_start_wall_s": start_s,
            "display_end_wall_s": end_s,
            "omitted_loads": sorted({p["load"] for p in trial["phases"] if p not in phases}),
            "csv_units": "wall-clock seconds and microseconds; CPU is percent of allocation",
        }, stream, indent=2)
        stream.write("\n")
    save_plot(fig, output, plot_name)
    plt.close(fig)
    with (output / f"{plot_name}-replot.json").open("w") as stream:
        json.dump({
            "version": 1, "manifest": manifest,
            "options": {
                "trial_index": trial_index, "plot_name": plot_name,
                "combine_seeds": combine_seeds, "latency_window_s": latency_window_s,
                "reference_time": reference_time, "cpu_window_s": window_s,
                "minimum_load": minimum_load, "smooth_windows": smooth_windows,
            },
            "latency_points": raw_points, "cpu_points": samples,
        }, stream, allow_nan=False, separators=(",", ":"))
        stream.write("\n")


def replot_figure6(bundle_path, output):
    """Redraw the same Figure 6 without raw request or server files."""
    with Path(bundle_path).open() as stream:
        bundle = json.load(stream)
    if bundle["version"] != 1:
        raise ValueError("unsupported Figure 6 replot bundle version")
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    plot_figure6(bundle["manifest"], output, **bundle["options"],
                 latency_points=bundle["latency_points"], cpu_points=bundle["cpu_points"])


def plot_figure7(summary, output, label="", display_scale=1, reference_time=True,
                 display_limit_ms="focus", deadline_us=None):
    import matplotlib.pyplot as plt
    from matplotlib.colors import to_rgb
    from matplotlib.patches import Patch

    if not math.isfinite(display_scale) or display_scale <= 0:
        raise ValueError("Figure 7 display scale must be finite and positive")
    if deadline_us is not None and (not math.isfinite(deadline_us) or deadline_us <= 0):
        raise ValueError("Figure 7 deadline must be finite and positive")
    if display_limit_ms not in (None, "focus") and (
        not math.isfinite(display_limit_ms) or display_limit_ms <= 0
    ):
        raise ValueError("Figure 7 display limit must be finite and positive")
    styles = [
        ("round_robin", "RoundRobin", "#990000"), ("random", "Random", "#995000"),
        ("wrr", "WeightedRR", "#ccaa00"), ("least_loaded", "LeastLoaded", "#339900"),
        ("least_loaded_cyclic", "LL-cyclic", "#339900"),
        ("least_loaded_random", "LL-random", "#66aa44"),
        ("ll_po2c", "LL-Po2C", "#3366cc"), ("yarp_po2c", "YARP-Po2C", "#880088"),
        ("linear", "Linear", "#666699"), ("c3", "C3", "#338888"),
        ("prequal", "Prequal", "#888888"),
    ]
    present = {row["policy"] for row in summary}
    optional = {"least_loaded", "least_loaded_cyclic", "least_loaded_random"}
    styles = [style for style in styles if style[0] not in optional or style[0] in present]
    divisor = display_scale if reference_time else 1
    if display_limit_ms in (None, "focus"):
        axis_policies = {style[0] for style in styles}
        if display_limit_ms == "focus":
            axis_policies -= {"random", "round_robin", "wrr"}
        values = [row[name] / 1000 / divisor for row in summary
                  if row["policy"] in axis_policies
                  and any(abs(row["load"] - load) < 1e-6 for load in (.7, .9))
                  for name in ("p90_us", "p99_us")]
        if not values or any(not math.isfinite(v) or v < 0 for v in values):
            raise ValueError("Figure 7 needs finite nonnegative latency percentiles")
        if display_limit_ms == "focus":
            # Leave comparison room without letting simple baseline tails set the zoom.
            target = max(1., max(values) * 2)
            magnitude = 10 ** math.floor(math.log10(target))
            limit = next(step * magnitude for step in (1, 2, 5, 10)
                         if step * magnitude >= target)
        else:
            limit = max(1., max(values) * 1.1)
    else:
        limit = display_limit_ms
    only_timeouts = all("timeouts" in row and "failures" in row
                        and float(row["timeouts"]) == row["failures"] for row in summary)
    fig, axes = plt.subplots(2, 1, figsize=(11, 11), sharex=True)
    fig.subplots_adjust(left=.14, right=.98, top=.90, bottom=.17, hspace=.16)
    for ax, load in zip(axes, (.7, .9)):
        policy_labels = []
        for i, (policy, policy_label, color) in enumerate(styles):
            rows = [r for r in summary if r["policy"] == policy and abs(r["load"] - load) < 1e-6]
            if not rows:
                raise ValueError(f"missing Figure 7 trial: {policy} at {load}")
            name = policy_label
            if all("failures" in row for row in rows):
                failures = int(sum(row["failures"] for row in rows))
                if failures > 0:
                    name += f"\n{failures} {'timeouts' if only_timeouts else 'failures'}"
            policy_labels.append(name)
            # Show each repeat's quantile, not a pooled distribution hiding variability.
            p90 = sum(r["p90_us"] for r in rows) / len(rows) / 1000 / divisor
            p99 = sum(r["p99_us"] for r in rows) / len(rows) / 1000 / divisor
            y = i
            light = tuple(.75 + .25 * component for component in to_rgb(color))
            ax.barh(y, min(p99, limit), color=light, height=1, zorder=2)
            ax.barh(y, min(p90, limit), color=color, height=1, zorder=3)
            tails = [r["p99_us"] / 1000 / divisor for r in rows]
            ax.plot([min(min(tails), limit), min(max(tails), limit)], [y, y],
                    color="#333333", linewidth=.8, marker="|", markersize=7, zorder=4)
            ax.scatter([min(tail, limit) for tail in tails], [y] * len(tails),
                       s=16, facecolors="white", edgecolors="#333333", linewidths=.8, zorder=5)
            for name, value in (("p90", p90), ("p99", p99)):
                text = f"{value:.0f}"
                if any(r[name + "_timeout"] for r in rows):
                    text = "TO"
                elif any(r[name + "_censored"] for r in rows):
                    text = "ERR"
                elif value > limit:
                    text += ">"
                at_limit = value >= .88 * limit
                ax.annotate(
                    text, (min(value, limit), y + (-.23 if name == "p90" else .23)),
                    xytext=(-4 if at_limit else 4, 0), textcoords="offset points",
                    va="center", ha="right" if at_limit else "left",
                    color="black", fontsize=8, fontweight="bold",
                )
        ax.set(xlim=(0, limit), ylim=(len(styles) - .2, -.8),
               yticks=range(len(styles)), yticklabels=policy_labels,
               title=f"{load:.0%} load")
        ax.grid(axis="x", alpha=.3, zorder=0)
        ax.spines[["right", "top"]].set_visible(False)
        ax.tick_params(axis="y", length=0)
    axes[-1].set_xlabel(
        f"Latency (ms; reference time = wall-clock / {display_scale:.3f})"
        if reference_time else "Latency (ms)")
    fig.legend(handles=[
        Patch(color="#555555", label="p90"), Patch(color="#bbbbbb", label="p99"),
        plt.Line2D([0], [0], color="#333333", linewidth=.8, marker="o",
                   markerfacecolor="white", label="p99 seeds + min-max"),
    ], loc="upper center", bbox_to_anchor=(.5, .965), ncol=3, frameon=False)
    fig.suptitle("Figure 7", fontsize=10)
    caption = (
        "Figure 7: Comparison of replica selection rules.\n"
        "Dark portions show the 90th percentile; light portions show the 99th percentile.\n"
        f"Bars exceeding {limit / 1000:g} s are truncated. Dots show each seed's p99; whiskers span min-max."
    )
    if deadline_us is not None:
        timeout = f"{deadline_us / 1e6 / divisor:.3g} s"
        if reference_time:
            timeout += " (reference time)"
        caption += (f"\nPer-policy timeout counts are requests exceeding the {timeout} deadline."
                    if only_timeouts else
                    f"\nTimeout deadline: {timeout}; failures may also include other request errors.")
    fig.text(.5, .025, caption, ha="center", va="bottom", fontsize=9)
    save_plot(fig, output, "figure7")
    plt.close(fig)
    with (output / "figure7-replot.json").open("w") as stream:
        json.dump({"version": 1, "figure": "7", "summary": summary, "options": {
            "label": label, "display_scale": display_scale, "reference_time": reference_time,
            "display_limit_ms": display_limit_ms,
            "deadline_us": deadline_us,
        }}, stream, allow_nan=False)
        stream.write("\n")


def replot_saved(bundle_path, output, figure7_max_ms="saved"):
    bundle_path = Path(bundle_path)
    bundle = json.loads(bundle_path.read_text())
    if bundle.get("figure") == "7" and "trials" in bundle:
        import sys
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)   # experiments/ lives at the repo root
        from experiments.retain_results import certified_summary, summary_rows

        rows = summary_rows(bundle_path.parent / "summary.csv")
        if not certified_summary(bundle, rows):
            raise ValueError("Figure 7 summary does not match the manifest trials")
        settings = {**bundle["settings"], "label": "\n".join(filter(None, (
            bundle["settings"].get("label", ""), packing_validation_note(bundle),
        )))}
        bundle = {"version": 1, "figure": "7", "summary": rows,
                  "settings": settings, "timing": bundle.get("timing", {}),
                  "deadline_us": bundle.get("deadline_us")}
    if bundle.get("figure") != "7":
        if figure7_max_ms != "saved":
            raise ValueError("--figure7-max-ms applies only to Figure 7 summaries")
        return replot_figure6(bundle_path, output)
    if bundle.get("version") != 1:
        raise ValueError("unsupported Figure 7 replot bundle version")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    options = bundle.get("options")
    if options is None:
        factor = bundle.get("timing", {}).get("factor", 1)
        options = {"label": bundle["settings"].get("label", ""),
                   "display_scale": factor, "reference_time": True,
                   "deadline_us": bundle.get("deadline_us")}
    if figure7_max_ms != "saved":
        options = {**options, "display_limit_ms": figure7_max_ms}
    plot_figure7(bundle["summary"], output, **options)


def analyze(manifest_path, plots=True, output=None, combine_seeds=None,
            latency_window_s=None, reference_time=None, cpu_window_s=None, minimum_load=None,
            figure7_max_ms="focus", smooth_windows=1):
    manifest_path = Path(manifest_path).resolve()
    with manifest_path.open() as stream:
        manifest = json.load(stream)
    if not manifest["trials"]:
        raise ValueError("manifest contains no completed trials; cannot regenerate measurements")
    if manifest["figure"] == "6":
        repeats = manifest["settings"].get("repeats")
        if repeats is not None and len(manifest["trials"]) != repeats:
            raise ValueError(
                f'incomplete Figure 6 measurements: {len(manifest["trials"])} of {repeats} trials; '
                "analysis cannot recover missing measurements"
            )
    expected_clients = (manifest["settings"].get("client_processes")
                        or manifest["settings"].get("clients"))
    if expected_clients is not None:
        for trial in manifest["trials"]:
            validate_client_files(trial["path"], expected_clients)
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
        scale = manifest.get("timing", {}).get("factor", 1)
        combine_seeds = True if combine_seeds is None else combine_seeds
        reference_time = True if reference_time is None else reference_time
        latency_window_s = scale if latency_window_s is None else latency_window_s
        cpu_window_s = scale if cpu_window_s is None else cpu_window_s
        if minimum_load is None:
            minimum_load = .5 if any(p["load"] >= .5 for p in manifest["trials"][0]["phases"]) else 0
        plot_figure6(manifest, output, combine_seeds=combine_seeds,
                     latency_window_s=latency_window_s, reference_time=reference_time,
                     cpu_window_s=cpu_window_s, minimum_load=minimum_load,
                     smooth_windows=smooth_windows)
        if len(manifest["trials"]) > 1 and not combine_seeds:
            for index, trial in enumerate(manifest["trials"]):
                plot_figure6(manifest, output, index, f'figure6-seed{trial["seed"]}',
                             latency_window_s=latency_window_s, reference_time=reference_time,
                             cpu_window_s=cpu_window_s, minimum_load=minimum_load,
                             smooth_windows=smooth_windows)
    else:
        reference_time = True if reference_time is None else reference_time
        factor = manifest.get("timing", {}).get("factor", 1)
        label = "\n".join(filter(None, (
            manifest["settings"].get("label", ""), packing_validation_note(manifest),
        )))
        if "timing" in manifest:
            units = "reference-time latency" if reference_time else "actual wall-clock latency"
            label = (label + f"\nTime-scaled variant: {factor:.3g}x; {units}").strip()
        plot_figure7(summary, output, label, factor, reference_time=reference_time,
                     display_limit_ms=figure7_max_ms, deadline_us=manifest["deadline_us"])
    return summary


def figure7_axis_limit(value):
    if value == "focus":
        return "focus"
    if value == "auto":
        return None
    try:
        limit = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("use focus, auto or a positive finite millisecond limit") from error
    if not math.isfinite(limit) or limit <= 0:
        raise argparse.ArgumentTypeError("use focus, auto or a positive finite millisecond limit")
    return limit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", nargs="?")
    parser.add_argument("--out", type=Path, help="new directory for analysis; preserve original plots")
    parser.add_argument("--from-summaries", type=Path, metavar="REPLOT_JSON",
                        help="redraw saved plot inputs, or Figure 7 manifest + summary.csv; no raw CSVs")
    parser.add_argument("--combine-seeds", action=argparse.BooleanOptionalAction, default=None,
                        help="Figure 6: mean per-seed percentiles with min-max shading (default: on)")
    parser.add_argument("--latency-window-seconds", type=float,
                        help="Figure 6 wall-clock bin width (default: one reference second)")
    parser.add_argument("--reference-time", action=argparse.BooleanOptionalAction, default=None,
                        help="normalize time/latency (default: on for both figures)")
    parser.add_argument("--figure7-max-ms", type=figure7_axis_limit, default=argparse.SUPPRESS,
                        help="focus, auto (full range), or positive maximum in displayed ms (default: focus; "
                             "saved replot bundles retain their original view)")
    parser.add_argument("--cpu-window-seconds", type=float,
                        help="Figure 6 wall-clock CPU window (default: one reference second)")
    parser.add_argument("--smooth-windows", type=int, default=1,
                        help="Figure 6: plot means of this many consecutive latency windows (default: 1)")
    parser.add_argument("--minimum-load", type=float,
                        help="Figure 6 display cutoff (default: .5 when present; 0 shows all lead-ins)")
    args = parser.parse_args()
    if args.from_summaries:
        if args.manifest or args.out is None or any(value is not None for value in (
            args.combine_seeds, args.latency_window_seconds, args.reference_time,
            args.cpu_window_seconds, args.minimum_load,
        )):
            parser.error("--from-summaries requires --out and cannot be combined with a manifest "
                         "or aggregation overrides; changing aggregation requires raw CSVs")
        replot_saved(args.from_summaries, args.out,
                     **({"figure7_max_ms": args.figure7_max_ms}
                        if hasattr(args, "figure7_max_ms") else {}))
    else:
        if args.manifest is None:
            parser.error("provide a manifest or --from-summaries")
        analyze(args.manifest, output=args.out, combine_seeds=args.combine_seeds,
                latency_window_s=args.latency_window_seconds, reference_time=args.reference_time,
                cpu_window_s=args.cpu_window_seconds, minimum_load=args.minimum_load,
                figure7_max_ms=getattr(args, "figure7_max_ms", "focus"),
                smooth_windows=args.smooth_windows)