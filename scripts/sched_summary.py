"""Summarise a bpftrace -f json dump from scripts/sched_profile.bt.

usage: python3 scripts/sched_summary.py <dump.json> <label> > results/sched/<label>.txt
Prints p50/p90/p99 run-queue latency, totals and the log2 histograms.
"""
import json
import sys


def load(path):
    maps = {}
    with open(path) as stream:
        for line in stream:
            line = line.strip()
            if not line.startswith("{"):
                continue
            record = json.loads(line)
            if record.get("type") in ("map", "hist", "stats"):
                maps.update(record["data"])
    return maps


def buckets(hist):
    # [(low, high, count)]; open-ended buckets get the other bound.
    out = []
    for b in hist:
        low = b.get("min", b.get("max", 0))
        high = b.get("max", low) + 1
        out.append((low, high, b["count"]))
    return out


def percentile(fine, coarse, q):
    total = sum(c for _, _, c in fine)
    if total == 0:
        return float("nan")
    rank = q * total
    seen = 0
    for low, high, count in fine:
        if low >= 1000:  # overflow bucket of the fine histogram
            break
        if seen + count >= rank:
            return low + (high - low) * (rank - seen) / count
        seen += count
    for low, high, count in coarse:
        if low < 1000:
            continue
        if seen + count >= rank:
            return low + (high - low) * (rank - seen) / count
        seen += count
    return float("inf")


def render(name, hist):
    lines = [f"{name}:"]
    peak = max((b["count"] for b in hist), default=1) or 1
    for low, high, count in buckets(hist):
        bar = "@" * round(40 * count / peak)
        lines.append(f"  [{low}, {high}) {count:>10} |{bar:<40}|")
    return "\n".join(lines)


def main():
    path, label = sys.argv[1], sys.argv[2]
    m = load(path)
    fine = buckets(m.get("@runq_fine_us", []))
    coarse = buckets(m.get("@runq_coarse_us", []))
    switches = sum(c for _, _, c in fine)
    print(f"policy: {label}")
    print(f"runq_samples: {switches}")
    for q in (0.5, 0.9, 0.99):
        print(f"runq_p{round(q * 100)}_us: {percentile(fine, coarse, q):.1f}")
    print(f"runq_total_ms: {m.get('@runq_total_us', 0) / 1000:.1f}")
    print(f"offcpu_total_ms: {m.get('@offcpu_total_us', 0) / 1000:.1f}")
    print(f"preempted_switches: {m.get('@preempted', 0)}")
    print(f"blocked_switches: {m.get('@blocked', 0)}")
    for key, title in (("@oncpu_by_backend_us", "oncpu"), ("@runq_by_backend_us", "runq")):
        values = sorted(v / 1000 for v in m.get(key, {}).values())
        if not values:
            continue
        mean = sum(values) / len(values)
        sd = (sum((v - mean) ** 2 for v in values) / len(values)) ** .5
        print(f"{title}_per_backend_ms: n={len(values)} mean={mean:.1f} min={values[0]:.1f} "
              f"max={values[-1]:.1f} cv={sd / mean if mean else 0:.3f} "
              f"all=[{', '.join(f'{v:.0f}' for v in values)}]")
    print()
    print(render("runq_us (log2)", m.get("@runq_us", [])))
    print()
    print(render("offcpu_us (log2)", m.get("@offcpu_us", [])))


if __name__ == "__main__":
    main()
