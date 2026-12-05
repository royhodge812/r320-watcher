#!/usr/bin/env bash
# R320 watcher v3 — mark the start of a gauging run.
# Run this ONCE, right when the run begins. The dashboard draws its
# 3h / 6h / 24h / 7d checkpoint markers from this timestamp.
# Running it again re-starts the clock (old markers are replaced).
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG="$DIR/config.env"
if [ ! -f "$CONFIG" ]; then
  echo "FAULT: $CONFIG missing — copy config.env.example to config.env first"
  exit 1
fi
DATA_DIR="$(grep -E '^DATA_DIR=' "$CONFIG" | cut -d= -f2-)"
DATA_DIR="${DATA_DIR:-/var/lib/r320-watcher}"
mkdir -p "$DATA_DIR"
EPOCH="$(date +%s)"
ISO="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '{"start_epoch": %s, "started_at_utc": "%s", "started": true}\n' "$EPOCH" "$ISO" > "$DATA_DIR/test_start.json"
echo "OK: test start marked at $ISO (epoch $EPOCH)"
echo "Checkpoints land at +3h, +6h, +24h, +7d from this moment."
