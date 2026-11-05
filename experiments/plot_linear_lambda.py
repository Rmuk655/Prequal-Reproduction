"""Plot p99/p50 latency against Linear lambda from results/server-linear-lambda."""
import csv
from pathlib import Path
import sys
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

root = Path(sys.argv[1] if len(sys.argv) > 1 else "results/server-linear-lambda")
out = Path(sys.argv[2] if len(sys.argv) > 2 else "figures/linear-lambda-sweep")


def row(name):
    with (root / name / "summary.csv").open() as f:
        return next(csv.DictReader(f))


lams, rows = [], []
for d in root.glob("linear-l*"):
    if d.is_dir():
        lams.append(float(d.name[len("linear-l"):]))
lams.sort()
rows = [row(f"linear-l{l:g}") for l in lams]
pq = row("prequal-q084")
fig, ax = plt.subplots(figsize=(7, 4.2))
for key, label, style in (("p99_us", "Linear p99", "o-"), ("p50_us", "Linear p50", "s--")):
    ax.plot(lams, [float(r[key]) / 1000 for r in rows], style, label=label)
ax.axhline(float(pq["p99_us"]) / 1000, color="C3", ls="-", label="Prequal p99 (Q_RIF=0.84)")
ax.axhline(float(pq["p50_us"]) / 1000, color="C3", ls="--", label="Prequal p50")
ax.set_yscale("log")
ax.set_xlabel("lambda (0 = latency only, 1 = RIF only)")
ax.set_ylabel("latency (ms)")
ax.set_title("Linear lambda sweep, N=10 (5 slow 2x), 94% load, 1 seed")
ax.grid(alpha=.3)
ax.legend(fontsize=8)
fig.tight_layout()
for ext in ("png", "svg"):
    fig.savefig(f"{out}.{ext}", dpi=150)
print("lambda  p50_ms  p99_ms  failures")
for l, r in zip(lams, rows):
    print(f"{l:g}  {float(r['p50_us'])/1000:.1f}  {float(r['p99_us'])/1000:.1f}  {r['failures']}")
print(f"prequal  {float(pq['p50_us'])/1000:.1f}  {float(pq['p99_us'])/1000:.1f}  {pq['failures']}")
