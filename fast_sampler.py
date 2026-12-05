#!/usr/bin/env python3
"""R320 watcher v3 — fast live-load sampler (10 Hz, local counters only).

Roy wants the load chart to move in real time, about every 100 ms.
The Proxmox API cannot do 10 Hz, so this sampler never calls it.
It reads plain files only, which are cheap at that rate:

  /proc/stat                    host CPU (total vs idle)
  /proc/meminfo                 host memory (MemTotal / MemAvailable)
  /sys/fs/cgroup/qemu.slice/    one scope per running VM:
                                  cpu.stat usage_usec, memory.current
  /etc/pve/qemu-server/<id>.conf  per-VM vCPUs + configured RAM
  `qm list`                     which VMs are running + their PIDs
                                (cached a few seconds, not every tick)

Outputs (under DATA_DIR from config.env):
  fast_latest.json    latest ~100 ms sample (atomic replace)
  fast_history.jsonl  one 1-second aggregate per line, last 1800
                      lines (30 minutes) — the backfill for a fresh
                      browser tab, so the chart is not empty on load.

Honesty rule: a VM with no cgroup yet (just starting) or a failed
read is left out of that sample — never invented, never zero-filled.
If a read fails, the loop logs it and keeps going; this process
must never die on a transient error. A stopped VM simply has no
line; when it starts, its line appears within a couple of ticks.

Env overrides (for tests): DATA_DIR, CGROUP_ROOT, PROC_STAT_PATH,
MEMINFO_PATH, QEMU_CONF_DIR, QM_BIN, FAST_INTERVAL.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
INTERVAL = float(os.environ.get("FAST_INTERVAL", "0.1"))
HISTORY_MAX = 1800  # 30 minutes of 1-second aggregates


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
    for key in ("DATA_DIR",):
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def parse_proc_stat_cpu(text):
    """(total, idle) jiffies from the aggregate `cpu` line."""
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()
            nums = [int(x) for x in parts[1:]]
            if len(nums) < 5:
                return None
            total = sum(nums)
            idle = nums[3] + nums[4]  # idle + iowait
            return total, idle
    return None


def parse_meminfo(text):
    total = avail = None
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) * 1024
        elif line.startswith("MemAvailable:"):
            avail = int(line.split()[1]) * 1024
    if total is None or avail is None:
        return None
    return total, avail


def parse_cpu_stat(text):
    for line in text.splitlines():
        if line.startswith("usage_usec"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def read_conf_vcpus_mem(conf_path):
    """(vcpus, mem_bytes) from a qemu-server conf, or (None, None)."""
    vcpus = mem_bytes = None
    try:
        text = read_text(conf_path)
    except OSError:
        return None, None
    cores = sockets = None
    for line in text.splitlines():
        if line.startswith("cores:"):
            try:
                cores = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("sockets:"):
            try:
                sockets = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("memory:"):
            try:
                mem_bytes = int(line.split(":", 1)[1].strip()) * 1048576
            except ValueError:
                pass
    if cores:
        vcpus = cores * (sockets or 1)
    return vcpus, mem_bytes


def qm_list(qm_bin):
    """{vmid: (name, status, pid)} from `qm list`, or {} on failure."""
    out = {}
    try:
        proc = subprocess.run(
            [qm_bin, "list"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return out
    if proc.returncode != 0:
        return out
    for line in proc.stdout.splitlines():
        m = re.match(r"\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+[\d.]+\s+(\d+)", line)
        if m:
            try:
                out[m.group(1)] = (m.group(2), m.group(3), int(m.group(5)))
            except ValueError:
                continue
    return out


class FastSampler:
    def __init__(self, cfg):
        self.data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
        self.cgroup_root = os.environ.get(
            "CGROUP_ROOT", "/sys/fs/cgroup/qemu.slice"
        )
        self.proc_stat_path = os.environ.get("PROC_STAT_PATH", "/proc/stat")
        self.meminfo_path = os.environ.get("MEMINFO_PATH", "/proc/meminfo")
        self.conf_dir = os.environ.get(
            "QEMU_CONF_DIR", "/etc/pve/qemu-server"
        )
        self.qm_bin = os.environ.get("QM_BIN", "/usr/sbin/qm")
        self.prev_host = None  # (total, idle, monotonic)
        self.prev_vm = {}  # vmid -> (usage_usec, monotonic)
        self.vm_cgroup = {}  # vmid -> cgroup dir (cached while PID same)
        self.vm_cgroup_warn = {}  # vmid -> last "no cgroup" warning (monotonic)
        self.vm_pid = {}  # vmid -> qemu pid
        self.vm_list_cache = {}  # from qm list
        self.vm_list_ts = 0.0
        self.conf_cache = {}  # vmid -> (vcpus, mem_bytes, cached_at)
        self.second_acc = {}  # second -> list of samples (for 1s aggregate)
        self.last_second = None

    def find_cgroup(self, vmid, pid):
        """Cgroup dir for a VM: scan qemu.slice for a dir naming the
        vmid, else resolve it from /proc/<pid>/cgroup. Cached per PID."""
        if self.vm_pid.get(vmid) == pid and self.vm_cgroup.get(vmid):
            return self.vm_cgroup[vmid]
        found = None
        try:
            for name in os.listdir(self.cgroup_root):
                if not os.path.isdir(os.path.join(self.cgroup_root, name)):
                    continue
                # Names look like "100.scope"; match the vmid as a token.
                if re.search(r"(^|[^0-9])%s([^0-9]|$)" % re.escape(str(vmid)), name):
                    found = os.path.join(self.cgroup_root, name)
                    break
        except OSError:
            pass
        if not found and pid:
            try:
                cg = read_text("/proc/%d/cgroup" % pid)
                for line in cg.splitlines():
                    parts = line.strip().split(":")
                    if len(parts) == 3 and parts[2]:
                        rel = parts[2].lstrip("/")
                        cand = os.path.join("/sys/fs/cgroup", rel)
                        if os.path.isfile(os.path.join(cand, "cpu.stat")):
                            found = cand
                            break
            except OSError:
                pass
        if found:
            self.vm_cgroup[vmid] = found
            self.vm_pid[vmid] = pid
        return found

    def vm_conf(self, vmid):
        now = time.monotonic()
        cached = self.conf_cache.get(vmid)
        if cached and now - cached[2] < 60:
            return cached[0], cached[1]
        vcpus, mem_bytes = read_conf_vcpus_mem(
            os.path.join(self.conf_dir, "%s.conf" % vmid)
        )
        self.conf_cache[vmid] = (vcpus, mem_bytes, now)
        return vcpus, mem_bytes

    def refresh_vm_list(self):
        now = time.monotonic()
        if now - self.vm_list_ts < 5:
            return
        self.vm_list_cache = qm_list(self.qm_bin)
        self.vm_list_ts = now

    def sample_once(self):
        """One ~100 ms sample, or None when the host counters unreadable.
        The first call only seeds previous values and returns None."""
        now = time.monotonic()
        wall = time.time()
        try:
            host_cpu = parse_proc_stat_cpu(read_text(self.proc_stat_path))
            meminfo = parse_meminfo(read_text(self.meminfo_path))
        except OSError as exc:
            print("fast sampler: cannot read host counters: %s" % exc, file=sys.stderr)
            return None
        if host_cpu is None or meminfo is None:
            return None
        total, idle = host_cpu
        mem_total, mem_avail = meminfo
        host_mem_pct = round(100.0 * (1 - mem_avail / mem_total), 1) if mem_total else None
        host_cpu_pct = None
        if self.prev_host is not None:
            p_total, p_idle, p_now = self.prev_host
            d_total = total - p_total
            d_idle = idle - p_idle
            dt = now - p_now
            if d_total > 0 and dt > 0:
                host_cpu_pct = round(100.0 * (1 - d_idle / d_total), 1)
                host_cpu_pct = max(0.0, min(100.0, host_cpu_pct))
        self.prev_host = (total, idle, now)
        if host_cpu_pct is None:
            return None  # seeding: need two reads for a delta

        self.refresh_vm_list()
        vms = []
        for vmid, (_name, status, pid) in sorted(self.vm_list_cache.items()):
            if status != "running":
                self.prev_vm.pop(vmid, None)
                continue
            vcpus, mem_bytes = self.vm_conf(vmid)
            cg = self.find_cgroup(vmid, pid)
            if not cg:
                # A running VM with no cgroup is worth one log line a
                # minute (not silence, not spam): if Roy starts a VM
                # and no line appears, this is the first place to look.
                if now - self.vm_cgroup_warn.get(vmid, 0) > 60:
                    print(
                        "fast sampler: no cgroup found for running VM %s "
                        "(looked under %s)" % (vmid, self.cgroup_root),
                        file=sys.stderr,
                    )
                    self.vm_cgroup_warn[vmid] = now
                continue
            try:
                usage = parse_cpu_stat(read_text(os.path.join(cg, "cpu.stat")))
                mem_cur = int(read_text(os.path.join(cg, "memory.current")).strip())
            except (OSError, ValueError):
                continue
            if usage is None:
                continue
            cpu_pct = None
            prev = self.prev_vm.get(vmid)
            if prev is not None:
                p_usage, p_now = prev
                dt = now - p_now
                if dt > 0 and usage >= p_usage and vcpus:
                    cpu_pct = round(
                        100.0 * (usage - p_usage) / (dt * 1e6 * vcpus), 1
                    )
                    cpu_pct = max(0.0, min(100.0, cpu_pct))
            self.prev_vm[vmid] = (usage, now)
            if cpu_pct is None:
                continue  # seeding this VM: no point until the next tick
            mem_pct = None
            if mem_bytes:
                mem_pct = round(100.0 * mem_cur / mem_bytes, 1)
                mem_pct = max(0.0, min(100.0, mem_pct))
            vms.append(
                {"vmid": vmid, "cpu": cpu_pct, "mem": mem_pct}
            )
        return {
            "ts": wall,
            "host_cpu": host_cpu_pct,
            "host_mem": host_mem_pct,
            "vms": vms,
        }

    def write_json_atomic(self, path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)

    def append_history(self, sample):
        """Fold this sample into its wall-clock second; when the
        second rolls over, append the mean as one history line."""
        sec = int(sample["ts"])
        if self.last_second is None:
            self.last_second = sec
        if sec != self.last_second:
            self.flush_second(self.last_second)
            self.last_second = sec
            self.second_acc = {}
        self.second_acc.setdefault(sec, []).append(sample)

    def flush_second(self, sec):
        samples = self.second_acc.get(sec, [])
        if not samples:
            return
        n = len(samples)
        vm_cpu = {}
        vm_mem = {}
        for s in samples:
            for v in s.get("vms", []):
                vm_cpu.setdefault(v["vmid"], []).append(v["cpu"])
                if v.get("mem") is not None:
                    vm_mem.setdefault(v["vmid"], []).append(v["mem"])
        agg = {
            "ts": sec + 0.5,
            "host_cpu": round(sum(s["host_cpu"] for s in samples) / n, 1),
            "host_mem": round(sum(s["host_mem"] for s in samples) / n, 1),
            "vms": [
                {
                    "vmid": vmid,
                    "cpu": round(sum(vals) / len(vals), 1),
                    "mem": round(sum(vm_mem[vmid]) / len(vm_mem[vmid]), 1)
                    if vmid in vm_mem
                    else None,
                }
                for vmid, vals in sorted(vm_cpu.items())
            ],
        }
        path = os.path.join(self.data_dir, "fast_history.jsonl")
        lines = []
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                lines = []
        lines.append(json.dumps(agg))
        lines = lines[-HISTORY_MAX:]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)

    def discard_stale_history(self, max_gap=30):
        """Start clean after downtime: drop any history before the last
        gap longer than max_gap, and drop everything if the newest
        point is stale. After a host reboot the chart must start
        clean, not draw a diagonal from pre-reboot data to
        post-reboot data. A quick service restart (no gap) keeps its
        history."""
        path = os.path.join(self.data_dir, "fast_history.jsonl")
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return
        if not lines:
            return
        stamps = []
        for line in lines:
            try:
                stamps.append(float(json.loads(line).get("ts", 0)))
            except (ValueError, TypeError):
                stamps.append(None)
        now = time.time()
        keep_from = 0
        for i in range(1, len(lines)):
            prev, cur = stamps[i - 1], stamps[i]
            if prev is None or cur is None:
                continue
            if cur - prev > max_gap:
                keep_from = i
        if stamps[-1] is None or now - stamps[-1] > max_gap:
            keep_from = len(lines)
        if keep_from == 0:
            return
        if keep_from >= len(lines):
            os.remove(path)
            print(
                "fast sampler: discarded stale fast history "
                "(fresh start after downtime)",
                file=sys.stderr,
            )
            return
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines[keep_from:]) + "\n")
            os.replace(tmp, path)
            print(
                "fast sampler: dropped %d pre-gap history lines "
                "(fresh start after downtime)" % keep_from,
                file=sys.stderr,
            )
        except OSError:
            pass

    def run(self, iterations=None):
        os.makedirs(self.data_dir, exist_ok=True)
        self.discard_stale_history()
        done = 0
        while iterations is None or done < iterations:
            tick_start = time.monotonic()
            try:
                sample = self.sample_once()
            except Exception as exc:  # never die on a transient error
                print("fast sampler: tick failed: %s" % exc, file=sys.stderr)
                sample = None
            if sample is not None:
                try:
                    self.write_json_atomic(
                        os.path.join(self.data_dir, "fast_latest.json"), sample
                    )
                    self.append_history(sample)
                except OSError as exc:
                    print("fast sampler: write failed: %s" % exc, file=sys.stderr)
            done += 1
            elapsed = time.monotonic() - tick_start
            time.sleep(max(0.0, INTERVAL - elapsed))


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher fast sampler")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    parser.add_argument("--iterations", type=int, default=None,
                        help="run N ticks then exit (test mode)")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    sampler = FastSampler(cfg)
    try:
        sampler.run(iterations=args.iterations)
    except KeyboardInterrupt:
        pass
    # Flush the in-progress second so a short test run still writes history.
    if sampler.last_second is not None:
        try:
            sampler.flush_second(sampler.last_second)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
