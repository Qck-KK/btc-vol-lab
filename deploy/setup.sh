#!/usr/bin/env bash
# Run once on the cloud VM from the project root:  bash deploy/setup.sh
# Works on Ubuntu and Oracle Linux (x86 and ARM). Needs outbound internet only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if command -v apt-get >/dev/null; then
  sudo apt-get update -y && sudo apt-get install -y python3-venv python3-pip
elif command -v dnf >/dev/null; then
  sudo dnf install -y python3 python3-pip
fi

python3 -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install --upgrade pip
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"

sed -e "s|__ROOT__|$ROOT|g" -e "s|__USER__|$USER|g" "$ROOT/deploy/btc-recorder.service" \
  | sudo tee /etc/systemd/system/btc-recorder.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now btc-recorder
sleep 5
systemctl --no-pager status btc-recorder | head -n 12
echo "Logs: journalctl -u btc-recorder -f"
