"""Redraw saved ten-server Figure 9 CPU measurements without running workloads."""

import argparse
import csv
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    state = json.loads((args.out / "supplemental.json").read_text())
    if state["status"] != "complete":
        raise ValueError("CPU redraw requires a complete supplemental checkpoint")
    report = {
        "source": str(args.out / "supplemental.json"),
        "method": (
            "Read-only redraw of accepted trials. CPU is measured worker CPU, "
            "expressed as percent of one CPU core's execution time. 1s and 5s windows use "
            "linear interpolation of cumulative counters at aligned boundaries; "
            "uncovered windows are excluded. Whole-trial means use the first "
            "and last recorded counter inside the 90s measurement phase. "
            "Bands are observation percentiles, not confidence intervals."
        ),
        "variants": {},
    }
    for inclusive in (False, True):
        cells = [
            c for c in state["cells"].values()
            if c["profile"]["figure"] == "9"
            and c["profile"]["hcl_inclusive"] == inclusive
        ]
        if len(cells) != 42 or not all(c["summary"]["cpu_target_met"] for c in cells):
            raise ValueError("Expected 42 accepted CPU-valid trials per HCL variant")
        quantiles = sorted({c["profile"]["q_rif"] for c in cells})
        samples = {
            window: {q: {"fast": [], "slow": []} for q in quantiles}
            for window in ("250ms", "1s", "5s", "whole trial")
        }
        for cell in cells:
            manifest = json.loads(Path(cell["manifest"]).read_text())
            config = manifest["settings"]
            trial = manifest["trials"][0]
            phase = trial["phases"][0]
            if config["allocation"] != 0.25:
                raise ValueError("Secondary axis assumes a 0.25-core allocation")
            if config["servers"] != 10 or config["slow_servers"] != 5:
                raise ValueError("This redraw requires five fast and five slow servers")
            warmup = phase["start_s"] + trial["warmup_s"]
            stop = phase["end_s"]
            q = cell["profile"]["q_rif"]
            for server, origin in enumerate(trial["server_starts_us"]):
                with (Path(trial["path"]) / f"server-{server}.csv").open() as stream:
                    rows = list(csv.DictReader(stream))
                times = np.array([
                    (origin + int(r["elapsed_us"]) - trial["start_us"]) / 1e6
                    for r in rows
                ])
                cpu = np.array([int(r["cpu_us"]) for r in rows], dtype=float)
                inside = (times >= warmup) & (times < stop)
                t, work = times[inside], cpu[inside]
                if len(t) < 2 or not np.all(np.diff(times) > 0):
                    raise ValueError(f"Insufficient/nonmonotonic CPU counters: {cell['manifest']}")
                split = len(trial["server_starts_us"]) - config["slow_servers"]
                cohort = "slow" if server >= split else "fast"
                samples["250ms"][q][cohort].extend(
                    100 * np.diff(work) / (np.diff(t) * 1e6)
                )
                samples["whole trial"][q][cohort].append(
                    100 * (work[-1] - work[0]) / ((t[-1] - t[0]) * 1e6)
                )
                for width in (1, 5):
                    edges = np.arange(warmup, stop + 1e-8, width)
                    edges = edges[(edges >= times[0]) & (edges <= times[-1])]
                    interpolated = np.interp(edges, times, cpu)
                    samples[f"{width}s"][q][cohort].extend(
                        100 * np.diff(interpolated) / (width * 1e6)
                    )

        variant = "inclusive" if inclusive else "strict"
        variant_report = {}
        colors = {"fast": "#1764a0", "slow": "#c66b16"}
        labels = [f"{q:.3f}".rstrip("0").rstrip(".") for q in quantiles]
        x = np.arange(len(quantiles))
        fig, axes = plt.subplots(2, 2, figsize=(15, 8), sharex=True)
        for ax, (window, values) in zip(axes.flat, samples.items()):
            window_report = {}
            for cohort, color in colors.items():
                arrays = [np.asarray(values[q][cohort]) for q in quantiles]
                means = np.array([a.mean() for a in arrays])
                lo, hi = np.array([np.percentile(a, [10, 90]) for a in arrays]).T
                ax.fill_between(x, lo, hi, color=color, alpha=0.16)
                ax.plot(x, means, ".-", color=color, label=f"{cohort}: mean")
                for i, a in enumerate(arrays):
                    offset = -0.07 if cohort == "fast" else 0.07
                    ax.vlines(i + offset, a.min(), a.max(), color=color, alpha=0.3)
                window_report[cohort] = [
                    {
                        "q_rif": q, "n": len(a), "mean": float(a.mean()),
                        "p10": float(np.percentile(a, 10)),
                        "p90": float(np.percentile(a, 90)),
                        "min": float(a.min()), "max": float(a.max()),
                    }
                    for q, a in zip(quantiles, arrays)
                ]
            ax.set_title(
                "Per-server ~90s means (15 observations/cohort/Q)"
                if window == "whole trial" else f"Per-server {window} CPU windows"
            )
            maximum = max(max(values[q][c]) for q in quantiles for c in colors)
            ax.set_ylim(0, math.ceil(maximum / 5) * 5)
            ax.set_ylabel("CPU (% of one CPU core)")
            ax.grid(alpha=0.2)
            ax.set_xticks(x, labels, rotation=45, ha="right")
            ax.set_xlabel(r"$Q_{\mathrm{RIF}}$ (independent trials)")
            secondary = ax.secondary_yaxis("right", functions=(lambda y: 4*y, lambda y: y/4))
            secondary.set_ylabel("CPU (% of allocated 0.25 core)")
            variant_report[window] = window_report
        axes[0, 0].legend(loc="upper left")
        fig.suptitle(
            f"Figure 9 CPU - {variant} HCL; same saved measurements, different averaging\n"
            "Lines: cohort means; shading: 10-90%; whiskers: full observed range. "
            "Panel scales differ; no observations clipped."
        )
        fig.tight_layout()
        for suffix in ("png", "svg"):
            fig.savefig(args.out / f"figure9-{variant}-cpu-windows.{suffix}", dpi=160)
        plt.close(fig)

        fig, ax = plt.subplots(figsize=(12, 4.8))
        for cohort, color in colors.items():
            arrays = [np.asarray(samples["whole trial"][q][cohort]) for q in quantiles]
            means = [a.mean() for a in arrays]
            lo, hi = np.array([np.percentile(a, [10, 90]) for a in arrays]).T
            ax.fill_between(x, lo, hi, color=color, alpha=0.18)
            ax.plot(x, means, "o-", color=color, label=f"{cohort} servers")
            for i, a in enumerate(arrays):
                ax.scatter(np.linspace(i - 0.13, i + 0.13, len(a)), a,
                           color=color, s=9, alpha=0.5)
        maximum = max(
            max(samples["whole trial"][q][c]) for q in quantiles for c in colors
        )
        ax.set_ylim(0, math.ceil(maximum / 5) * 5)
        ax.set_xticks(x, labels, rotation=45, ha="right")
        ax.set_xlabel(r"$Q_{\mathrm{RIF}}$ (independent trials, not a continuous ramp)")
        ax.set_ylabel("CPU (% of one CPU core)")
        ax.grid(alpha=0.2)
        ax.legend()
        secondary = ax.secondary_yaxis("right", functions=(lambda y: 4*y, lambda y: y/4))
        secondary.set_ylabel("CPU (% of allocated 0.25 core)")
        ax.set_title(
            f"Figure 9 CPU - {variant} HCL, ~90s per-server averages\n"
            "Line: cohort mean; shading: 10-90%; dots: all 15 server/trial means per cohort/Q"
        )
        fig.tight_layout()
        for suffix in ("png", "svg"):
            fig.savefig(args.out / f"figure9-{variant}-cpu-averaged.{suffix}", dpi=160)
        plt.close(fig)
        report["variants"][variant] = variant_report
    (args.out / "figure9-cpu-redraw.json").write_text(json.dumps(report, indent=2) + "\n")
    for variant, windows in report["variants"].items():
        for window, cohorts in windows.items():
            print(variant, window, {
                cohort: [
                    (r["q_rif"], round(r["mean"], 2), round(r["p90"] - r["p10"], 2))
                    for r in rows if r["q_rif"] in (0, 0.9, 0.99, 1)
                ]
                for cohort, rows in cohorts.items()
            })


if __name__ == "__main__":
    main()
