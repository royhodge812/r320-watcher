#!/usr/bin/env python3
"""R320 load-test temperature watchdog — pause the load drivers if the
host CPU gets too hot, resume them when it cools.

Thresholds (Roy, Dec 2 2026): pause when any core reads above 85 C,
resume only when the max core temp has fallen back below 75 C
(hysteresis, so it does not flap). Thresholds are overridable by
environment (TEMP_PAUSE_C / TEMP_RESUME_C) for testing only.

What pauses: ONLY the load-driver loops inside the guests — the
stress-ng burn on VM 100 and the xmrig mining on VM 102 (driver PID in
/var/run/load-driver.pid, plus any stress-ng / xmrig children). Never
a VM power action, never the watcher, never the test, never the host.

How it runs: root cron every 2 minutes, unattended, independent of
Muse. State in temp_watchdog_state.json, event log in
temp_watchdog.log (both under DATA_DIR, default /var/lib/r320-watcher).
A pause/resume is also picked up by the hourly checkpoint, which logs
it in the checkpoint log and the test record.

Fail-open: if the temps cannot be read, log a warning and do nothing.
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import time

PAUSE_C = float(os.environ.get("TEMP_PAUSE_C", "85"))
RESUME_C = float(os.environ.get("TEMP_RESUME_C", "75"))
SYSFS = os.environ.get("CORETEMP_SYSFS", "/sys/class/hwmon")
DATA_DIR = os.environ.get("TEMP_WATCHDOG_DATA_DIR", "/var/lib/r320-watcher")
STATE_PATH = os.path.join(DATA_DIR, "temp_watchdog_state.json")
LOG_PATH = os.path.join(DATA_DIR, "temp_watchdog.log")

# (vmid, load-process pattern, driver label). The bracket trick in the
# pattern (stress-n[g]) keeps pkill/pgrep from matching the shell that
# runs the pkill command itself, whose command line contains the text.
DRIVERS = [(100, "stress-n[g]", "burn"), (102, "xmr[i]g", "mining")]


def read_temps(sysfs_root=None):
    """Core temps from the coretemp hwmon sensor, degrees C.

    Returns {"cores_c": [...], "max_c": float, "max_f": float} or None
    when the sensors are unreadable. Never raises.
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


def decide(state, max_c):
    """Pause / resume / none from the state machine. Pure: unit-tested."""
    if max_c is None:
        return "none"
    if state == "paused":
        return "resume" if max_c < RESUME_C else "none"
    return "pause" if max_c > PAUSE_C else "none"


def qm_exec(vmid, script):
    """Run a bash snippet inside a guest via qm guest exec.
    Returns (exitcode, stdout-text). Never raises."""
    try:
        proc = subprocess.run(
            ["qm", "guest", "exec", str(vmid), "--", "bash", "-c", script],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "qm guest exec failed: %s" % exc
    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out)
        return int(data.get("exitcode", -1)), str(data.get("out-data", ""))
    except (ValueError, TypeError):
        return proc.returncode, out


def driver_running(vmid):
    code, out = qm_exec(
        vmid,
        'if [ -f /var/run/load-driver.pid ] && kill -0 $(cat /var/run/load-driver.pid) 2>/dev/null; then echo RUNNING; else echo STOPPED; fi',
    )
    return "RUNNING" in out


def pause_drivers():
    """Stop the load drivers in the guests. Returns {vmid: result}."""
    results = {}
    for vmid, pattern, label in DRIVERS:
        script = (
            'P=$(cat /var/run/load-driver.pid 2>/dev/null); '
            '[ -n "$P" ] && kill $P 2>/dev/null; '
            'pkill -f "%s" 2>/dev/null; sleep 1; '
            'if [ -n "$P" ] && kill -0 $P 2>/dev/null; then echo DRIVER_ALIVE; else echo DRIVER_STOPPED; fi; '
            'pgrep -f "%s" >/dev/null 2>&1 && echo LOAD_ALIVE || echo LOAD_STOPPED'
            % (pattern, pattern)
        )
        code, out = qm_exec(vmid, script)
        stopped = "DRIVER_STOPPED" in out and "LOAD_STOPPED" in out
        results[vmid] = {"label": label, "stopped": stopped, "out": out.strip()}
    return results


