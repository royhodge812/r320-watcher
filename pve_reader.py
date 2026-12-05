#!/usr/bin/env python3
"""R320 watcher v3 — Proxmox VE API reader (host + VM load/capacity).

Standard library only. Read-only: it never starts, stops, or changes
any VM. It only asks the Proxmox API for numbers and writes them down.

What it reads (this is the simplification: no custom sampler):
  GET /nodes/{node}/status                 host CPU / memory / load / uptime
  GET /nodes/{node}/qemu                   VM list + status
  GET /nodes/{node}/qemu/{vmid}/status/current   per-VM CPU / mem / disk / net
  GET /nodes/{node}/rrddata?timeframe=day  time-series for the charts
  ipmitool sensor list (local)             measured host power in watts,
                                           volts and amps from the Dell
                                           iDRAC BMC — no network, no
                                           iDRAC license needed
  ip-api.com (cached, hourly)              public (WAN) IP + ISP
  tailscale status / wg show (local)       swarm membership: Tailscale
                                           online/peers, WireGuard mesh
                                           interface/peers/handshake

Modes:
  --check-once   prove the API works: print host summary + VM list
  --diagnose     one OK/FAULT line per piece (API, VM list, per-VM, RRD)
  --collect      write one sample (latest + history + status files)

Outputs (under DATA_DIR from config.env):
  pve_latest.json    newest sample (host carries power_watts, power_volts,
                     power_amps when the BMC sensor answers)
  pve_history.jsonl  one sample per line, newest last (trimmed to 5000)
  pve_status.json    {"ok": true/false, "ts": ..., "error": ...}
  power_energy.json  measured energy accumulation: total / today / this
                     month kWh + $, energy-weighted average watts, the
                     $/day rate and the $/year projection at $0.14/kWh
  demo_rates.json    the SIMULATED demo pricing model (base $/hr +
                     $/hr per vCPU burned + $/hr per GB of RAM held)
                     — not real prices
  demo_ledger.json   simulated demo accrual: per-hour buckets (last 48)
                     with money made + power cost per hour, plus today /
                     this month / total money and power

Honesty rule: if the API is unreachable, --collect writes a FAILED
status and leaves the last good sample untouched. The dashboard then
shows "unavailable", never invented numbers. A stale sample is visible
because it carries its own timestamp.

Config: config.env next to this script (or --config PATH). Any
PROXMOX_* or DATA_DIR environment variable overrides the file, which
is how the dry-run test points the reader at a fake API.
"""

import argparse
import glob
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


class ApiError(Exception):
    pass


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
    for key in (
        "PROXMOX_HOST",
        "PROXMOX_NODE",
        "PROXMOX_SCHEME",
        "PROXMOX_PORT",
        "PROXMOX_VERIFY_TLS",
        "PROXMOX_TOKEN_ID",
        "PROXMOX_TOKEN_SECRET",
        "DATA_DIR",
    ):
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def api_get(cfg, path):
    scheme = cfg.get("PROXMOX_SCHEME", "https")
    host = cfg.get("PROXMOX_HOST", "192.168.1.155")
    port = cfg.get("PROXMOX_PORT", "8006")
    url = "%s://%s:%s/api2/json%s" % (scheme, host, port, path)
    req = urllib.request.Request(url)
    req.add_header(
        "Authorization",
        "PVEAPIToken=%s=%s"
        % (cfg.get("PROXMOX_TOKEN_ID", ""), cfg.get("PROXMOX_TOKEN_SECRET", "")),
    )
    ctx = None
    if scheme == "https" and cfg.get("PROXMOX_VERIFY_TLS", "false").lower() != "true":
        ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError("HTTP %s on %s: %s" % (exc.code, path, detail))
    except urllib.error.URLError as exc:
        raise ApiError("cannot reach %s (%s)" % (url, exc.reason))
    except (OSError, ValueError) as exc:
        raise ApiError("request to %s failed: %s" % (path, exc))
    if "data" not in payload:
        raise ApiError("unexpected API reply on %s (no 'data' field)" % path)
    return payload["data"]


def pct(used, total):
    if used is None or total in (None, 0):
        return None
    return round(100.0 * used / total, 1)


def read_cpu_temps(sysfs_root=None):
    """Host CPU core temps from the coretemp hwmon sensor, degrees C.

    Returns {"cores_c": [...], "max_c": float, "max_f": float} or None
    when the sensors are unreadable. Never raises: a missing sensor
    must not break the collect — temps are supplementary, the Proxmox
    numbers are the ones that count. The hwmon path is matched by the
    sensor's `name` file ("coretemp"), never a hardcoded hwmon number.
    CORETEMP_SYSFS overrides the sysfs root (tests point it at a fake
    tree); otherwise /sys/class/hwmon.
    """
    root = sysfs_root or os.environ.get("CORETEMP_SYSFS", "/sys/class/hwmon")
    try:
        hwmons = sorted(glob.glob(os.path.join(root, "hwmon*")))
    except OSError:
        return None
    for hwmon in hwmons:
        try:
            with open(os.path.join(hwmon, "name"), encoding="utf-8") as fh:
                if fh.read().strip() != "coretemp":
                    continue
        except OSError:
            continue
        cores = []
        for inp in sorted(glob.glob(os.path.join(hwmon, "temp*_input"))):
            try:
                with open(inp, encoding="utf-8") as fh:
                    cores.append(round(int(fh.read().strip()) / 1000.0, 1))
            except (OSError, ValueError):
                continue
        if cores:
            max_c = max(cores)
            return {
                "cores_c": cores,
                "max_c": max_c,
                "max_f": round(max_c * 9.0 / 5.0 + 32.0, 1),
            }
        return None
    return None


