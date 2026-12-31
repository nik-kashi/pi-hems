"""Solar forecast (forecast.py + sun.py) on made-up days: offline, no devices, no network.

Made-up panels: 1.5 kW per kW/m2 of direct sun, 1.8 of sky light, a building that
blocks the direct sun until 11:00. The weather alternates sunny and grey days.
"""
import csv
import math
import os
import sys
import tempfile
import time

os.environ["TZ"] = "Europe/Amsterdam"
time.tzset()
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../hems"))
from datetime import datetime, timedelta

import config as C
import forecast as F
import sun

tmp = tempfile.mkdtemp()
F.DATA_DIR = tmp
sun.CACHE = os.path.join(tmp, "sun.json")
NOW = datetime(2026, 5, 20, 14, 5).astimezone()
DAY0 = NOW.replace(hour=0, minute=0)
F.datetime = type("Now", (datetime,), {"now": classmethod(lambda cls, tz=None: NOW)})

checks = []
def check(name, cond, info=""):
    checks.append(cond)
    print(f"{'ok  ' if cond else 'FAIL'} {name:62} {info}")


def weather(t, sunny):
    """(tilted, diffuse) in W/m2 at local time t."""
    h = t.hour + t.minute / 60
    up = max(0.0, math.sin(math.pi * (h - 6) / 14)) if 6 < h < 20 else 0.0
    return (850 * up, 150 * up) if sunny else (190 * up, 200 * up)


def true_w(t, sunny):
    g, s = weather(t, sunny)
    d, k = F._light(g, s)
    return 1000 * (1.5 * d * (t.hour >= 11) + 1.8 * k)


