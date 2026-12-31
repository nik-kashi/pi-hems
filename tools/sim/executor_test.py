"""Executor modes against a simple SolarFlow + P1 model (no hardware).

Device model (the behaviour HOLD and SELL_SOLAR rely on; confirmed on the
real device on 2026-12-22, tools/solartest.py): acMode 2 outputs outputLimit
from solar first, then the battery; solar above the output charges the
battery. A full battery (SOC at socSet) cannot take it: the MPPT curtails the
solar, and the solar reading then only shows what is used. With holdoff=s the
battery also takes nothing for s seconds after each change of outputLimit (the
real device on 2026-12-24: its solar reading then equals the output). acMode 1 charges
inputLimit from the grid, plus all solar. The output ramps 200 W/s, the P1
meter lags 2 s, and the device report shows a write 2 s later.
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
    def __init__(self, soc=50, solar=0, load=800, clamp_out=None, calibrating=False, holdoff=0):
        self.soc, self.solar, self.load = soc, solar, load
        self.props = {"acMode": 1, "inputLimit": 0, "outputLimit": 0, "smartMode": 1,
                      "socSet": C.MAX_SOC * 10, "socStatus": 1 if calibrating else 0}
        self.shown = dict(self.props)      # what the report shows (2 s behind the writes)
        self.clamp_out = clamp_out
        self.holdoff, self.hold_until = holdoff, 0.0
        self.out = self.ac_in = self.from_bat = self.to_bat = 0.0
        self.solar_used = solar
        self.bat_wh = 0.0                  # AC energy out of the battery during the run
        self.p1 = []                       # (t, grid_w) history for the lag

    def write(self, props):
        if props.get("outputLimit", self.props["outputLimit"]) != self.props["outputLimit"]:
            self.hold_until = clock.t + self.holdoff
        self.props.update(props)
        if self.clamp_out is not None:
            self.props["outputLimit"] = min(self.props["outputLimit"], self.clamp_out)
        return {"success": True}

    def step(self, dt=2):
        mode, lim_in, lim_out = self.props["acMode"], self.props["inputLimit"], self.props["outputLimit"]
        cap_wh = C.CAPACITY_KWH * 1000
        full = self.soc >= C.MAX_SOC
        takes = not full and not (mode == 2 and clock.t < self.hold_until)   # the battery takes surplus solar
        if mode == 2:
            target = lim_out if self.soc > C.MIN_SOC else min(lim_out, self.solar * 0.95)
            self.out += max(-400, min(400, target - self.out))
            self.ac_in = 0.0
        else:
            self.out = 0.0
            self.ac_in = 0.0 if full else lim_in
        from_solar = min(self.out, self.solar * 0.95)
        self.from_bat = self.out - from_solar
        self.to_bat = ((self.solar - from_solar / 0.95) * 0.97 if takes else 0.0) + self.ac_in * 0.93
        self.solar_used = self.solar if takes else from_solar / 0.95     # not taken: the MPPT curtails
        self.soc = min(C.MAX_SOC, self.soc + (self.to_bat - self.from_bat / 0.93) * dt / 3600 / cap_wh * 100)
        self.bat_wh += self.from_bat * dt / 3600
        self.p1.append((clock.t, self.load - self.out + self.ac_in))
        self.shown = dict(self.props)
        clock.t += dt

    def grid_lagged(self):
        old = [g for t, g in self.p1 if t <= clock.t - 2]
        return old[-1] if old else (self.p1[-1][1] if self.p1 else self.load)


def run(mode, planned_w=0, x=0.25, secs=120, p1_stale=False, switch=None, events=(), avg_s=60, dry=False,
        fc=None, **dev):
    """switch = (seconds, mode, planned_w, load_step_s, load): the plan changes mode
    after `seconds`, and the house load changes to `load` at `load_step_s`.
    events = [(seconds, fn(device))]: something changes the device at that time.
    p1_stale = a frozen meter: it answers, but its messageId never moves.
    fc = the plan's solar forecast for the slot (default: the solar there is)."""
    d = Device(**dev)
    t0 = clock.t
    devices.solarflow_report = lambda: {"sn": "TEST", "properties": {
        **d.shown, "gridInputPower": round(d.ac_in), "outputHomePower": round(d.out),
        "electricLevel": round(d.soc), "solarInputPower": round(d.solar_used),
        "packInputPower": round(d.from_bat / 0.93), "outputPackPower": round(d.to_bat)}, "packData": []}
    devices.read_p1 = lambda: {"grid_w": round(d.grid_lagged()), "phases_w": [0, 0, round(d.grid_lagged())],
                               "msg": 0 if p1_stale else clock.t, "ts": clock.t}
    writes = []
    devices.write_solarflow = lambda sn, props: writes.append((clock.t - t0, dict(props))) or d.write(props)
    slot = [mode, planned_w]
    fc = dev.get("solar", 0) if fc is None else fc
    executor.current_slot = lambda: (slot[0], slot[1], "plan", x, fc)
    logs = []
    executor.log = logs.append
    ex = executor.Executor()
    ex.dry = dry
    after, hist = [], []                            # outputLimit after the switch; (out, grid, battery)
    events = sorted(events)
    for i in range(secs // 2):
        while events and i * 2 >= events[0][0]:
            events.pop(0)[1](d)
        if switch and i * 2 == switch[3]:
            d.load = switch[4]
        if switch and i * 2 >= switch[0]:
            slot[:] = switch[1:3]
            after.append(d.props["outputLimit"])
        ex.step()
        d.step()
        hist.append((d.out, d.p1[-1][1], d.from_bat, d.to_bat))
    last = hist[-(avg_s // 2):]
    grid = d.p1[-1][1]
    return {"acMode": d.props["acMode"], "outLimit": d.props["outputLimit"], "inLimit": d.props["inputLimit"],
            "out_w": round(d.out), "grid_w": round(grid), "bat_out_w": round(d.from_bat),
            "export_w": round(max(0, -grid)),
            "avg_out": round(sum(h[0] for h in last) / len(last)),
            "avg_export": round(sum(max(0, -h[1]) for h in last) / len(last)),
            "avg_bat_out": round(sum(h[2] for h in last) / len(last)), "bat_wh": round(d.bat_wh, 1),
            "avg_bat_in": round(sum(h[3] for h in last) / len(last)),
            "writes_end": sum(t >= secs - avg_s for t, w in writes if "outputLimit" in w),
            "min_after_switch": min(after) if after else None,
            "resends": sum("device shows" in m for m in logs), "writes": writes}


checks = []
def check(name, cond, r):
    checks.append(cond)
    r = {k: v for k, v in r.items() if k != "writes"} if isinstance(r, dict) else r
    print(f"{'ok  ' if cond else 'FAIL'} {name:56} {r}")

r = run("HOLD", solar=0, load=900)
check("HOLD night: acMode 1, nothing out", r["acMode"] == 1 and r["out_w"] == 0, r)
hold = dict(secs=900, avg_s=600)
r = run("HOLD", solar=600, load=900, **hold)
check("HOLD sun < house: all solar to the house, battery idle",
      550 <= r["avg_out"] <= 570 and r["avg_bat_in"] <= 8 and r["avg_bat_out"] <= 3, r)
r = run("HOLD", solar=330, load=1000, soc=94, holdoff=6, **hold)
check("HOLD, battery held back after each change: no slide", r["avg_out"] >= 300 and r["writes_end"] <= 10, r)
r = run("HOLD", solar=330, load=1000, soc=94, holdoff=15, **hold)
check("HOLD, held back 15 s: no slide", r["avg_out"] >= 300 and r["writes_end"] <= 10, r)
r = run("HOLD", solar=100, load=1300, soc=C.MIN_SOC, holdoff=6, **hold)
check("HOLD, battery empty: solar to the house, limit stays near it",
      r["avg_out"] >= 85 and r["outLimit"] - r["out_w"] <= 40, r)
r = run("HOLD", solar=30, load=900, holdoff=6, **hold)
check("HOLD, 30 W of sun: still to the house", r["acMode"] == 2 and r["avg_out"] >= 20, r)
r = run("HOLD", solar=200, load=900, holdoff=6, secs=600, avg_s=120, events=[(300, lambda d: setattr(d, "solar", 600))])
check("HOLD, sun 200 -> 600 W: output follows it up", r["avg_out"] >= 540, r)
r = run("HOLD", solar=200, load=900, secs=600, avg_s=120, soc=C.MAX_SOC, events=[(300, lambda d: setattr(d, "solar", 600))])
check("HOLD, battery full, sun 200 -> 600 W: found by trying", r["avg_out"] >= 520, r)
r = run("HOLD", solar=600, load=900, holdoff=6, secs=600, avg_s=300, events=[(300, lambda d: setattr(d, "solar", 200))])
check("HOLD, cloud 600 -> 200 W: down at once, battery barely used",
      175 <= r["avg_out"] <= 195 and r["avg_bat_out"] <= 3 and r["bat_wh"] <= 3, r)
r = run("HOLD", solar=200, load=900, soc=C.MAX_SOC, **hold)
check("HOLD, battery full at dawn (reading 0 in acMode 1): forecast starts it", r["acMode"] == 2 and r["avg_out"] >= 175, r)
r = run("HOLD", solar=0, load=900, soc=C.MAX_SOC, fc=0, **hold)
check("HOLD, battery full at night: acMode 1, no tries", r["acMode"] == 1 and len(r["writes"]) <= 2, r)
r = run("HOLD", solar=0, load=900, soc=C.MAX_SOC, fc=300, **hold)
check("HOLD, battery full, sun forecast but none: few small tries", r["bat_wh"] <= 1 and r["writes_end"] <= 4, r)
r = run("HOLD", solar=1500, load=400)
check("HOLD sun > load: no export, surplus to battery", r["export_w"] <= 5 and 360 <= r["out_w"] <= 400, r)
r = run("SELF", solar=0, load=1200)
check("SELF: battery covers the load, ~10 W import", 0 <= r["grid_w"] <= 30 and r["export_w"] == 0, r)
r = run("SELF", solar=0, load=2500)
check(f"SELF: capped at {C.DISCHARGE_MAX_W} W", r["out_w"] == C.DISCHARGE_MAX_W, r)
r = run("SELF", solar=0, load=1200, p1_stale=True)
check("SELF with a frozen P1 meter: no discharge", r["out_w"] == 0, r)
r = run("SELF", solar=0, load=900, secs=90, switch=(60, "EXPORT", 400, 56, 1300))
check("SELF -> EXPORT right after a write: no dip to 0 W", r["min_after_switch"] >= 1200 and r["out_w"] == min(1700, C.DISCHARGE_MAX_W), r)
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
check(f"EXPORT: total capped at {C.DISCHARGE_MAX_W} W", r["out_w"] == C.DISCHARGE_MAX_W, r)
r = run("EXPORT", planned_w=800, x=-0.01, solar=0, load=500)
check("EXPORT at negative spot: acts as SELF", r["export_w"] <= 5 and r["out_w"] >= 450, r)
r = run("CHARGE", planned_w=2000, solar=0, load=500)
check("CHARGE: grid charging at planned power", r["acMode"] == 1 and r["grid_w"] >= 2400, r)
r = run("BYPASS", solar=600, load=900)
check("BYPASS (no plan): acMode 1, solar only into the battery", r["acMode"] == 1 and r["out_w"] == 0, r)

# battery full (SOC at socSet): the surplus is exported, not curtailed, and the battery is not used for it
full = dict(soc=C.MAX_SOC, secs=360, avg_s=120)
r = run("HOLD", solar=1500, load=400, **full)
check("HOLD, battery full: surplus exported", r["avg_export"] >= 900 and r["avg_bat_out"] <= 15, r)
r = run("HOLD", solar=1500, load=400, x=-0.02, **full)
check("HOLD, battery full, negative spot: solar covers the house only", r["avg_export"] <= 10 and 360 <= r["avg_out"] <= 400, r)
r = run("HOLD", solar=300, load=900, **full)
check("HOLD, battery full, sun < house: all solar to the house", 250 <= r["avg_out"] <= 290 and r["avg_bat_out"] <= 15, r)
r = run("SELF", solar=1500, load=400, **full)
check("SELF, battery full: surplus exported, battery not used", r["avg_export"] >= 900 and r["avg_bat_out"] <= 15, r)
r = run("SELF", solar=200, load=900, **full)
check("SELF, battery full, sun < house: battery covers the rest", 860 <= r["avg_out"] <= 900 and r["avg_export"] <= 10, r)
r = run("SELL_SOLAR", planned_w=300, solar=1500, load=400, **full)
check("SELL_SOLAR, battery full: all of the surplus exported", r["avg_export"] >= 900 and r["avg_bat_out"] <= 15, r)
r = run("HOLD", solar=1500, load=400, secs=300, events=[(150, lambda d: setattr(d, "solar", 500))], soc=C.MAX_SOC, avg_s=60)
check("HOLD, battery full, cloud: output follows the solar down", r["avg_bat_out"] <= 15 and 380 <= r["avg_out"] <= 480, r)

# the device shows other values than sent -> send again
r = run("CHARGE", planned_w=2000, solar=0, load=500, secs=180, events=[(60, lambda d: d.props.update(inputLimit=0))])
again = [t for t, w in r["writes"] if t > 60 and w.get("inputLimit") == 2000]
check("CHARGE: inputLimit lost on the device -> sent again", again and again[0] <= 70 and r["inLimit"] == 2000, r)
r = run("HOLD", solar=0, load=900, secs=120, events=[(60, lambda d: d.props.update(acMode=2, outputLimit=800))])
check("HOLD night: the app sets acMode 2 / 800 W -> sent back", r["acMode"] == 1 and r["outLimit"] == 0, r)
r = run("CHARGE", planned_w=2000, solar=0, load=500, secs=600)
check("CHARGE, device shows what was sent: no extra writes", r["resends"] == 0 and len(r["writes"]) <= 3, r)
r = run("EXPORT", planned_w=1600, solar=0, load=900, secs=1800, clamp_out=1500)
check(f"device keeps 1500 W for {C.DISCHARGE_MAX_W} W sent: resends back off", 3 <= r["resends"] <= 7, r)
r = run("CHARGE", planned_w=2000, solar=0, load=500, secs=180, calibrating=True,
        events=[(60, lambda d: d.props.update(inputLimit=0))])
check("SOC calibration (socStatus 1): no resends", r["resends"] == 0, r)

stale = {"acMode": 1, "outputHomePower": 1600, "solarInputPower": 40, "packInputPower": 0, "outputPackPower": 40}
check("acMode 1 stale 1600 W output: solar charges the battery -> 0", devices.ac_out(stale) == 0, devices.ac_out(stale))
stale2 = {"acMode": 2, "outputHomePower": 29, "solarInputPower": 37, "packInputPower": 0, "outputPackPower": 37}
check("acMode 2 outputLimit 0, stale 29 W: all solar in the battery -> 0", devices.ac_out(stale2) == 0, devices.ac_out(stale2))
live = {"acMode": 2, "outputHomePower": 1600, "solarInputPower": 0, "packInputPower": 1720}
check("acMode 2 output passed through", devices.ac_out(live) == 1600, devices.ac_out(live))
print("ALL OK" if all(checks) else f"{checks.count(False)} FAILED")
sys.exit(0 if all(checks) else 1)