def resume_drivers():
    """Restart the load drivers in the guests (only if not running).
    Returns {vmid: result}."""
    results = {}
    for vmid, pattern, label in DRIVERS:
        if driver_running(vmid):
            results[vmid] = {"label": label, "started": False,
                             "out": "ALREADY_RUNNING"}
            continue
        code, out = qm_exec(
            vmid,
            'nohup /root/load-driver.sh >/dev/null 2>&1 & sleep 2; '
            'kill -0 $(cat /var/run/load-driver.pid) 2>/dev/null && echo STARTED || echo FAILED',
        )
        results[vmid] = {"label": label, "started": "STARTED" in out,
                         "out": out.strip()}
    return results


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict) and st.get("state") in ("running", "paused"):
            return st
    except (OSError, ValueError):
        pass
    return {"state": "running", "paused_since": None, "paused_max_c": None,
            "last_check_ts": None, "last_max_c": None, "events": 0}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    os.replace(tmp, STATE_PATH)


def log_event(kind, max_c, detail):
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = "%s %s max=%.1fC %s\n" % (ts, kind, max_c if max_c is not None else -1, detail)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(line)
    return line.strip()


def do_check():
    os.makedirs(DATA_DIR, exist_ok=True)
    st = load_state()
    now = int(time.time())
    temps = read_temps()
    st["last_check_ts"] = now
    if temps is None:
        st["last_max_c"] = None
        save_state(st)
        line = log_event("WARN", None, "no temp data readable, no action taken")
        print(line)
        return 0
    st["last_max_c"] = temps["max_c"]
    action = decide(st["state"], temps["max_c"])
    if action == "pause":
        results = pause_drivers()
        detail = ", ".join(
            "VM %s (%s): %s" % (vmid, r["label"], "stopped" if r["stopped"] else "FAILED: " + r["out"])
            for vmid, r in results.items()
        )
        st["state"] = "paused"
        st["paused_since"] = now
        st["paused_max_c"] = temps["max_c"]
        st["events"] = st.get("events", 0) + 1
        save_state(st)
        print(log_event("PAUSE", temps["max_c"], detail))
        return 0
    if action == "resume":
        results = resume_drivers()
        detail = ", ".join(
            "VM %s (%s): %s" % (vmid, r["label"], "restarted" if r["started"] else "already running" if "ALREADY" in r["out"] else "FAILED: " + r["out"])
            for vmid, r in results.items()
        )
        st["state"] = "running"
        st["paused_since"] = None
        st["paused_max_c"] = None
        st["events"] = st.get("events", 0) + 1
        save_state(st)
        print(log_event("RESUME", temps["max_c"], detail))
        return 0
    save_state(st)
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description="R320 load-test temperature watchdog")
    parser.add_argument("--check", action="store_true", help="one check pass (cron mode)")
    parser.add_argument("--test-pause", action="store_true",
                        help="run the real pause path once, log as TEST (does not change state)")
    parser.add_argument("--test-resume", action="store_true",
                        help="run the real resume path once, log as TEST (does not change state)")
    parser.add_argument("--status", action="store_true", help="print the state file")
    args = parser.parse_args(argv)
    if args.status:
        print(json.dumps(load_state(), indent=1))
        return 0
    if args.test_pause:
        temps = read_temps()
        max_c = temps["max_c"] if temps else None
        results = pause_drivers()
        detail = ", ".join(
            "VM %s (%s): %s" % (vmid, r["label"], "stopped" if r["stopped"] else "FAILED: " + r["out"])
            for vmid, r in results.items()
        )
        print(log_event("TEST-PAUSE", max_c, detail))
        return 0 if all(r["stopped"] for r in results.values()) else 1
    if args.test_resume:
        temps = read_temps()
        max_c = temps["max_c"] if temps else None
        results = resume_drivers()
        detail = ", ".join(
            "VM %s (%s): %s" % (vmid, r["label"], "restarted" if r["started"] else "already running" if "ALREADY" in r["out"] else "FAILED: " + r["out"])
            for vmid, r in results.items()
        )
        print(log_event("TEST-RESUME", max_c, detail))
        return 0 if all(r["started"] or "ALREADY" in r["out"] for r in results.values()) else 1
    if args.check:
        return do_check()
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