def write_log(days, held_back=None, gap_day=None):
    """energy-*.csv for the days before NOW; held_back = (from hour, soc): on sunny days the panels
    give 20 % from then on, with the battery at that SOC."""
    rows = {}
    for n in range(days, 0, -1):
        for i in range(96):
            t = (DAY0 - timedelta(days=n)).replace(tzinfo=None) + timedelta(minutes=15 * i)
            t = t.astimezone()
            if n == gap_day and i > 40:
                continue
            w, soc = true_w(t, n % 2 == 0), 50
            if held_back and n % 2 == 0 and t.hour >= held_back[0]:
                w, soc = 0.2 * w, held_back[1]
            rows.setdefault(f"{t:%Y-%m}", []).append(
                {"start": t.isoformat(), "soc_start": soc, "soc_end": soc, "solar_wh": w / 4, "ac_out_wh": 0,
                 "dc_out_wh": 0, "ac_in_wh": 0, "grid_import_wh": 200, "grid_export_wh": 0, "car_wh": 0, "covered_s": 900})
    for f in os.listdir(tmp):
        if f.startswith("energy-"):
            os.remove(os.path.join(tmp, f))
    for m, r in rows.items():
        with open(f"{tmp}/energy-{m}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, r[0])
            w.writeheader()
            w.writerows(r)


def write_sun(age_s=0, last_h=48):
    """sun.json: the past days, today sunny, tomorrow grey."""
    slots = []
    for i in range(-96 * C.SOLAR_LEARN_DAYS, last_h * 4):
        t = DAY0 + timedelta(minutes=15 * i)
        n = (DAY0.date() - t.date()).days
        slots.append([int(t.timestamp()), *weather(t, n % 2 == 0)])
    sun._save(slots)
    os.utime(sun.CACHE, (time.time() - age_s,) * 2)


def day_kwh(fc, d):
    return sum(F.solar_w(fc, DAY0 + timedelta(days=d, minutes=15 * i)) for i in range(96)) / 4000


def true_kwh(sunny, hours=range(24)):
    return sum(true_w(DAY0 + timedelta(minutes=15 * i), sunny) for i in range(96) if i // 4 in hours) / 4000


write_log(28)
write_sun()
fc = F.get(NOW)
near = lambda x, y, tol: abs(x - y) <= tol * y
check("sunny today, grey tomorrow: both right within 7 %",
      near(day_kwh(fc, 0), true_kwh(True), .07) and near(day_kwh(fc, 1), true_kwh(False), .07),
      f"{day_kwh(fc, 0):.2f} / {true_kwh(True):.2f}, {day_kwh(fc, 1):.2f} / {true_kwh(False):.2f} kWh")
old = sum(fc["solar_w"]) / 4000
check("... better than the mean of the last days", abs(old - true_kwh(True)) > 5 * abs(day_kwh(fc, 0) - true_kwh(True)), f"{old:.2f} kWh")
nine = DAY0 + timedelta(hours=9, minutes=22)
morning = sum(F.solar_w(fc, DAY0 + timedelta(hours=9, minutes=15 * i)) for i in range(4)) / 4
real, blocked = true_w(nine, True), 1500 * F._light(*weather(nine, True))[0]
check("shade until 11:00: most of the blocked sun is taken out", morning - real <= blocked / 3,
      f"09:00 {morning:.0f} W, true {real:.0f} W, without shade {real + blocked:.0f} W")
check("night: 0 W", F.solar_w(fc, DAY0 + timedelta(hours=26)) == 0)
check("the slot of the forecast is the slot of the log (no shift)",
      max(range(96), key=lambda i: F.solar_w(fc, DAY0 + timedelta(minutes=15 * i))) in range(50, 54))

# held back every sunny afternoon: with a full battery those hours are left out (the
# other hours then stand in for them), otherwise it is new shade and must be learned
held = {}
for soc in (C.MAX_SOC, 80):
    write_log(28, held_back=(14, soc))
    F._cache["key"] = None
    fc = F.get(NOW)
    held[soc] = day_kwh(fc, 0)
off = {soc: abs(x - true_kwh(True)) for soc, x in held.items()}
check("panels held back by a full battery: not learned", off[C.MAX_SOC] < .15 * true_kwh(True) and off[C.MAX_SOC] < off[80] / 3,
      f"{held[C.MAX_SOC]:.2f} kWh, learned it would be {held[80]:.2f}")
less = sum(F.solar_w(fc, DAY0 + timedelta(hours=15, minutes=15 * i)) for i in range(4)) / 4
check("less solar with a battery that is not full (new shade): learned", less < .5 * true_w(DAY0 + timedelta(hours=15, minutes=22), True), f"15:00 {less:.0f} W")

write_log(28, gap_day=3)
F._cache["key"] = None
check("a day with a hole in the log is left out", near(day_kwh(F.get(NOW), 0), true_kwh(True), .07))

write_log(28)
write_sun(age_s=30 * 3600)
fc = F.get(NOW)
check("sun data older than 24 h: mean of the last days", not fc["sun_w"] and near(day_kwh(fc, 0), sum(fc["solar_w"]) / 4000, .001))
write_sun()
check("new sun data: used at once", bool(F.get(NOW)["sun_w"]))
with open(sun.CACHE, "w") as f:
    f.write('[[1, 2')
fc = F.get(NOW)
check("broken sun file: mean of the last days, load forecast kept", not fc["sun_w"] and near(sum(fc["load_w"]) / 4000, 19.2, .01))
write_sun(last_h=20)
fc = F.get(NOW)
check("slots after the end of the sun data: mean of the last days", near(day_kwh(fc, 1), sum(fc["solar_w"]) / 4000, .001) and fc["sun_w"])
write_log(1)
F._cache["key"] = None
fc = F.get(NOW)
check("one day of log: flat load, no solar (as before)", fc.get("fallback") and F.solar_w(fc, NOW) == 0)
a, b, factor = F.panels([], {})
check("nothing logged: the measured starting values", (round(a, 2), round(b, 2), factor) == (F.DIRECT_KW, F.SKY_KW, {}), f"{a:.2f} {b:.2f}")

# Open-Meteo labels the mean of the 15 minutes before a time
class Answer:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self): return b'{"minutely_15": {"time": [1800, 2700, 3600], "global_tilted_irradiance": [10, null, 30], "diffuse_radiation": [5, 6, 7]}}'
urls = []
sun.urllib.request.urlopen = lambda req, timeout: urls.append(req.full_url) or Answer()
check("fetch: slot starts 15 min before the label, holes left out", sun.fetch() == [[900, 10, 5], [2700, 30, 7]])
check("fetch: only the rounded location is sent", f"latitude={C.LAT}&longitude={C.LON}&" in urls[0])
print("ALL OK" if all(checks) else f"{checks.count(False)} FAILED")
sys.exit(0 if all(checks) else 1)
