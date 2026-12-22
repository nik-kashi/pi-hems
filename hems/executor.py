#!/usr/bin/env python3
"""HEMS executor: turns the planner's current slot into SolarFlow commands.

Modes -> device properties (always with smartMode=1, so nothing is written
to the device's flash):
  CHARGE     acMode=1 (AC input), inputLimit=planned W, outputLimit=0
  planner v1:
  BYPASS     acMode=1, inputLimit=0, outputLimit=0   (solar still charges)
  DISCHARGE  acMode=2 (AC output), inputLimit=0, outputLimit=follows load
  planner v2 (outputLimit always follows the house load, from the P1 meter):
  HOLD       battery idle. With sun: acMode=2, outputLimit = min(solar, house),
             so solar feeds the house and only the surplus charges the battery.
             Without sun: as BYPASS.
  SELF       zero-export load follower up to DISCHARGE_MAX_W (battery + solar)
  SELL_SOLAR outputLimit = min(solar, house + planned export): solar goes to
             the house and the grid, the battery does not discharge
  EXPORT     outputLimit = min(DISCHARGE_MAX_W, house + planned export)
  A slot with an export price <= 0 never exports: SELL_SOLAR acts as HOLD,
  EXPORT as SELF.

DISCHARGE while net metering lasts (slot "export": true): outputLimit = planned
W, whatever the house uses; the rest is exported (worth the all-in price).
No P1 data is needed for that: discharging only lowers the phase current.

DISCHARGE after that is a zero-export load follower on the P1 total:
  house  = grid_now + device_output_now      (independent of command lag)
  output = clamp(house - TARGET_GRID_W, 0, planned W)
After each change the loop waits WRITE_MIN_INTERVAL_S (device ramp + P1
delay) before correcting again; changes smaller than DEADBAND_W are skipped.
A new plan mode applies its target at once, starting from the output that is
commanded now (no dip to 0 W between two output modes).

Safety:
  - plan missing/stale        -> BYPASS
  - P1 data stale (no answer, or its messageId has not moved for P1_STALE_S:
    a frozen meter keeps answering with its last reading)
                              -> no zero-export discharge (output 0)
  - CHARGE is limited to the spare capacity on the battery's phase, and
    stops without P1 data (guard.py)
  - SIGTERM / exit            -> BYPASS
With EXECUTOR_DRY_RUN=True nothing is sent; commands are only logged.
"""
import json
import os
import signal
import sys
import time
from datetime import datetime

import config as C
import devices
from guard import ChargeGuard

PLAN_FILE = "/run/hems/plan.json"
STATE_FILE = "/run/hems/executor.json"


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def current_slot():
    """(mode, planned_w, reason, export, export_price) for now; BYPASS if no valid plan.
    export_price is None for planner v1 plans."""
    try:
        with open(PLAN_FILE) as f:
            plan = json.load(f)
    except Exception:
        return "BYPASS", 0, "no plan", False, None
    created = datetime.fromisoformat(plan["created"])
    if time.time() - created.timestamp() > C.PLAN_STALE_S:
        return "BYPASS", 0, "plan stale", False, None
    now = datetime.now().astimezone()
    for s in plan["slots"]:
        start = datetime.fromisoformat(s["start"])
        if start.timestamp() <= now.timestamp() < start.timestamp() + C.SLOT_MIN * 60:
            return (s["mode"], s["power_w"], plan.get("planner", "v1"), bool(s.get("export")),
                    s.get("export_price"))
    return "BYPASS", 0, "slot not in plan", False, None


