"""Collect statistics of every reproduction run: runs.csv, trials.csv, network.csv and charts.
Usage: python -m experiments.run_statistics --out docs/stats"""
import argparse, csv, glob, json, os, re
from collections import defaultdict
from pathlib import Path

R = Path("results")
RUNS = [  # (run id, figure, directory)
    ("n100-s301-303", "6", R / "reproduction-100x100-s301-303-20261113-1753/figure6"),
    ("n100-s301-303", "7", R / "reproduction-100x100-s301-303-20261113-1753/figure7"),
    ("n100-s301-c3rerun", "7", R / "c3-70-s301-rerun/figure7"),
    ("n10-s201-203", "6", R / "server-small-fleet/server-small-fleet-20261105-1533/10-fig6-n10"),
    ("n9-s201-203", "7", R / "server-small-fleet/server-small-fleet-20261105-1533/11-fig7-n9"),
    ("n9-s201-203", "6", R / "server-small-fleet/server-small-fleet-figs-20261105-1826/12-fig6-n9"),
    ("n10-s201-203", "7", R / "server-small-fleet/server-small-fleet-figs-20261105-1826/13-fig7-n10"),
]
# Stalled trial replaced by the rerun run "n100-s301-c3rerun": (run, figure, policy, load, repeat)
STALLED = ("n100-s301-303", "7", "c3", 0.7, "0")
OUT_ROWS = {"runs": [], "trials": [], "network": []}


def collect():
    for run, fig, d in RUNS:
        if not (d / "summary.csv").exists():
            continue
        m = json.loads((d / "manifest.json").read_text())
        scale = (m.get("timing") or {}).get("factor") or m["settings"]["control_time_scale"]
        rows = list(csv.DictReader((d / "summary.csv").open()))
        rows = [r for r in rows if (run, fig, r["policy"], float(r["load"]), r["repeat"]) != STALLED]
        for r in rows:
            OUT_ROWS["trials"].append({
                "run": run, "figure": fig, "policy": r["policy"], "load": r["load"], "repeat": r["repeat"],
                "seed": r["seed"], "requests": r["requests"], "failures": r["failures"], "timeouts": r["timeouts"],
                "dropped": r["dropped"], "wall_s": f'{float(r["end_s"]) - float(r["start_s"]):.1f}',
                **{f"{k}_ref_ms": f'{float(r[f"{k}_us"]) / 1000 / scale:.2f}' for k in ("p50", "p90", "p99", "p999")},
                "p99_censored": r["p99_censored"], "p999_censored": r["p999_censored"]})
        win = d / "figure6-latency-windows.csv"
        nwin = sum(1 for _ in win.open()) - 1 if win.exists() else ""
        reqs = [int(r["requests"]) for r in rows]
        OUT_ROWS["runs"].append({
            "run": run, "figure": fig, "servers": m["settings"]["servers"], "clients": m["settings"].get("clients", ""),
            "seeds": " ".join(map(str, m["settings"].get("repeat_seeds") or sorted({r["seed"] for r in rows}))), "status": m["status"],
            "time_scale": f"{scale:.3f}", "deadline_ref_s": m["deadline_us"] / 1e6 / scale,
            "phase_s_wall": f'{m["settings"].get("phase_seconds", 0):.1f}', "warmup_s_wall": f'{m["settings"].get("warmup_seconds", 0):.1f}',
            "repeat_trials": len(m["trials"]), "summary_rows": len(rows),
            "incomplete_trials": sum(1 for t in m["trials"] if not t.get("client_wall_seconds")) ,
            "requests": sum(reqs), "min_requests_per_row": min(reqs), "failed_requests": sum(int(r["failures"]) for r in rows),
            "timeouts": sum(int(r["timeouts"]) for r in rows), "latency_window_points": nwin,
            "packing_preflight": m.get("packing_preflight", {}).get("status", "not recorded"), "source_commit": m["source_commit"][:8],
            "dirty": m["source_dirty"]})
    for run, fig, d in RUNS:
        for p in sorted(glob.glob(str(d.parent / "**/network-*.json"), recursive=True)):
            if f"figure{fig}" not in p or "plan" in p or "tshark" in p:
                continue
            j = json.loads(open(p).read())
            if "decoded_unique_rpc_counts" not in j:
                continue
            c, cap = j["decoded_unique_rpc_counts"], j["capture"]
            if (run, fig, cap["policy"], float(cap["load"]), str(cap.get("repeat", "0"))) == STALLED:
                continue
            pk = re.search(r"(\d+) packets captured", cap["capture_log"])
            q, pr = c.get("QUERY", 0), c.get("PROBE", 0)
            OUT_ROWS["network"].append({
                "run": run, "figure": fig, "capture": os.path.relpath(p, d.parent), "policy": cap["policy"], "load": cap["load"],
                "seed": cap["seed"], "span_s": f'{j["decoded_span_s"]:.2f}', "packets": pk.group(1) if pk else "",
                "QUERY": q, "QUERY_RESP": c.get("QUERY_RESP", 0), "PROBE": pr, "PROBE_RESP": c.get("PROBE_RESP", 0),
                "TELEMETRY": c.get("TELEMETRY", 0), "TELEMETRY_RESP": c.get("TELEMETRY_RESP", 0),
                "probe_per_query": f"{pr / q:.2f}" if q and pr else "", "bad_frames": j["bad_frames"],
                "kernel_dropped": re.search(r"(\d+) packets dropped", cap["capture_log"]).group(1)})
    # drop duplicate captures seen via a shared parent (same run/figure/capture)
    seen, uniq = set(), []
    for r in OUT_ROWS["network"]:
        k = (r["run"], r["figure"], r["capture"])
        if k not in seen:
            seen.add(k); uniq.append(r)
    OUT_ROWS["network"] = uniq


