"""Plot Prequal vs Prequal + RTT vs round robin from results/netns-rtt/*/summary.csv.

Usage: python3 experiments/plot_netns_rtt.py [results/netns-rtt] [figures/netns-rtt.png]
Left: far share and mean latency against load (far 10 ms one way).
Right: mean latency against far one-way delay (400 qps).
"""
import csv
import statistics
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else "results/netns-rtt")
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "figures/netns-rtt.png")
STYLE = {"prequal": ("Prequal", "tab:blue"), "prequal_rtt": ("Prequal + RTT", "tab:green"),
         "round_robin": ("Round robin", "tab:gray")}


def load(dirname):
    g = defaultdict(list)
    f = ROOT / dirname / "summary.csv"
    if f.exists():
        for r in csv.DictReader(open(f)):
            g[(r["policy"], int(r["qps"]))].append(r)
    return g


def mean(rs, k):
    return statistics.fmean(float(r[k]) for r in rs)


load_runs = {**load("far10ms"), **load("far10ms-highload")}
delay_runs = {}
for ms in (5, 10, 20, 40):
    for (p, q), rs in load(f"far{ms}ms").items():
        if q == 400:
            delay_runs[(p, ms)] = rs

fig, ax = plt.subplots(1, 3, figsize=(15, 4.2))
for p, (label, color) in STYLE.items():
    pts = sorted((q, rs) for (pp, q), rs in load_runs.items() if pp == p)
    if pts:
        x = [q for q, _ in pts]
        ax[0].plot(x, [mean(rs, "far_share") for _, rs in pts], "o-", color=color, label=label)
        ax[1].plot(x, [mean(rs, "mean_ms") for _, rs in pts], "o-", color=color, label=label)
    pts = sorted((d, rs) for (pp, d), rs in delay_runs.items() if pp == p)
    if pts:
        ax[2].plot([d for d, _ in pts], [mean(rs, "mean_ms") for _, rs in pts], "o-", color=color, label=label)
ax[0].set(title="Share of queries to far backends\n(far 10 ms one way)", xlabel="offered load (qps)",
          ylabel="far share", ylim=(0, 0.6))
ax[1].set(title="Mean latency vs load\n(far 10 ms one way)", xlabel="offered load (qps)", ylabel="mean latency (ms)")
ax[2].set(title="Mean latency vs far delay\n(400 qps)", xlabel="far one-way delay (ms)", ylabel="mean latency (ms)")
for a in ax:
    a.grid(alpha=0.3)
ax[0].legend()
fig.text(0.5, -0.02, "Routed netns topology, 2 near (0.5 ms one way) + 2 far backends, 20 s per run, "
         "3 seeds (201-203), mean over seeds.", ha="center", fontsize=9)
fig.tight_layout()
OUT.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(OUT, dpi=150, bbox_inches="tight")
print("wrote", OUT)
