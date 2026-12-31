"""House load and solar forecasts per 15-minute slot, from the energy log.

  house load  = grid import - grid export + battery AC out - battery AC in - car
                (what the house itself used, whatever supplied it)
  load forecast  = mean of the same slot of day over the last LOAD_FC_DAYS days
                   at home: days far below the median day (holiday) are left out
  solar forecast = the forecast sun on the panels (sun.py) x what the panels made of
                   the sun over the last SOLAR_LEARN_DAYS days (see panels());
                   without weather data the mean of the same slot over the last
                   SOLAR_FC_DAYS days

Slots are indexed by local time of day (0 = 00:00-00:15); the weather-based solar
forecast is per date and slot. Planner v2 uses these as upper bounds for what the
battery and solar may supply to the house.
"""
import csv
import math
import statistics
from datetime import datetime, timedelta

import config as C
import sun

DATA_DIR = "/var/lib/hems"
SLOTS_PER_DAY = 24 * 60 // C.SLOT_MIN
MIN_COVERED_S = 600           # a slot logged for less than this is skipped
MIN_SLOTS_PER_DAY = 88        # a day with fewer good slots is incomplete

# What the panels make of direct sun and of light from the sky, in kW per kW/m2:
# measured with satellite sun data in Oct-Nov 2026. Sky light always reaches them;
# direct sun only when the sun is above the surroundings (about 15 deg in the south:
# by late December it added little). panels() starts from these values.
DIRECT_KW, SKY_KW = 1.3, 1.75
FIT_PULL = 0.5                # how strongly the fit is pulled towards them
HOUR_PULL_KWH = 1.0           # ... and the factor per hour of day towards 1
SKY_VIEW = (1 + math.cos(math.radians(C.PANEL_TILT))) / 2   # part of the sky the panels see

_cache = {"key": None, "value": None}


