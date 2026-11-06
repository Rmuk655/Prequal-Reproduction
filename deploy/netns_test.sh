#!/bin/bash
# Test of the routed netns plan with sudo: h1 -> r1 -> {near b1,b2 | far b3,b4}.
# Usage (from the repo root): sudo bash deploy/netns_test.sh   (log: results/netns_test.log)
set -u
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
BE="$REPO/build/backend/backend_server"
WG="$REPO/build/workload-generator/workload_generator"
mkdir -p "$REPO/results"; LOG="$REPO/results/netns_test.log"
exec > >(tee "$LOG") 2>&1

cleanup() {
  for n in h1 r1 b1 b2 b3 b4; do ip netns pids $n 2>/dev/null | xargs -r kill 2>/dev/null; ip netns del $n 2>/dev/null; done
  for b in br1 br2 br3; do ip link del $b 2>/dev/null; done
}
trap cleanup EXIT
cleanup

# link NS IFACE BRIDGE ADDR
link() {
  ip link add name "$2" type veth peer name "$2-p"
  ip link set "$2" netns "$1"
  ip link set "$2-p" master "$3" up
  ip netns exec "$1" ip addr add "$4" dev "$2"
  ip netns exec "$1" ip link set "$2" up
}

echo "== build topology"
for n in h1 r1 b1 b2 b3 b4; do ip netns add $n; ip netns exec $n ip link set lo up; done
for b in br1 br2 br3; do ip link add $b type bridge; ip link set $b up; done
sysctl -qw net.bridge.bridge-nf-call-iptables=0 2>/dev/null || true
link h1 h1e0 br1 10.0.1.10/24
link r1 r1e0 br1 10.0.1.254/24
link r1 r1e1 br2 10.0.2.1/24
link r1 r1e2 br3 10.0.3.1/24
link b1 b1e0 br2 10.0.2.11/24
link b2 b2e0 br2 10.0.2.12/24
link b3 b3e0 br3 10.0.3.11/24
link b4 b4e0 br3 10.0.3.12/24
ip netns exec r1 sysctl -qw net.ipv4.ip_forward=1
ip netns exec h1 ip route add default via 10.0.1.254
for n in b1 b2; do ip netns exec $n ip route add default via 10.0.2.1; done
for n in b3 b4; do ip netns exec $n ip route add default via 10.0.3.1; done

echo "== netem: near 0.5 ms, far 10 ms one way (both directions)"
ip netns exec r1 tc qdisc add dev r1e1 root netem delay 0.5ms limit 100000
ip netns exec r1 tc qdisc add dev r1e2 root netem delay 10ms limit 100000
for n in b1 b2; do ip netns exec $n tc qdisc add dev ${n}e0 root netem delay 0.5ms limit 100000; done
for n in b3 b4; do ip netns exec $n tc qdisc add dev ${n}e0 root netem delay 10ms limit 100000; done

echo "== ping from h1"
for a in 10.0.2.11 10.0.2.12 10.0.3.11 10.0.3.12; do
  printf "%s " $a; ip netns exec h1 ping -c 3 -q $a | tail -1
done
echo "== traceroute h1 -> 10.0.3.11"
if command -v traceroute >/dev/null; then ip netns exec h1 traceroute -n -q 1 10.0.3.11
else ip netns exec h1 tracepath -n 10.0.3.11; fi

echo "== start backends"
i=2
for pair in b1:10.0.2.11 b2:10.0.2.12 b3:10.0.3.11 b4:10.0.3.12; do
  ns=${pair%%:*}; ip=${pair#*:}
  ip netns exec $ns taskset -c $i "$BE" --host $ip --port 9000 --workers 1 > /dev/null 2>&1 &
  i=$((i+1))
done
sleep 1.5
SERVERS=10.0.2.11:9000,10.0.2.12:9000,10.0.3.11:9000,10.0.3.12:9000

for spec in "prequal" "round_robin" "linear --linear-lambda 1"; do
  echo "== policy: $spec (10 s, 200 qps)"
  ip netns exec h1 taskset -c 1 "$WG" --servers $SERVERS --policy $spec \
    --qps 200 --duration 10s --seed 201 --out /tmp/netns_$$.csv 2>&1 | grep -E "latency_us|probe_replies|failed|error" | head -4
  python3 - /tmp/netns_$$.csv <<'PY'
import csv, sys, collections
rows = list(csv.DictReader(open(sys.argv[1])))
key = next((k for k in rows[0] if k in ("server", "backend", "endpoint", "server_index")), None) if rows else None
if key:
    c = collections.Counter(r[key] for r in rows)
    far = sum(v for k, v in c.items() if "10.0.3." in k or k in ("2", "3"))
    print(f"   per-server {dict(c)}  far share {far/len(rows):.2f}")
else:
    print("   columns:", list(rows[0]) if rows else "no rows")
PY
  rm -f /tmp/netns_$$.csv
done

echo "== tc stats on r1"
ip netns exec r1 tc -s qdisc show | grep -E "qdisc|dropped"
echo "== DONE"
