#!/usr/bin/env python3
"""HEMS battery planner: a self-consumption plan with house load and solar forecasts.

Every slot (15 min) a linear program over all slots with known Tibber prices
(see make_plan) plans grid charging, solar and battery use against a house
load and solar forecast (forecast.py), with the all-in import price and a
per-slot export price: the all-in price while saldering lasts (config
SALDERING_UNTIL), then the spot price (Tibber's 'energy' part). The first slot
becomes one mode, CHARGE / HOLD / SELF / SELL_SOLAR / EXPORT, which
executor.py turns into SolarFlow commands.

Re-planned every slot with the measured SOC, so forecast errors self-correct.
MIN_SOC/MAX_SOC are read from the device (minSoc/socSet as set in the Zendure
app), so lowering the charge limit there (e.g. 60 % while away) is followed
within 30 s; config values are the fallback. The wear cost stays fixed.

The plan goes to /run/hems/plan.json. The first plan of each slot is logged in
/var/lib/hems/plan-log-YYYY-MM.csv, one row per slot; what the battery really
did is in the energy log (energy-YYYY-MM.csv, same slot start). Planner v1
(price arbitrage: CHARGE / BYPASS / DISCHARGE with a flat house load, live
until 2026-12-22) was retired that day; it is in the git history.

Usage:
  planner.py           run as service (writes /run/hems/plan.json for the executor)
  planner.py --print   compute the plan now and print it
"""
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta

import numpy as np
import scipy.sparse as sp
from scipy.optimize import linprog

import config as C
import devices
import forecast
import tibber

PLAN_FILE = "/run/hems/plan.json"
DATA_DIR = "/var/lib/hems"
H = C.SLOT_MIN / 60  # hours per slot
TIE_EUR = 0.001      # EUR/kWh: with saldering, house use and export are worth the same


def slot_start(t):
    return t.replace(minute=t.minute - t.minute % C.SLOT_MIN, second=0, microsecond=0)


SALDERING_END = (datetime.fromisoformat(C.SALDERING_UNTIL).date()
                 if getattr(C, "SALDERING_UNTIL", None) else None)


def export_allowed(start):
    """True if net metering applies to a slot starting at `start`: an export is
    then worth the all-in price, otherwise the spot price (it may export either way)."""
    return SALDERING_END is not None and start.date() < SALDERING_END


def soc_limits(sf):
    """(min %, max %) from the device, or the config values if missing/implausible."""
    try:
        lo, hi = float(sf["min_soc"]), float(sf["max_soc"])
        if 0 <= lo < hi <= 100:
            return lo, hi
    except (KeyError, TypeError, ValueError):
        pass
    return C.MIN_SOC, C.MAX_SOC


