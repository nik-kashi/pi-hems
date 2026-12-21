#!/usr/bin/env python3
"""HEMS battery planner (v1 and v2).

Every slot (15 min) the battery is in one of three modes:
  CHARGE     charge from the grid
  BYPASS     hold; house runs on grid (solar may still charge)
  DISCHARGE  until saldering ends (config SALDERING_UNTIL): planned power,
             exporting what the house does not use (export is worth the
             all-in price); after that: self-use, cover house load, never export

The plan is a linear program over all slots with known Tibber prices:
  minimise   sum p_t*c_t  -  sum (p_t - wear)*d_t  -  V_end * (SOC_end - SOC_now)
  subject to SOC_t = SOC_now + sum_{j<=t} (eta_c*c_j - d_j/eta_d)
             MIN_SOC <= SOC_t <= MAX_SOC
             0 <= c_t <= CHARGE_MAX,  0 <= d_t <= DISCHARGE_MAX  (min(DISCHARGE_MAX, house load) after saldering)
(c, d = AC energy per slot in kWh, SOC in kWh at the cells.)

A charge/discharge pair is only chosen when
  discharge price > charge price / (eta_c * eta_d) + wear
which is exactly the break-even rule, applied across the whole horizon.

Re-planned every slot with the measured SOC, so forecast errors self-correct.
MIN_SOC/MAX_SOC are read from the device (minSoc/socSet as set in the Zendure
app), so lowering the charge limit there (e.g. 60 % while away) is followed
within 30 s; config values are the fallback. The wear cost stays fixed.

Planner v2 (make_plan_v2, from config PLANNER_V2_FROM): self-consumption plan
with a house load and solar forecast (forecast.py), all-in import price and a
per-slot export price (all-in while saldering lasts, then spot). Modes CHARGE /
HOLD / SELF / SELL_SOLAR / EXPORT. Both planners run every slot: the live one
goes to /run/hems/plan.json, the other to /run/hems/plan-shadow.json, and
/var/lib/hems/plan-compare-YYYY-MM.csv logs both side by side.

Usage:
  planner.py                  run as service (writes /run/hems/plan.json for the executor)
  planner.py --print [--v1|--v2]  compute the plans now and print the live one (or v1/v2)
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
SHADOW_FILE = "/run/hems/plan-shadow.json"
DECISION_DIR = "/var/lib/hems"
H = C.SLOT_MIN / 60  # hours per slot
V2_FROM = datetime.fromisoformat(C.PLANNER_V2_FROM).date() if getattr(C, "PLANNER_V2_FROM", None) else None
V2_MODES = ("CHARGE", "HOLD", "SELF", "SELL_SOLAR", "EXPORT")
TIE_EUR = 0.001      # EUR/kWh: with saldering, house use and export are worth the same


def slot_start(t):
    return t.replace(minute=t.minute - t.minute % C.SLOT_MIN, second=0, microsecond=0)


SALDERING_END = (datetime.fromisoformat(C.SALDERING_UNTIL).date()
                 if getattr(C, "SALDERING_UNTIL", None) else None)


def export_allowed(start):
    """True if a slot starting at `start` may export (net metering still on)."""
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


def make_plan(now, soc_pct, slots, min_soc=C.MIN_SOC, max_soc=C.MAX_SOC):
    """Return plan dict for the slots from the current one to the last known price."""
    cur = slot_start(now)
    slots = [s for s in slots if s[0] >= cur]
    n = len(slots)
    if n == 0:
        return None
    prices = np.array([s[1] for s in slots])

    cap = C.CAPACITY_KWH
    e_now = soc_pct / 100 * cap
    e_min = min(min_soc / 100 * cap, e_now)     # never infeasible if already below
    e_max = max(max_soc / 100 * cap, e_now)     # above the limit: only discharge
    eta_c, eta_d, wear = C.ETA_CHARGE, C.ETA_DISCHARGE, C.WEAR_EUR_PER_KWH

    # remaining fraction of the current slot
    frac = np.ones(n)
    frac[0] = max(0.05, 1 - (now - cur).total_seconds() / (C.SLOT_MIN * 60))

    c_max = C.CHARGE_MAX_W / 1000 * H * frac
    export = np.array([export_allowed(s[0]) for s in slots])
    d_max = np.where(export, C.DISCHARGE_MAX_W,
                     min(C.DISCHARGE_MAX_W, C.HOUSE_LOAD_W)) / 1000 * H * frac

    v_end = max(0.0, float(np.quantile(prices, C.END_VALUE_QUANTILE)) * eta_d - wear)

    # x = [c_0..c_{n-1}, d_0..d_{n-1}]
    cost = np.concatenate([prices - v_end * eta_c, -(prices - wear) + v_end / eta_d])

    L = np.tril(np.ones((n, n)))                 # cumulative sum
    A_soc = np.hstack([eta_c * L, -L / eta_d])   # SOC_t - e_now
    A_ub = np.vstack([A_soc, -A_soc])
    b_ub = np.concatenate([np.full(n, e_max - e_now), np.full(n, e_now - e_min)])
    bounds = [(0, c) for c in c_max] + [(0, d) for d in d_max]

    res = linprog(cost, A_ub=A_ub, b_ub=b_ub, bounds=bounds, method="highs")
    if not res.success:
        raise RuntimeError(f"LP failed: {res.message}")

    c, d = res.x[:n], res.x[n:]
    soc_kwh = e_now + A_soc @ res.x
    out = []
    for i, (start, price, level) in enumerate(slots):
        dur_h = H * frac[i]
        cw, dw = c[i] / dur_h * 1000, d[i] / dur_h * 1000
        if cw >= C.MIN_ACTION_W:
            mode, power = "CHARGE", round(cw)
        elif dw >= C.MIN_ACTION_W:
            mode, power = "DISCHARGE", round(dw)
        else:
            mode, power = "BYPASS", 0
        out.append({"start": start.isoformat(), "price": price, "level": level,
                    "mode": mode, "power_w": power, "export": bool(export[i]),
                    "soc_end": round(100 * soc_kwh[i] / cap, 1)})

    grid_saving = float(prices @ d - prices @ c)
    return {
        "planner": "v1",
        "created": now.isoformat(timespec="seconds"),
        "soc_now": soc_pct,
        "min_soc": min_soc,
        "max_soc": max_soc,
        "shadow": C.EXECUTOR_DRY_RUN,
        "v_end": round(v_end, 4),
        "charged_kwh": round(float(c.sum()), 2),
        "discharged_kwh": round(float(d.sum()), 2),
        "grid_saving_eur": round(grid_saving, 2),
        "wear_eur": round(float(d.sum()) * wear, 2),
        "slots": out,
    }


def v2_live(now):
    return V2_FROM is not None and now.date() >= V2_FROM


def make_plan_v2(now, soc_pct, slots, spot, fc, min_soc=C.MIN_SOC, max_soc=C.MAX_SOC):
    """Planner v2: self-consumption plan with house load and solar forecasts.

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
        raise RuntimeError(f"LP v2 failed: {res.message}")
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
        "shadow": C.EXECUTOR_DRY_RUN,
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


