#!/usr/bin/env python3
"""R320 watcher — long-horizon rollups, client ledger, operating costs.

Standard library only. Read-only against the history the 5-minute
collector writes; it only adds derived files under DATA_DIR:

  rollups.json       day / week / month / year windows, plus a
                     per-window revenue-vs-cost comparison built from
                     the client ledger and costs.json.
  rollup_daily.jsonl one aggregate record per calendar day (host-local
                     date). Raw 5-minute history is trimmed to 5000
                     samples (~17 days), so month and year windows are
                     built from these daily records; day and week come
                     straight from the raw samples.
  costs.json         created with the modeled power figures if it does
                     not exist yet (never overwritten once present).
  client_ledger.json created empty ("no clients yet") if absent.

Honesty rules (same as the rest of the watcher):
  - Windows are computed from the data that actually exists. A window
    longer than the stored history is reported over the span actually
    covered, with a note that it fills in as data accumulates.
  - Uptime is confirmed-up time only. Gaps with no sample are "unknown",
    never counted as up. A host-uptime reset (reboot) bounds a downtime
    interval between the last pre-reset sample and the first post-reset
    sample; that whole interval counts as down. Two uptime figures are
    reported: uptime_pct (confirmed-up share of the whole window) and
    uptime_pct_of_covered (confirmed-up share of the time actually
    observed — the useful number while history is still short).
  - No clients means the ledger says "no clients yet" — never zeros
    dressed up as data. Unknown costs are listed as unknown, never zero.

Cost figures (Nov 24, 2026 model, from MEMORY.md — verify before
quoting elsewhere): host power avg 128.6 W, peak 159 W; $0.43/day,
$12.96/30 days at $0.14/kWh.

Run by the r320-watcher-rollup timer (hourly) or by hand:
  python3 rollup.py --config /opt/r320-watcher/config.env
"""

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

WINDOWS = [
    ("day", "Day", 86400, "raw"),
    ("week", "Week", 7 * 86400, "raw"),
    ("month", "Month", 30 * 86400, "daily"),
    ("year", "Year", 365 * 86400, "daily"),
]

SAMPLE_SECONDS = 300  # collector spacing
DAY_SAMPLES = 288     # samples expected per calendar day

DEFAULT_COSTS = {
    "power_w_avg": 128.6,
    "power_w_peak": 159,
    "electricity_usd_per_kwh": 0.14,
    "power_usd_per_day": 0.43,
    "power_usd_per_30d": 12.96,
    "source": "Nov 24 2026 modeled figures (MEMORY.md): avg 128.6 W, peak 159 W, $0.43/day, $12.96/30 days at $0.14/kWh",
    "unknown_costs": [
        "internet share (hotel connection — no split on record)",
        "hardware replacement / wear",
        "Proxmox subscription (none — pve-no-subscription repo)",
        "Roy's time running the box",
    ],
}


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
    if "DATA_DIR" in os.environ:
        cfg["DATA_DIR"] = os.environ["DATA_DIR"]
    return cfg


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(tmp, path)


