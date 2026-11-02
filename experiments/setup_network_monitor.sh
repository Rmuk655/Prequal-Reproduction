#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
missing=()
for tool in tcpdump tshark setcap; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done
if ((${#missing[@]})); then
  echo "Installing missing capture tools: ${missing[*]}"
  sudo apt-get update -qq
  sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    tcpdump tshark libcap2-bin
fi
if ! python -c 'import yaml, numpy, matplotlib'; then
  python -m pip install -r experiments/requirements.txt
fi

uid=$(id -u)
group=$(id -gn)
directory="/usr/local/lib/prequal-capture-$uid"
echo "Installing a root-owned tcpdump copy accessible to group $group."
echo "It receives CAP_NET_RAW for packet capture; the system tcpdump is unchanged."
sudo install -d -o root -g "$group" -m 0750 "$directory"
sudo install -o root -g "$group" -m 0750 "$(command -v tcpdump)" "$directory/tcpdump"
sudo setcap cap_net_raw=ep "$directory/tcpdump"
echo "Capture executable: $directory/tcpdump"
echo "Setup complete. The experiment runner itself must run as your normal user."
