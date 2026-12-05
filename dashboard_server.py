#!/usr/bin/env python3
"""R320 watcher v3 — LAN dashboard server (standard library only).

Serves dashboard.html plus small JSON endpoints over the data the two
readers write. It invents nothing: if a file is missing, the endpoint
says so and the page shows "no data yet" / "unavailable".

Endpoints:
  /                        dashboard.html
  /api/pve                 {status, latest} from the Proxmox reader
  /api/pve_history?n=NN    last NN history samples (default 288 = 24h
                           at 5-minute spacing)
  /api/net                 {status, latest} from the network/IDS reader
  /api/net_connections?n=NN  last NN connection records
  /api/live                live snapshot (30s sampler): current
                           connections with geolocation + VM status
  /api/test_start          test-start marker, or {"started": false}
  /api/rollups             day/week/month/year rollups (rollup.py,
                           hourly) or {"available": false}
  /api/ledger              client time-sold ledger, or {"entries": []}
  /api/costs               modeled operating costs, or null
  /api/power               measured power + energy (power_energy.json),
                           or {"available": false}
  /api/demo_rates          the SIMULATED demo pricing model
                           (GET) / update it (POST). Demo only — never
                           a real price.
  /api/demo_ledger         simulated demo accrual: per-hour money made
                           + power cost, or {"available": false}
  /api/export_connections?format=json|csv
                           snapshot of the connection history as a file
                           under <data>/exports/ (history untouched)
  /api/archive_connections (POST)
                           moves net_connections.jsonl to <data>/archive/
                           (history kept, list starts fresh)
  /api/vm_start (POST)     {"vmid": N} -> qm start N (runs as root)
  /api/vm_stop (POST)      {"vmid": N} -> qm stop N (immediate kill)
                           Both validate the VM exists first via
                           `qm status`; a bad vmid fails safely with no
                           power action. LAN-only, same as the dashboard.
  /api/vnc_status          whether VM 101's remote desktop is reachable:
                           {available, proxy_up, vnc_up, vmid, port}.
                           The desktop itself is served by websockify +
                           noVNC on port 8104 (separate service); this
                           endpoint only reports whether the path is up.
                           No password is stored or sent anywhere — the
                           viewer prompts Roy for it once.

Bind/port come from config.env (DASHBOARD_BIND / DASHBOARD_PORT).
LAN-only by design: there is no login on this page, so never forward
its port to the internet.
"""

import argparse
import datetime
import json
import os
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


def load_config(path):
    cfg = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                cfg[key.strip()] = value.strip()
    for key in ("DATA_DIR", "DASHBOARD_BIND", "DASHBOARD_PORT"):
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


QM_BIN = "/usr/sbin/qm"

# VM 101 is the only GUI VM (TigerVNC :1). Its remote desktop is served
# by a separate websockify + noVNC service on port 8104, forwarding to
# the VM's VNC port. This endpoint only checks the path is up.
VNC_GUI_VMID = 101
VNC_PROXY_HOST = "127.0.0.1"
VNC_PROXY_PORT = 8104
VNC_TARGET_HOST = "192.168.1.187"
VNC_TARGET_PORT = 5901


