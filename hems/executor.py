#!/usr/bin/env python3
"""HEMS executor: turns the planner's current slot into SolarFlow commands.

Modes -> device properties (always with smartMode=1, so nothing is written
to the device's flash). The output modes follow the house load from the P1
meter:
  CHARGE     acMode=1 (AC input), inputLimit=planned W, outputLimit=0
  HOLD       battery idle. With sun: acMode=2, the output follows the solar
             up to the house load (see Solar following), so all solar goes to
             the house and only a surplus above the house load charges the
             battery. Without sun: acMode=1, both limits 0.
  SELF       zero-export load follower up to DISCHARGE_MAX_W (battery + solar)
  SELL_SOLAR as HOLD, up to the house load + the planned export: solar goes to
             the house and the grid, the battery does not discharge
  EXPORT     outputLimit = min(DISCHARGE_MAX_W, house + planned export)
  BYPASS     no valid plan, or stopping: acMode=1, both limits 0 (solar still
             charges the battery)
A slot with an export price <= 0 never exports: SELL_SOLAR acts as HOLD,
EXPORT as SELF.

Load following: house = grid_now + device_output_now (independent of command
lag). After each change the loop waits WRITE_MIN_INTERVAL_S (device ramp + P1
delay) before correcting again; changes smaller than DEADBAND_W are skipped.
A new plan mode applies its target at once, starting from the output that is
commanded now (no dip to 0 W between two output modes).

Solar following (HOLD and SELL_SOLAR with sun, SELF with a full battery): the
output should be what the panels give, so that the battery neither charges nor
discharges. The solar reading cannot show that: whenever the battery takes
nothing (full, or for some seconds after each change of the output, seen on
2026-12-24) the device holds the panels back to the output, and the reading is
just the output. Steering by it (90 % of the reading until 2026-12-24) made the
output slide down while the battery kept starting and stopping to charge. So
the battery's own power steers the output:
  battery gives power  -> the output is above the solar: down by that much
  battery takes power  -> below the solar: up by that much, up to the mode's
                          cap (above it the battery stores the surplus)
  neither              -> the panels may give more: try SOLAR_STEP_W up. A try
                          the panels covered doubles the next step (up to
                          SOLAR_STEP_MAX_W); one the battery had to fill in
                          doubles the wait before the next (SOLAR_TRY_S up to
                          SOLAR_TRY_MAX_S)
A full battery (SOC at the device's socSet) cannot store a surplus: HOLD and
SELL_SOLAR then export it (up to DISCHARGE_MAX_W) when the export price is
above 0, and SELF does the same above the house load. HOLD feeds solar from
SOLAR_ON_W until below SOLAR_OFF_W, switching at most every SOLAR_SWITCH_S. A
full battery takes no solar in acMode 1, so its reading stays 0: feeding then
also starts when the plan forecasts SOLAR_ON_W of solar for the slot.

The device shows each command in its report about 2 s later. If it shows other
values for acMode / inputLimit / outputLimit than were sent RESEND_S or more
ago, the command is sent again (a lost write, or the Zendure app changed it),
with the wait doubling up to RESEND_MAX_S while it keeps differing. CHARGE and
HOLD at night never change their command, so they would never resend it.

Safety:
  - plan missing/stale        -> BYPASS
  - P1 data stale (no answer, or its messageId has not moved for P1_STALE_S:
    a frozen meter keeps answering with its last reading)
                              -> no load-following discharge (output 0)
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
LIMITS = ("acMode", "inputLimit", "outputLimit")


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def current_slot():
    """(mode, planned_w, reason, export_price, solar forecast W) for now;
    BYPASS if no valid plan."""
    try:
        with open(PLAN_FILE) as f:
            plan = json.load(f)
    except Exception:
        return "BYPASS", 0, "no plan", None, 0
    created = datetime.fromisoformat(plan["created"])
    if time.time() - created.timestamp() > C.PLAN_STALE_S:
        return "BYPASS", 0, "plan stale", None, 0
    now = datetime.now().astimezone()
    for s in plan["slots"]:
        start = datetime.fromisoformat(s["start"])
        if start.timestamp() <= now.timestamp() < start.timestamp() + C.SLOT_MIN * 60:
            return s["mode"], s["power_w"], "plan", s.get("export_price"), s.get("solar_w", 0)
    return "BYPASS", 0, "slot not in plan", None, 0


def battery_full(p):
    """SOC at the charge limit set in the Zendure app (socSet, in 0.1 %)."""
    try:
        return p["electricLevel"] >= p["socSet"] / 10
    except (KeyError, TypeError):
        return False


class Executor:
    def __init__(self):
        self.dry = C.EXECUTOR_DRY_RUN
        self.sn = None
        self.sent = {}            # last values we commanded
        self.sent_at = {}         # ... and when each was written
        self.last_write = 0.0
        self.mode = None
        self.out_cmd = 0          # our own running output setpoint
        self.solar_feed = False   # HOLD: feeding solar to the house ...
        self.feed_switched = 0.0  # ... switched on or off at this time
        self.try_at = 0.0         # solar following: no try up before this time
        self.try_wait = C.SOLAR_TRY_S
        self.try_step = C.SOLAR_STEP_W
        self.tried = False        # the last change of the output was a try up
        self.differ_n = 0         # steps in a row in which the device showed other values
        self.resend_wait = C.RESEND_S
        self.guard = ChargeGuard()
        self.p1_msg = None        # last P1 messageId and when it last changed
        self.p1_new = 0.0

    # -- device io ----------------------------------------------------------
    def send(self, props, why, force=False):
        changed = dict(props) if force else {k: v for k, v in props.items() if self.sent.get(k) != v}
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
        now = time.time()
        self.sent.update(changed)
        self.sent_at.update(dict.fromkeys(changed, now))
        self.last_write = now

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

        mode, planned_w, why, x, solar_fc = current_slot()
        if mode != self.mode:
            log(f"mode {self.mode} -> {mode} ({why}, planned {planned_w} W, SOC {p['electricLevel']}%"
                + (f", export price {x:.3f}" if x is not None else "") + ")")
            self.mode = mode
            # the settle time is for load corrections: a new mode acts at once,
            # from the output commanded now (no dip to 0 W between output modes)
            self.out_cmd = int(self.sent.get("outputLimit", 0)) if self.sent.get("acMode") == 2 else 0
            self.last_write = 0.0
            self.try_at, self.try_wait, self.try_step, self.tried = 0.0, C.SOLAR_TRY_S, C.SOLAR_STEP_W, False

        # never export when the export price is not positive
        export_ok = x is not None and x > 0
        if x is not None and x <= 0:
            mode = {"SELL_SOLAR": "HOLD", "EXPORT": "SELF"}.get(mode, mode)
        solar = p["solarInputPower"]
        out_now = devices.ac_out(p)
        house = p1["grid_w"] + out_now if p1_ok else None   # house load, lag-independent
        full = battery_full(p)
        bat = f"battery {p['outputPackPower'] - p['packInputPower']:+d} W"     # + = charging

        if mode == "HOLD":
            if self.sun(solar, full, solar_fc) and house is not None:
                self.solar_follow(p, 0, C.DISCHARGE_MAX_W if full and export_ok else house - C.TARGET_GRID_W,
                                  f"hold{', battery full' if full else ''}: solar {solar} W, {bat}, house {house} W")
            else:
                self.out_cmd = 0
                self.send({"acMode": 1, "inputLimit": 0, "outputLimit": 0},
                          "hold" + ("" if self.solar_feed else ": no sun") + ("" if p1_ok else ", P1 stale"))

        elif mode == "SELF":
            if house is None:
                self.out_cmd = 0
                self.send({"acMode": 2, "inputLimit": 0, "outputLimit": 0}, "P1 stale -> no discharge")
            else:
                need = max(0, min(C.DISCHARGE_MAX_W, house - C.TARGET_GRID_W))
                if full and export_ok:
                    self.solar_follow(p, need, C.DISCHARGE_MAX_W,
                                      f"self-use, battery full: house {house} W, solar {solar} W, {bat}")
                else:
                    self.follow(need, f"self-use: grid {p1['grid_w']} W, out {out_now} W")

        elif mode == "SELL_SOLAR":
            want = planned_w if house is None else house + planned_w
            self.solar_follow(p, 0, C.DISCHARGE_MAX_W if full else min(C.DISCHARGE_MAX_W, want),
                              f"sell solar{', battery full' if full else ''}: solar {solar} W, {bat}, "
                              f"planned export {planned_w} W")

        elif mode == "EXPORT":
            want = planned_w if house is None else house + planned_w
            self.follow(max(0, min(C.DISCHARGE_MAX_W, want)),
                        f"export {planned_w} W at {x if x is not None else '?'} EUR/kWh, grid {p1['grid_w'] if p1 else '?'} W")

        elif mode == "CHARGE":
            limit = min(planned_w, C.CHARGE_MAX_W)
            limit, gwhy = self.guard.allow(time.time(), limit)
            why = gwhy if gwhy != "plan" else why
            self.send({"acMode": 1, "outputLimit": 0, "inputLimit": int(limit)}, why)

        else:  # BYPASS
            self.send({"acMode": 1, "inputLimit": 0, "outputLimit": 0}, why)

        self.reconcile(p)
        self.publish(mode, planned_w, p, p1, full)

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

    def sun(self, solar, full, solar_fc):
        """HOLD: feed solar to the house? From SOLAR_ON_W until below SOLAR_OFF_W,
        switching at most every SOLAR_SWITCH_S (no on/off at dawn and dusk). A full
        battery takes no solar in acMode 1, so the reading stays 0: then the
        slot's solar forecast decides when to start."""
        now = time.time()
        if now - self.feed_switched >= C.SOLAR_SWITCH_S:
            if self.solar_feed and solar < C.SOLAR_OFF_W:
                self.solar_feed, self.feed_switched = False, now
            elif not self.solar_feed and (solar >= C.SOLAR_ON_W or (full and (solar_fc or 0) >= C.SOLAR_ON_W)):
                self.solar_feed, self.feed_switched = True, now
        return self.solar_feed

    def solar_follow(self, p, need, cap, why):
        """acMode 2 with the output at what the panels give, the battery idle (see
        Solar following in the module doc). need: the least the mode sends out
        (SELF: the house load); cap: the most (above it the battery stores)."""
        now = time.time()
        if now - self.last_write < C.WRITE_MIN_INTERVAL_S:       # the last change has not settled
            self.follow(self.out_cmd, why)
            return
        given, taken = p["packInputPower"], p["outputPackPower"]
        out_now = devices.ac_out(p)
        tried, self.tried = self.tried, False
        target, trying = self.out_cmd, False
        if p["acMode"] != 2:
            # from acMode 1: all solar went into the battery, so the reading is all of it
            target = p["solarInputPower"] * C.ETA_SOLAR_AC - C.SOLAR_MARGIN_W
        elif self.out_cmd > need and (given > C.SOLAR_BAT_W or self.out_cmd - out_now >= C.DEADBAND_W):
            # above the solar: the battery fills in (an empty one cannot: the output falls short)
            target = min(self.out_cmd - given * C.ETA_DISCHARGE, out_now) - C.SOLAR_MARGIN_W
            if tried:
                self.try_step = C.SOLAR_STEP_W
                self.try_wait = min(2 * self.try_wait, C.SOLAR_TRY_MAX_S)
            self.try_at = now + self.try_wait
        elif taken > C.SOLAR_BAT_W and self.out_cmd < cap:
            # below the solar: the battery takes the rest
            target = self.out_cmd + taken * C.ETA_SOLAR_AC
            self.try_step, self.try_wait = C.SOLAR_STEP_W, C.SOLAR_TRY_S
        elif tried or now >= self.try_at:
            # neither: the panels may give more than the reading shows
            if tried:
                self.try_step = min(2 * self.try_step, C.SOLAR_STEP_MAX_W)
                self.try_wait = C.SOLAR_TRY_S
            target, trying = self.out_cmd + self.try_step, True
            self.try_at = now + self.try_wait
        target = int(max(0, min(cap, max(need, target))))
        self.tried = trying and target - self.out_cmd >= C.DEADBAND_W
        self.follow(target, why)

    def reconcile(self, p):
        """Send a command again when the device shows other values (see the module doc)."""
        if self.dry or p.get("socStatus") == 1:     # SOC calibration ignores local limits
            return
        now = time.time()
        differ = [k for k in LIMITS if k in self.sent and p.get(k) != self.sent[k]]
        self.differ_n = self.differ_n + 1 if differ else 0
        if not differ:
            self.resend_wait = C.RESEND_S
            return
        due = [k for k in differ if now - self.sent_at.get(k, 0) >= self.resend_wait]
        if due and self.differ_n >= 2:           # seen twice in a row: not a one-off report
            log(f"device shows {({k: p.get(k) for k in due})}, sent {({k: self.sent[k] for k in due})}")
            self.send({k: self.sent[k] for k in due}, "sending again", force=True)
            self.resend_wait = min(2 * self.resend_wait, C.RESEND_MAX_S)

    def publish(self, mode, planned_w, p, p1, full=False):
        state = {
            "ts": time.time(), "dry_run": self.dry, "mode": mode, "planned_w": planned_w,
            "battery_full": full,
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
