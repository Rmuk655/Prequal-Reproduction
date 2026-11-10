"""Summarise deploy/netns_rtt.sh runs: far share and latency percentiles.

Usage: python3 experiments/analyze_netns_rtt.py results/netns-rtt/far10ms [more dirs]
Reads <policy>_q<QPS>_s<SEED>.csv (one row per request) and writes
summary.csv next to them, then prints a per-(policy, qps) table averaged over seeds.
Servers 0 and 1 are near (10.0.2.x), 2 and 3 are far (10.0.3.x).
"""
import csv
import math
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

FAR = {"2", "3"}
NAME = re.compile(r"(?P<policy>.+)_q(?P<qps>\d+)_s(?P<seed>\d+)\.csv$")


def pct(xs, q):
    # Nearest rank, same as the workload generator's percentile_sorted.
    xs = sorted(xs)
    return xs[max(0, math.ceil(q * len(xs)) - 1)] if xs else float("nan")


def one(path):
    rows = list(csv.DictReader(open(path)))
    # Percentiles over every request: a timeout counts at its recorded latency,
    # so a policy cannot look better by failing requests.
    ok = [r for r in rows if r["status"] == "0"]
    lat = [float(r["latency_us"]) / 1000 for r in rows]
    far = sum(r["server"] in FAR for r in rows)
    return {"n": len(rows), "ok": len(ok), "far_share": far / len(rows) if rows else float("nan"),
            "p50_ms": pct(lat, 0.50), "p90_ms": pct(lat, 0.90), "p99_ms": pct(lat, 0.99),
            "mean_ms": statistics.fmean(lat) if lat else float("nan")}


def main(dirs):
    for d in map(Path, dirs):
        per = []
        for f in sorted(d.glob("*.csv")):
            m = NAME.match(f.name)
            if not m:
                continue
            per.append({**m.groupdict(), **one(f)})
        if not per:
            continue
        keys = list(per[0])
        with open(d / "summary.csv", "w", newline="") as out:
            w = csv.DictWriter(out, keys)
            w.writeheader()
            w.writerows(per)
        groups = defaultdict(list)
        for r in per:
            groups[(int(r["qps"]), r["policy"])].append(r)
        print(f"\n## {d}  (mean over seeds; min-max in brackets)")
        print("| qps | policy | seeds | ok/sent | far share | p50 ms | p90 ms | p99 ms |")
        print("|---|---|---|---|---|---|---|---|")
        for (q, p), rs in sorted(groups.items()):
            def agg(k, fmt="{:.1f}"):
                v = [r[k] for r in rs]
                return f"{fmt.format(statistics.fmean(v))} [{fmt.format(min(v))}-{fmt.format(max(v))}]"
            print(f"| {q} | {p} | {len(rs)} | {sum(r['ok'] for r in rs)}/{sum(r['n'] for r in rs)} "
                  f"| {agg('far_share', '{:.2f}')} | {agg('p50_ms')} | {agg('p90_ms')} | {agg('p99_ms')} |")


if __name__ == "__main__":
    main(sys.argv[1:] or ["results/netns-rtt/far10ms"])
