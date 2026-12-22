#!/usr/bin/env python3
"""HEMS executor: turns the planner's current slot into SolarFlow commands.

Modes -> device properties (always with smartMode=1, so nothing is written
to the device's flash). The output modes follow the house load from the P1
meter:
  CHARGE     acMode=1 (AC input), inputLimit=planned W, outputLimit=0
  HOLD       battery idle. With sun: acMode=2, outputLimit = min(solar, house),
             so solar feeds the house and only the surplus charges the battery.
             Without sun: acMode=1, both limits 0.
  SELF       zero-export load follower up to DISCHARGE_MAX_W (battery + solar)
  SELL_SOLAR outputLimit = min(solar, house + planned export): solar goes to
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

Battery full (SOC at the device's socSet) in HOLD, SELL_SOLAR and SELF: the
device cannot store more solar and curtails it, so its solar reading only
shows what is used, not what the panels could give. The output then goes up
in FULL_STEP_W steps while the battery does not discharge, and down by what
the battery gives as soon as it does; the next step up waits FULL_RETRY_S.
So the surplus is exported (up to DISCHARGE_MAX_W) when the export price is
above 0; otherwise solar only covers the house.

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
    """(mode, planned_w, reason, export_price) for now; BYPASS if no valid plan."""
    try:
        with open(PLAN_FILE) as f:
            plan = json.load(f)
    except Exception:
        return "BYPASS", 0, "no plan", None
    created = datetime.fromisoformat(plan["created"])
    if time.time() - created.timestamp() > C.PLAN_STALE_S:
        return "BYPASS", 0, "plan stale", None
    now = datetime.now().astimezone()
    for s in plan["slots"]:
        start = datetime.fromisoformat(s["start"])
        if start.timestamp() <= now.timestamp() < start.timestamp() + C.SLOT_MIN * 60:
            return s["mode"], s["power_w"], "plan", s.get("export_price")
    return "BYPASS", 0, "slot not in plan", None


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
        self.solar_feed = False   # HOLD: solar high enough to feed the house (hysteresis)
        self.full_wait = 0.0      # battery full: no step up before this time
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

        mode, planned_w, why, x = current_slot()
        if mode != self.mode:
            log(f"mode {self.mode} -> {mode} ({why}, planned {planned_w} W, SOC {p['electricLevel']}%"
                + (f", export price {x:.3f}" if x is not None else "") + ")")
            self.mode = mode
            # the settle time is for load corrections: a new mode acts at once,
            # from the output commanded now (no dip to 0 W between output modes)
            self.out_cmd = int(self.sent.get("outputLimit", 0)) if self.sent.get("acMode") == 2 else 0
            self.last_write = 0.0
            self.full_wait = 0.0

        # never export when the export price is not positive
        export_ok = x is not None and x > 0
        if x is not None and x <= 0:
            mode = {"SELL_SOLAR": "HOLD", "EXPORT": "SELF"}.get(mode, mode)
        solar = p["solarInputPower"]
        solar_ac = solar * C.SOLAR_AC_FRAC
        out_now = devices.ac_out(p)
        house = p1["grid_w"] + out_now if p1_ok else None   # house load, lag-independent
        full = battery_full(p)

        if mode == "HOLD":
            if solar >= C.HOLD_SOLAR_ON_W:
                self.solar_feed = True
            elif solar < C.HOLD_SOLAR_OFF_W:
                self.solar_feed = False
            if self.solar_feed and house is not None and full:
                self.surplus(p, 0, C.DISCHARGE_MAX_W if export_ok else house - C.TARGET_GRID_W,
                             f"hold, battery full: solar {solar} W out, house {house} W")
            elif self.solar_feed and house is not None:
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
                need = max(0, min(C.DISCHARGE_MAX_W, house - C.TARGET_GRID_W))
                if full and export_ok:
                    self.surplus(p, need, C.DISCHARGE_MAX_W,
                                 f"self-use, battery full: house {house} W, solar {solar} W")
                else:
                    self.follow(need, f"self-use: grid {p1['grid_w']} W, out {out_now} W")

        elif mode == "SELL_SOLAR":
            if full:
                self.surplus(p, 0, C.DISCHARGE_MAX_W, f"sell solar, battery full: solar {solar} W out")
            else:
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

    def surplus(self, p, need, cap, why):
        """Battery full: the device curtails the solar it cannot store, so the
        solar reading does not show what is left. From `need` (what the mode
        itself sends out) step the output up towards `cap` while the battery does
        not discharge, and down by what it gives as soon as it does."""
        now = time.time()
        given = p["packInputPower"]
        target = self.out_cmd
        if given > C.FULL_DISCHARGE_W and self.out_cmd > need:    # above the solar: the battery fills in
            target = self.out_cmd - given - C.FULL_MARGIN_W
            self.full_wait = now + C.FULL_RETRY_S
        elif given <= C.FULL_DISCHARGE_W and now >= self.full_wait:
            target = self.out_cmd + C.FULL_STEP_W
        self.follow(max(0, min(cap, max(need, target))), why)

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
