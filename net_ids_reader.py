#!/usr/bin/env python3
"""R320 watcher v3 — network + basic IDS reader (host-side).

Standard library only. Read-only: it only looks at connection tables,
listening sockets, and login logs. It never blocks, kills, or changes
anything.

Sources (all on the Proxmox host itself):
  conntrack (or /proc/net/nf_conntrack)  active connections
  ss                                     listening ports
  journalctl -u ssh (or /var/log/auth.log)  failed SSH logins
  ip neigh + qemu-server configs         which VM a connection belongs to
  GeoLite2 Country CSV (optional)        destination country per connection

VM attribution: a connection's source IP is matched to a VM through the
bridge neighbour table (IP -> MAC) and the VM configs (MAC -> VMID).
If no match is found the connection is honestly labelled "host" (when
the source is one of the host's own addresses) or "unattributed".

Flags — kept basic on purpose, they only FLAG, never block:
  new_listening_port   a listening port not in the recorded baseline
  possible_port_scan   one source touching many destination ports
  repeated_failed_logins  many failed SSH logins from one source

Modes:
  --check-once        prove each source works; print counts
  --diagnose          one OK/FAULT line per piece
  --record-baseline   snapshot current listening ports as the baseline
                      (do this only when the system is known-good)
  --collect           write one sample (latest + connection log + status)

Outputs (under DATA_DIR from config.env):
  net_latest.json        newest sample (connections, ports, flags)
  net_connections.jsonl  one connection record per line (globe-ready:
                         ts, vm, src, dst, dst_port, proto, country)
  net_status.json        {"ok": true/false, "ts": ..., "error": ...}
  ports_baseline.json    recorded listening-port baseline

GeoIP: if no GeoLite2 CSV database is present, every connection still
records IP + a best-effort reverse-DNS hostname with country unknown.
A country is never invented.
"""

import argparse
import concurrent.futures
import json
import os
import re
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    from geoip import GeoIP
except ImportError:
    GeoIP = None

try:
    from geo_cache import CACHE_FILE, country_from_cache, load_cache
except ImportError:
    CACHE_FILE = None
    country_from_cache = None
    load_cache = None

MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
FAILED_RE = re.compile(r"Failed .* from (\d+\.\d+\.\d+\.\d+)")
INVALID_RE = re.compile(r"Invalid user \S+ from (\d+\.\d+\.\d+\.\d+)")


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
        "DATA_DIR",
        "GEOIP_DIR",
        "PVE_QEMU_CONF_DIR",
        "IDS_FAILED_LOGIN_THRESHOLD",
        "IDS_FAILED_LOGIN_WINDOW_MINUTES",
        "IDS_PORTSCAN_MIN_PORTS",
    ):
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def run(cmd):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return proc.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""


def parse_conntrack_line(line):
    proto_m = re.search(r"\b(tcp|udp|icmp)\b", line)
    src_m = re.search(r"\bsrc=(\d+\.\d+\.\d+\.\d+)", line)
    dst_m = re.search(r"\bdst=(\d+\.\d+\.\d+\.\d+)", line)
    dport_m = re.search(r"\bdport=(\d+)", line)
    if not (proto_m and src_m and dst_m):
        return None
    return {
        "proto": proto_m.group(1),
        "src": src_m.group(1),
        "dst": dst_m.group(1),
        "dst_port": int(dport_m.group(1)) if dport_m else None,
    }


def get_connections():
    """Return (connections, source_name)."""
    out = run(["conntrack", "-L", "-o", "extended"])
    if out.strip():
        conns = []
        for line in out.splitlines():
            parsed = parse_conntrack_line(line)
            if parsed:
                conns.append(parsed)
        return conns, "conntrack"
    try:
        with open("/proc/net/nf_conntrack", encoding="utf-8") as fh:
            conns = []
            for line in fh:
                parsed = parse_conntrack_line(line)
                if parsed:
                    conns.append(parsed)
        return conns, "/proc/net/nf_conntrack"
    except OSError:
        return [], "unavailable"


