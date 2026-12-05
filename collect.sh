#!/usr/bin/env bash
# R320 watcher v3 — one collection pass (both readers).
# Called by the systemd timer every 5 minutes. Each reader prints OK
# or FAULT; a failing reader never stops the other one.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG="$DIR/config.env"
if [ ! -f "$CONFIG" ]; then
  echo "FAULT: $CONFIG missing — copy config.env.example to config.env first"
  exit 1
fi
python3 "$DIR/pve_reader.py" --config "$CONFIG" --collect || echo "pve_reader failed (see above)"
python3 "$DIR/net_ids_reader.py" --config "$CONFIG" --collect || echo "net_ids_reader failed (see above)"