def _num(v):
    """Coerce a value to float (Proxmox returns loadavg as strings)."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _avg(vals):
    vals = [_num(v) for v in vals]
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 1)


def _wavg(pairs):
    """Weighted average: list of (value, weight)."""
    tot = 0.0
    wsum = 0.0
    for v, w in pairs:
        v = _num(v)
        if v is None or not w:
            continue
        tot += v * w
        wsum += w
    if not wsum:
        return None
    return round(tot / wsum, 1)


def _max(vals):
    vals = [_num(v) for v in vals]
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def _uptime_breakdown(samples):
    """Confirmed up / down / unknown seconds across consecutive samples.
    Returns (up, down, unknown, reboots)."""
    up = down = unknown = 0.0
    reboots = 0
    for a, b in zip(samples, samples[1:]):
        dt = b["ts"] - a["ts"]
        if dt <= 0:
            continue
        ua = (a.get("host") or {}).get("uptime_seconds")
        ub = (b.get("host") or {}).get("uptime_seconds")
        if ua is None or ub is None:
            unknown += dt
            continue
        du = ub - ua
        if du < 0:
            down += dt
            reboots += 1
        elif abs(du - dt) <= 90:
            up += dt
        else:
            unknown += dt
    return up, down, unknown, reboots


def _vm_rows(samples):
    """Per-VM aggregates over a list of samples."""
    vms = {}
    for s in samples:
        for v in s.get("vms") or []:
            vms.setdefault(v.get("vmid"), {"vmid": v.get("vmid"), "name": v.get("name")})
    rows = []
    for vmid, meta in sorted(vms.items(), key=lambda kv: str(kv[0])):
        seq = []
        for s in samples:
            for v in s.get("vms") or []:
                if v.get("vmid") == vmid:
                    seq.append((s["ts"], v))
        running_s = 0.0
        for (_ta, _va), (tb, vb) in zip(seq, seq[1:]):
            if (vb or {}).get("status") == "running":
                running_s += max(0, tb - _ta)
        cpu_vals = [v.get("cpu_percent") for _ts, v in seq if v.get("status") == "running"]
        mem_vals = [v.get("mem_percent") for _ts, v in seq if v.get("status") == "running"]
        net_in = net_out = None
        counter_reset = False
        first_in = next(
            (v.get("net_in_bytes") for _ts, v in seq if v.get("net_in_bytes") is not None),
            None,
        )
        last_in = next(
            (v.get("net_in_bytes") for _ts, v in reversed(seq) if v.get("net_in_bytes") is not None),
            None,
        )
        first_out = next(
            (v.get("net_out_bytes") for _ts, v in seq if v.get("net_out_bytes") is not None),
            None,
        )
        last_out = next(
            (v.get("net_out_bytes") for _ts, v in reversed(seq) if v.get("net_out_bytes") is not None),
            None,
        )
        if first_in is not None and last_in is not None:
            if last_in >= first_in:
                net_in = last_in - first_in
            else:
                counter_reset = True
        if first_out is not None and last_out is not None:
            if last_out >= first_out:
                net_out = last_out - first_out
            else:
                counter_reset = True
        rows.append(
            {
                "vmid": meta["vmid"],
                "name": meta["name"],
                "running_seconds": int(running_s),
                "cpu_avg": _avg(cpu_vals),
                "cpu_max": _max(cpu_vals),
                "mem_avg": _avg(mem_vals),
                "mem_max": _max(mem_vals),
                "net_in_bytes": net_in,
                "net_out_bytes": net_out,
                "counter_reset_noted": counter_reset,
            }
        )
    return rows


def _pct(part, total):
    if total <= 0:
        return 0.0
    return round(100.0 * part / total, 1)


def _costs_for(revenue, hours_sold, entries_count, days, power_per_day):
    power_cost = round(power_per_day * days, 2)
    revenue = round(revenue, 2)
    if not entries_count:
        verdict = "no revenue yet"
    elif revenue >= power_cost:
        verdict = "covers costs"
    else:
        verdict = "does not cover costs"
    return {
        "revenue_usd": revenue,
        "power_cost_usd": power_cost,
        "hours_sold": round(hours_sold, 1),
        "entries_count": entries_count,
        "balance_usd": round(revenue - power_cost, 2),
        "verdict": verdict,
    }


def _ledger_slice(entries, start_ts, end_ts):
    return [e for e in entries if start_ts <= e.get("ts", 0) <= end_ts]


def compute_raw_window(samples, window_seconds, now_ts, ledger_entries, costs):
    """Day/week window straight from the 5-minute samples."""
    start = now_ts - window_seconds
    win = [s for s in samples if s["ts"] >= start]
    up, down, unknown, reboots = _uptime_breakdown(win)
    # Edges with no data count as unknown.
    if win:
        unknown += max(0, win[0]["ts"] - start)
        unknown += max(0, now_ts - win[-1]["ts"])
    else:
        unknown += window_seconds
    total = max(up + down + unknown, 1.0)
    hosts = [s.get("host") or {} for s in win]
    vm_rows = _vm_rows(win)
    entries = _ledger_slice(ledger_entries, start, now_ts)
    days = window_seconds / 86400.0
    return {
        "source": "raw samples",
        "window_seconds": window_seconds,
        "window_start_ts": start,
        "window_end_ts": now_ts,
        "samples_present": len(win),
        "samples_expected": max(1, window_seconds // SAMPLE_SECONDS),
        "coverage_pct": _pct(len(win), max(1, window_seconds // SAMPLE_SECONDS)),
        "history_covers_full_window": bool(win) and win[0]["ts"] <= start + SAMPLE_SECONDS,
        "span_first_ts": win[0]["ts"] if win else None,
        "span_last_ts": win[-1]["ts"] if win else None,
        "span_hours": round((win[-1]["ts"] - win[0]["ts"]) / 3600.0, 1) if win else 0.0,
        "uptime_seconds_confirmed": int(up),
        "downtime_seconds": int(down),
        "unknown_seconds": int(unknown),
        "uptime_pct": _pct(up, total),
        "uptime_pct_of_covered": _pct(up, up + down) if (up + down) > 0 else None,
        "downtime_pct": _pct(down, total),
        "unknown_pct": _pct(unknown, total),
        "reboots_detected": reboots,
        "host_cpu_avg": _avg([h.get("cpu_percent") for h in hosts]),
        "host_cpu_max": _max([h.get("cpu_percent") for h in hosts]),
        "host_mem_avg": _avg([h.get("mem_percent") for h in hosts]),
        "host_mem_max": _max([h.get("mem_percent") for h in hosts]),
        "host_load1_avg": _avg([(h.get("loadavg") or [None])[0] for h in hosts]),
        "vms": vm_rows,
        "net_in_bytes_total": sum((r["net_in_bytes"] or 0) for r in vm_rows),
        "net_out_bytes_total": sum((r["net_out_bytes"] or 0) for r in vm_rows),
        "costs": _costs_for(
            sum(e.get("amount_usd", 0) or 0 for e in entries),
            sum(e.get("hours", 0) or 0 for e in entries),
            len(entries),
            days,
            costs.get("power_usd_per_day", 0.43),
        ),
    }


def day_key(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def compute_daily_record(samples, date_str, ledger_entries, costs):
    """One calendar day (host-local date) aggregated from raw samples."""
    day_samples = [s for s in samples if day_key(s["ts"]) == date_str]
    up, down, unknown, reboots = _uptime_breakdown(day_samples)
    # A day's unknown also includes time before the first and after the
    # last sample of that day — only for the current (partial) day this
    # is a big number, and the dashboard says so.
    if day_samples:
        day_start = int(time.mktime(time.strptime(date_str, "%Y-%m-%d")))
        day_end = day_start + 86400
        unknown += max(0, day_samples[0]["ts"] - day_start)
        unknown += max(0, min(day_end, int(time.time())) - day_samples[-1]["ts"])
    else:
        up = down = 0.0
        unknown = 86400.0
    total = max(up + down + unknown, 1.0)
    hosts = [s.get("host") or {} for s in day_samples]
    vm_rows = _vm_rows(day_samples)
    day_start = int(time.mktime(time.strptime(date_str, "%Y-%m-%d")))
    entries = _ledger_slice(ledger_entries, day_start, day_start + 86400 - 1)
    return {
        "date": date_str,
        "samples_present": len(day_samples),
        "samples_expected": DAY_SAMPLES,
        "coverage_pct": _pct(len(day_samples), DAY_SAMPLES),
        "uptime_seconds_confirmed": int(up),
        "downtime_seconds": int(down),
        "unknown_seconds": int(unknown),
        "uptime_pct": _pct(up, total),
        "uptime_pct_of_covered": _pct(up, up + down) if (up + down) > 0 else None,
        "downtime_pct": _pct(down, total),
        "unknown_pct": _pct(unknown, total),
        "reboots_detected": reboots,
        "host_cpu_avg": _avg([h.get("cpu_percent") for h in hosts]),
        "host_cpu_max": _max([h.get("cpu_percent") for h in hosts]),
        "host_mem_avg": _avg([h.get("mem_percent") for h in hosts]),
        "host_mem_max": _max([h.get("mem_percent") for h in hosts]),
        "host_load1_avg": _avg([(h.get("loadavg") or [None])[0] for h in hosts]),
        "vms": vm_rows,
        "net_in_bytes_total": sum((r["net_in_bytes"] or 0) for r in vm_rows),
        "net_out_bytes_total": sum((r["net_out_bytes"] or 0) for r in vm_rows),
        "revenue_usd": round(sum(e.get("amount_usd", 0) or 0 for e in entries), 2),
        "hours_sold": round(sum(e.get("hours", 0) or 0 for e in entries), 1),
        "ledger_entries": len(entries),
    }


def aggregate_daily(records, window_seconds, now_ts, costs):
    """Month/year window built from daily records."""
    days = window_seconds // 86400
    start = now_ts - window_seconds
    in_window = [r for r in records if r["date"] >= day_key(start)]
    days_covered = len(in_window)
    up = sum(r["uptime_seconds_confirmed"] for r in in_window)
    down = sum(r["downtime_seconds"] for r in in_window)
    unknown = sum(r["unknown_seconds"] for r in in_window)
    total = max(up + down + unknown, 1.0)
    samples_present = sum(r["samples_present"] for r in in_window)
    vm_map = {}
    for r in in_window:
        for v in r.get("vms") or []:
            slot = vm_map.setdefault(
                v["vmid"], {"vmid": v["vmid"], "name": v["name"], "running": 0,
                            "cpu": [], "mem": [], "net_in": 0, "net_out": 0,
                            "reset": False}
            )
            slot["running"] += v["running_seconds"]
            if v.get("cpu_avg") is not None:
                slot["cpu"].append((v["cpu_avg"], v["running_seconds"] or 1))
            if v.get("mem_avg") is not None:
                slot["mem"].append((v["mem_avg"], v["running_seconds"] or 1))
            slot["net_in"] += v.get("net_in_bytes") or 0
            slot["net_out"] += v.get("net_out_bytes") or 0
            slot["reset"] = slot["reset"] or v.get("counter_reset_noted", False)
    vm_rows = []
    for vmid in sorted(vm_map, key=str):
        s = vm_map[vmid]
        vm_rows.append(
            {
                "vmid": s["vmid"],
                "name": s["name"],
                "running_seconds": s["running"],
                "cpu_avg": _wavg(s["cpu"]),
                "cpu_max": None,  # daily records keep per-day max; max-of-max is in the daily file
                "mem_avg": _wavg(s["mem"]),
                "mem_max": None,
                "net_in_bytes": s["net_in"],
                "net_out_bytes": s["net_out"],
                "counter_reset_noted": s["reset"],
            }
        )
    # cpu_max / mem_max across the window: max of the daily maxima.
    for row in vm_rows:
        row["cpu_max"] = _max(
            [v.get("cpu_max") for r in in_window for v in r.get("vms") or [] if v.get("vmid") == row["vmid"]]
        )
        row["mem_max"] = _max(
            [v.get("mem_max") for r in in_window for v in r.get("vms") or [] if v.get("vmid") == row["vmid"]]
        )
    revenue = round(sum(r["revenue_usd"] for r in in_window), 2)
    hours_sold = round(sum(r["hours_sold"] for r in in_window), 1)
    entries_count = sum(r["ledger_entries"] for r in in_window)
    return {
        "source": "daily records",
        "window_seconds": window_seconds,
        "window_start_ts": start,
        "window_end_ts": now_ts,
        "samples_present": samples_present,
        "samples_expected": max(1, window_seconds // SAMPLE_SECONDS),
        "coverage_pct": _pct(samples_present, max(1, window_seconds // SAMPLE_SECONDS)),
        "history_covers_full_window": days_covered >= days,
        "days_covered": days_covered,
        "days_in_window": days,
        "span_first_ts": None,
        "span_last_ts": None,
        "span_hours": round(days_covered * 24.0, 1),
        "uptime_seconds_confirmed": int(up),
        "downtime_seconds": int(down),
        "unknown_seconds": int(unknown),
        "uptime_pct": _pct(up, total),
        "uptime_pct_of_covered": _pct(up, up + down) if (up + down) > 0 else None,
        "downtime_pct": _pct(down, total),
        "unknown_pct": _pct(unknown, total),
        "reboots_detected": sum(r["reboots_detected"] for r in in_window),
        "host_cpu_avg": _wavg([(r["host_cpu_avg"], r["samples_present"]) for r in in_window]),
        "host_cpu_max": _max([r["host_cpu_max"] for r in in_window]),
        "host_mem_avg": _wavg([(r["host_mem_avg"], r["samples_present"]) for r in in_window]),
        "host_mem_max": _max([r["host_mem_max"] for r in in_window]),
        "host_load1_avg": _wavg([(r["host_load1_avg"], r["samples_present"]) for r in in_window]),
        "vms": vm_rows,
        "net_in_bytes_total": sum(r["net_in_bytes_total"] for r in in_window),
        "net_out_bytes_total": sum(r["net_out_bytes_total"] for r in in_window),
        "costs": _costs_for(
            revenue, hours_sold, entries_count,
            window_seconds / 86400.0, costs.get("power_usd_per_day", 0.43),
        ),
    }


def do_rollup(cfg):
    data_dir = cfg.get("DATA_DIR", "/var/lib/r320-watcher")
    os.makedirs(data_dir, exist_ok=True)

    costs_path = os.path.join(data_dir, "costs.json")
    costs = read_json(costs_path)
    if not costs:
        costs = dict(DEFAULT_COSTS)
        write_json(costs_path, costs)
        print("wrote default costs.json (modeled power figures)")

    # Measured power (V3): once the collector has at least an hour of
    # BMC readings, the window power costs use the measured $/day rate
    # instead of the modeled one. The modeled figures stay the fallback
    # until then, and the basis is recorded in the output so the
    # dashboard can label the window table honestly.
    cost_basis = "modeled"
    energy = read_json(os.path.join(data_dir, "power_energy.json"))
    if isinstance(energy, dict) and (energy.get("measured_hours") or 0) >= 1.0:
        measured_per_day = energy.get("power_usd_per_day")
        if isinstance(measured_per_day, (int, float)) and measured_per_day > 0:
            costs = dict(costs)
            costs["power_usd_per_day"] = measured_per_day
            cost_basis = "measured"
            print(
                "using measured power rate $%.4f/day (avg %.1f W over %.2f h)"
                % (measured_per_day, energy.get("avg_watts"), energy.get("measured_hours"))
            )

    ledger_path = os.path.join(data_dir, "client_ledger.json")
    ledger = read_json(ledger_path)
    if not ledger:
        ledger = {
            "entries": [],
            "note": "No clients yet — no time sold, no payments recorded. "
            "Entries are added on the host (ledger_add.sh) as dated records.",
        }
        write_json(ledger_path, ledger)
        print("wrote empty client_ledger.json (no clients yet)")
    entries = ledger.get("entries", []) if isinstance(ledger, dict) else []

    hist_path = os.path.join(data_dir, "pve_history.jsonl")
    samples = []
    if os.path.isfile(hist_path):
        with open(hist_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    samples.append(json.loads(line))
                except ValueError:
                    continue
    samples.sort(key=lambda s: s.get("ts", 0))
    now_ts = samples[-1]["ts"] if samples else int(time.time())

    # --- Daily records: upsert today (and any day present in history
    # that has no record yet, so backfill happens automatically). ---
    daily_path = os.path.join(data_dir, "rollup_daily.jsonl")
    daily = {}
    if os.path.isfile(daily_path):
        with open(daily_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    daily[rec["date"]] = rec
                except (ValueError, KeyError):
                    continue
    dates_in_history = sorted({day_key(s["ts"]) for s in samples})
    for d in dates_in_history:
        daily[d] = compute_daily_record(samples, d, entries, costs)
    with open(daily_path, "w", encoding="utf-8") as fh:
        for d in sorted(daily)[-730:]:
            fh.write(json.dumps(daily[d]) + "\n")

    windows = {}
    daily_records = [daily[d] for d in sorted(daily)]
    for key, label, seconds, source in WINDOWS:
        if source == "raw":
            w = compute_raw_window(samples, seconds, now_ts, entries, costs)
        else:
            w = aggregate_daily(daily_records, seconds, now_ts, costs)
        w["label"] = label
        windows[key] = w

    total_revenue = round(sum(e.get("amount_usd", 0) or 0 for e in entries), 2)
    total_hours = round(sum(e.get("hours", 0) or 0 for e in entries), 1)
    out = {
        "generated_ts": int(time.time()),
        "generated_from_sample_ts": now_ts,
        "history_first_ts": samples[0]["ts"] if samples else None,
        "history_samples": len(samples),
        "history_days": round((now_ts - samples[0]["ts"]) / 86400.0, 2) if samples else 0.0,
        "daily_records": len(daily),
        "cost_basis": cost_basis,
        "power_usd_per_day": costs.get("power_usd_per_day"),
        "measured_avg_watts": (energy.get("avg_watts") if cost_basis == "measured" else None),
        "measured_since_ts": (energy.get("started_ts") if cost_basis == "measured" else None),
        "windows": windows,
        "ledger_totals": {
            "entries": len(entries),
            "hours_sold": total_hours,
            "revenue_usd": total_revenue,
        },
    }
    write_json(os.path.join(data_dir, "rollups.json"), out)
    print(
        "OK: rollups written (%d samples, %.2f days history, %d daily records) to %s"
        % (len(samples), out["history_days"], len(daily), os.path.join(data_dir, "rollups.json"))
    )
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description="R320 watcher long-horizon rollups")
    parser.add_argument("--config", default=os.path.join(HERE, "config.env"))
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    return do_rollup(cfg)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