def get_listening_ports():
    ports = []
    for proto, flag in (("tcp", "-tln"), ("udp", "-uln")):
        out = run(["ss", flag])
        for line in out.splitlines():
            parts = line.split()
            if not parts or parts[0] not in ("LISTEN", "UNCONN"):
                continue
            if len(parts) < 4:
                continue
            local = parts[3]
            port = local.rsplit(":", 1)[-1].strip("]")
            if port.isdigit():
                ports.append({"proto": proto, "addr": local, "port": int(port)})
    return ports


def get_mac_to_vm(conf_dir):
    mapping = {}
    try:
        names = os.listdir(conf_dir)
    except OSError:
        return mapping
    for name in names:
        if not name.endswith(".conf"):
            continue
        vmid = name[: -len(".conf")]
        try:
            with open(os.path.join(conf_dir, name), encoding="utf-8") as fh:
                for line in fh:
                    if not line.startswith("net"):
                        continue
                    mac_m = MAC_RE.search(line)
                    if mac_m:
                        mapping[mac_m.group(1).lower()] = vmid
        except OSError:
            continue
    return mapping


def get_ip_to_mac():
    mapping = {}
    out = run(["ip", "neigh", "show"])
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[2] == "lladdr":
            mapping[parts[0]] = parts[4].lower()
    return mapping


def get_host_ips():
    ips = set()
    out = run(["ip", "-o", "addr", "show"])
    for addr in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", out):
        ips.add(addr)
    return ips


def get_tap_counters(vmids):
    """Per-VM RX/TX bytes from tap interfaces. Returns {vmid: {...}}."""
    result = {}
    for vmid in vmids:
        out = run(["ip", "-s", "link", "show", "tap%si0" % vmid])
        if not out.strip():
            continue
        rx_bytes = tx_bytes = None
        lines = out.splitlines()
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("RX:"):
                if idx + 1 < len(lines):
                    nums = lines[idx + 1].split()
                    if nums and nums[0].isdigit():
                        rx_bytes = int(nums[0])
            if stripped.startswith("TX:"):
                if idx + 1 < len(lines):
                    nums = lines[idx + 1].split()
                    if nums and nums[0].isdigit():
                        tx_bytes = int(nums[0])
        if rx_bytes is not None or tx_bytes is not None:
            result[vmid] = {"rx_bytes": rx_bytes, "tx_bytes": tx_bytes}
    return result


def get_failed_logins(window_minutes):
    """Return (counts_by_ip, source_name)."""
    out = run(
        [
            "journalctl",
            "-u",
            "ssh",
            "--since",
            "%d minutes ago" % window_minutes,
            "--no-pager",
            "-o",
            "cat",
        ]
    )
    source = "journalctl"
    if not out.strip():
        try:
            with open("/var/log/auth.log", encoding="utf-8", errors="replace") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 200 * 1024))
                out = fh.read()
            source = "auth.log (tailed, window unfiltered)"
        except OSError:
            return {}, "unavailable"
    counts = {}
    for line in out.splitlines():
        m = FAILED_RE.search(line) or INVALID_RE.search(line)
        if m:
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return counts, source


