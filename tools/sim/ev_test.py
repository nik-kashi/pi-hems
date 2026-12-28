"""EV smart charging: full-car detection and decide() (no charger, no files).

A car that takes no power for EV_FULL_MIN while current is offered is full:
the session is done (0 A). A short pause, or 0 A outside the planned slots,
must not count; the kiosk's skip still offers it current. The target ends every
session, also a skipped one.
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../hems"))
import config as C
import ev


class NoCharger:
    def read(self): raise OSError("no charger in this test")


ev.Charger = NoCharger
ev.log = lambda msg: None

T0 = datetime(2026, 12, 23, 1, 0).astimezone()
SESSION = {"start": T0.isoformat(timespec="seconds"), "start_wh": 1_000_000.0}
PRICE = {T0 + timedelta(minutes=15 * i): 0.20 + 0.01 * (i % 8) for i in range(96)}


def live(mode3="C2", power_w=10500, max_a=16.0, kwh=10.0):
    return {"mode3": mode3, "power_w": power_w, "max_a": max_a, "energy_wh": SESSION["start_wh"] + kwh * 1000}


def watch(ctl, samples, step_s=2):
    """Feed (seconds, live, sent_amps) runs to car_full; returns the result after each run."""
    t, out = 0.0, []
    for secs, lv, sent in samples:
        ctl.sent = sent
        for _ in range(int(secs / step_s)):
            r = ctl.car_full(lv, SESSION, t)
            t += step_s
        out.append(r)
    return out


checks = []
def check(name, cond, info=""):
    checks.append(bool(cond))
    print(f"{'ok  ' if cond else 'FAIL'} {name:62} {info}")


ctl = ev.Controller()
r = watch(ctl, [(3600, live(), 16)])
check("charging car: not full", r == [False], r)

ctl = ev.Controller()
r = watch(ctl, [(C.EV_FULL_MIN * 60 - 60, live("B2", 0), 16), (120, live("B2", 0), 16)])
check(f"B2 at 16 A: full after {C.EV_FULL_MIN} min, not before", r == [False, True], r)

ctl = ev.Controller()
r = watch(ctl, [(300, live("B2", 0), 16), (60, live(), 16), (C.EV_FULL_MIN * 60 - 120, live("B2", 0), 16)])
check("a 5 min pause, then charging again: not full", r == [False, False, False], r)

ctl = ev.Controller()
r = watch(ctl, [(3 * 3600, live("B1", 0, 0.0), 0)])
check("0 A outside the planned slots (B1) for 3 h: not full", r == [False], r)

ctl = ev.Controller()
r = watch(ctl, [(C.EV_FULL_MIN * 60 + 60, live("B2", 0, 8.0), 8)])
check("guard lowered the current to 8 A, car takes nothing: full", r == [True], r)

ctl = ev.Controller()
r = watch(ctl, [(C.EV_FULL_MIN * 60 + 60, live("B2", 0), 16), (3600, live("B1", 0, 0.0), 0)])
check("once full, it stays full for the session (at 0 A)", r == [True, True], r)
ctl.car_full(live("A", 0, 0.0), None, 0)
check("unplugged: forgotten", ctl.full is None and ctl.idle_since is None)

now = T0 + timedelta(hours=1)
amps, st = ev.decide(now, live("B2", 0), SESSION, None, PRICE, 10500, 40, full=True)
check("decide, car full: 0 A, mode done", amps == 0 and st["mode"] == "done" and st.get("full"), st["why"])
amps, st = ev.decide(now, live("B2", 0), SESSION, {"session": SESSION["start"]}, PRICE, 10500, 40, full=True)
check("decide, car full but skipped from the kiosk: current offered", amps == C.EV_MAX_A and st["mode"] == "normal", st["why"])
amps, st = ev.decide(now, live(kwh=40.0), SESSION, None, PRICE, 10500, 40)
check("decide, target reached: done, not marked full", amps == 0 and st["mode"] == "done" and not st.get("full"), st["why"])
amps, st = ev.decide(now, live(kwh=10.0), SESSION, None, PRICE, 10500, 40)
check("decide, 30 kWh to go: smart, slots planned", st["mode"] == "smart" and len(st["slots"]) == 12, f"{amps} A, {len(st['slots'])} slots")
SKIP = {"session": SESSION["start"]}
amps, st = ev.decide(now, live(kwh=10.0), SESSION, SKIP, PRICE, 10500, 40)
check("skipped, 30 kWh to go: charging at once", amps == C.EV_MAX_A and st["mode"] == "normal", st["why"])
amps, st = ev.decide(now, live(kwh=39.96), SESSION, SKIP, PRICE, 10500, 40)
check("skipped, target reached: stops", amps == 0 and st["mode"] == "done", st["why"])
amps, st = ev.decide(now, live("B1", 0, 0.0, kwh=39.96), SESSION, SKIP, PRICE, 10500, 50)
check("skipped, target raised afterwards: goes on", amps == C.EV_MAX_A and st["mode"] == "normal", f"{st['need_kwh']} kWh to go")
amps, st = ev.decide(now, live(kwh=32.0), SESSION, SKIP, PRICE, 10500, 30)
check("skipped, target set below what is in: stops", amps == 0 and st["mode"] == "done", st["why"])
late = T0 + timedelta(hours=C.EV_WINDOW_H + 1)
r = [ev.decide(late, live(kwh=k), SESSION, None, PRICE, 10500, 40)[0] for k in (39.0, 40.0)]
check("past the deadline: charges until the target, then stops", r == [C.EV_MAX_A, 0], r)
print("ALL OK" if all(checks) else f"{checks.count(False)} FAILED")
sys.exit(0 if all(checks) else 1)
