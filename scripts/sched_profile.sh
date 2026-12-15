#!/usr/bin/env bash
# Trace backend scheduler behaviour during one high-load real-process run.
#
# usage (as root, e.g. `sudo` or `wsl -u root`):
#   RUN_AS=<user> bash scripts/sched_profile.sh <policy> [tag] [extra run_experiment args...]
# Defaults: 9 backends, calibrated Figure 7 settings, 130% load, seed 201.
# The trace starts when the measured trial starts (after calibration) and stops
# when the run ends. Writes results/sched/<policy>[-<tag>].txt; the experiment
# output and the raw trace go to a temporary directory that is removed afterwards.
set -euo pipefail

policy=${1:?policy (e.g. prequal, round_robin, ll_po2c)}
tag=${2:-}
shift $(( $# < 2 ? $# : 2 ))
user=${RUN_AS:-${SUDO_USER:-}}
[ "$(id -u)" -eq 0 ] || { echo "run as root (bpftrace needs it)" >&2; exit 1; }
[ -n "$user" ] && [ "$user" != root ] || { echo "set RUN_AS to the user that runs the experiment" >&2; exit 1; }

root=$(cd "$(dirname "$0")/.." && pwd)
name=$policy${tag:+-$tag}
work=$(mktemp -d /tmp/sched-profile.XXXXXX)
chmod 777 "$work"
tracer=0 runner=0
cleanup() {
    local p
    for p in "$tracer" "$runner"; do
        if [ "$p" -gt 0 ]; then kill "$p" 2>/dev/null || true; fi
    done
    rm -rf "$work"
}
trap cleanup EXIT

cd "$root"
runuser -u "$user" -- env PYTHONPATH="$root" python3 experiments/run_experiment.py \
    --config experiments/configs/selection_rules_calibrated.yaml \
    --servers 9 --loads 1.3 --policies "$policy" --repeats 1 --repeat-seeds 201 \
    --no-plot --out "$work/run" "$@" > "$work/run.log" 2>&1 &
runner=$!

# Calibration runs first at low load; attach when the measured trial begins.
until grep -q "^Figure 7: repeat" "$work/run.log"; do
    kill -0 "$runner" 2>/dev/null || { tail -20 "$work/run.log" >&2; exit 1; }
    sleep 0.2
done
bpftrace -f json -o "$work/trace.json" scripts/sched_profile.bt &
tracer=$!

wait "$runner" || { tail -20 "$work/run.log" >&2; exit 1; }
runner=0
kill -INT "$tracer"
wait "$tracer" || true
tracer=0

mkdir -p results/sched
{
    python3 scripts/sched_summary.py "$work/trace.json" "$name"
    echo
    echo "request latency (run summary.csv):"
    python3 - "$work/run/summary.csv" <<'EOF'
import csv, sys
for row in csv.DictReader(open(sys.argv[1])):
    print(f"  {row['policy']} load={row['load']} seed={row['seed']} requests={row['requests']} "
          f"p50_ms={float(row['p50_us'])/1000:.1f} p99_ms={float(row['p99_us'])/1000:.1f} "
          f"timeouts={row['timeouts']}")
EOF
} > "results/sched/$name.txt"
sed -n '1,9p;/^request latency/,$p' "results/sched/$name.txt"