def _num(r, k):
    v = r.get(k)
    try:
        return float(v) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def _read_month(month):
    try:
        with open(f"{DATA_DIR}/energy-{month}.csv", newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def history(now, days):
    """{date: {slot: (house_wh, solar_wh, start epoch, battery full)}} for complete days before today."""
    first = (now - timedelta(days=days)).date()
    months = sorted({(now - timedelta(days=d)).strftime("%Y-%m") for d in range(days + 1)})
    by_day = {}
    for m in months:
        for r in _read_month(m):
            try:
                t = datetime.fromisoformat(r["start"])
            except (KeyError, ValueError):
                continue
            if not (first <= t.date() < now.date()):
                continue
            cov = _num(r, "covered_s")
            if cov < MIN_COVERED_S:
                continue
            k = 900 / cov
            # AC output can only come from solar or the battery; the cap removes the
            # stale output the device reported in acMode 1 before devices.ac_out() (Dec 2026)
            ac_out = min(_num(r, "ac_out_wh"), _num(r, "solar_wh") + _num(r, "dc_out_wh"))
            house = (_num(r, "grid_import_wh") - _num(r, "grid_export_wh") + ac_out
                     - _num(r, "ac_in_wh") - _num(r, "car_wh")) * k
            slot = (t.hour * 60 + t.minute) // C.SLOT_MIN
            # a full battery can hold the panels back (at an export price <= 0)
            full = min(_num(r, "soc_start"), _num(r, "soc_end")) >= C.MAX_SOC
            by_day.setdefault(t.date(), {})[slot] = (max(0.0, house), _num(r, "solar_wh") * k,
                                                     int(t.timestamp()) // 900 * 900, full)
    return {d: v for d, v in by_day.items() if len(v) >= MIN_SLOTS_PER_DAY}


def _profile(days_data, idx):
    """Mean W per slot of day over the given days; gaps filled from the day mean."""
    out = []
    for s in range(SLOTS_PER_DAY):
        vals = [d[s][idx] for d in days_data if s in d]
        out.append(sum(vals) / len(vals) * 4 if vals else None)   # Wh per 15 min -> W
    known = [v for v in out if v is not None]
    fill = sum(known) / len(known) if known else 0.0
    return [fill if v is None else v for v in out]


def _light(tilted, diffuse):
    """(direct sun, sky light) on the panels in kW/m2."""
    sky = diffuse * SKY_VIEW
    return max(0.0, tilted - sky) / 1000, sky / 1000


def panels(days_data, light):
    """What the panels made of the sun over the given days: (a, b, {hour: factor}) for
      solar kW = (a * direct + b * sky) * factor[hour]      (light in kW/m2)

    a and b are a least-squares fit over the hours, then scaled so that the total
    equals the logged solar. The factor per hour of day (logged / fitted energy)
    is the shade at that time and a direction other than PANEL_AZIMUTH (one factor for
    both kinds of light: with real weather forecasts as good as one for the direct sun
    only). With little sun all stay near their starting values. Slots with a full
    battery are left out.
    """
    hours = {}                                   # (day, hour) -> kWh/m2 direct, kWh/m2 sky, kWh solar
    for n, day in enumerate(days_data):
        for s, (_, solar_wh, t, full) in day.items():
            if t in light and not full:
                h = hours.setdefault((n, s * C.SLOT_MIN // 60), [0.0, 0.0, 0.0])
                d, k = _light(*light[t])
                h[0] += d * C.SLOT_MIN / 60
                h[1] += k * C.SLOT_MIN / 60
                h[2] += solar_wh / 1000
    dd = sum(d * d for d, k, y in hours.values()) + FIT_PULL
    kk = sum(k * k for d, k, y in hours.values()) + FIT_PULL
    dk = sum(d * k for d, k, y in hours.values())
    dy = sum(d * y for d, k, y in hours.values()) + FIT_PULL * DIRECT_KW
    ky = sum(k * y for d, k, y in hours.values()) + FIT_PULL * SKY_KW
    det = dd * kk - dk * dk
    a, b = max(0.0, (dy * kk - ky * dk) / det), max(0.0, (ky * dd - dy * dk) / det)
    fitted, logged = {}, {}
    for (_, hour), (d, k, y) in hours.items():
        fitted[hour] = fitted.get(hour, 0.0) + a * d + b * k
        logged[hour] = logged.get(hour, 0.0) + y
    scale = (sum(logged.values()) + HOUR_PULL_KWH) / (sum(fitted.values()) + HOUR_PULL_KWH)
    factor = {h: (logged[h] + HOUR_PULL_KWH) / (scale * fitted[h] + HOUR_PULL_KWH) for h in fitted}
    return a * scale, b * scale, factor


def solar_from_sun(hist, now):
    """{slot start (epoch): W} from today 00:00 to the end of the sun forecast; {} without weather data."""
    light = sun.slots()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    first = now.date() - timedelta(days=C.SOLAR_LEARN_DAYS)
    if not light or max(light) < now.timestamp():
        return {}
    a, b, factor = panels([v for d, v in hist.items() if d >= first], light)
    out = {}
    for t, x in light.items():
        if t >= today.timestamp():
            d, k = _light(*x)
            out[t] = 1000 * (a * d + b * k) * factor.get(datetime.fromtimestamp(t).hour, 1.0)
    return out


def compute(now):
    """{'load_w': [96], 'solar_w': [96] (last days), 'sun_w': {epoch: W} (weather), 'days': n,
    'away': [dates]} or None if too little data."""
    hist = history(now, max(C.LOAD_FC_DAYS, C.SOLAR_FC_DAYS) + 21)   # spare days for holidays
    if not hist:
        return None
    dates = sorted(hist)
    totals = {d: sum(v[0] for v in hist[d].values()) for d in dates}
    # reference = a typical day at home: the 75th percentile, so it still works
    # right after a holiday, when most days in the window were away days
    ref = statistics.quantiles(totals.values(), n=4)[2] if len(totals) >= 2 else max(totals.values())
    home = [d for d in dates if totals[d] >= C.AWAY_DAY_FRACTION * ref]
    away = [d for d in dates if d not in home]
    load_days = [hist[d] for d in home[-C.LOAD_FC_DAYS:]]
    solar_days = [hist[d] for d in dates[-C.SOLAR_FC_DAYS:]]
    if len(load_days) < 2:
        return None
    try:
        sun_w = solar_from_sun(hist, now)
    except Exception as e:                        # never lose the load forecast over this
        print(f"solar forecast failed: {e}", flush=True)
        sun_w = {}
    return {"load_w": _profile(load_days, 0), "solar_w": _profile(solar_days, 1), "sun_w": sun_w,
            "days": len(load_days), "away": [d.isoformat() for d in away]}


def get(now=None):
    """Cached forecast (recomputed every hour and after each sun fetch); falls back to a flat load."""
    now = now or datetime.now().astimezone()
    key = (now.date(), now.hour, sun.fetched_at())
    if _cache["key"] != key:
        try:
            fc = compute(now)
        except Exception as e:
            print(f"forecast failed: {e}", flush=True)
            fc = None
        if fc is None:
            fc = {"load_w": [float(C.HOUSE_LOAD_W)] * SLOTS_PER_DAY, "solar_w": [0.0] * SLOTS_PER_DAY,
                  "sun_w": {}, "days": 0, "away": [], "fallback": True}
        _cache.update(key=key, value=fc)
    return _cache["value"]


def slot_index(t):
    return (t.hour * 60 + t.minute) // C.SLOT_MIN


def solar_w(fc, start):
    """Solar forecast (W) for the slot starting at `start`: from the weather, else the mean of the last days."""
    return fc["sun_w"].get(int(start.timestamp()), fc["solar_w"][slot_index(start)])


if __name__ == "__main__":
    now = datetime.now().astimezone()
    fc = get(now)
    print(f"days used {fc['days']}, away {fc['away']}, fallback {fc.get('fallback', False)}")
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cols = [fc["load_w"], fc["solar_w"]] + [[solar_w(fc, day0 + timedelta(days=d, minutes=C.SLOT_MIN * i))
                                             for i in range(SLOTS_PER_DAY)] for d in (0, 1) if fc["sun_w"]]
    print("              load  solar: last days" + ("     today  tomorrow (weather)" if fc["sun_w"] else " (no weather data)"))
    print("  kWh/day " + "".join(f"{sum(c) / 4000:10.2f}" for c in cols))
    for h in range(24):
        print(f"  {h:02d}:00   " + "".join(f"{sum(c[h * 4:h * 4 + 4]) / 4:8.0f} W" for c in cols))
    if fc["sun_w"]:
        first = now.date() - timedelta(days=C.SOLAR_LEARN_DAYS)
        a, b, factor = panels([v for d, v in history(now, C.SOLAR_LEARN_DAYS).items() if d >= first], sun.slots())
        print(f"panels: {a:.2f} kW per kW/m2 of direct sun, {b:.2f} of sky light; factor per hour "
              + ", ".join(f"{h}h {f:.2f}" for h, f in sorted(factor.items()) if abs(f - 1) >= 0.02))