def write(out):
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in OUT_ROWS.items():
        with (out / f"{name}.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)


def charts(out):
    import matplotlib; matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    T = OUT_ROWS["trials"]
    fig, ax = plt.subplots(1, 2, figsize=(12, 4.2))
    # requests per trial row, per run/figure
    g = defaultdict(list)
    for r in T:
        g[f'{r["run"]} Fig{r["figure"]}'].append(int(r["requests"]))
    ax[0].boxplot(list(g.values()), tick_labels=list(g), showfliers=True); ax[0].set_yscale("log")
    ax[0].set_ylabel("measured requests per phase/trial"); ax[0].tick_params(axis="x", rotation=60, labelsize=7)
    ax[0].axhline(10000, color="r", ls="--", lw=1); ax[0].text(0.6, 11000, "10,000 (p99.9 rule)", color="r", fontsize=8)
    # failed requests per policy and load (Fig 6 N=100 new run)
    f6 = [r for r in T if r["run"] == "n100-s301-303" and r["figure"] == "6"]
    for pol, c in (("prequal", "tab:blue"), ("wrr", "tab:gray")):
        d = defaultdict(int)
        for r in f6:
            if r["policy"] == pol: d[float(r["load"])] += int(r["failures"])
        xs = sorted(d); ax[1].plot([x * 100 for x in xs], [d[x] for x in xs], "o-", label=pol, color=c)
    ax[1].set_xlabel("load (% of allocation)"); ax[1].set_ylabel("failed requests (3 seeds summed)"); ax[1].legend()
    ax[1].set_title("Fig 6, N=100, seeds 301-303")
    fig.tight_layout(); fig.savefig(out / "requests-and-failures.png", dpi=130); plt.close(fig)
    # network counts
    N = [r for r in OUT_ROWS["network"] if r["run"] == "n100-s301-303"]
    pols = sorted({r["policy"] for r in N})
    fig, ax = plt.subplots(1, 2, figsize=(12, 4.2))
    avg = lambda pol, k: sum(int(r[k]) for r in N if r["policy"] == pol) / max(1, sum(1 for r in N if r["policy"] == pol))
    bottom = [0] * len(pols)
    for k, c in (("QUERY", "tab:blue"), ("PROBE", "tab:orange"), ("TELEMETRY", "tab:green")):
        v = [avg(p, k) for p in pols]; ax[0].bar(pols, v, bottom=bottom, label=k, color=c); bottom = [a + b for a, b in zip(bottom, v)]
    ax[0].set_ylabel("requests per 10 s capture (mean)"); ax[0].legend(); ax[0].tick_params(axis="x", rotation=60, labelsize=8)
    ax[0].set_title("RPC request messages on the wire, 70% load")
    ax[1].bar(pols, [avg(p, "packets") for p in pols], color="tab:purple"); ax[1].set_ylabel("packets per 10 s capture")
    ax[1].tick_params(axis="x", rotation=60, labelsize=8); ax[1].set_title("Packets captured")
    fig.tight_layout(); fig.savefig(out / "network-counts.png", dpi=130); plt.close(fig)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--out", type=Path, default=Path("docs/stats")); a = ap.parse_args()
    collect(); write(a.out); charts(a.out)
    for r in OUT_ROWS["runs"]:
        print(r["run"], "fig", r["figure"], r["status"], r["summary_rows"], "rows", r["requests"], "req", r["failed_requests"], "failed", r["incomplete_trials"], "incomplete")
