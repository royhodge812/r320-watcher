#!/usr/bin/env python3
"""R320 watcher v3 — fast live-connections sampler (every 30 seconds).

Reads the host connection table (conntrack) and the running VM list,
enriches each distinct public destination with a cached geolocation,
and writes one small snapshot: net_live.json. The globe polls it every
10 seconds, so a VM starting or a connection opening shows up within
about 40 seconds, and fades within about 40 seconds of closing.

Deliberately light: one conntrack read, one `qm list`, and at most one
Proxmox API call per running VM (5 s timeout, fail soft). It never
starts, stops, or changes any VM. The 5-minute collectors (host/VM
stats, IDS) are untouched.

Output (under DATA_DIR from config.env):
  net_live.json   {ts, connections: [...], vms: [...], vm_count, vm_ips}
  geoip_cache.json  geolocation cache (shared with the 5-minute reader,
                  which consults it for the country column only)

Attribution: a connection's source IP is matched to a VM first through
the guest agent (`qm agent <vmid> network-get-interfaces` — the VM's
own view of its addresses, read fresh every run, nothing hardcoded),
then through the bridge neighbour table + VM configs, then the host's
own addresses. Anything else is honestly "unattributed". Each running
VM's entry also carries its live uptime (seconds, from the Proxmox
API), so the globe shows uptime from this 30-second feed instead of
the 5-minute sample after a power tap.

Connection records: one per (src, dst, dst_port, proto), with a count
of how many conntrack entries collapsed into it. Loopback and broadcast
traffic is skipped — it is not a connection across the network. A
record carries lat/lon for a public destination, local=true for a
LAN/Tailscale address, and neither (lat/lon null) when the location
could not be determined — the globe draws no arc for those.
"""

import argparse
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
sys.path.insert(0, HERE)

from geo_cache import (  # noqa: E402
    CACHE_FILE,
    MAX_NEW_LOOKUPS_PER_RUN,
    enrich,
    is_local_ip,
    load_cache,
    save_cache,
)
from net_ids_reader import (  # noqa: E402
    get_connections,
    get_host_ips,
    get_ip_to_mac,
    get_mac_to_vm,
)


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
        "PVE_QEMU_CONF_DIR",
    ):
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def api_get(cfg, path, timeout=5):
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
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["data"]


