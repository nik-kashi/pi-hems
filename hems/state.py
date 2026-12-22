#!/usr/bin/env python3
"""HEMS live state: /run/hems/state.json, every 2 s.

Polls the P1 meter and SolarFlow and publishes their values, the energy flow
between solar, grid, battery and home, the weather and the Pi's CPU / RAM /
disk use. Read by the web page (/api/state) and so the kiosk and the TFT
screen (tft/tft.py, on another Pi), and by ev.py (battery grid charging, for
the car's fuse guard). Until 2026-12-22 this was display.py, which also drew
the TFT on this Pi.
"""
import json
import os
import time

import devices
import weather

REFRESH_S = 2
STALE_S = 15                  # older device data counts as missing
STATE_FILE = "/run/hems/state.json"
RO_ROOT = "/media/root-ro"    # read-only SD card (hems-overlay-init): the card is here, "/" is the RAM layer


class Res:
    """Tiny CPU / RAM / disk / temperature sampler."""
    def __init__(self):
        self.prev = self._cpu()

    @staticmethod
    def _cpu():
        with open("/proc/stat") as f:
            v = list(map(int, f.readline().split()[1:]))
        return v[3] + v[4], sum(v)

    def sample(self):
        idle, total = self._cpu()
        pi, pt = self.prev
        self.prev = (idle, total)
        cpu = 100 * (1 - (idle - pi) / max(1, total - pt))
        with open("/proc/meminfo") as f:
            mem = {l.split(":")[0]: int(l.split()[1]) for l in f}
        ram = 100 * (mem["MemTotal"] - mem["MemAvailable"]) / mem["MemTotal"]
        ro = os.path.ismount(RO_ROOT)
        st = os.statvfs(RO_ROOT if ro else "/")
        disk = 100 * (1 - st.f_bavail / st.f_blocks)
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            temp = int(f.read()) / 1000
        out = {"cpu": cpu, "ram": ram, "disk": disk, "temp": temp, "cores": os.cpu_count(),
               "ram_gb": mem["MemTotal"] * 1024 / 1e9, "disk_gb": st.f_blocks * st.f_frsize / 1e9}
        if ro:
            ov = os.statvfs("/")
            out["ram_layer"] = 100 * (1 - ov.f_bavail / ov.f_blocks)
        return out


_last = {"p1": None, "sf": None}


def poll():
    """Latest device values; a failed read keeps the previous one (it goes stale)."""
    for key, fn in (("p1", devices.read_p1), ("sf", devices.read_solarflow)):
        try:
            _last[key] = fn()
        except Exception:
            pass
    return _last


def _fresh(x):
    return x is not None and time.time() - x["ts"] < STALE_S


def flows(p1, sf):
    """Energy flows in W between solar, grid, battery and home (all >= 0), and the home load."""
    f = dict.fromkeys(["solar_grid", "solar_battery", "solar_home",
                       "grid_battery", "grid_home", "battery_home", "battery_grid"], 0)
    if not sf:
        return f, None
    solar, ac_in, ac_out = sf["solar_w"], sf["grid_to_bat_w"], sf["to_home_w"]
    solar_out = min(solar, ac_out)                 # solar sent out on the AC side
    f["solar_battery"] = max(0, solar - solar_out)
    bat_out = max(0, ac_out - solar_out)           # battery sent out on the AC side
    f["battery_home"] = bat_out
    f["grid_battery"] = ac_in
    home = None
    if p1:
        g = p1["grid_w"]
        home = max(0, g + ac_out - ac_in)
        if g >= 0:
            f["grid_home"] = max(0, g - ac_in)
            f["solar_home"] = solar_out
        else:                                      # exporting
            f["solar_grid"] = min(solar_out, -g)
            f["solar_home"] = max(0, solar_out - f["solar_grid"])
            f["battery_grid"] = min(bat_out, -g - f["solar_grid"])   # rest of the export
            f["battery_home"] = bat_out - f["battery_grid"]
    return f, home


def publish_state(values, res):
    """Snapshot for the web page (RAM only)."""
    p1, sf = values.get("p1"), values.get("sf")
    p1_ok, sf_ok = _fresh(p1), _fresh(sf)
    f, home = flows(p1 if p1_ok else None, sf if sf_ok else None)
    state = {"ts": time.time(), "p1": p1 if p1_ok else None, "sf": sf if sf_ok else None,
             "flows": f, "home_w": home, "res": res, "weather": weather.current()}
    if state["weather"]:
        state["weather"] = dict(state["weather"], kind=weather.kind(state["weather"]["code"]))
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def main():
    weather.start()
    r = Res()
    time.sleep(0.5)
    while True:
        publish_state(poll(), r.sample())
        time.sleep(REFRESH_S)


if __name__ == "__main__":
    main()