def read_power(ipmitool=None):
    """Measured host power from the Dell iDRAC BMC, via local IPMI.

    Runs `ipmitool sensor list` once (local /dev/ipmi0 KCS interface —
    no network, no iDRAC license needed) and parses three lines:
      Pwr Consumption | 84.000 | Watts
      Voltage 2       | 118.000 | Volts
      Current 2       | 0.800  | Amps
    Returns {"watts": float, "volts": float, "amps": float} (volts/amps
    only when their sensors also answer) or None when the power sensor
    is unreadable. Never raises: a missing sensor must not break the
    collect — power is supplementary, the Proxmox numbers are the ones
    that count. The IPMITOOL environment variable overrides the binary
    (tests point it at a fake script).
    """
    cmd = [ipmitool or os.environ.get("IPMITOOL", "ipmitool"), "sensor", "list"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    vals = {}
    for line in (out.stdout or "").splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3:
            continue
        name, reading, unit = parts[0], parts[1], parts[2]
        try:
            value = float(reading)
        except ValueError:
            continue  # "na" / "No Reading" — sensor not present
        if name == "Pwr Consumption" and unit == "Watts":
            vals["watts"] = value
        elif name == "Voltage 2" and unit == "Volts":
            vals["volts"] = value
        elif name == "Current 2" and unit == "Amps":
            vals["amps"] = value
    if "watts" not in vals:
        return None
    return vals


ENERGY_FILE = "power_energy.json"
MAX_DT_SECONDS = 600  # never bill more than 10 min to one sample, so a
# long collector gap is never charged at the last reading.


def _electricity_rate(data_dir):
    """$/kWh from costs.json when present, else Roy's $0.14/kWh."""
    try:
        with open(os.path.join(data_dir, "costs.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        return float(cfg.get("electricity_usd_per_kwh") or 0.14)
    except (OSError, ValueError, TypeError):
        return 0.14


def update_power_energy(data_dir, ts, watts, rate=None):
    """Accumulate measured energy from the 5-minute power samples.

    power_energy.json keeps running totals: total kWh + $, today's
    kWh + $, this month's kWh + $, and the energy-weighted average
    watts — which gives the $/day rate and the $/year projection.
    The day/month buckets roll on the host-local calendar date.
    Returns the updated dict, or None when watts is None (the file is
    then left untouched — a missed reading never invents energy).
    """
    if watts is None:
        return None
    if rate is None:
        rate = _electricity_rate(data_dir)
    path = os.path.join(data_dir, ENERGY_FILE)
    energy = None
    try:
        with open(path, encoding="utf-8") as fh:
            energy = json.load(fh)
    except (OSError, ValueError):
        energy = None
    if not isinstance(energy, dict):
        energy = {}
    lt = time.localtime(ts)
    date_str = time.strftime("%Y-%m-%d", lt)
    month_str = time.strftime("%Y-%m", lt)
    if energy.get("started_ts") is None:
        energy["started_ts"] = ts
    today = energy.get("today") or {}
    if today.get("date") != date_str:
        today = {"date": date_str, "kwh": 0.0, "usd": 0.0}
    month = energy.get("month") or {}
    if month.get("month") != month_str:
        month = {"month": month_str, "kwh": 0.0, "usd": 0.0}
    watt_seconds = float(energy.get("watt_seconds") or 0.0)
    seconds = float(energy.get("seconds") or 0.0)
    total_kwh = float(energy.get("total_kwh") or 0.0)
    total_usd = float(energy.get("total_usd") or 0.0)
    last_ts = energy.get("last_ts")
    if last_ts is not None:
        dt = ts - int(last_ts)
        if 0 < dt <= MAX_DT_SECONDS:
            kwh = watts * dt / 3600000.0
            usd = kwh * rate
            today["kwh"] = round(today.get("kwh", 0.0) + kwh, 6)
            today["usd"] = round(today.get("usd", 0.0) + usd, 6)
            month["kwh"] = round(month.get("kwh", 0.0) + kwh, 6)
            month["usd"] = round(month.get("usd", 0.0) + usd, 6)
            total_kwh = round(total_kwh + kwh, 6)
            total_usd = round(total_usd + usd, 6)
            watt_seconds += watts * dt
            seconds += dt
    energy["last_ts"] = ts
    energy["last_watts"] = watts
    energy["usd_per_kwh"] = rate
    energy["today"] = today
    energy["month"] = month
    energy["total_kwh"] = total_kwh
    energy["total_usd"] = total_usd
    energy["watt_seconds"] = round(watt_seconds, 1)
    energy["seconds"] = round(seconds, 1)
    energy["measured_hours"] = round(seconds / 3600.0, 2)
    if seconds > 0:
        avg_watts = watt_seconds / seconds
    else:
        avg_watts = watts  # first reading: best estimate until an interval lands
    energy["avg_watts"] = round(avg_watts, 1)
    energy["power_usd_per_day"] = round(avg_watts * 24.0 * rate / 1000.0, 4)
    energy["projected_usd_per_year"] = round(
        energy["power_usd_per_day"] * 365.0, 2
    )
    write_json(path, energy)
    return energy


DEMO_RATES_FILE = "demo_rates.json"
DEMO_LEDGER_FILE = "demo_ledger.json"
# Demo pricing model (SIMULATED — not real prices; VM pricing is
# suspended/unconfirmed). A running VM's effective $/hr is:
#   base + cpu_price x vCPUs burned + mem_price x GB of RAM held
# so the more a VM uses the system, the more expensive its hour is.
# An idle VM pays little more than the base. Round generic defaults.
DEMO_DEFAULT_MODEL = {
    "base_usd_per_hr": 0.01,
    "cpu_usd_per_vcpu_hr": 0.02,
    "mem_usd_per_gb_hr": 0.005,
}


def read_demo_rates(data_dir):
    """The demo pricing model: {"base_usd_per_hr": 0.01,
    "cpu_usd_per_vcpu_hr": 0.02, "mem_usd_per_gb_hr": 0.005, ...}.
    Creates the file with the defaults (clearly labeled simulated)
    when it does not exist yet, so the dashboard always has a model
    to show. Never raises."""
    path = os.path.join(data_dir, DEMO_RATES_FILE)
    rates = None
    try:
        with open(path, encoding="utf-8") as fh:
            rates = json.load(fh)
    except (OSError, ValueError):
        rates = None
    if not isinstance(rates, dict):
        rates = {}
    for key, default in DEMO_DEFAULT_MODEL.items():
        if not isinstance(rates.get(key), (int, float)):
            rates[key] = default
    rates["note"] = (
        "SIMULATED demo pricing — not real prices. "
        "VM pricing is suspended/unconfirmed."
    )
    try:
        write_json(path, rates)
    except OSError:
        pass
    return rates


def effective_rate_for_vm(rates, vm):
    """A running VM's effective $/hr under the demo pricing model.

    base + cpu_price x vCPUs burned + mem_price x GB held.
    vCPUs burned = cpu_percent/100 x vcpus (Proxmox reports a VM's
    cpu_percent against its own vCPU capacity, so 100% on a 2-vCPU
    VM is 2 cores). RAM held is the guest's actual mem_used in GB.
    A stopped VM (or one with no readings) bills the base only while
    running — the caller only accrues for running VMs, so a stopped
    VM accrues nothing at all.
    """
    base = float(rates.get("base_usd_per_hr", DEMO_DEFAULT_MODEL["base_usd_per_hr"]))
    cpu_price = float(rates.get("cpu_usd_per_vcpu_hr", DEMO_DEFAULT_MODEL["cpu_usd_per_vcpu_hr"]))
    mem_price = float(rates.get("mem_usd_per_gb_hr", DEMO_DEFAULT_MODEL["mem_usd_per_gb_hr"]))
    cpu_pct = vm.get("cpu_percent")
    vcpus = vm.get("vcpus") or 1
    try:
        cores = (float(cpu_pct) / 100.0) * float(vcpus) if cpu_pct is not None else 0.0
    except (TypeError, ValueError):
        cores = 0.0
    mem_used = vm.get("mem_used")
    try:
        mem_gb = float(mem_used) / (1024.0 ** 3) if mem_used is not None else 0.0
    except (TypeError, ValueError):
        mem_gb = 0.0
    return base + cpu_price * cores + mem_price * mem_gb


def _hour_key(ts):
    return time.strftime("%Y-%m-%dT%H:00", time.localtime(ts))


def update_demo_ledger(data_dir, ts, vms, watts, elec_rate=None):
    """Accrue SIMULATED demo money for running VMs, hour by hour.

    demo_ledger.json keeps: per-hour buckets (last 48) with money made
    and power cost for that hour, plus today / this month / total
    money and power. Each running VM accrues at its effective $/hr —
    base + cpu_price x vCPUs burned + mem_price x GB held, measured
    from that sample's own CPU/memory readings — so money made rises
    when VMs work hard and flattens when they idle. A stopped VM
    accrues nothing. The power cost in each hour comes from the same
    measured watts as the energy file. Changing the pricing model
    affects future accrual only; past hours keep the rates they
    accrued at. Returns the updated dict, or None when there is no
    interval to accrue yet (first sample).
    """
    if elec_rate is None:
        elec_rate = _electricity_rate(data_dir)
    rates = read_demo_rates(data_dir)
    path = os.path.join(data_dir, DEMO_LEDGER_FILE)
    ledger = None
    try:
        with open(path, encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (OSError, ValueError):
        ledger = None
    if not isinstance(ledger, dict):
        ledger = {}
    if ledger.get("started_ts") is None:
        ledger["started_ts"] = ts
    lt = time.localtime(ts)
    date_str = time.strftime("%Y-%m-%d", lt)
    month_str = time.strftime("%Y-%m", lt)
    today = ledger.get("today") or {}
    if today.get("date") != date_str:
        today = {"date": date_str, "money_usd": 0.0, "power_usd": 0.0}
    month = ledger.get("month") or {}
    if month.get("month") != month_str:
        month = {"month": month_str, "money_usd": 0.0, "power_usd": 0.0}
    total_money = float(ledger.get("total_money_usd") or 0.0)
    total_power = float(ledger.get("total_power_usd") or 0.0)
    hours = ledger.get("hours") or []
    if not isinstance(hours, list):
        hours = []
    hour_key = _hour_key(ts)
    bucket = None
    for h in hours:
        if h.get("hour") == hour_key:
            bucket = h
            break
    if bucket is None:
        bucket = {"hour": hour_key, "money_usd": 0.0, "power_usd": 0.0,
                  "vm_seconds": {}, "vm_money": {}}
        hours.append(bucket)
    last_ts = ledger.get("last_ts")
    accrued = False
    if last_ts is not None:
        dt = ts - int(last_ts)
        if 0 < dt <= MAX_DT_SECONDS:
            accrued = True
            money = 0.0
            for vm in vms or []:
                if vm.get("status") != "running":
                    continue
                vmid = str(vm.get("vmid"))
                rate = effective_rate_for_vm(rates, vm)
                earned = rate * dt / 3600.0
                money += earned
                vm_secs = bucket.get("vm_seconds") or {}
                vm_secs[vmid] = int(vm_secs.get(vmid, 0)) + dt
                bucket["vm_seconds"] = vm_secs
                vm_money = bucket.get("vm_money") or {}
                vm_money[vmid] = round(vm_money.get(vmid, 0.0) + earned, 6)
                bucket["vm_money"] = vm_money
                bucket["vm_rates"] = bucket.get("vm_rates") or {}
                bucket["vm_rates"][vmid] = round(rate, 4)
            power_cost = 0.0
            if watts is not None:
                power_cost = watts * dt / 3600000.0 * elec_rate
            bucket["money_usd"] = round(bucket.get("money_usd", 0.0) + money, 6)
            bucket["power_usd"] = round(bucket.get("power_usd", 0.0) + power_cost, 6)
            today["money_usd"] = round(today.get("money_usd", 0.0) + money, 6)
            today["power_usd"] = round(today.get("power_usd", 0.0) + power_cost, 6)
            month["money_usd"] = round(month.get("money_usd", 0.0) + money, 6)
            month["power_usd"] = round(month.get("power_usd", 0.0) + power_cost, 6)
            total_money = round(total_money + money, 6)
            total_power = round(total_power + power_cost, 6)
    ledger["last_ts"] = ts
    ledger["today"] = today
    ledger["month"] = month
    ledger["total_money_usd"] = total_money
    ledger["total_power_usd"] = total_power
    ledger["hours"] = hours[-48:]
    ledger["pricing"] = {
        "base_usd_per_hr": rates.get("base_usd_per_hr"),
        "cpu_usd_per_vcpu_hr": rates.get("cpu_usd_per_vcpu_hr"),
        "mem_usd_per_gb_hr": rates.get("mem_usd_per_gb_hr"),
    }
    ledger["note"] = rates.get("note")
    write_json(path, ledger)
    return ledger if accrued else None


PUBLIC_IP_FILE = "public_ip.json"
PUBLIC_IP_TTL_SECONDS = 3600  # the hotel's public IP rarely changes;
# re-check at most once an hour. A failed lookup keeps the last
# cached value (marked stale) rather than inventing an address.


def read_public_ip(data_dir):
    """The host's public (WAN) IP + ISP, via one ip-api.com lookup.

    Same free no-key service the globe's geolocation cache already
    uses. The result is cached on disk and re-checked at most once
    an hour. Returns {"ip": str, "isp": str, "org": str, "ts": int,
    "stale": bool} or None when there is no reading at all (never
    raises — a failed lookup must not break the collect). The
    IPAPI_URL environment variable overrides the endpoint (tests
    point it at an unreachable address).
    """
    path = os.path.join(data_dir, PUBLIC_IP_FILE)
    cached = None
    try:
        with open(path, encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = None
    now = int(time.time())
    if isinstance(cached, dict) and cached.get("ip"):
        age = now - int(cached.get("ts") or 0)
        if 0 <= age < PUBLIC_IP_TTL_SECONDS:
            return dict(cached, stale=False)
    url = os.environ.get(
        "IPAPI_URL",
        "http://ip-api.com/json/?fields=status,query,isp,org,as",
    )
    req = urllib.request.Request(url, headers={"User-Agent": "r320-watcher/3"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        if isinstance(cached, dict) and cached.get("ip"):
            return dict(cached, stale=True)
        return None
    if payload.get("status") != "success" or not payload.get("query"):
        if isinstance(cached, dict) and cached.get("ip"):
            return dict(cached, stale=True)
        return None
    entry = {
        "ip": payload.get("query"),
        "isp": payload.get("isp"),
        "org": payload.get("org"),
        "as": payload.get("as"),
        "ts": now,
        "stale": False,
    }
    try:
        write_json(path, entry)
    except OSError:
        pass
    return entry


def _run_capture(cmd, timeout=8):
    """Run a command, return (stdout, returncode) or (None, None) on
    any failure (missing binary, timeout, non-zero exit is reported
    as the real rc — callers decide what a non-zero rc means)."""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return out.stdout or "", out.returncode


def _read_ts_json(tailscale_bin):
    """`tailscale status --json` peers keyed by tailnet IP.

    Returns {ip: {"online": bool, "active": bool}} — the
    control-plane view of whether each peer is up. {} when the
    command fails or the JSON is unusable. Never raises.
    """
    out, rc = _run_capture([tailscale_bin, "status", "--json"], timeout=8)
    if out is None or rc != 0:
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        return {}
    peers = {}
    for peer in (data.get("Peer") or {}).values():
        ips = peer.get("TailscaleIPs") or []
        if not ips:
            continue
        peers[ips[0]] = {
            "online": bool(peer.get("Online")),
            "active": bool(peer.get("Active")),
        }
    return peers


def _ping_peer(tailscale_bin, peer_ip, timeout_s=3):
    """One `tailscale ping` to a peer.

    Returns (reachable, latency_ms): (True, ms) when the peer
    answers, (False, None) when it does not. Never raises.
    """
    out, rc = _run_capture(
        [tailscale_bin, "ping", "-c", "1", "--timeout", "%ds" % timeout_s,
         peer_ip],
        timeout=timeout_s + 2)
    if out is None or rc != 0:
        return False, None
    m = re.search(r"in (\d+)ms", out)
    return True, (int(m.group(1)) if m else None)


def _peer_state(tailscale_bin, peer_ip, status_text, json_peer):
    """Reachability-based state for one non-self peer.

    Returns (state, detail, latency_ms). state is "online",
    "offline", or "unknown":
    - ping answers -> online ("active" or "idle" from the status
      text, plus the latency; a relay name is kept);
    - ping silent but the control plane says Online -> online,
      "idle · no ping reply" (the node is up; it just did not
      answer this ping — e.g. a sleeping phone);
    - ping silent and the control plane says offline -> offline,
      "Tailscale: offline";
    - neither check produced data -> "unknown", "state unknown".
    Never raises.
    """
    reachable, latency_ms = _ping_peer(tailscale_bin, peer_ip)
    json_known = json_peer is not None
    json_online = bool((json_peer or {}).get("online"))
    relay = re.search(r'relay "([^"]+)"', status_text or "")
    if reachable:
        if relay:
            detail = 'online · active · via DERP relay "%s"' % relay.group(1)
        elif status_text.startswith("active"):
            detail = "online · active"
        else:
            detail = "online · idle"
        if latency_ms is not None:
            detail += " · %d ms" % latency_ms
        return "online", detail, latency_ms
    if json_known and json_online:
        return "online", "online · idle · no ping reply", None
    if json_known and not json_online:
        return "offline", "Tailscale: offline", None
    return "unknown", "state unknown", None


def read_swarm():
    """Whether this node is in the swarm (Black Mesh), verified live.

    Tailscale: `tailscale ip -4` proves the daemon answers and the
    node is logged in; `tailscale status` gives the peer list — every
    peer's tailnet name, IP, OS, and active/idle/relay detail, parsed
    from the status text. Peer STATE comes from reachability, never
    from the active flag: "-" in the status text means IDLE (no
    active session), not offline. Each peer is checked with a short
    `tailscale ping` and cross-checked against the control-plane
    `Online` flag in `tailscale status --json`: reachable (ping
    answers) or control-plane-online means online (sub-note "idle"
    when there is no active session); ping silent AND the control
    plane says offline means offline; no data at all means unknown.
    The local node's own row is marked this_node. WireGuard mesh:
    `wg show` lists real interfaces — no interface means not joined,
    stated plainly. Returns
    {"tailscale": {"online": bool, "ip": str|None, "peers": int,
                   "peers_list": [{"name", "ip", "os", "online",
                   "state", "latency_ms", "detail", "this_node",
                   "mesh_ip"}]},
     "wireguard": {"joined": bool, "interface": str|None,
                   "ip": str|None, "peers": int,
                   "peers_list": [{"mesh_ip", "endpoint",
                   "last_handshake"}],
                   "last_handshake": str|None}}.
    mesh_ip is None for every peer until the WireGuard mesh joins:
    the mesh address per peer can only be filled once the mesh
    controller maps mesh peers to names (bootstrap), so the slot
    stays "—" on the card until then — never a guessed address.
    Never raises. TAILSCALE_BIN / WG_BIN / IP_BIN env overrides exist
    for tests.
    """
    tailscale_bin = os.environ.get("TAILSCALE_BIN", "tailscale")
    wg_bin = os.environ.get("WG_BIN", "wg")
    ip_bin = os.environ.get("IP_BIN", "ip")
    ts_ip, _ = _run_capture([tailscale_bin, "ip", "-4"])
    ts_ip = (ts_ip or "").strip().splitlines()[0].strip() if ts_ip else None
    ts_status, ts_rc = _run_capture([tailscale_bin, "status"])
    json_peers = _read_ts_json(tailscale_bin)
    peers_list = []
    if ts_status is not None and ts_rc == 0:
        for line in ts_status.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            peer_ip, peer_name = parts[0], parts[1]
            rest = parts[2:]
            # The user field always contains "@"; if it is absent the
            # field was empty and the columns shift left.
            if rest and "@" in rest[0]:
                rest = rest[1:]
            # The OS is a known token; if the next token is a status
            # word instead, tailscale did not report an OS for this
            # peer (the muse row has an empty OS field) and the
            # status starts here.
            os_tokens = {"linux", "android", "windows", "macos", "ios",
                         "freebsd", "openbsd", "netbsd", "darwin", "tvos",
                         "watchos"}
            peer_os = ""
            if rest and rest[0].lower() in os_tokens:
                peer_os = rest[0]
                rest = rest[1:]
            status_text = " ".join(rest).strip()
            this_node = peer_ip == (ts_ip or "")
            if this_node:
                state, detail, latency_ms = "online", "this node", None
            else:
                state, detail, latency_ms = _peer_state(
                    tailscale_bin, peer_ip, status_text,
                    json_peers.get(peer_ip))
            peers_list.append({
                "name": peer_name,
                "ip": peer_ip,
                "os": peer_os,
                "online": state == "online",
                "state": state,
                "latency_ms": latency_ms,
                "detail": detail,
                "this_node": this_node,
                "mesh_ip": None,
            })
    tailscale = {
        "online": bool(ts_ip),
        "ip": ts_ip,
        "peers": len([p for p in peers_list if not p["this_node"]]) if ts_ip else 0,
        "peers_list": peers_list,
    }
    wg_out, wg_rc = _run_capture([wg_bin, "show"])
    wg = {"joined": False, "interface": None, "ip": None, "peers": 0,
          "peers_list": [], "last_handshake": None}
    if wg_out is not None and wg_rc == 0 and wg_out.strip():
        iface = None
        handshakes = []
        wg_peers = []
        cur = None
        for line in wg_out.splitlines():
            line = line.strip()
            if line.startswith("interface:"):
                iface = line.split(":", 1)[1].strip()
            elif line.startswith("peer:"):
                if cur is not None:
                    wg_peers.append(cur)
                cur = {"mesh_ip": None, "endpoint": None,
                       "last_handshake": None}
            elif line.startswith("endpoint:") and cur is not None:
                cur["endpoint"] = line.split(":", 1)[1].strip()
            elif line.startswith("allowed ips:") and cur is not None:
                # First allowed IP is the peer's mesh address.
                ips = line.split(":", 1)[1].strip().split(",")
                if ips:
                    cur["mesh_ip"] = ips[0].strip().split("/")[0]
            elif line.startswith("latest handshake:") and cur is not None:
                cur["last_handshake"] = line.split(":", 1)[1].strip()
                handshakes.append(cur["last_handshake"])
        if cur is not None:
            wg_peers.append(cur)
        if iface:
            wg["joined"] = True
            wg["interface"] = iface
            wg["peers"] = len(wg_peers)
            wg["peers_list"] = wg_peers
            wg["last_handshake"] = handshakes[-1] if handshakes else None
            addr_out, addr_rc = _run_capture([ip_bin, "addr", "show", iface])
            if addr_out is not None and addr_rc == 0:
                for line in addr_out.splitlines():
                    line = line.strip()
                    if line.startswith("inet "):
                        wg["ip"] = line.split()[1].split("/")[0]
                        break
    return {"tailscale": tailscale, "wireguard": wg}


PEER_NAMES_FILE = "peer-names.json"


def _apply_peer_names(swarm, data_dir):
    """Attach friendly shorthands + device kinds to the live peer list.

    The mapping lives in peer-names.json under DATA_DIR, keyed by
    tailnet hostname: {"x390": {"shorthand": "x390", "kind": "laptop",
    "note": "ThinkPad X390"}, ...}. An unknown peer keeps its tailnet
    name as its shorthand and kind "unknown" — never a guessed
    identity. The mapping is only ever read, never written, by the
    collector. Never raises.
    """
    mapping = {}
    try:
        with open(os.path.join(data_dir, PEER_NAMES_FILE),
                  encoding="utf-8") as fh:
            mapping = json.load(fh) or {}
    except (OSError, ValueError):
        mapping = {}
    if not isinstance(mapping, dict):
        mapping = {}
    for peer in (swarm.get("tailscale") or {}).get("peers_list") or []:
        info = mapping.get(peer.get("name") or "") or {}
        if not isinstance(info, dict):
            info = {}
        peer["shorthand"] = info.get("shorthand") or peer["name"]
        peer["kind"] = info.get("kind") or "unknown"
        peer["note"] = info.get("note") or ""
    return swarm


MATRIX_FEED_FILE = "/home/muse/matrix/inputs-feed.json"


def read_matrix_feed(path=None):
    """Latest Matrix input event per node, for the globe.

    Reads the feed the Matrix channel maintains
    (inputs-feed.json: {"updated": ..., "nodes": {name: event}}).
    Returns {"updated": str|None, "events": [event, ...]} — events
    keep the feed's own shape (node, kind, text, claimed_identity,
    verified_identity). A missing, unreadable, or invalid file means
    no events, never an error and never invented data. Never raises.
    MATRIX_FEED_FILE env override exists for tests.
    """
    feed_path = path or os.environ.get("MATRIX_FEED_FILE", MATRIX_FEED_FILE)
    result = {"updated": None, "events": []}
    try:
        with open(feed_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return result
    if not isinstance(data, dict):
        return result
    result["updated"] = data.get("updated")
    nodes = data.get("nodes") or {}
    if isinstance(nodes, dict):
        for event in nodes.values():
            if isinstance(event, dict):
                result["events"].append(event)
    return result


NET_STATE_FILE = "net_throughput.json"


def _read_iface_bytes(stats_dir):
    try:
        with open(os.path.join(stats_dir, "rx_bytes")) as fh:
            rx = int(fh.read().strip())
        with open(os.path.join(stats_dir, "tx_bytes")) as fh:
            tx = int(fh.read().strip())
        return rx, tx
    except (OSError, ValueError):
        return None


def read_net_throughput(data_dir):
    """Live host throughput from the physical uplink's byte counters.

    Reads /sys/class/net/nic1/statistics (falls back to vmbr0 if the
    uplink's counters are unreadable) and compares against the
    previous collect's counters, kept in net_throughput.json. The
    result is the average over the real interval (normally 5 min) —
    not an instantaneous rate, and labeled as such on the card. The
    first sample after deploy has no previous reading, so the rates
    are None until the second collect; a gap over 15 min or a counter
    reset also yields None rather than a made-up number. Never
    raises. NET_IFACE / NET_STATS_DIR env overrides exist for tests.
    """
    now = int(time.time())
    path = os.path.join(data_dir, NET_STATE_FILE)
    prev = None
    try:
        with open(path, encoding="utf-8") as fh:
            prev = json.load(fh)
    except (OSError, ValueError):
        prev = None
    preferred = os.environ.get("NET_IFACE", "nic1")
    for iface in (preferred, "vmbr0"):
        stats_dir = (os.environ.get("NET_STATS_DIR")
                     if iface == preferred and os.environ.get("NET_STATS_DIR")
                     else "/sys/class/net/%s/statistics" % iface)
        cur = _read_iface_bytes(stats_dir)
        if cur is None:
            continue
        rx, tx = cur
        result = {"iface": iface, "rx_mbps": None, "tx_mbps": None,
                  "interval_seconds": None}
        if isinstance(prev, dict) and prev.get("iface") == iface:
            dt = now - int(prev.get("ts") or 0)
            drx = rx - int(prev.get("rx_bytes") or 0)
            dtx = tx - int(prev.get("tx_bytes") or 0)
            if 0 < dt <= 900 and drx >= 0 and dtx >= 0:
                result["rx_mbps"] = round(drx * 8.0 / dt / 1e6, 2)
                result["tx_mbps"] = round(dtx * 8.0 / dt / 1e6, 2)
                result["interval_seconds"] = dt
        try:
            write_json(path, {"ts": now, "iface": iface,
                              "rx_bytes": rx, "tx_bytes": tx})
        except OSError:
            pass
        return result
    return {"iface": None, "rx_mbps": None, "tx_mbps": None,
            "interval_seconds": None}


# Last-known disk health, Oct 21 audit — used ONLY when a live SMART
# read is unavailable. Never presented as a fresh reading: the card
# labels it "(last known, Oct 21 audit)".
SMART_AUDIT = {"available": False, "source": "audit-2026-10-21",
               "health": "PASSED",
               "verdict": "OK — aging, watch it (Oct 21 audit)",
               "hours": 62290, "reallocated": 176,
               "offline_uncorrectable": 24, "temp_c": None}


def _read_smart():
    """Live SMART health for the host disk, read-only via smartctl.

    Returns {"available": True, "source": "live", "health", "verdict",
    "hours", "reallocated", "offline_uncorrectable", "temp_c"} or None
    when smartctl is missing or the disk does not answer. The verdict
    is plain: FAILED means replace; PASSED with any reallocated or
    offline-uncorrectable sectors means "OK — aging, watch it".
    SMARTCTL_BIN / SMART_DISK env overrides exist for tests.
    """
    cmd = [os.environ.get("SMARTCTL_BIN", "smartctl"), "-H", "-A",
           os.environ.get("SMART_DISK", "/dev/sda")]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout or ""
    if "PASSED" not in text and "FAILED" not in text:
        return None
    health = "PASSED" if "PASSED" in text else "FAILED"
    attrs = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 10 and parts[0].isdigit():
            try:
                attrs[parts[1]] = int(parts[9])
            except ValueError:
                pass
    hours = attrs.get("Power_On_Hours")
    reallocated = attrs.get("Reallocated_Sector_Ct")
    offline = attrs.get("Offline_Uncorrectable")
    temp = attrs.get("Temperature_Celsius")
    if hours is None and reallocated is None and offline is None:
        return None
    if health == "PASSED":
        verdict = ("OK — aging, watch it"
                   if (reallocated or 0) > 0 or (offline or 0) > 0 else "OK")
    else:
        verdict = "FAILING — replace"
    return {"available": True, "source": "live", "health": health,
            "verdict": verdict, "hours": hours,
            "reallocated": reallocated,
            "offline_uncorrectable": offline, "temp_c": temp}


def read_disk(cfg):
    """Thin-pool usage (live, Proxmox storage API) + disk health.

    The pool is local-lvm (337.86 GiB total); usage comes from the
    API each collect, so the card never shows a stale percentage.
    Health is a live SMART read when smartctl answers, else the
    Oct 21 audit figures labeled as last-known — never a fresh
    verdict invented from old numbers. Never raises: a failed
    storage call yields a pool-less result, not a broken collect.
    """
    node = cfg.get("PROXMOX_NODE", "pve")
    disk = {"pool": None, "total_gb": None, "used_gb": None,
            "avail_gb": None, "used_pct": None,
            "smart": dict(SMART_AUDIT)}
    try:
        stores = api_get(cfg, "/nodes/%s/storage" % node)
    except ApiError:
        stores = None
    if isinstance(stores, list):
        for st in stores:
            if st.get("storage") == "local-lvm" and st.get("total"):
                total = st["total"]
                used = st.get("used") or 0
                disk["pool"] = "local-lvm"
                disk["total_gb"] = round(total / 1024.0 ** 3, 1)
                disk["used_gb"] = round(used / 1024.0 ** 3, 1)
                disk["avail_gb"] = round(
                    (st.get("avail") or (total - used)) / 1024.0 ** 3, 1)
                disk["used_pct"] = round(used * 100.0 / total, 1)
                break
    smart = _read_smart()
    if smart is not None:
        disk["smart"] = smart
    return disk


def collect_sample(cfg):
    node = cfg.get("PROXMOX_NODE", "pve")
    host_raw = api_get(cfg, "/nodes/%s/status" % node)
    host = {
        "cpu_percent": round(host_raw.get("cpu", 0) * 100, 1)
        if host_raw.get("cpu") is not None
        else None,
        "loadavg": host_raw.get("loadavg"),
        "uptime_seconds": host_raw.get("uptime"),
        "mem_used": (host_raw.get("memory") or {}).get("used"),
        "mem_total": (host_raw.get("memory") or {}).get("total"),
    }
    host["mem_percent"] = pct(host["mem_used"], host["mem_total"])

    vm_list = api_get(cfg, "/nodes/%s/qemu" % node)
    vms = []
    for vm in vm_list:
        vmid = vm.get("vmid")
        entry = {
            "vmid": vmid,
            "name": vm.get("name"),
            "status": vm.get("status"),
            "cpu_percent": None,
            "mem_percent": None,
            "disk_percent": None,
            "vcpus": vm.get("maxcpu") or vm.get("cpus"),
            "mem_used": None,
            "mem_total": vm.get("maxmem"),
            "net_in_bytes": vm.get("netin"),
            "net_out_bytes": vm.get("netout"),
            "uptime_seconds": vm.get("uptime"),
        }
        if vm.get("status") == "running" and vmid is not None:
            cur = api_get(cfg, "/nodes/%s/qemu/%s/status/current" % (node, vmid))
            entry["name"] = cur.get("name", entry["name"])
            if cur.get("cpu") is not None:
                entry["cpu_percent"] = round(cur["cpu"] * 100, 1)
            entry["mem_percent"] = pct(cur.get("mem"), cur.get("maxmem"))
            entry["disk_percent"] = pct(cur.get("disk"), cur.get("maxdisk"))
            entry["vcpus"] = cur.get("maxcpu") or cur.get("cpus") or entry["vcpus"]
            entry["mem_used"] = cur.get("mem")
            entry["mem_total"] = cur.get("maxmem", entry["mem_total"])
            entry["net_in_bytes"] = cur.get("netin", entry["net_in_bytes"])
            entry["net_out_bytes"] = cur.get("netout", entry["net_out_bytes"])
            entry["uptime_seconds"] = cur.get("uptime", entry["uptime_seconds"])
        vms.append(entry)

    try:
        rrd = api_get(cfg, "/nodes/%s/rrddata?timeframe=day&cf=AVERAGE" % node)
        if isinstance(rrd, list):
            rrd = rrd[-300:]
    except ApiError:
        rrd = None  # RRD is supplementary; history samples carry the charts

    now = int(time.time())
    if host["cpu_percent"] == 0:
        # The node-status `cpu` is a single pvestatd sample and flickers
        # to exactly 0.0 on ~25% of reads, even under heavy load
        # (loadavg 4-7, VMs at 40-90%): the 5-minute host CPU and the
        # rail's SYSTEM LOAD then read 0% while the 100 ms sampler
        # shows ~90%. The RRD series fetched in the same call is a
        # stable average, so it is the cross-check. Never report a
        # false 0.
        rrd_cpu = None
        if rrd:
            latest = rrd[-1] if rrd else None
            if isinstance(latest, dict) and isinstance(
                latest.get("cpu"), (int, float)
            ):
                age = now - latest.get("time", 0)
                if 0 <= age <= 600:
                    rrd_cpu = round(latest["cpu"] * 100, 1)
        if rrd_cpu is not None:
            host["cpu_percent"] = rrd_cpu
        else:
            # No usable RRD: a 0 with real load behind it is a bad
            # read — report unknown (the dashboard shows "—") rather
            # than 0%.
            load0 = None
            try:
                load0 = float((host.get("loadavg") or [None])[0])
            except (TypeError, ValueError):
                load0 = None
            vm_busy = any(
                v.get("status") == "running"
                and isinstance(v.get("cpu_percent"), (int, float))
                and v["cpu_percent"] > 5
                for v in vms
            )
            if (load0 is not None and load0 > 1.0) or vm_busy:
                host["cpu_percent"] = None

    temps = read_cpu_temps()
    host["cpu_temps_c"] = temps["cores_c"] if temps else None
    host["cpu_temp_max_c"] = temps["max_c"] if temps else None
    host["cpu_temp_max_f"] = temps["max_f"] if temps else None

    power = read_power()
    host["power_watts"] = power["watts"] if power else None
    host["power_volts"] = power.get("volts") if power else None
    host["power_amps"] = power.get("amps") if power else None
    host["power_source"] = "ipmi" if power else None

    pub = read_public_ip(cfg.get("DATA_DIR", "/var/lib/r320-watcher"))
    host["public_ip"] = pub["ip"] if pub else None
    host["public_isp"] = pub.get("isp") if pub else None
    host["public_ip_org"] = pub.get("org") if pub else None
    host["public_ip_stale"] = bool(pub.get("stale")) if pub else None
    host["swarm"] = read_swarm()
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    _apply_peer_names(host["swarm"], data_dir)
    host["matrix_inputs"] = read_matrix_feed()
    host["net"] = read_net_throughput(data_dir)
    host["disk"] = read_disk(cfg)

    return {
        "ts": now,
        "host": host,
        "vms": vms,
        "rrd_day": rrd,
    }


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def do_collect(cfg):
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    os.makedirs(data_dir, exist_ok=True)
    ts = int(time.time())
    try:
        sample = collect_sample(cfg)
    except ApiError as exc:
        write_json(
            os.path.join(data_dir, "pve_status.json"),
            {"ok": False, "ts": ts, "error": str(exc)},
        )
        print("FAULT: %s" % exc, file=sys.stderr)
        print("No sample written; last good sample (if any) left untouched.")
        return 1
    write_json(os.path.join(data_dir, "pve_latest.json"), sample)
    hist_path = os.path.join(data_dir, "pve_history.jsonl")
    lines = []
    if os.path.isfile(hist_path):
        with open(hist_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    lines.append(json.dumps(sample))
    lines = lines[-5000:]
    with open(hist_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    watts = (sample.get("host") or {}).get("power_watts")
    energy = update_power_energy(data_dir, sample["ts"], watts)
    if energy is not None:
        print(
            "OK: measured power %s W (%.1f V x %.2f A); energy today %.4f kWh ($%.4f)"
            % (
                energy["last_watts"],
                (sample["host"] or {}).get("power_volts") or 0,
                (sample["host"] or {}).get("power_amps") or 0,
                energy["today"]["kwh"],
                energy["today"]["usd"],
            )
        )
    else:
        print("NOTE: no measured power this sample (BMC sensor unreadable)")
    demo = update_demo_ledger(data_dir, sample["ts"], sample.get("vms"), watts)
    if demo is not None:
        running = [str(v.get("vmid")) for v in sample.get("vms") or [] if v.get("status") == "running"]
        print(
            "OK: demo accrual — running VMs %s, demo money today $%.4f (SIMULATED load-scaled pricing)"
            % (", ".join(running) if running else "none", demo["today"]["money_usd"])
        )
    write_json(
        os.path.join(data_dir, "pve_status.json"),
        {"ok": True, "ts": ts, "error": None, "vm_count": len(sample["vms"])},
    )
    print(
        "OK: sample written (%d VMs) to %s"
        % (len(sample["vms"]), os.path.join(data_dir, "pve_latest.json"))
    )
    return 0


def do_check_once(cfg):
    try:
        sample = collect_sample(cfg)
    except ApiError as exc:
        print("FAULT: %s" % exc, file=sys.stderr)
        return 1
    host = sample["host"]
    print("OK: Proxmox API reachable.")
    print(
        "Host: CPU %s%%, memory %s%%, uptime %s seconds, load %s"
        % (
            host["cpu_percent"],
            host["mem_percent"],
            host["uptime_seconds"],
            host["loadavg"],
        )
    )
    temps = read_cpu_temps()
    if temps:
        print(
            "CPU temps: %s C (max %s C / %s F)"
            % (temps["cores_c"], temps["max_c"], temps["max_f"])
        )
    else:
        print("CPU temps: unavailable (no coretemp sensor)")
    power = read_power()
    if power:
        print(
            "Measured power: %s W (%s V x %s A)"
            % (power["watts"], power.get("volts"), power.get("amps"))
        )
    else:
        print("Measured power: unavailable (no BMC power sensor)")
    pub = read_public_ip(cfg.get("DATA_DIR", "/var/lib/r320-watcher"))
    if pub:
        print("Public IP: %s (%s)" % (pub["ip"], pub.get("isp") or "ISP unknown"))
    else:
        print("Public IP: unavailable (lookup failed)")
    swarm = read_swarm()
    _apply_peer_names(swarm, cfg.get("DATA_DIR", "/var/lib/r320-watcher"))
    ts = swarm["tailscale"]
    wg = swarm["wireguard"]
    print(
        "Swarm: Tailscale %s (%s, %d peers) · WireGuard mesh %s"
        % (
            "online" if ts["online"] else "offline",
            ts["ip"] or "no IP",
            ts["peers"],
            ("joined as %s (%d peers)" % (wg["ip"], wg["peers"]))
            if wg["joined"] else "not joined yet",
        )
    )
    mx = read_matrix_feed()
    print(
        "Matrix inputs: %d event(s)%s"
        % (len(mx["events"]),
           (" (updated %s)" % mx["updated"]) if mx["updated"] else "")
    )
    for peer in ts.get("peers_list") or []:
        print(
            "  - %s (%s): %s, mesh %s%s"
            % (
                peer.get("shorthand") or peer["name"],
                peer["ip"],
                peer["detail"],
                peer.get("mesh_ip") or "—",
                " [this node]" if peer.get("this_node") else "",
            )
        )
    net = host.get("net") or {}
    if net.get("rx_mbps") is not None:
        print(
            "Network: %s ↓ %.2f Mbps · ↑ %.2f Mbps (avg over last %s s)"
            % (net["iface"], net["rx_mbps"], net["tx_mbps"],
               net["interval_seconds"])
        )
    else:
        print("Network: collecting first sample (no prior counters)")
    disk = host.get("disk") or {}
    sm = disk.get("smart") or {}
    if disk.get("pool"):
        print(
            "Disk: %s %.1f GB used of %.1f GB (%.1f%%) · SMART %s, %s hrs, "
            "%s reallocated, %s offline-uncorrectable (%s)"
            % (
                disk["pool"], disk["used_gb"], disk["total_gb"],
                disk["used_pct"], sm.get("verdict") or "unknown",
                sm.get("hours"), sm.get("reallocated"),
                sm.get("offline_uncorrectable"), sm.get("source"),
            )
        )
    else:
        print("Disk: storage API unavailable this sample")
    print("VMs (%d):" % len(sample["vms"]))
    for vm in sample["vms"]:
        print(
            "  - %s (%s): %s, CPU %s%%, mem %s%%, uptime %s"
            % (
                vm["vmid"],
                vm["name"],
                vm["status"],
                vm["cpu_percent"],
                vm["mem_percent"],
                vm["uptime_seconds"],
            )
        )
    return 0


def do_diagnose(cfg):
    node = cfg.get("PROXMOX_NODE", "pve")
    checks = []
    if not cfg.get("PROXMOX_TOKEN_ID") or not cfg.get("PROXMOX_TOKEN_SECRET"):
        checks.append(("config: token id + secret present", False))
    else:
        checks.append(("config: token id + secret present", True))
    try:
        api_get(cfg, "/nodes/%s/status" % node)
        checks.append(("API: host status", True))
    except ApiError as exc:
        checks.append(("API: host status (%s)" % exc, False))
    try:
        vms = api_get(cfg, "/nodes/%s/qemu" % node)
        checks.append(("API: VM list (%d VMs)" % len(vms), True))
    except ApiError as exc:
        checks.append(("API: VM list (%s)" % exc, False))
        vms = []
    try:
        running = [v for v in vms if v.get("status") == "running"]
        if running:
            api_get(
                cfg,
                "/nodes/%s/qemu/%s/status/current" % (node, running[0]["vmid"]),
            )
            checks.append(("API: per-VM current (VM %s)" % running[0]["vmid"], True))
        else:
            checks.append(("API: per-VM current (no VM running, skipped)", True))
    except ApiError as exc:
        checks.append(("API: per-VM current (%s)" % exc, False))
    try:
        api_get(cfg, "/nodes/%s/rrddata?timeframe=day&cf=AVERAGE" % node)
        checks.append(("API: RRD time-series", True))
    except ApiError as exc:
        checks.append(("API: RRD time-series (%s)" % exc, False))
    bad = 0
    for label, ok in checks:
        print("%s: %s" % ("OK  " if ok else "FAULT", label))
        if not ok:
            bad += 1
    return 1 if bad else 0


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher v3 Proxmox reader")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    parser.add_argument("--check-once", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.check_once:
        return do_check_once(cfg)
    if args.diagnose:
        return do_diagnose(cfg)
    if args.collect:
        return do_collect(cfg)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
