"""House load and solar forecasts per 15-minute slot, from the energy log.

  house load  = grid import - grid export + battery AC out - battery AC in - car
                (what the house itself used, whatever supplied it)
  load forecast  = mean of the same slot of day over the last LOAD_FC_DAYS days
                   at home: days far below the median day (holiday) are left out
  solar forecast = mean of the same slot over the last SOLAR_FC_DAYS days
                   (persistence; a weather-based forecast is the next step)

Slots are indexed by local time of day (0 = 00:00-00:15). Planner v2 uses
these as upper bounds for what the battery and solar may supply to the house.
"""
import csv
import statistics
from datetime import datetime, timedelta

import config as C

DATA_DIR = "/var/lib/hems"
SLOTS_PER_DAY = 24 * 60 // C.SLOT_MIN
MIN_COVERED_S = 600           # a slot logged for less than this is skipped
MIN_SLOTS_PER_DAY = 88        # a day with fewer good slots is incomplete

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
    """{date: {slot: (house_wh, solar_wh)}} for complete days before today."""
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
            by_day.setdefault(t.date(), {})[slot] = (max(0.0, house), _num(r, "solar_wh") * k)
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


def compute(now):
    """{'load_w': [96], 'solar_w': [96], 'days': n, 'away': [dates]} or None if too little data."""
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
    return {"load_w": _profile(load_days, 0), "solar_w": _profile(solar_days, 1),
            "days": len(load_days), "away": [d.isoformat() for d in away]}


def get(now=None):
    """Cached forecast (recomputed once per hour); falls back to a flat load."""
    now = now or datetime.now().astimezone()
    key = (now.date(), now.hour)
    if _cache["key"] != key:
        try:
            fc = compute(now)
        except Exception as e:
            print(f"forecast failed: {e}", flush=True)
            fc = None
        if fc is None:
            fc = {"load_w": [float(C.HOUSE_LOAD_W)] * SLOTS_PER_DAY, "solar_w": [0.0] * SLOTS_PER_DAY,
                  "days": 0, "away": [], "fallback": True}
        _cache.update(key=key, value=fc)
    return _cache["value"]


def slot_index(t):
    return (t.hour * 60 + t.minute) // C.SLOT_MIN


if __name__ == "__main__":
    fc = get()
    print(f"days used {fc['days']}, away {fc['away']}, fallback {fc.get('fallback', False)}")
    print(f"load {sum(fc['load_w']) / 4000:.1f} kWh/day, solar {sum(fc['solar_w']) / 4000:.2f} kWh/day")
    for h in range(24):
        sl = slice(h * 4, h * 4 + 4)
        print(f"  {h:02d}:00  load {sum(fc['load_w'][sl]) / 4:5.0f} W   solar {sum(fc['solar_w'][sl]) / 4:5.0f} W")