def make_plan(now, soc_pct, slots, spot, fc, min_soc=C.MIN_SOC, max_soc=C.MAX_SOC):
    """Self-consumption plan with house load and solar forecasts.

    Per slot t six AC/DC energy flows (kWh): g grid->battery, sb solar->cells,
    sh solar->house, sx solar->grid, dh battery->house, dx battery->grid.
      minimise  sum p_t*(g - eta_pv*sh - dh) - x_t*(eta_pv*sx + dx) + wear*(dh + dx) - V_end*SOC_end
      SOC_t = SOC_{t-1} + eta_c*g + eta_s*sb - (dh + dx)/eta_d,  minSoc <= SOC <= socSet
      eta_pv*sh + dh <= load forecast     (self-use never exports through the house path)
      sb + sh + sx   <= solar forecast    (the rest is curtailed)
      eta_pv*(sh+sx) + dh + dx <= DISCHARGE_MAX,  g <= CHARGE_MAX
    p = all-in import price, x = export price: the all-in price while saldering
    lasts, then the spot ('energy') price. The first slot becomes one mode:
    CHARGE (g), EXPORT (dx), SELL_SOLAR (sx), SELF (dh) or HOLD.
    """
    cur = slot_start(now)
    slots = [s for s in slots if s[0] >= cur]
    n = len(slots)
    if n == 0:
        return None
    p = np.array([s[1] for s in slots])
    export = np.array([export_allowed(s[0]) for s in slots])
    x = np.array([p[i] if export[i] else (spot.get(s[0]) if spot.get(s[0]) is not None else 0.0)
                  for i, s in enumerate(slots)])
    idx = [forecast.slot_index(s[0]) for s in slots]

    cap = C.CAPACITY_KWH
    e_now = soc_pct / 100 * cap
    e_min = min(min_soc / 100 * cap, e_now)
    e_max = max(max_soc / 100 * cap, e_now)
    eta_c, eta_d, eta_s, eta_pv = C.ETA_CHARGE, C.ETA_DISCHARGE, C.ETA_SOLAR_DC, C.ETA_SOLAR_AC
    wear = C.WEAR_EUR_PER_KWH

    frac = np.ones(n)
    frac[0] = max(0.05, 1 - (now - cur).total_seconds() / (C.SLOT_MIN * 60))
    load = np.array([fc["load_w"][i] for i in idx]) / 1000 * H * frac
    solar = np.array([fc["solar_w"][i] for i in idx]) / 1000 * H * frac
    out_max = C.DISCHARGE_MAX_W / 1000 * H * frac
    ch_max = C.CHARGE_MAX_W / 1000 * H * frac
    v_end = max(0.0, float(np.quantile(p, C.END_VALUE_QUANTILE)) * eta_d - wear)

    G, SB, SH, SX, DH, DX, SOC = range(7)          # variable blocks of n
    N = 7 * n
    col = lambda b, t: b * n + t
    t = np.arange(n)
    c = np.zeros(N)
    c[G * n:(G + 1) * n] = p
    c[SH * n:(SH + 1) * n] = -p * eta_pv
    c[SX * n:(SX + 1) * n] = -x * eta_pv + TIE_EUR       # tie-break: use in the house before exporting
    c[DH * n:(DH + 1) * n] = -p + wear
    c[DX * n:(DX + 1) * n] = -x + wear + TIE_EUR
    c[col(SOC, n - 1)] = -v_end
    lb, ub = np.zeros(N), np.full(N, np.inf)
    ub[G * n:(G + 1) * n] = ch_max
    for b in (SB, SH, SX):
        ub[b * n:(b + 1) * n] = solar
    ub[DH * n:(DH + 1) * n] = out_max
    ub[DX * n:(DX + 1) * n] = out_max
    lb[SOC * n:] = e_min
    ub[SOC * n:] = e_max

    # SOC dynamics: SOC_t - SOC_{t-1} - eta_c g - eta_s sb + (dh+dx)/eta_d = 0 (SOC_{-1} = e_now)
    rows, cols, vals = [], [], []
    for b, k in ((G, -eta_c), (SB, -eta_s), (DH, 1 / eta_d), (DX, 1 / eta_d), (SOC, 1.0)):
        rows += list(t); cols += list(b * n + t); vals += [k] * n
    rows += list(t[1:]); cols += list(SOC * n + t[:-1]); vals += [-1.0] * (n - 1)
    A_eq = sp.csr_matrix((vals, (rows, cols)), shape=(n, N))
    b_eq = np.zeros(n)
    b_eq[0] = e_now

    rows, cols, vals, b_ub = [], [], [], []
    def add(terms, rhs):
        r0 = len(b_ub)
        for b, k in terms:
            rows.extend(r0 + t); cols.extend(b * n + t); vals.extend([k] * n)
        b_ub.extend(rhs)
    add([(SB, 1), (SH, 1), (SX, 1)], solar)
    add([(SH, eta_pv), (DH, 1)], load)
    add([(SH, eta_pv), (SX, eta_pv), (DH, 1), (DX, 1)], out_max)
    A_ub = sp.csr_matrix((vals, (rows, cols)), shape=(len(b_ub), N))

    res = linprog(c, A_ub=A_ub, b_ub=np.array(b_ub), A_eq=A_eq, b_eq=b_eq,
                  bounds=list(zip(lb, ub)), method="highs")
    if not res.success:
        raise RuntimeError(f"LP failed: {res.message}")
    v = {name: res.x[b * n:(b + 1) * n] for name, b in
         (("g", G), ("sb", SB), ("sh", SH), ("sx", SX), ("dh", DH), ("dx", DX), ("soc", SOC))}

    out = []
    for i, (start, price, level) in enumerate(slots):
        w = lambda a: a[i] / (H * frac[i]) * 1000          # kWh in this slot -> W
        g, sx, dh, dx = w(v["g"]), w(v["sx"]) * eta_pv, w(v["dh"]), w(v["dx"])
        if g >= C.MIN_ACTION_W:
            mode, power = "CHARGE", g
        elif dx >= C.MIN_ACTION_W:
            mode, power = "EXPORT", dx
        elif sx >= C.MIN_ACTION_W:
            mode, power = "SELL_SOLAR", sx
        elif dh >= C.MIN_ACTION_W:
            mode, power = "SELF", dh
        else:
            mode, power = "HOLD", 0
        out.append({"start": start.isoformat(), "price": price, "export_price": round(float(x[i]), 4),
                    "level": level, "mode": mode, "power_w": round(power), "export": bool(export[i]),
                    "load_w": round(fc["load_w"][idx[i]]), "solar_w": round(fc["solar_w"][idx[i]]),
                    "flows_w": {k: round(w(v[k])) for k in ("g", "sb", "sh", "sx", "dh", "dx")},
                    "soc_end": round(100 * v["soc"][i] / cap, 1)})

    saving = float(p @ (eta_pv * v["sh"] + v["dh"] - v["g"]) + x @ (eta_pv * v["sx"] + v["dx"]))
    disch = float((v["dh"] + v["dx"]).sum())
    return {
        "planner": "v2",
        "created": now.isoformat(timespec="seconds"),
        "soc_now": soc_pct,
        "min_soc": min_soc,
        "max_soc": max_soc,
        "v_end": round(v_end, 4),
        "charged_kwh": round(float(v["g"].sum()), 2),
        "discharged_kwh": round(disch, 2),
        "exported_kwh": round(float((eta_pv * v["sx"] + v["dx"]).sum()), 2),
        "load_fc_kwh": round(float(load.sum()), 2),
        "solar_fc_kwh": round(float(solar.sum()), 2),
        "forecast_days": fc.get("days", 0),
        "grid_saving_eur": round(saving, 2),
        "wear_eur": round(disch * wear, 2),
        "slots": out,
    }


