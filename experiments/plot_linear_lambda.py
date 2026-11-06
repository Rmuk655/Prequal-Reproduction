"""Plot Linear lambda sweep latency (mean and min/max over seeds) against Prequal."""
import csv
from pathlib import Path
import statistics
import sys
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

roots = [Path(p) for p in (sys.argv[1:] or [
    "results/server-linear-lambda", "results/server-linear-lambda-s202", "results/server-linear-lambda-s203"])]
out = Path("figures/linear-lambda-sweep")


def val(root, name, key):
    with (root / name / "summary.csv").open() as f:
        return float(next(csv.DictReader(f))[key]) / 1000


lams = sorted(float(d.name[len("linear-l"):]) for d in roots[0].glob("linear-l*") if d.is_dir())


def stats(name, key):
    v = [val(r, name, key) for r in roots]
    return statistics.mean(v), min(v), max(v), v


fig, ax = plt.subplots(figsize=(7.5, 4.4))
table = {}
for key, label, style in (("p99_us", "Linear p99", "o-"), ("p50_us", "Linear p50", "s--")):
    s = [stats(f"linear-l{l:g}", key) for l in lams]
    table[key] = s
    m = [x[0] for x in s]
    ax.errorbar(lams, m, yerr=[[a - x[1] for a, x in zip(m, s)], [x[2] - a for a, x in zip(m, s)]],
                fmt=style, capsize=3, label=f"{label} (mean, min/max of {len(roots)} seeds)")
pq = {k: stats("prequal-q084", k) for k in ("p99_us", "p50_us")}
for key, ls, label in (("p99_us", "-", "Prequal p99"), ("p50_us", "--", "Prequal p50")):
    ax.axhline(pq[key][0], color="C3", ls=ls, label=f"{label} (Q_RIF=0.84)")
    ax.axhspan(pq[key][1], pq[key][2], color="C3", alpha=.1)
ax.set_yscale("log")
ax.set_xlabel("lambda (0 = latency only, 1 = RIF only)")
ax.set_ylabel("latency (ms)")
ax.set_title(f"Linear lambda sweep, N=10 (5 slow 2x), 94% load, {len(roots)} seeds")
ax.grid(alpha=.3)
ax.legend(fontsize=7)
fig.tight_layout()
for ext in ("png", "svg"):
    fig.savefig(f"{out}.{ext}", dpi=150)
print("lambda p50mean p99mean p99min p99max p99 per seed")
for l, a, b in zip(lams, table["p50_us"], table["p99_us"]):
    print(f"{l:g} {a[0]:.1f} {b[0]:.1f} {b[1]:.1f} {b[2]:.1f} {[round(x) for x in b[3]]}")
a, b = pq["p50_us"], pq["p99_us"]
print(f"prequal {a[0]:.1f} {b[0]:.1f} {b[1]:.1f} {b[2]:.1f} {[round(x) for x in b[3]]}")