def tcp_open(host, port, timeout=2):
    """True when a TCP connect succeeds; never raises, never waits long."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def vm_101_running():
    """True when VM 101 is running (qm status). Never touches the VNC port."""
    try:
        out = subprocess.run(["qm", "status", str(VNC_GUI_VMID)], capture_output=True, text=True, timeout=5)
        return "status: running" in out.stdout
    except Exception:
        return False


def vnc_status():
    """{available, proxy_up, vnc_up, vmid, port} for VM 101's desktop.

    available means the whole path is up: the websockify proxy answers
    AND VM 101 is running (its VNC server autostarts on boot). While 101
    is stopped the desktop is down, so available is false — which is the
    honest state, not an error. The VNC port itself is NEVER probed: a
    bare TCP connect to TigerVNC counts as a failed security attempt and
    blacklists the R320 IP.
    """
    proxy_up = tcp_open(VNC_PROXY_HOST, VNC_PROXY_PORT)
    vnc_up = vm_101_running()
    return {
        "available": bool(proxy_up and vnc_up),
        "proxy_up": proxy_up,
        "vnc_up": vnc_up,
        "vmid": VNC_GUI_VMID,
        "port": VNC_PROXY_PORT,
    }


def vm_power(action, vmid_raw):
    """Run `qm start|stop <vmid>` and report the result.

    Validates first: vmid must be an integer in range, and the VM must
    exist (`qm status` must succeed). A bad vmid fails here with no power
    action. `qm start` on an already-running VM and `qm stop` on a
    stopped VM are refused by Proxmox with no state change. No shell is
    used; the command is an argv list.
    """
    if action not in ("start", "stop"):
        return {"ok": False, "error": "bad action"}
    try:
        vmid = int(str(vmid_raw).strip())
    except (TypeError, ValueError, AttributeError):
        return {"ok": False, "error": "vmid must be a number"}
    if vmid < 100 or vmid > 9999:
        return {"ok": False, "error": "vmid out of range"}
    try:
        chk = subprocess.run(
            [QM_BIN, "status", str(vmid)],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": "qm status failed: %s" % e}
    if chk.returncode != 0:
        return {"ok": False, "error": "no such VM: %s" % vmid}
    try:
        proc = subprocess.run(
            [QM_BIN, action, str(vmid)],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "qm %s timed out" % action}
    except OSError as e:
        return {"ok": False, "error": "qm failed: %s" % e}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return {"ok": False, "error": out[-500:] or ("qm %s failed" % action)}
    return {
        "ok": True, "vmid": vmid, "action": action,
        "was": chk.stdout.strip(), "output": out[-500:],
    }


def read_jsonl_tail(path, limit):
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def validate_demo_rates(body):
    """Validate a posted demo pricing model.

    The model is three numbers (base $/hr, $/hr per vCPU burned,
    $/hr per GB of RAM held), each 0–10. Anything else is refused —
    this is a demo meter, not a billing system, and a typo must never
    turn into a wild rate. Returns (rates_dict, error_or_None).
    """
    if not isinstance(body, dict):
        return None, "body must be JSON"
    out = {}
    for key in ("base_usd_per_hr", "cpu_usd_per_vcpu_hr", "mem_usd_per_gb_hr"):
        value = body.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "%s must be a number" % key
        if value < 0 or value > 10:
            return None, "%s must be between 0 and 10" % key
        out[key] = float(value)
    out["note"] = (
        "SIMULATED demo pricing — not real prices. "
        "VM pricing is suspended/unconfirmed."
    )
    out["updated_ts"] = int(time.time())
    return out, None


def make_handler(data_dir):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            limit = 288
            try:
                limit = int(query.get("n", [288])[0])
            except ValueError:
                pass
            limit = max(1, min(limit, 5000))
            if parsed.path in ("/", "/dashboard.html"):
                try:
                    with open(os.path.join(HERE, "dashboard.html"), "rb") as fh:
                        body = fh.read()
                except OSError:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"dashboard.html missing")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/pve":
                self.send_json(
                    {
                        "status": read_json(os.path.join(data_dir, "pve_status.json")),
                        "latest": read_json(os.path.join(data_dir, "pve_latest.json")),
                    }
                )
                return
            if parsed.path == "/api/pve_history":
                self.send_json(
                    read_jsonl_tail(
                        os.path.join(data_dir, "pve_history.jsonl"), limit
                    )
                )
                return
            if parsed.path == "/api/net":
                self.send_json(
                    {
                        "status": read_json(os.path.join(data_dir, "net_status.json")),
                        "latest": read_json(os.path.join(data_dir, "net_latest.json")),
                    }
                )
                return
            if parsed.path == "/api/net_connections":
                self.send_json(
                    read_jsonl_tail(
                        os.path.join(data_dir, "net_connections.jsonl"), limit
                    )
                )
                return
            if parsed.path == "/api/live":
                live = read_json(os.path.join(data_dir, "net_live.json"))
                self.send_json(live if live else {"available": False})
                return
            if parsed.path == "/api/fast_latest":
                latest = read_json(os.path.join(data_dir, "fast_latest.json"))
                self.send_json(latest if latest else {"available": False})
                return
            if parsed.path == "/api/fast_stream":
                # Server-sent events: the 100 ms live-load stream.
                # One backfill event (1-second history, last 30 min) so
                # a fresh tab is not empty, then one sample event per
                # new fast_latest.json write (~10 Hz). The sampler is a
                # separate process; this handler only relays its files.
                hist = read_jsonl_tail(
                    os.path.join(data_dir, "fast_history.jsonl"), 1800
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    body = (
                        "event: backfill\ndata: "
                        + json.dumps({"points": hist})
                        + "\n\n"
                    ).encode("utf-8")
                    self.wfile.write(body)
                    self.wfile.flush()
                    last_ts = None
                    last_keepalive = time.time()
                    while True:
                        latest = read_json(
                            os.path.join(data_dir, "fast_latest.json")
                        )
                        if latest and latest.get("ts") != last_ts:
                            last_ts = latest.get("ts")
                            body = (
                                "event: sample\ndata: "
                                + json.dumps(latest)
                                + "\n\n"
                            ).encode("utf-8")
                            self.wfile.write(body)
                            self.wfile.flush()
                        now = time.time()
                        if now - last_keepalive > 15:
                            self.wfile.write(b": keep-alive\n\n")
                            self.wfile.flush()
                            last_keepalive = now
                        time.sleep(0.1)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass  # browser tab closed; the thread just ends
                return
            if parsed.path == "/api/test_start":
                marker = read_json(os.path.join(data_dir, "test_start.json"))
                self.send_json(marker if marker else {"started": False})
                return
            if parsed.path == "/api/rollups":
                rollups = read_json(os.path.join(data_dir, "rollups.json"))
                self.send_json(rollups if rollups else {"available": False})
                return
            if parsed.path == "/api/ledger":
                ledger = read_json(os.path.join(data_dir, "client_ledger.json"))
                self.send_json(ledger if ledger else {"entries": []})
                return
            if parsed.path == "/api/costs":
                self.send_json(read_json(os.path.join(data_dir, "costs.json")))
                return
            if parsed.path == "/api/power":
                power = read_json(os.path.join(data_dir, "power_energy.json"))
                self.send_json(power if power else {"available": False})
                return
            if parsed.path == "/api/demo_rates":
                rates = read_json(os.path.join(data_dir, "demo_rates.json"))
                if not rates:
                    rates = {
                        "base_usd_per_hr": 0.01,
                        "cpu_usd_per_vcpu_hr": 0.02,
                        "mem_usd_per_gb_hr": 0.005,
                        "note": "SIMULATED demo pricing — not real prices. "
                        "VM pricing is suspended/unconfirmed.",
                    }
                self.send_json(rates)
                return
            if parsed.path == "/api/demo_ledger":
                ledger = read_json(os.path.join(data_dir, "demo_ledger.json"))
                self.send_json(ledger if ledger else {"available": False})
                return
            if parsed.path == "/api/vnc_status":
                self.send_json(vnc_status())
                return
            if parsed.path == "/api/export_connections":
                fmt = query.get("format", ["json"])[0].lower()
                if fmt not in ("json", "csv"):
                    fmt = "json"
                recs = read_jsonl_tail(
                    os.path.join(data_dir, "net_connections.jsonl"), 5000
                )
                os.makedirs(os.path.join(data_dir, "exports"), exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                if fmt == "csv":
                    fname = "connections-%s.csv" % stamp
                    path = os.path.join(data_dir, "exports", fname)
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("ts,time,vm,src,dst,dst_port,proto,country,hostname\n")
                        for c in recs:
                            fh.write(
                                "%s,%s,%s,%s,%s,%s,%s,%s,%s\n"
                                % (
                                    c.get("ts", ""),
                                    datetime.datetime.fromtimestamp(
                                        c.get("ts", 0)
                                    ).isoformat()
                                    if c.get("ts")
                                    else "",
                                    c.get("vm", ""),
                                    c.get("src", ""),
                                    c.get("dst", ""),
                                    c.get("dst_port", ""),
                                    c.get("proto", ""),
                                    c.get("country", ""),
                                    c.get("hostname", ""),
                                )
                            )
                else:
                    fname = "connections-%s.json" % stamp
                    path = os.path.join(data_dir, "exports", fname)
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump(recs, fh, indent=1)
                self.send_json(
                    {"ok": True, "file": path, "rows": len(recs), "format": fmt}
                )
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/demo_rates":
                # Update the SIMULATED demo pricing model. LAN-only, same
                # trust as the VM power buttons. Changing the model
                # affects future accrual only — past hours keep the
                # rates they accrued at.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    self.send_json({"ok": False, "error": "body must be JSON"})
                    return
                rates, error = validate_demo_rates(body)
                if error:
                    self.send_json({"ok": False, "error": error})
                    return
                try:
                    with open(
                        os.path.join(data_dir, "demo_rates.json"), "w", encoding="utf-8"
                    ) as fh:
                        json.dump(rates, fh, indent=1)
                except OSError as e:
                    self.send_json({"ok": False, "error": "could not save: %s" % e})
                    return
                self.send_json({"ok": True, "rates": rates})
                return
            if parsed.path in ("/api/vm_start", "/api/vm_stop"):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except ValueError:
                    self.send_json({"ok": False, "error": "body must be JSON"})
                    return
                action = "start" if parsed.path == "/api/vm_start" else "stop"
                self.send_json(vm_power(action, body.get("vmid")))
                return
            if parsed.path == "/api/archive_connections":
                src = os.path.join(data_dir, "net_connections.jsonl")
                if not os.path.isfile(src):
                    self.send_json(
                        {"ok": False, "error": "no connection history file yet"}
                    )
                    return
                try:
                    with open(src, encoding="utf-8") as fh:
                        rows = sum(1 for _ in fh)
                except OSError:
                    rows = 0
                os.makedirs(os.path.join(data_dir, "archive"), exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                dst = os.path.join(
                    data_dir, "archive", "connections-%s.jsonl" % stamp
                )
                try:
                    os.replace(src, dst)
                except OSError as e:
                    self.send_json({"ok": False, "error": str(e)})
                    return
                self.send_json(
                    {"ok": True, "archived_file": dst, "rows": rows}
                )
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")

    return Handler


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher v3 dashboard")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    bind = cfg.get("DASHBOARD_BIND", "0.0.0.0")
    port = int(cfg.get("DASHBOARD_PORT", "8102"))
    server = ThreadingHTTPServer((bind, port), make_handler(data_dir))
    print("R320 watcher v3 dashboard on %s:%d (data: %s)" % (bind, port, data_dir))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
