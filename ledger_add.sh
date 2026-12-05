#!/usr/bin/env bash
# R320 watcher — add one dated record to the client ledger.
# Usage (on the host, as root):
#   bash ledger_add.sh --client "Jon Stokes" --vmid 100 \
#     --hours 24 --amount 25 --note "first friends-only pilot VM"
#   bash ledger_add.sh --client "Dane Walter" --vmid 101 \
#     --hours 72 --amount 0 --note "test use, no charge"
# The dashboard shows the ledger; revenue and hours sold roll into the
# day/week/month/year cost comparison automatically (next hourly rollup).
# Amount is USD actually paid. Hours is the time sold. Workload observed
# comes from the rollups for that VM over the same period.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
LEDGER="${LEDGER_FILE:-/var/lib/r320-watcher/client_ledger.json}"
CLIENT=""; VMID=""; HOURS=""; AMOUNT=""; NOTE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --client) CLIENT="$2"; shift 2;;
    --vmid) VMID="$2"; shift 2;;
    --hours) HOURS="$2"; shift 2;;
    --amount) AMOUNT="$2"; shift 2;;
    --note) NOTE="$2"; shift 2;;
    *) echo "unknown argument: $1" >&2; exit 2;;
  esac
done
if [ -z "$CLIENT" ] || [ -z "$VMID" ] || [ -z "$HOURS" ] || [ -z "$AMOUNT" ]; then
  echo "usage: ledger_add.sh --client NAME --vmid ID --hours H --amount USD [--note TEXT]" >&2
  exit 2
fi
python3 - "$LEDGER" "$CLIENT" "$VMID" "$HOURS" "$AMOUNT" "$NOTE" <<'PYEOF'
import json, sys, time
path, client, vmid, hours, amount, note = sys.argv[1:7]
try:
    with open(path, encoding="utf-8") as fh:
        ledger = json.load(fh)
except (OSError, ValueError):
    ledger = {"entries": [], "note": ""}
ledger.setdefault("entries", [])
try:
    vmid = int(vmid)
except ValueError:
    pass
ledger["entries"].append({
    "ts": int(time.time()),
    "client": client,
    "vmid": vmid,
    "hours": float(hours),
    "amount_usd": float(amount),
    "note": note,
})
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(ledger, fh, indent=1)
import os
os.replace(tmp, path)
print("OK: ledger entry added for %s (VM %s, %s h, $%s)" % (client, vmid, hours, amount))
PYEOF