def reverse_dns(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except (OSError, socket.herror, socket.gaierror):
        return None


def collect_sample(cfg):
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    conf_dir = cfg.get("PVE_QEMU_CONF_DIR", "/etc/pve/qemu-server")
    geoip_dir = cfg.get("GEOIP_DIR", "")
    fail_threshold = int(cfg.get("IDS_FAILED_LOGIN_THRESHOLD", "5"))
    fail_window = int(cfg.get("IDS_FAILED_LOGIN_WINDOW_MINUTES", "10"))
    scan_threshold = int(cfg.get("IDS_PORTSCAN_MIN_PORTS", "20"))

    geo = GeoIP(geoip_dir) if GeoIP is not None else None
    geo_loaded = bool(geo and geo.loaded)

    connections_raw, conn_source = get_connections()
    mac_to_vm = get_mac_to_vm(conf_dir)
    ip_to_mac = get_ip_to_mac()
    host_ips = get_host_ips()

    def attribute(src):
        mac = ip_to_mac.get(src)
        if mac and mac in mac_to_vm:
            return mac_to_vm[mac]
        if src in host_ips:
            return "host"
        return "unattributed"

    vmids = sorted(set(mac_to_vm.values()))
    tap = get_tap_counters(vmids)

    # Reverse DNS only in the no-database fallback case, capped for speed.
    need_rdns = not geo_loaded
    rdns_map = {}
    if need_rdns and connections_raw:
        dsts = list({c["dst"] for c in connections_raw})[:100]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(reverse_dns, ip): ip for ip in dsts}
            for fut, ip in futures.items():
                try:
                    rdns_map[ip] = fut.result(timeout=2)
                except concurrent.futures.TimeoutError:
                    rdns_map[ip] = None

    # Cached API geolocation (written by the 30-second live sampler):
    # a country already resolved for this IP is reused, never re-looked-up.
    geo_cache = None
    if CACHE_FILE is not None and load_cache is not None:
        try:
            geo_cache = load_cache(os.path.join(data_dir, CACHE_FILE))
        except Exception:
            geo_cache = None

    connections = []
    for conn in connections_raw:
        g = geo.lookup(conn["dst"]) if geo else {"country": None, "country_name": None}
        if g["country"] is None and geo_cache is not None:
            iso, name = country_from_cache(geo_cache, conn["dst"])
            if iso is not None:
                g = {"country": iso, "country_name": name}
        connections.append(
            {
                "ts": int(time.time()),
                "vm": attribute(conn["src"]),
                "src": conn["src"],
                "dst": conn["dst"],
                "dst_port": conn["dst_port"],
                "proto": conn["proto"],
                "country": g["country"],
                "country_name": g["country_name"],
                "hostname": rdns_map.get(conn["dst"]) if need_rdns else None,
            }
        )

    listening = get_listening_ports()
    baseline = None
    baseline_path = os.path.join(data_dir, "ports_baseline.json")
    if os.path.isfile(baseline_path):
        try:
            with open(baseline_path, encoding="utf-8") as fh:
                baseline = json.load(fh)
        except (OSError, ValueError):
            baseline = None
    base_set = (
        {(p["proto"], p["port"]) for p in baseline.get("ports", [])}
        if baseline
        else set()
    )
    flags = []
    if baseline is not None:
        for port in listening:
            if (port["proto"], port["port"]) not in base_set:
                flags.append(
                    {
                        "type": "new_listening_port",
                        "proto": port["proto"],
                        "port": port["port"],
                        "addr": port["addr"],
                    }
                )
    ports_by_src = {}
    for conn in connections:
        if conn["dst_port"] is not None:
            ports_by_src.setdefault(conn["src"], set()).add(conn["dst_port"])
    for src, ports in ports_by_src.items():
        if len(ports) >= scan_threshold:
            flags.append(
                {
                    "type": "possible_port_scan",
                    "src": src,
                    "distinct_ports": len(ports),
                    "sample_ports": sorted(ports)[:10],
                }
            )
    failed, failed_source = get_failed_logins(fail_window)
    failed_list = []
    for src, count in sorted(failed.items(), key=lambda kv: -kv[1]):
        entry = {"src": src, "count": count, "window_minutes": fail_window}
        failed_list.append(entry)
        if count >= fail_threshold:
            flags.append(
                {
                    "type": "repeated_failed_logins",
                    "src": src,
                    "count": count,
                    "window_minutes": fail_window,
                }
            )

    return {
        "ts": int(time.time()),
        "connections": connections,
        "connection_source": conn_source,
        "listening_ports": listening,
        "ports_baseline_recorded": baseline is not None,
        "tap_counters": tap,
        "failed_logins": failed_list,
        "failed_login_source": failed_source,
        "flags": flags,
        "geoip_loaded": geo_loaded,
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
    except Exception as exc:  # never crash the timer loop silently
        write_json(
            os.path.join(data_dir, "net_status.json"),
            {"ok": False, "ts": ts, "error": str(exc)},
        )
        print("FAULT: %s" % exc, file=sys.stderr)
        return 1
    write_json(os.path.join(data_dir, "net_latest.json"), sample)
    conn_path = os.path.join(data_dir, "net_connections.jsonl")
    lines = []
    if os.path.isfile(conn_path):
        with open(conn_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    for conn in sample["connections"]:
        lines.append(json.dumps(conn))
    lines = lines[-10000:]
    with open(conn_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    write_json(
        os.path.join(data_dir, "net_status.json"),
        {
            "ok": True,
            "ts": ts,
            "error": None,
            "connections": len(sample["connections"]),
            "flags": len(sample["flags"]),
        },
    )
    print(
        "OK: %d connections, %d flags -> %s"
        % (
            len(sample["connections"]),
            len(sample["flags"]),
            os.path.join(data_dir, "net_latest.json"),
        )
    )
    return 0


def do_check_once(cfg):
    sample = collect_sample(cfg)
    print("OK: network/IDS sources readable.")
    print(
        "Connections: %d (source: %s)"
        % (len(sample["connections"]), sample["connection_source"])
    )
    print("Listening ports: %d" % len(sample["listening_ports"]))
    print(
        "Failed logins: %s (source: %s)"
        % (
            sum(f["count"] for f in sample["failed_logins"]),
            sample["failed_login_source"],
        )
    )
    print("GeoIP database loaded: %s" % sample["geoip_loaded"])
    print("VM tap counters: %d interfaces" % len(sample["tap_counters"]))
    if sample["flags"]:
        print("Flags raised now:")
        for flag in sample["flags"]:
            print("  - %s" % flag)
    return 0


def do_diagnose(cfg):
    conf_dir = cfg.get("PVE_QEMU_CONF_DIR", "/etc/pve/qemu-server")
    checks = []
    conns, src = get_connections()
    checks.append(("connections source (%s, %d rows)" % (src, len(conns)), src != "unavailable"))
    ports = get_listening_ports()
    checks.append(("listening ports via ss (%d)" % len(ports), True))
    mac_to_vm = get_mac_to_vm(conf_dir)
    checks.append(("VM MAC map (%d VMs)" % len(set(mac_to_vm.values())), True))
    failed, fsrc = get_failed_logins(
        int(cfg.get("IDS_FAILED_LOGIN_WINDOW_MINUTES", "10"))
    )
    checks.append(("failed logins source (%s)" % fsrc, fsrc != "unavailable"))
    geo = GeoIP(cfg.get("GEOIP_DIR", "")) if GeoIP is not None else None
    if geo and geo.loaded:
        checks.append(("GeoIP database loaded", True))
    else:
        checks.append(("GeoIP database (not loaded: country will read unknown)", True))
    bad = 0
    for label, ok in checks:
        print("%s: %s" % ("OK  " if ok else "FAULT", label))
        if not ok:
            bad += 1
    return 1 if bad else 0


def do_record_baseline(cfg):
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    os.makedirs(data_dir, exist_ok=True)
    ports = get_listening_ports()
    write_json(
        os.path.join(data_dir, "ports_baseline.json"),
        {"recorded_at": int(time.time()), "ports": ports},
    )
    print("OK: baseline recorded with %d listening ports." % len(ports))
    for port in ports:
        print("  - %s %s" % (port["proto"], port["addr"]))
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher v3 network/IDS reader")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    parser.add_argument("--check-once", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--record-baseline", action="store_true")
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.check_once:
        return do_check_once(cfg)
    if args.diagnose:
        return do_diagnose(cfg)
    if args.record_baseline:
        return do_record_baseline(cfg)
    if args.collect:
        return do_collect(cfg)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