def next_change(plan):
    """(mode, start) of the first slot whose mode differs from the current one."""
    s = plan["slots"]
    for x in s[1:]:
        if x["mode"] != s[0]["mode"]:
            return x["mode"], x["start"]
    return None


def write_plan(plan, path=PLAN_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(plan, f)
    os.replace(tmp, path)


def log_decision(plan, sf):
    """One row per slot: what we planned vs. what the device actually did."""
    s0 = plan["slots"][0]
    start = datetime.fromisoformat(s0["start"])
    path = f"{DECISION_DIR}/decisions-{start:%Y-%m}.csv"
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["slot_start", "price", "plan_mode", "plan_power_w", "soc",
                        "dev_ac_mode", "dev_ac_in_w", "dev_ac_out_w", "dev_solar_w", "shadow"])
        w.writerow([s0["start"], s0["price"], s0["mode"], s0["power_w"], plan["soc_now"],
                    sf["ac_mode"], sf["grid_to_bat_w"], sf["to_home_w"], sf["solar_w"],
                    int(plan["shadow"])])


def log_compare(v1, v2, live, sf):
    """One row per slot with both planners' first slot, for comparing v1 and v2."""
    s1 = v1["slots"][0] if v1 else {}
    s2 = v2["slots"][0] if v2 else {}
    s0 = s2 or s1
    start = datetime.fromisoformat(s0["start"])
    path = f"{DECISION_DIR}/plan-compare-{start:%Y-%m}.csv"
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["slot_start", "live", "price", "export_price", "load_fc_w", "solar_fc_w",
                        "v1_mode", "v1_power_w", "v2_mode", "v2_power_w", "soc",
                        "dev_ac_mode", "dev_ac_in_w", "dev_ac_out_w", "dev_solar_w"])
        w.writerow([s0["start"], live, s0["price"], s2.get("export_price", ""), s2.get("load_w", ""),
                    s2.get("solar_w", ""), s1.get("mode", ""), s1.get("power_w", ""),
                    s2.get("mode", ""), s2.get("power_w", ""), sf["soc"],
                    sf["ac_mode"], sf["grid_to_bat_w"], sf["to_home_w"], sf["solar_w"]])


