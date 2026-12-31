"""Sun on the solar panels from Open-Meteo (free, no API key): the last
SOLAR_LEARN_DAYS days and the forecast, per 15-minute slot.

Only the planner fetches (start()), once an hour, and keeps the answer in
/run/hems/sun.json (RAM), so a restarted planner and `hems-plan` have it too.
Only the approximate location from config.py is sent. forecast.py turns the
sun into the expected solar power; without a fetch from the last 24 h it uses
the mean of the last days instead.
"""
import json
import os
import threading
import time
import urllib.request

import config as C

URL = ("https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
       "&minutely_15=global_tilted_irradiance,diffuse_radiation&tilt={tilt}&azimuth={azimuth}"
       "&past_days={past}&forecast_days=3&timeformat=unixtime")
CACHE = "/run/hems/sun.json"
REFRESH_S = 3600
RETRY_S = 5 * 60
MAX_AGE_S = 24 * 3600         # an older forecast is not used


def fetch():
    """[[slot start (epoch), sun on the tilted panels, diffuse light], ...] in W/m2."""
    url = URL.format(lat=C.LAT, lon=C.LON, tilt=C.PANEL_TILT, azimuth=C.PANEL_AZIMUTH, past=C.SOLAR_LEARN_DAYS)
    req = urllib.request.Request(url, headers={"User-Agent": "hems-pi/0.1"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)["minutely_15"]
    # Open-Meteo gives the mean of the 15 minutes before each time, so the slot starts 15 min earlier
    return [[t - 900, g, s] for t, g, s in zip(d["time"], d["global_tilted_irradiance"], d["diffuse_radiation"])
            if g is not None and s is not None]


def _save(slots):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(slots, f)
    os.replace(tmp, CACHE)


def fetched_at():
    """Time of the last fetch (0 = none)."""
    try:
        return os.path.getmtime(CACHE)
    except OSError:
        return 0.0


def slots():
    """{slot start (epoch): (sun on the panels, diffuse light)} in W/m2; {} without a recent fetch."""
    if time.time() - fetched_at() > MAX_AGE_S:
        return {}
    try:
        with open(CACHE) as f:
            return {t: (g, s) for t, g, s in json.load(f)}
    except (OSError, ValueError):
        return {}


def _worker():
    while True:
        if time.time() - fetched_at() >= REFRESH_S:
            try:
                _save(fetch())
            except Exception as e:
                print(f"sun: fetch failed: {e}", flush=True)
                time.sleep(RETRY_S)
                continue
        time.sleep(60)


def start():
    threading.Thread(target=_worker, daemon=True, name="sun").start()
