#!/bin/bash
# Prequal vs Prequal + RTT on the routed netns topology, without sudo.
# Same topology as deploy/netns_test.sh: h1 -> r1 -> {near b1,b2 | far b3,b4}.
# This shell's own network namespace is the router r1; hosts are child
# namespaces held open by "sleep infinity" and addressed by PID.
#
# Usage (from the repo root):
#   unshare -rn --fork bash deploy/netns_rtt.sh
# Environment knobs (defaults in brackets):
#   FAR_MS [10]  one-way far delay     NEAR_MS [0.5]  one-way near delay
#   QPS ["200 400 600"]   SEEDS ["201 202 203"]   DUR [20s]
#   POLICIES ["prequal|prequal --probe-add-rtt 1|round_robin"]
#   PTO [max(50, 4*FAR_MS)]  probe timeout in ms, passed to every policy (a probe
#        slower than this is dropped, so it must exceed the far RTT of 2*FAR_MS)
#   OUT [results/netns-rtt/far<FAR_MS>ms]
# Each run writes OUT/<policy-tag>_q<QPS>_s<SEED>.csv (one row per request).
set -u
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
BE="$REPO/build/backend/backend_server"
WG="$REPO/build/workload-generator/workload_generator"
FAR_MS=${FAR_MS:-10}; NEAR_MS=${NEAR_MS:-0.5}
QPS=${QPS:-"200 400 600"}; SEEDS=${SEEDS:-"201 202 203"}; DUR=${DUR:-20s}
POLICIES=${POLICIES:-"prequal|prequal --probe-add-rtt 1|round_robin"}
OUT=${OUT:-$REPO/results/netns-rtt/far${FAR_MS}ms}
PTO=${PTO:-$(awk -v f="$FAR_MS" 'BEGIN{t=4*f; print (t>50?int(t+0.5):50)}')}
mkdir -p "$OUT"

declare -A PID
BEPIDS=()
cleanup() { kill "${BEPIDS[@]}" $(jobs -p) 2>/dev/null; wait 2>/dev/null; }
trap cleanup EXIT

ip link set lo up
for n in h1 b1 b2 b3 b4; do
  unshare -n sleep infinity & PID[$n]=$!
done
sleep 0.3
x() { nsenter -t "${PID[$1]}" -n "${@:2}"; }
# Background form: exec so the job PID is the process itself, not a subshell.
xb() { exec nsenter -t "${PID[$1]}" -n "${@:2}"; }

# r1 owns the bridges; each bridge's address is the gateway for its subnet.
for b in br1:10.0.1.254 br2:10.0.2.1 br3:10.0.3.1; do
  ip link add name ${b%%:*} type bridge
  ip addr add ${b#*:}/24 dev ${b%%:*}
  ip link set ${b%%:*} up
done
echo 1 > /proc/sys/net/ipv4/ip_forward

# link NS BRIDGE ADDR GW
link() {
  ip link add name "$1e0" type veth peer name "$1p"
  ip link set "$1e0" netns "${PID[$1]}"
  ip link set "$1p" master "$2" up
  x "$1" ip link set lo up
  x "$1" ip addr add "$3/24" dev "$1e0"
  x "$1" ip link set "$1e0" up
  x "$1" ip route add default via "$4"
}
link h1 br1 10.0.1.10 10.0.1.254
link b1 br2 10.0.2.11 10.0.2.1
link b2 br2 10.0.2.12 10.0.2.1
link b3 br3 10.0.3.11 10.0.3.1
link b4 br3 10.0.3.12 10.0.3.1

# One-way delay both directions: r1-side port (towards the host) and host side.
for n in b1 b2; do
  tc qdisc add dev ${n}p root netem delay ${NEAR_MS}ms limit 100000
  x $n tc qdisc add dev ${n}e0 root netem delay ${NEAR_MS}ms limit 100000
done
for n in b3 b4; do
  tc qdisc add dev ${n}p root netem delay ${FAR_MS}ms limit 100000
  x $n tc qdisc add dev ${n}e0 root netem delay ${FAR_MS}ms limit 100000
done

echo "== near ${NEAR_MS} ms, far ${FAR_MS} ms one way, probe timeout ${PTO} ms; ping from h1"
for a in 10.0.2.11 10.0.3.11; do printf "%s " $a; x h1 ping -c 3 -q $a | tail -1; done

i=2
for pair in b1:10.0.2.11 b2:10.0.2.12 b3:10.0.3.11 b4:10.0.3.12; do
  ns=${pair%%:*}; ip=${pair#*:}
  xb $ns taskset -c $i "$BE" --host $ip --port 9000 --workers 1 > /dev/null 2>&1 &
  BEPIDS+=($!)
  i=$((i+1))
done
sleep 1.5
SERVERS=10.0.2.11:9000,10.0.2.12:9000,10.0.3.11:9000,10.0.3.12:9000

IFS='|' read -ra PLIST <<< "$POLICIES"
for q in $QPS; do
  for s in $SEEDS; do
    for spec in "${PLIST[@]}"; do
      tag=$(echo "$spec" | sed 's/--probe-add-rtt 1/rtt/; s/--//g; s/ /_/g')
      f="$OUT/${tag}_q${q}_s${s}.csv"
      echo "== $spec  qps=$q seed=$s"
      rm -f "$f"
      x h1 taskset -c 1 "$WG" --servers $SERVERS --policy $spec --probe-timeout-ms $PTO \
        --qps $q --duration $DUR --seed $s --out "$f" > "$f.log" 2>&1
      rc=$?
      grep -E "requests|probe_replies" "$f.log"; rm -f "$f.log"
      [ $rc -eq 0 ] && [ -s "$f" ] || { echo "!! run failed (exit $rc), CSV removed"; rm -f "$f"; }
    done
  done
done
echo "== DONE: $OUT"