class Executor:
    def __init__(self):
        self.dry = C.EXECUTOR_DRY_RUN
        self.sn = None
        self.sent = {}            # last values we commanded
        self.last_write = 0.0
        self.mode = None
        self.out_cmd = 0          # our own running output setpoint
        self.solar_feed = False   # HOLD: solar high enough to feed the house (hysteresis)
        self.guard = ChargeGuard()
        self.p1_msg = None        # last P1 messageId and when it last changed
        self.p1_new = 0.0

    # -- device io ----------------------------------------------------------
    def send(self, props, why):
        changed = {k: v for k, v in props.items() if self.sent.get(k) != v}
        if not changed:
            return
        tag = "DRY-RUN" if self.dry else "WRITE"
        log(f"{tag} {changed}  ({why})")
        if not self.dry:
            try:
                rsp = devices.write_solarflow(self.sn, changed)
                if isinstance(rsp, dict) and rsp.get("success") is False:
                    log(f"write rejected: {rsp}")
                    return
            except Exception as e:
                log(f"write failed: {e}")
                return
        self.sent.update(changed)
        self.last_write = time.time()

    # -- one control step ---------------------------------------------------
    def step(self):
        rep = devices.solarflow_report()
        p = rep["properties"]
        self.sn = rep["sn"]

        # device reboot restores flash values -> re-assert smartMode
        if p.get("smartMode") != 1 and not self.dry:
            self.sent.clear()      # limits were reset too, send everything again
        self.send({"smartMode": 1}, "no flash writes")

        try:
            p1 = devices.read_p1()
        except Exception:
            p1 = None
        p1_ok = self.p1_fresh(time.time(), p1)

        self.guard.observe(time.time(), p1["phases_w"][C.BATTERY_PHASE] if p1 else None,
                           p1["msg"] if p1 else None, p["gridInputPower"], devices.ac_out(p))

        mode, planned_w, why, export, x = current_slot()
        if mode != self.mode:
            log(f"mode {self.mode} -> {mode} ({why}, planned {planned_w} W, SOC {p['electricLevel']}%"
                + (f", export price {x:.3f}" if x is not None else "") + ")")
            self.mode = mode
            # the settle time is for load corrections: a new mode acts at once,
            # from the output commanded now (no dip to 0 W between output modes)
            self.out_cmd = int(self.sent.get("outputLimit", 0)) if self.sent.get("acMode") == 2 else 0
            self.last_write = 0.0

        # planner v2: never export when the export price is not positive
        if x is not None and x <= 0:
            mode = {"SELL_SOLAR": "HOLD", "EXPORT": "SELF"}.get(mode, mode)
        solar = p["solarInputPower"]
        solar_ac = solar * C.SOLAR_AC_FRAC
        out_now = devices.ac_out(p)
        house = p1["grid_w"] + out_now if p1_ok else None   # house load, lag-independent

        if mode == "HOLD":
            if solar >= C.HOLD_SOLAR_ON_W:
                self.solar_feed = True
            elif solar < C.HOLD_SOLAR_OFF_W:
                self.solar_feed = False
            if self.solar_feed and house is not None:
                self.follow(max(0, min(solar_ac, house - C.TARGET_GRID_W, C.DISCHARGE_MAX_W)),
                            f"hold: solar {solar} W to the house ({house} W)")
            else:
                self.out_cmd = 0
                self.send({"acMode": 1, "inputLimit": 0, "outputLimit": 0},
                          "hold" + ("" if self.solar_feed else ": no sun") + ("" if p1_ok else ", P1 stale"))

        elif mode == "SELF":
            if house is None:
                self.out_cmd = 0
                self.send({"acMode": 2, "inputLimit": 0, "outputLimit": 0}, "P1 stale -> no discharge")
            else:
                self.follow(max(0, min(C.DISCHARGE_MAX_W, house - C.TARGET_GRID_W)),
                            f"self-use: grid {p1['grid_w']} W, out {out_now} W")

        elif mode == "SELL_SOLAR":
            want = planned_w if house is None else house + planned_w
            self.follow(max(0, min(solar_ac, want, C.DISCHARGE_MAX_W)),
                        f"sell solar: {solar} W, planned export {planned_w} W")

        elif mode == "EXPORT":
            want = planned_w if house is None else house + planned_w
            self.follow(max(0, min(C.DISCHARGE_MAX_W, want)),
                        f"export {planned_w} W at {x if x is not None else '?'} EUR/kWh, grid {p1['grid_w'] if p1 else '?'} W")

        elif mode == "CHARGE":
            limit = min(planned_w, C.CHARGE_MAX_W)
            limit, gwhy = self.guard.allow(time.time(), limit)
            why = gwhy if gwhy != "plan" else why
            self.send({"acMode": 1, "outputLimit": 0, "inputLimit": int(limit)}, why)

        elif mode == "DISCHARGE":                         # planner v1
            cap = min(planned_w, C.DISCHARGE_MAX_W)
            if export:
                self.out_cmd = int(cap)
                self.send({"acMode": 2, "inputLimit": 0, "outputLimit": self.out_cmd},
                          f"export allowed (saldering), grid {p1['grid_w'] if p1 else '?'} W")
            elif house is None:
                self.out_cmd = 0
                self.send({"acMode": 2, "inputLimit": 0, "outputLimit": 0}, "P1 stale -> no discharge")
            else:
                self.follow(max(0, min(cap, house - C.TARGET_GRID_W)), f"grid {p1['grid_w']} W, out {out_now} W")

        else:  # BYPASS
            self.send({"acMode": 1, "inputLimit": 0, "outputLimit": 0}, why)

        self.publish(mode, planned_w, p, p1, export)

    def p1_fresh(self, now, p1):
        """True if the P1 meter answered and its messageId moved within P1_STALE_S.
        A meter without messageId counts as fresh whenever it answers."""
        if p1 is None:
            return False
        if p1.get("msg") is None or p1["msg"] != self.p1_msg:
            self.p1_msg, self.p1_new = p1.get("msg"), now
        return now - self.p1_new < C.P1_STALE_S

    def follow(self, target, why):
        """acMode 2 with outputLimit moving to target. After each change wait until
        the device has ramped and the (slower) P1 has caught up before correcting
        again (correcting sooner reacts to stale data and makes the output
        oscillate); changes smaller than DEADBAND_W are skipped."""
        settled = time.time() - self.last_write >= C.WRITE_MIN_INTERVAL_S
        if settled and abs(int(target) - self.out_cmd) >= C.DEADBAND_W:
            self.out_cmd = int(target)
        self.send({"acMode": 2, "inputLimit": 0, "outputLimit": self.out_cmd}, why)

    def publish(self, mode, planned_w, p, p1, export=False):
        state = {
            "ts": time.time(), "dry_run": self.dry, "mode": mode, "planned_w": planned_w,
            "export": export,
            "commanded": self.sent, "device": {"acMode": p["acMode"], "inputLimit": p["inputLimit"],
                                               "outputLimit": p["outputLimit"], "smartMode": p.get("smartMode")},
            "grid_w": p1["grid_w"] if p1 else None,
        }
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)

    def safe_stop(self, *_):
        log("stopping -> BYPASS")
        try:
            if self.sn:
                self.send({"acMode": 1, "inputLimit": 0, "outputLimit": 0}, "shutdown")
        finally:
            sys.exit(0)


def main():
    ex = Executor()
    signal.signal(signal.SIGTERM, ex.safe_stop)
    signal.signal(signal.SIGINT, ex.safe_stop)
    log(f"executor started ({'DRY-RUN' if ex.dry else 'LIVE'})")
    while True:
        t0 = time.monotonic()
        try:
            ex.step()
        except Exception as e:
            log(f"step failed: {e}")
        time.sleep(max(0, C.EXEC_INTERVAL_S - (time.monotonic() - t0)))


if __name__ == "__main__":
    main()
