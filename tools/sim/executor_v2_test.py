"""Executor v2 modes against a simple SolarFlow + P1 model (no hardware).

Device model (the behaviour HOLD and SELL_SOLAR rely on; confirmed on the
real device on 2026-12-22, tools/solartest.py): acMode 2 outputs outputLimit
from solar first, then the battery; solar above the output charges the
battery, and is curtailed when it is full. acMode 1 charges inputLimit from
the grid, plus all solar. The output ramps 200 W/s and the P1 meter lags 2 s.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../hems"))
import config as C
import devices
import executor


class Clock:
    t = 1_000_000.0
    def time(self): return self.t
    def monotonic(self): return self.t
    def sleep(self, s): self.t += s


clock = Clock()
executor.STATE_FILE = os.path.join(tempfile.gettempdir(), "hems-executor-test-state.json")
executor.time = clock


class Device:
    def __init__(self, soc=50, solar=0, load=800):
        self.soc, self.solar, self.load = soc, solar, load
        self.props = {"acMode": 1, "inputLimit": 0, "outputLimit": 0, "smartMode": 1}
        self.out = 0.0
        self.ac_in = 0.0
        self.p1 = []                       # (t, grid_w) history for the lag

    def step(self, dt=2):
        mode, lim_in, lim_out = self.props["acMode"], self.props["inputLimit"], self.props["outputLimit"]
        cap_wh = C.CAPACITY_KWH * 1000
        if mode == 2:
            target = lim_out if self.soc > C.MIN_SOC else min(lim_out, self.solar * 0.95)
            self.out += max(-400, min(400, target - self.out))
            self.ac_in = 0.0
        else:
            self.out = 0.0
            self.ac_in = lim_in if self.soc < C.MAX_SOC else 0.0
        from_solar = min(self.out, self.solar * 0.95)
        from_bat = self.out - from_solar
        to_bat = (self.solar - from_solar / 0.95) * 0.97 if self.soc < C.MAX_SOC else 0.0
        to_bat += self.ac_in * 0.93
        self.soc += (to_bat - from_bat / 0.93) * dt / 3600 / cap_wh * 100
        self.from_bat, self.to_bat, self.curtailed = from_bat, to_bat, self.soc >= C.MAX_SOC
        self.p1.append((clock.t, self.load - self.out + self.ac_in))
        clock.t += dt

    def grid_lagged(self):
        old = [g for t, g in self.p1 if t <= clock.t - 2]
        return old[-1] if old else (self.p1[-1][1] if self.p1 else self.load)


def run(mode, planned_w=0, x=0.25, secs=120, p1_stale=False, planner="v2", export=False, switch=None, **dev):
    """switch = (seconds, mode, planned_w, load_step_s, load): the plan changes mode
    after `seconds`, and the house load changes to `load` at `load_step_s`.
    p1_stale = a frozen meter: it answers, but its messageId never moves."""
    d = Device(**dev)
    devices.solarflow_report = lambda: {"sn": "TEST", "properties": {
        **d.props, "gridInputPower": round(d.ac_in), "outputHomePower": round(d.out),
        "electricLevel": round(d.soc), "solarInputPower": round(d.solar),
        "packInputPower": round(getattr(d, "from_bat", 0) / 0.93),
        "outputPackPower": round(getattr(d, "to_bat", 0))}, "packData": []}
    devices.read_p1 = lambda: {"grid_w": round(d.grid_lagged()), "phases_w": [0, 0, round(d.grid_lagged())],
                               "msg": 0 if p1_stale else clock.t, "ts": clock.t}
    devices.write_solarflow = lambda sn, props: d.props.update(props) or {"success": True}
    slot = [mode, planned_w]
    executor.current_slot = lambda: (slot[0], slot[1], planner, export, x if planner == "v2" else None)
    executor.log = lambda msg: None
    ex = executor.Executor()
    ex.dry = False
    after = []                                      # outputLimit after the switch
    for i in range(secs // 2):
        if switch and i * 2 == switch[3]:
            d.load = switch[4]
        if switch and i * 2 >= switch[0]:
            slot[:] = switch[1:3]
            after.append(d.props["outputLimit"])
        ex.step()
        d.step()
    grid = d.p1[-1][1]
    return {"acMode": d.props["acMode"], "outLimit": d.props["outputLimit"], "out_w": round(d.out),
            "grid_w": round(grid), "bat_out_w": round(d.from_bat), "export_w": round(max(0, -grid)),
            "min_after_switch": min(after) if after else None}


checks = []
def check(name, cond, r):
    checks.append(cond)
    print(f"{'ok  ' if cond else 'FAIL'} {name:52} {r}")

r = run("HOLD", solar=0, load=900)
check("HOLD night: acMode 1, nothing out", r["acMode"] == 1 and r["out_w"] == 0, r)
r = run("HOLD", solar=600, load=900)
check("HOLD sun < load: solar to house, battery idle", 500 <= r["out_w"] <= 570 and r["bat_out_w"] <= 5, r)
r = run("HOLD", solar=1500, load=400)
check("HOLD sun > load: no export, surplus to battery", r["export_w"] <= 5 and 360 <= r["out_w"] <= 400, r)
r = run("SELF", solar=0, load=1200)
check("SELF: battery covers the load, ~10 W import", 0 <= r["grid_w"] <= 30 and r["export_w"] == 0, r)
r = run("SELF", solar=0, load=2500)
check("SELF: capped at 1.6 kW", r["out_w"] == C.DISCHARGE_MAX_W, r)
r = run("SELF", solar=0, load=1200, p1_stale=True)
check("SELF with a frozen P1 meter: no discharge", r["out_w"] == 0, r)
r = run("SELF", solar=0, load=900, secs=90, switch=(60, "EXPORT", 400, 56, 1300))
check("SELF -> EXPORT right after a write: no dip to 0 W", r["min_after_switch"] >= 1200 and r["out_w"] == 1600, r)
r = run("HOLD", solar=1500, load=400, secs=90, switch=(60, "SELF", 300, 56, 700))
check("HOLD (sun) -> SELF right after a write: no dip to 0 W", r["min_after_switch"] >= 600 and 660 <= r["out_w"] <= 700, r)
r = run("SELL_SOLAR", planned_w=500, solar=1500, load=400)
check("SELL_SOLAR: ~500 W export, battery not used", 450 <= r["export_w"] <= 520 and r["bat_out_w"] <= 5, r)
r = run("SELL_SOLAR", planned_w=500, solar=300, load=400)
check("SELL_SOLAR, little sun: no battery to export", r["bat_out_w"] <= 5 and r["export_w"] == 0, r)
r = run("SELL_SOLAR", planned_w=500, x=-0.02, solar=1500, load=400)
check("SELL_SOLAR at negative spot: acts as HOLD", r["export_w"] <= 5, r)
r = run("EXPORT", planned_w=800, solar=0, load=500)
check("EXPORT 800 W: house + 800 W out", 760 <= r["export_w"] <= 820, r)
r = run("EXPORT", planned_w=1600, solar=0, load=900)
check("EXPORT: total capped at 1.6 kW", r["out_w"] == C.DISCHARGE_MAX_W, r)
r = run("EXPORT", planned_w=800, x=-0.01, solar=0, load=500)
check("EXPORT at negative spot: acts as SELF", r["export_w"] <= 5 and r["out_w"] >= 450, r)
r = run("CHARGE", planned_w=2000, solar=0, load=500)
check("CHARGE: grid charging at planned power", r["acMode"] == 1 and r["grid_w"] >= 2400, r)
# stale output report in acMode 1 (real reading 2026-12-21 15:06: P1 showed the output had stopped)
stale = {"acMode": 1, "outputHomePower": 1600, "solarInputPower": 40, "packInputPower": 0, "outputPackPower": 40}
check("acMode 1 stale 1600 W output: solar charges the battery -> 0", devices.ac_out(stale) == 0, devices.ac_out(stale))
stale2 = {"acMode": 2, "outputHomePower": 29, "solarInputPower": 37, "packInputPower": 0, "outputPackPower": 37}
check("acMode 2 outputLimit 0, stale 29 W: all solar in the battery -> 0", devices.ac_out(stale2) == 0, devices.ac_out(stale2))
live = {"acMode": 2, "outputHomePower": 1600, "solarInputPower": 0, "packInputPower": 1720}
check("acMode 2 output passed through", devices.ac_out(live) == 1600, devices.ac_out(live))

# planner v1 plans (live until PLANNER_V2_FROM) must behave as before
r = run("BYPASS", planner="v1", solar=600, load=900)
check("v1 BYPASS: acMode 1, solar only into the battery", r["acMode"] == 1 and r["out_w"] == 0, r)
r = run("DISCHARGE", planned_w=1600, planner="v1", export=True, solar=0, load=500)
check("v1 DISCHARGE with saldering: planned 1.6 kW", r["out_w"] == 1600 and r["export_w"] >= 1000, r)
r = run("DISCHARGE", planned_w=1600, planner="v1", export=False, solar=0, load=500)
check("v1 DISCHARGE after saldering: load follower", r["export_w"] == 0 and 450 <= r["out_w"] <= 500, r)
print("ALL OK" if all(checks) else f"{checks.count(False)} FAILED")
sys.exit(0 if all(checks) else 1)