def write_plan(plan, path=PLAN_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(plan, f)
    os.replace(tmp, path)


def _last_start(path):
    """slot_start of the file's last row, or None."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 512))
            lines = f.read().decode(errors="replace").splitlines()
        return lines[-1].split(",", 1)[0] if lines else None
    except OSError:
        return None


def log_plan(plan):
    """One row per slot: the slot's first plan (a restart adds no second row).
    What the battery really did is in energy-YYYY-MM.csv (same slot start)."""
    s0 = plan["slots"][0]
    path = f"{DATA_DIR}/plan-log-{datetime.fromisoformat(s0['start']):%Y-%m}.csv"
    if _last_start(path) == s0["start"]:
        return
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["slot_start", "price", "export_price", "load_fc_w", "solar_fc_w",
                        "mode", "power_w", "soc", "soc_end"])
        w.writerow([s0["start"], s0["price"], s0["export_price"], s0["load_w"], s0["solar_w"],
                    s0["mode"], s0["power_w"], plan["soc_now"], s0["soc_end"]])


def print_plan(plan):
    print(f"plan @ {plan['created']}  SOC {plan['soc_now']}% (limits {plan['min_soc']:g}-{plan['max_soc']:g}%)  "
          f"charge {plan['charged_kwh']} kWh, discharge {plan['discharged_kwh']} kWh, "
          f"export {plan['exported_kwh']} kWh | forecast load {plan['load_fc_kwh']} kWh, "
          f"solar {plan['solar_fc_kwh']} kWh ({plan['forecast_days']} days)")
    print(f"  saving €{plan['grid_saving_eur']} - wear €{plan['wear_eur']}  (end value €{plan['v_end']}/kWh)")
    prev = None
    for s in plan["slots"]:
        if s["mode"] != prev or s["mode"] != "HOLD":
            t = datetime.fromisoformat(s["start"])
            print(f"  {t:%a %H:%M}  {s['price']:.3f}  {s['mode']:<10} {s['power_w']:>5} W  -> SOC {s['soc_end']:5.1f}%"
                  f"  load {s['load_w']:>4} W solar {s['solar_w']:>4} W  exp €{s['export_price']:.3f}")
        prev = s["mode"]


def plan_now(now, sf, limits):
    return make_plan(now, sf["soc"], tibber.slots(), tibber.spot_prices(), forecast.get(now), *limits)


def run_once():
    tibber._load_cache()
    if not tibber.slots():
        tibber._store(tibber._fetch())
    sf = devices.read_solarflow()
    return plan_now(datetime.now().astimezone(), sf, soc_limits(sf))


def main():
    tibber.start()                    # the only process that fetches prices and keeps the history
    time.sleep(5)                     # let the price cache load
    last_slot, last_nslots, last_limits = None, 0, None
    while True:
        now = datetime.now().astimezone()
        cur = slot_start(now)
        nslots = len(tibber.slots())
        try:
            sf = devices.read_solarflow()
        except Exception as e:
            print(f"device read failed: {e}", flush=True)
            sf = None
        limits = soc_limits(sf) if sf else last_limits
        if sf and (cur != last_slot or nslots != last_nslots or limits != last_limits):
            try:
                if last_limits and limits != last_limits:
                    print(f"{now:%H:%M} SOC limits {last_limits[0]:g}-{last_limits[1]:g}% -> "
                          f"{limits[0]:g}-{limits[1]:g}%", flush=True)
                plan = plan_now(now, sf, limits)
                if plan:
                    write_plan(plan)
                    if cur != last_slot:
                        log_plan(plan)
                    s0 = plan["slots"][0]
                    print(f"{now:%H:%M} SOC {sf['soc']}% price {s0['price']:.3f} -> {s0['mode']} {s0['power_w']} W"
                          f" | horizon {len(plan['slots'])} slots, saving €{plan['grid_saving_eur']}", flush=True)
                    last_slot, last_nslots, last_limits = cur, nslots, limits
            except Exception as e:
                print(f"plan failed: {e}", flush=True)
        # every 30 s, and just after the next slot starts, so that the executor
        # gets the new slot's plan within seconds (not up to 30 s late)
        to_next = (cur + timedelta(minutes=C.SLOT_MIN) - datetime.now().astimezone()).total_seconds()
        time.sleep(max(1.0, min(30.0, to_next + 1)))


if __name__ == "__main__":
    if "--print" in sys.argv:
        plan = run_once()
        if not plan:
            sys.exit("no plan: no prices known from now on")
        print_plan(plan)
    else:
        main()