def qm_list():
    """[(vmid, name, status)] from one `qm list` call, or []."""
    try:
        proc = subprocess.run(
            ["qm", "list"], capture_output=True, text=True, timeout=15
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    out = []
    for line in proc.stdout.splitlines():
        m = re.match(r"\s*(\d+)\s+(\S+)\s+(\S+)", line)
        if m and m.group(1).isdigit():
            out.append((m.group(1), m.group(2), m.group(3)))
    return out


def guest_agent_ips(vmid, timeout=5):
    """{ip: vmid} from `qm agent <vmid> network-get-interfaces`, or {}.

    Reads the VM's own guest-agent view of its interfaces, so a
    connection is attributed by the VM's real IP — no ARP cache, no
    hardcoded addresses. Only a running VM with a responding agent
    answers; a stopped VM, a missing agent, or a timeout all mean no
    mapping, never a crash. Loopback and link-local addresses are
    skipped; only IPv4 is used.
    """
    try:
        proc = subprocess.run(
            ["qm", "agent", str(vmid), "network-get-interfaces"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return {}
    if isinstance(payload, dict):
        ifaces = payload.get("return", payload.get("result", []))
    elif isinstance(payload, list):
        ifaces = payload
    else:
        return {}
    out = {}
    for iface in ifaces or []:
        if not isinstance(iface, dict):
            continue
        for addr in iface.get("ip-addresses", []) or []:
            if not isinstance(addr, dict):
                continue
            ip = addr.get("ip-address")
            if not ip or not isinstance(ip, str):
                continue
            if addr.get("ip-address-type") != "ipv4":
                continue
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
                out[ip] = str(vmid)
    return out


def collect_live(cfg):
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    conf_dir = cfg.get("PVE_QEMU_CONF_DIR", "/etc/pve/qemu-server")
    node = cfg.get("PROXMOX_NODE", "pve")
    ts = int(time.time())

    # --- VMs: status from qm list, CPU/mem/uptime from the API for running ones.
    vms = []
    for vmid, name, status in qm_list():
        entry = {
            "vmid": vmid,
            "name": name,
            "status": status,
            "cpu_percent": None,
            "mem_percent": None,
            "vcpus": None,
            "mem_used": None,
            "mem_total": None,
            "uptime": None,
        }
        if status == "running":
            try:
                cur = api_get(
                    cfg, "/nodes/%s/qemu/%s/status/current" % (node, vmid)
                )
                if cur.get("cpu") is not None:
                    entry["cpu_percent"] = round(cur["cpu"] * 100, 1)
                if cur.get("mem") is not None and cur.get("maxmem"):
                    entry["mem_percent"] = round(
                        100.0 * cur["mem"] / cur["maxmem"], 1
                    )
                    entry["mem_used"] = cur.get("mem")
                    entry["mem_total"] = cur.get("maxmem")
                if cur.get("maxcpu") is not None or cur.get("cpus") is not None:
                    entry["vcpus"] = cur.get("maxcpu") or cur.get("cpus")
                if cur.get("uptime") is not None:
                    entry["uptime"] = int(cur["uptime"])
            except Exception:
                pass  # status is the must-have; CPU/mem fill in next run
        vms.append(entry)

    # --- Guest IPs: the running VMs' own view of their addresses, so a
    # connection is tagged with its VM even when the ARP cache has no
    # entry for it. Read fresh every run; nothing is hardcoded.
    agent_ip_to_vm = {}
    for v in vms:
        if v["status"] == "running":
            agent_ip_to_vm.update(guest_agent_ips(v["vmid"]))

    # --- Connections: conntrack, attributed to a VM/host, deduped.
    connections_raw, _source = get_connections()
    mac_to_vm = get_mac_to_vm(conf_dir)
    ip_to_mac = get_ip_to_mac()
    host_ips = get_host_ips()

    def attribute(src):
        # Guest agent first (authoritative), then the bridge neighbour
        # table + VM configs, then the host's own addresses.
        if src in agent_ip_to_vm:
            return agent_ip_to_vm[src]
        mac = ip_to_mac.get(src)
        if mac and mac in mac_to_vm:
            return mac_to_vm[mac]
        if src in host_ips:
            return "host"
        return "unattributed"

    grouped = {}
    for conn in connections_raw:
        src, dst = conn["src"], conn["dst"]
        # Loopback and broadcast are not connections across the network.
        if src == "127.0.0.1" and dst == "127.0.0.1":
            continue
        if dst == "255.255.255.255":
            continue
        key = (src, dst, conn["dst_port"], conn["proto"])
        slot = grouped.get(key)
        if slot is None:
            grouped[key] = {
                "vm": attribute(src),
                "src": src,
                "dst": dst,
                "dst_port": conn["dst_port"],
                "proto": conn["proto"],
                "count": 1,
            }
        else:
            slot["count"] += 1

    # --- Geolocation: cached; at most 10 fresh lookups per run.
    cache_path = os.path.join(data_dir, CACHE_FILE)
    cache = load_cache(cache_path)
    budget = MAX_NEW_LOOKUPS_PER_RUN
    changed = False
    connections = []
    for rec in grouped.values():
        entry, budget, did_change = enrich(rec["dst"], cache, budget)
        changed = changed or did_change
        out = dict(rec)
        out["local"] = bool(entry.get("local"))
        out["lat"] = entry.get("lat")
        out["lon"] = entry.get("lon")
        out["city"] = entry.get("city")
        out["country"] = entry.get("country")
        out["country_name"] = entry.get("country_name")
        out["geo_pending"] = bool(entry.get("pending"))
        connections.append(out)
    if changed:
        save_cache(cache_path, cache)

    connections.sort(key=lambda c: (str(c["vm"]), c["dst"] or ""))
    return {
        "ts": ts,
        "connections": connections,
        "vms": vms,
        "vm_count": len(vms),
        "vm_ips": agent_ip_to_vm,
        "geo_cache_entries": len(cache),
    }


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher live sampler")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--check-once", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.check_once:
        try:
            snap = collect_live(cfg)
        except Exception as exc:  # noqa: BLE001 - report, do not crash
            print("FAULT: %s" % exc, file=sys.stderr)
            return 1
        print(
            "OK: %d live connections, %d VMs (%d running)"
            % (
                len(snap["connections"]),
                snap["vm_count"],
                sum(1 for v in snap["vms"] if v["status"] == "running"),
            )
        )
        for c in snap["connections"][:20]:
            print(
                "  - vm=%s %s -> %s:%s %s local=%s lat=%s lon=%s %s"
                % (
                    c["vm"],
                    c["src"],
                    c["dst"],
                    c["dst_port"],
                    c["proto"],
                    c["local"],
                    c["lat"],
                    c["lon"],
                    c["city"] or c["country"] or "",
                )
            )
        return 0
    if args.collect:
        data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
        os.makedirs(data_dir, exist_ok=True)
        try:
            snap = collect_live(cfg)
        except Exception as exc:  # noqa: BLE001 - never crash the timer
            print("FAULT: %s" % exc, file=sys.stderr)
            return 1
        write_json(os.path.join(data_dir, "net_live.json"), snap)
        print(
            "OK: %d live connections, %d VMs -> %s"
            % (
                len(snap["connections"]),
                snap["vm_count"],
                os.path.join(data_dir, "net_live.json"),
            )
        )
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