def print_plan(plan):
    v2 = plan.get("planner") == "v2"
    head = (f"plan {plan.get('planner', 'v1')} @ {plan['created']}  SOC {plan['soc_now']}% "
            f"(limits {plan['min_soc']:g}-{plan['max_soc']:g}%)  charge {plan['charged_kwh']} kWh, "
            f"discharge {plan['discharged_kwh']} kWh")
    if v2:
        head += (f", export {plan['exported_kwh']} kWh | forecast load {plan['load_fc_kwh']} kWh, "
                 f"solar {plan['solar_fc_kwh']} kWh ({plan['forecast_days']} days)")
    print(head + f"\n  saving €{plan['grid_saving_eur']} - wear €{plan['wear_eur']}  (end value €{plan['v_end']}/kWh)")
    prev = None
    for s in plan["slots"]:
        if s["mode"] != prev or s["mode"] not in ("BYPASS", "HOLD"):
            t = datetime.fromisoformat(s["start"])
            extra = f"  load {s['load_w']:>4} W solar {s['solar_w']:>4} W  exp €{s['export_price']:.3f}" if v2 else ""
            print(f"  {t:%a %H:%M}  {s['price']:.3f}  {s['mode']:<10} {s['power_w']:>5} W  -> SOC {s['soc_end']:5.1f}%{extra}")
        prev = s["mode"]


def plans(now, sf, limits):
    """(live, shadow, v1, v2): both planners; v2 failing never stops the live plan."""
    slots = tibber.slots()
    v1 = v2 = None
    try:
        v1 = make_plan(now, sf["soc"], slots, *limits)
    except Exception as e:
        print(f"plan v1 failed: {e}", flush=True)
    try:
        v2 = make_plan_v2(now, sf["soc"], slots, tibber.spot_prices(), forecast.get(now), *limits)
    except Exception as e:
        print(f"plan v2 failed: {e}", flush=True)
    if v2_live(now) and v2:
        return v2, v1, v1, v2
    return v1 or v2, (v2 if v1 else None), v1, v2


def run_once():
    tibber._load_cache()
    if not tibber.slots():
        tibber._store(tibber._fetch())
    sf = devices.read_solarflow()
    return plans(datetime.now().astimezone(), sf, soc_limits(sf))


def main():
    tibber.start(archive=True)        # the planner keeps the price history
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
                plan, shadow, v1, v2 = plans(now, sf, limits)
                if plan:
                    write_plan(plan)
                    if shadow:
                        write_plan(shadow, SHADOW_FILE)
                    elif os.path.exists(SHADOW_FILE):
                        os.remove(SHADOW_FILE)
                    if cur != last_slot:
                        log_decision(plan, sf)
                        log_compare(v1, v2, plan["planner"], sf)
                    s0 = plan["slots"][0]
                    sh = f" | shadow {shadow['planner']}: {shadow['slots'][0]['mode']} {shadow['slots'][0]['power_w']} W" if shadow else ""
                    print(f"{now:%H:%M} SOC {sf['soc']}% price {s0['price']:.3f} -> {plan['planner']} {s0['mode']} "
                          f"{s0['power_w']} W | horizon {len(plan['slots'])} slots, saving €{plan['grid_saving_eur']}{sh}",
                          flush=True)
                    last_slot, last_nslots, last_limits = cur, nslots, limits
            except Exception as e:
                print(f"plan failed: {e}", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    if "--print" in sys.argv:
        live, shadow, v1, v2 = run_once()
        which = "v1" if "--v1" in sys.argv else "v2" if "--v2" in sys.argv else None
        print_plan({"v1": v1, "v2": v2}.get(which) or live)
        if not which and shadow:
            print(f"(shadow {shadow['planner']}: hems-plan --{shadow['planner']})")
    else:
        main()
