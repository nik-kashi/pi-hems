#!/usr/bin/env python3
"""Device test for planner v2 (Dec 2026): in acMode 2 with outputLimit below the
solar power, does the SolarFlow put the solar surplus into the battery and leave
the battery's own energy alone? The HOLD and SELL_SOLAR modes rely on that.

Waits until solar >= MIN_SOLAR_W for 2 minutes between START and END (local time),
outside a planned CHARGE slot; if that does not happen it exits without touching
the battery. Then it stops hems-executor, runs the phases and starts it again
(also when the test fails; the systemd unit restarts it too).

  prep : if the battery is (nearly) full, discharge at 1.6 kW until SOC <= socSet - 4
  A    : outputLimit = 40 % of solar   -> expect surplus into the battery, no discharge
  B    : outputLimit = 0               -> expect all solar into the battery
  C    : outputLimit = 150 % of solar  -> expect the battery to cover the rest

Samples every 5 s go to /var/lib/hems/solartest-YYYY-MM-DD.csv, the verdict to
/var/lib/hems/solartest-result.txt; that file also stops later scheduled runs.

  solartest.py                 scheduled run
  solartest.py --now [--min-solar W] [--phase-s S]
                               run at once (no result file; to check the mechanics)
"""
import argparse
import csv
import json
import os
import subprocess
import time
from datetime import datetime, timedelta

import devices

START, END = (11, 0), (14, 30)
MIN_SOLAR_W = 150
PHASE_S = 240
OUT_DIR = "/var/lib/hems"
RESULT = os.path.join(OUT_DIR, "solartest-result.txt")
PLAN = "/run/hems/plan.json"
FIELDS = ["time", "phase", "ac_mode", "output_limit", "out_home_w", "solar_w", "bat_charge_w",
          "bat_discharge_w", "grid_to_bat_w", "soc", "p1_grid_w"]


def log(msg):
    print(datetime.now().strftime("%H:%M:%S"), msg, flush=True)


def read():
    r = devices.solarflow_report()
    try:
        g = devices.read_p1()["grid_w"]
    except Exception:
        g = None
    return r["sn"], r["properties"], g


def plan_mode():
    try:
        now = datetime.now().astimezone()
        for s in json.load(open(PLAN))["slots"]:
            t = datetime.fromisoformat(s["start"])
            if t <= now < t + timedelta(minutes=15):
                return s["mode"]
    except (OSError, ValueError, KeyError):
        pass
    return None


def wait_for_sun(min_w, window):
    above = 0
    while True:
        now = datetime.now()
        if window and (now.hour, now.minute) >= END:
            return None
        _, p, _ = read()
        ok = p["solarInputPower"] >= min_w and plan_mode() != "CHARGE" and p.get("socStatus") != 1
        above = above + 1 if ok else 0
        if above >= 4:                                  # 4 readings, 30 s apart
            return p["solarInputPower"]
        time.sleep(30)


def phase(name, sn, props, secs, w):
    log(f"phase {name}: {props}")
    devices.write_solarflow(sn, props)
    rows, t0 = [], time.time()
    while time.time() - t0 < secs:
        time.sleep(5)
        _, p, g = read()
        row = {"time": datetime.now().isoformat(timespec="seconds"), "phase": name,
               "ac_mode": p["acMode"], "output_limit": p["outputLimit"], "out_home_w": p["outputHomePower"],
               "solar_w": p["solarInputPower"], "bat_charge_w": p["outputPackPower"],
               "bat_discharge_w": p["packInputPower"], "grid_to_bat_w": p["gridInputPower"],
               "soc": p["electricLevel"], "p1_grid_w": g}
        w.writerow(row)
        rows.append(row)
    return rows[len(rows) // 3:]                        # skip the ramp


def mean(rows, k):
    return sum(r[k] for r in rows) / max(1, len(rows))


def verdict(name, rows, limit):
    """Judged on the battery flows: the output report can be stale (see devices.ac_out)."""
    s, out = mean(rows, "solar_w"), mean(rows, "out_home_w")
    chg, dis = mean(rows, "bat_charge_w"), mean(rows, "bat_discharge_w")
    if name == "A":
        ok = dis <= 15 and chg >= 0.5 * max(0, s * 0.95 - limit)
        want = "surplus into the battery, no discharge"
    elif name == "B":
        ok = dis <= 15 and chg >= 0.8 * s
        want = "all solar into the battery"
    else:
        ok = dis >= 30 and s * 0.95 + dis >= 0.8 * limit
        want = "battery covers the part above solar"
    return (f"{name}: outputLimit {limit} W | solar {s:.0f} W, to house {out:.0f} W, "
            f"battery +{chg:.0f} / -{dis:.0f} W -> {'PASS' if ok else 'FAIL'} ({want})"), ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--min-solar", type=float, default=MIN_SOLAR_W)
    ap.add_argument("--phase-s", type=int, default=PHASE_S)
    a = ap.parse_args()
    if not a.now and os.path.exists(RESULT):
        log(f"already done: {RESULT}")
        return
    solar = wait_for_sun(a.min_solar, window=not a.now)
    if solar is None:
        log(f"not enough sun (< {a.min_solar:.0f} W) before {END[0]}:{END[1]:02d}; battery untouched")
        return

    log(f"solar {solar} W -> test starts; stopping hems-executor")
    subprocess.run(["systemctl", "stop", "hems-executor"], check=True)
    path = os.path.join(OUT_DIR, f"solartest-{datetime.now():%Y-%m-%d}.csv")
    lines, oks = [], []
    try:
        sn, p, _ = read()
        devices.write_solarflow(sn, {"smartMode": 1})
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, FIELDS)
            if f.tell() == 0:
                w.writeheader()
            max_soc = p["socSet"] / 10
            t0 = time.time()
            while p["electricLevel"] > max_soc - 4 and time.time() - t0 < 20 * 60:
                phase("prep", sn, {"acMode": 2, "inputLimit": 0, "outputLimit": 1600}, 60, w)
                _, p, _ = read()
            for name, frac in (("A", 0.4), ("B", 0.0), ("C", 1.5)):
                _, p, _ = read()
                s = p["solarInputPower"]
                limit = 0 if frac == 0 else int(max(30, s * frac + (100 if frac > 1 else 0)))
                rows = phase(name, sn, {"acMode": 2, "inputLimit": 0, "outputLimit": limit}, a.phase_s, w)
                line, ok = verdict(name, rows, limit)
                log(line)
                lines.append(line)
                oks.append(ok)
    finally:
        try:
            sn, _, _ = read()
            devices.write_solarflow(sn, {"acMode": 1, "inputLimit": 0, "outputLimit": 0})
        finally:
            subprocess.run(["systemctl", "start", "hems-executor"])
            log("hems-executor started again")
    text = (f"{datetime.now():%Y-%m-%d %H:%M} SolarFlow acMode 2 test, samples in {path}\n"
            + "\n".join(lines) + f"\nOVERALL: {'PASS' if all(oks) else 'CHECK'}\n")
    print(text, flush=True)
    if not a.now and len(oks) == 3:
        with open(RESULT, "w") as f:
            f.write(text)


if __name__ == "__main__":
    main()
