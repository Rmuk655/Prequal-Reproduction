#!/bin/bash
# Routed netns run with hping3 cross-traffic on the far path.
# Topology: h1 (client) and x1 (traffic generator) -> r1 -> {near b1,b2 | far b3,b4}.
# Far link: 10 ms one way, 20 Mbit/s, 1000-packet queue. Cross-traffic: hping3 UDP, about 120% of the far link.
# Matrix: policies prequal, wrr x {base, cross} x seeds 301 302 303; 60 s at 200 qps each.
# Usage (repo root): sudo bash deploy/netns_crosstraffic.sh   (output: results/netns-crosstraffic-<time>/)
set -u
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
BE="$REPO/build/backend/backend_server"
WG="$REPO/build/workload-generator/workload_generator"
command -v hping3 >/dev/null || { echo "hping3 missing: sudo apt install hping3"; exit 1; }
OUT="$REPO/results/netns-crosstraffic-$(date +%Y%m%d-%H%M)"; mkdir -p "$OUT"
exec > >(tee "$OUT/run.log") 2>&1
DURATION=${DURATION:-60s}; QPS=${QPS:-200}; SEEDS=${SEEDS:-"301 302 303"}; POLICIES=${POLICIES:-"prequal wrr"}
NS="h1 x1 r1 b1 b2 b3 b4"

cleanup() {
  pkill -f "hping3 --udp" 2>/dev/null
  for n in $NS; do ip netns pids $n 2>/dev/null | xargs -r kill 2>/dev/null; ip netns del $n 2>/dev/null; done
  for b in br1 br2 br3; do ip link del $b 2>/dev/null; done
}
trap cleanup EXIT
cleanup

link() {  # NS IFACE BRIDGE ADDR
  ip link add name "$2" type veth peer name "$2-p"
  ip link set "$2" netns "$1"
  ip link set "$2-p" master "$3" up
  ip netns exec "$1" ip addr add "$4" dev "$2"
  ip netns exec "$1" ip link set "$2" up
}

echo "== build topology"
for n in $NS; do ip netns add $n; ip netns exec $n ip link set lo up; done
for b in br1 br2 br3; do ip link add $b type bridge; ip link set $b up; done
sysctl -qw net.bridge.bridge-nf-call-iptables=0 2>/dev/null || true
link h1 h1e0 br1 10.0.1.10/24
link x1 x1e0 br1 10.0.1.20/24
link r1 r1e0 br1 10.0.1.254/24
link r1 r1e1 br2 10.0.2.1/24
link r1 r1e2 br3 10.0.3.1/24
link b1 b1e0 br2 10.0.2.11/24
link b2 b2e0 br2 10.0.2.12/24
link b3 b3e0 br3 10.0.3.11/24
link b4 b4e0 br3 10.0.3.12/24
ip netns exec r1 sysctl -qw net.ipv4.ip_forward=1
for n in h1 x1; do ip netns exec $n ip route add default via 10.0.1.254; done
for n in b1 b2; do ip netns exec $n ip route add default via 10.0.2.1; done
for n in b3 b4; do ip netns exec $n ip route add default via 10.0.3.1; done

echo "== netem: near 0.5 ms; far 10 ms + 20 Mbit/s bottleneck on r1 -> far subnet"
ip netns exec r1 tc qdisc add dev r1e1 root netem delay 0.5ms limit 100000
ip netns exec r1 tc qdisc add dev r1e2 root netem delay 10ms rate 20mbit limit 1000
for n in b1 b2; do ip netns exec $n tc qdisc add dev ${n}e0 root netem delay 0.5ms limit 100000; done
for n in b3 b4; do ip netns exec $n tc qdisc add dev ${n}e0 root netem delay 10ms limit 100000; done

echo "== ping from h1 (no cross-traffic)"
for a in 10.0.2.11 10.0.3.11; do printf "%s " $a; ip netns exec h1 ping -c 3 -q $a | tail -1; done

echo "== start backends"
i=2
for pair in b1:10.0.2.11 b2:10.0.2.12 b3:10.0.3.11 b4:10.0.3.12; do
  ns=${pair%%:*}; ip=${pair#*:}
  ip netns exec $ns taskset -c $i "$BE" --host $ip --port 9000 --workers 1 > /dev/null 2>&1 &
  i=$((i+1))
done
sleep 1.5
SERVERS=10.0.2.11:9000,10.0.2.12:9000,10.0.3.11:9000,10.0.3.12:9000

cross_on() {  # 2 x 1250 pkt/s x 1228 B ~ 24.5 Mbit/s offered into the 20 Mbit/s far link
  for t in 10.0.3.11 10.0.3.12; do
    ip netns exec x1 taskset -c 6 hping3 --udp -p 9 -d 1200 -i u800 -q $t > /dev/null 2>&1 &
  done
  sleep 3   # let the bottleneck queue fill
  printf "   ping under cross-traffic: "; ip netns exec h1 ping -c 3 -q 10.0.3.11 | tail -1
}

for seed in $SEEDS; do
  for policy in $POLICIES; do
    for cond in base cross; do
      echo "== seed $seed  policy $policy  $cond"
      ip netns exec r1 tc -s qdisc show dev r1e2 | grep -E "Sent" | sed 's/^/   before: /'
      [ $cond = cross ] && cross_on
      ip netns exec h1 taskset -c 1 "$WG" --servers $SERVERS --policy $policy --qps $QPS \
        --duration $DURATION --seed $seed --out "$OUT/$policy-$cond-s$seed.csv" 2>&1 | grep -E "failed|error" | head -3
      pkill -f "hping3 --udp" 2>/dev/null; sleep 2
      ip netns exec r1 tc -s qdisc show dev r1e2 | grep -E "Sent|dropped" | sed 's/^/   after: /'
    done
  done
done

python3 "$REPO/deploy/netns_summary.py" "$OUT" | tee "$OUT/summary.txt"
echo "== DONE: $OUT"
