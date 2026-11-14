"""Summarize netns_crosstraffic.sh CSVs: per policy and condition, mean (min-max) over seeds.
Failures count as the timeout (2000 ms) in the percentiles. Far backends are 10.0.3.x (index 2, 3)."""
import csv, glob, os, re, sys
from collections import defaultdict

TIMEOUT_MS = 2000.0


def pct(sorted_vals, q):
    return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]


def run_stats(path):
    lat, fails, far, n = [], 0, 0, 0
    for row in csv.DictReader(open(path)):
        n += 1
        ok = row["status"] == "0"
        fails += not ok
        lat.append(float(row["latency_us"]) / 1000 if ok else TIMEOUT_MS)
        far += "10.0.3." in row["server"] or row["server"] in ("2", "3")
    lat.sort()
    return {"n": n, "fail": fails, "far": far / n if n else 0,
            **{k: pct(lat, q) for k, q in (("p50", .5), ("p90", .9), ("p99", .99), ("p99.9", .999))}}


groups = defaultdict(list)
for path in sorted(glob.glob(os.path.join(sys.argv[1], "*-s*.csv"))):
    policy, cond, seed = re.match(r"(.+)-(base|cross)-s(\d+)\.csv", os.path.basename(path)).groups()
    groups[(policy, cond)].append(run_stats(path))

print("| Policy | Cross-traffic | Seeds | Requests | Failures | Far share | p50 | p90 | p99 | p99.9 (ms) |")
print("|---|---|---|---|---|---|---|---|---|---|")
for (policy, cond), runs in sorted(groups.items()):
    def cell(k, fmt="{:.0f}"):
        vals = [r[k] for r in runs]
        return f"{fmt.format(sum(vals) / len(vals))} ({fmt.format(min(vals))}-{fmt.format(max(vals))})"
    print(f"| {policy} | {'on' if cond == 'cross' else 'off'} | {len(runs)} | {sum(r['n'] for r in runs)} | "
          f"{sum(r['fail'] for r in runs)} | {cell('far', '{:.2f}')} | {cell('p50')} | {cell('p90')} | "
          f"{cell('p99')} | {cell('p99.9')} |")
