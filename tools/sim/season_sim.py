#!/usr/bin/env python3
"""Season simulator: replay real prices, house load and solar through battery
strategies under the rules after saldering (import = Tibber all-in price,
export = spot price, i.e. the 'energy' part). Used for the self-consumption
proposal of 2026-12-21; re-run it to tune the planner when more data exists.

Strategies: none (no battery), current (planner v1 after saldering),
proposed_noexport, proposed (planner v2 incl. SELL_SOLAR), and perfect
foresight with and without saldering (upper bounds).

  1. Copy the HEMS log:   scp root@hems.local:/var/lib/hems/{energy,prices}-*.csv DATA/
  2. Fetch history:       TIBBER_TOKEN=... season_sim.py fetch DATA 2025-12-01 2026-12-20
                          (Tibber hourly import, Open-Meteo hourly sun on a 35 deg south plane)
  3. Run a season:        season_sim.py run DATA home|winter|spring|summer|FROM:TO [EXTRA_KWP]
     home   = the days at home in the HEMS log (measured load and solar; away days are
              detected like forecast.py does); the others use Tibber's hourly import
              (car hours > 3.5 kWh removed) and modelled solar.

Needs pandas, numpy and scipy (run it on the laptop, not the Pi). Results are EUR/day.
"""
import json
import os
import sys
import urllib.request

import numpy as np
import pandas as pd
import scipy.sparse as sp
from scipy.optimize import linprog

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../hems"))
import config as Cfg

H = Cfg.SLOT_MIN / 60
CAP = Cfg.CAPACITY_KWH
EMIN, EMAX = Cfg.MIN_SOC / 100 * CAP, Cfg.MAX_SOC / 100 * CAP
ETA_C, ETA_D = Cfg.ETA_CHARGE, Cfg.ETA_DISCHARGE
ETA_S = Cfg.ETA_SOLAR_DC
ETA_PV = Cfg.ETA_SOLAR_AC
WEAR = float(os.environ.get("WEAR", Cfg.WEAR_EUR_PER_KWH))
OUT = Cfg.DISCHARGE_MAX_W / 1000 * H
CH = Cfg.CHARGE_MAX_W / 1000 * H
THR = Cfg.MIN_ACTION_W / 1000 * H
TZ = "Europe/Amsterdam"
SEASONS = {"winter": ("2025-12-01", "2026-02-28"), "spring": ("2026-03-01", "2026-04-30"),
           "summer": ("2026-05-01", "2026-08-31")}
DATA = "."


# ------------------------------------------------------------------ fetch
def fetch(data, start, end):
    os.makedirs(data, exist_ok=True)
    token = os.environ["TIBBER_TOKEN"]
    def q(query):
        r = urllib.request.Request("https://api.tibber.com/v1-beta/gql", data=json.dumps({"query": query}).encode(),
                                   headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                            "User-Agent": "hems-pi/0.1"})
        return json.load(urllib.request.urlopen(r, timeout=90))
    out, before = [], None
    for _ in range(30):
        arg = "resolution: HOURLY, last: 744" + (f', before: "{before}"' if before else "")
        conn = q("{ viewer { homes { consumption(%s) { pageInfo { startCursor hasPreviousPage } "
                 "nodes { from consumption } } } } }" % arg)["data"]["viewer"]["homes"][0]["consumption"]
        if not conn["nodes"]:
            break
        out = conn["nodes"] + out
        before = conn["pageInfo"]["startCursor"]
        if not conn["pageInfo"]["hasPreviousPage"] or out[0]["from"][:10] < start:
            break
    json.dump({"consumption": out}, open(f"{data}/tibber-hourly.json", "w"))
    url = ("https://archive-api.open-meteo.com/v1/archive?latitude=%s&longitude=%s&start_date=%s&end_date=%s"
           "&hourly=global_tilted_irradiance&tilt=35&azimuth=0&timezone=Europe%%2FAmsterdam"
           % (Cfg.LAT, Cfg.LON, start, end))
    req = urllib.request.Request(url, headers={"User-Agent": "hems-pi/0.1"})
    with urllib.request.urlopen(req, timeout=90) as r, open(f"{data}/meteo-gti.json", "wb") as f:
        f.write(r.read())
    print(f"{len(out)} hours of Tibber import, sun data {start}..{end} -> {data}")


# ------------------------------------------------------------------ data
def energy():
    import glob
    e = pd.concat([pd.read_csv(f) for f in sorted(glob.glob(f"{DATA}/energy-*.csv"))], ignore_index=True)
    e["t"] = pd.to_datetime(e["start"], utc=True).dt.tz_convert(TZ)
    e["date"] = e["t"].dt.date
    e["car_wh"] = e.get("car_wh", pd.Series(0, index=e.index)).fillna(0)
    return e


def prices():
    import glob
    p = pd.concat([pd.read_csv(f) for f in sorted(glob.glob(f"{DATA}/prices-*.csv"))], ignore_index=True)
    p["t"] = pd.to_datetime(p["start"], utc=True).dt.tz_convert(TZ)
    return p.drop_duplicates("t").set_index("t").sort_index()


def tibber_load():
    d = json.load(open(f"{DATA}/tibber-hourly.json"))
    c = pd.DataFrame(d["consumption"]).dropna(subset=["consumption"])
    c["t"] = pd.to_datetime(c["from"], utc=True).dt.tz_convert(TZ)
    c = c.set_index("t").consumption
    # strip EV charging: hours > 3.5 kWh -> median of that hour-of-day in that month
    med = c.groupby([c.index.strftime("%Y-%m"), c.index.hour]).transform("median")
    c = c.where(c <= 3.5, med)
    return c.resample("15min").ffill() / 4          # spread over the hour


def gti_slots():
    m = pd.DataFrame(json.load(open(f"{DATA}/meteo-gti.json"))["hourly"])
    m["t"] = pd.to_datetime(m.time).dt.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")
    g = m.dropna(subset=["t"]).set_index("t").global_tilted_irradiance.fillna(0) / 1000
    g = g.shift(-1, fill_value=0)     # Open-Meteo gives the mean of the hour before each time
    return g.resample("15min").ffill() / 4


def solar_model():
    """kWh per kWh/m2 of tilted sun by noon sun height (the panels are shaded at low sun):
    0.85 below 20 deg (fitted on the Nov-Dec 2026 log), 1.5 at 28 deg (best October
    days ~8 kWh), 1.75 from 45 deg (best summer days ~14 kWh)."""
    g = gti_slots()
    decl = 23.44 * np.sin(np.radians(360 / 365 * (g.index.day_of_year.values - 81)))
    return g * np.interp(90 - Cfg.LAT + decl, [20, 28, 45], [0.85, 1.5, 1.75])


def home_days(e):
    """Complete days at home, detected like forecast.py (>= 40 % of the 75th percentile day)."""
    e = e.assign(ac_out_wh=np.minimum(e.ac_out_wh, e.solar_wh + e.dc_out_wh))
    e = e.assign(L=(e.grid_import_wh - e.grid_export_wh + e.ac_out_wh - e.ac_in_wh - e.car_wh) / 1000)
    g = e.groupby("date").agg(L=("L", "sum"), n=("start", "count"))
    g = g[g.n >= 88]
    ref = g.L.quantile(0.75)
    return set(g[g.L >= Cfg.AWAY_DAY_FRACTION * ref].index)


def dataset(name, extra_pv_kwp=0.0):
    p = prices()
    if name == "home":
        e = energy()
        e["ac_out_wh"] = np.minimum(e.ac_out_wh, e.solar_wh + e.dc_out_wh)   # as forecast.py
        e = e[e.date.isin(home_days(e))]
        df = pd.DataFrame({"L": ((e.grid_import_wh - e.grid_export_wh + e.ac_out_wh - e.ac_in_wh
                                  - e.car_wh) / 1000).clip(lower=0).values,
                           "S": (e.solar_wh / 1000).values}, index=pd.DatetimeIndex(e.t.dt.floor("15min")))
        df = df[~df.index.duplicated()]
    else:
        rng = SEASONS.get(name) or tuple(name.split(":"))
        idx = pd.date_range(rng[0] + " 00:00", rng[1] + " 23:45", freq="15min", tz=TZ)
        df = pd.DataFrame({"L": tibber_load().reindex(idx), "S": solar_model().reindex(idx)}, index=idx)
    df = df.join(p[["total", "energy"]]).dropna()
    df["X"] = 0.0
    if extra_pv_kwp:      # uncontrolled extra PV (PV-expand inverters), unshaded, PR 0.85
        df["X"] = gti_slots().reindex(df.index).fillna(0) * 0.85 * extra_pv_kwp
    return df


# ------------------------------------------------------------------ LP
def plan(p, x, L, S, U, e0, allow_export=True, use_solar=True, load_aware=True, d_cap=None,
         v_end=None):
    """Variables per slot: g (grid->bat), gu (own surplus->bat), sb, sh, sx, dh, dx; then soc.
    L = net house load (after uncontrolled PV), U = uncontrolled surplus (exported unless absorbed)."""
    n = len(p)
    nv = 7
    N = nv * n + n
    soc = lambda t: nv * n + t
    c = np.zeros(N)
    c[0 * n:1 * n] = p                       # import for charging
    c[1 * n:2 * n] = x                       # lost export when absorbing own surplus
    c[3 * n:4 * n] = -p * ETA_PV             # solar to house saves import
    c[4 * n:5 * n] = -x * ETA_PV             # solar export earns spot
    c[5 * n:6 * n] = -p + WEAR               # battery to house
    c[6 * n:7 * n] = -x + WEAR               # battery export
    if v_end is None:
        v_end = max(0.0, float(np.quantile(p, 0.25)) * ETA_D - WEAR)
    c[soc(n - 1)] -= v_end
    lb = np.zeros(N); ub = np.full(N, np.inf)
    ub[0:n] = CH
    ub[n:2 * n] = np.minimum(U, CH)
    for k in (2, 3, 4):
        ub[k * n:(k + 1) * n] = S if use_solar else 0
    if not use_solar:
        ub[2 * n:3 * n] = S                  # solar still charges the battery
    ub[5 * n:6 * n] = OUT if d_cap is None else d_cap
    ub[6 * n:7 * n] = OUT if allow_export else 0
    if not allow_export:
        ub[4 * n:5 * n] = 0
    lb[nv * n:] = EMIN; ub[nv * n:] = EMAX
    lb[nv * n:] = np.minimum(EMIN, e0); ub[nv * n:] = np.maximum(EMAX, e0)
    t = np.arange(n)
    # SOC dynamics (equality)
    rows, cols, vals = [], [], []
    for k, coef in ((0, ETA_C), (1, ETA_C), (2, ETA_S), (5, -1 / ETA_D), (6, -1 / ETA_D)):
        rows += list(t); cols += list(k * n + t); vals += [coef] * n
    rows += list(t); cols += [soc(i) for i in t]; vals += [-1] * n
    rows += list(t[1:]); cols += [soc(i - 1) for i in t[1:]]; vals += [1] * (n - 1)
    Aeq = sp.csr_matrix((vals, (rows, cols)), shape=(n, N))
    beq = np.zeros(n); beq[0] = -e0
    # inequalities
    R, Cc, V, b = [], [], [], []
    r = 0
    def add(terms, rhs):
        nonlocal r
        for k, coef in terms:
            R.extend([r + i for i in t]); Cc.extend(list(k * n + t)); V.extend([coef] * n)
        b.extend(list(rhs)); r += n
    add([(2, 1), (3, 1), (4, 1)], S)                         # solar split
    if load_aware:
        add([(3, ETA_PV), (5, 1)], L)                        # no export through the house path
    add([(3, ETA_PV), (4, ETA_PV), (5, 1), (6, 1)], np.full(n, OUT))   # inverter limit
    add([(0, 1), (1, 1)], np.full(n, CH))                    # AC charge limit
    Aub = sp.csr_matrix((V, (R, Cc)), shape=(r, N))
    res = linprog(c, A_ub=Aub, b_ub=np.array(b), A_eq=Aeq, b_eq=beq,
                  bounds=list(zip(lb, ub)), method='highs')
    if not res.success:
        raise RuntimeError(res.message)
    v = res.x
    return {k: v[i * n:(i + 1) * n] for i, k in enumerate(['g', 'gu', 'sb', 'sh', 'sx', 'dh', 'dx'])}


# ------------------------------------------------------------------ execution of one slot
def execute(mode, P, L, S, U, x, e, current):
    """Return (import, export, bat_out_ac, new_e). P = planned AC power (kWh/slot)."""
    room = lambda e: max(0.0, EMAX - e)
    imp = exp = bout = 0.0
    sol_ac = S * ETA_PV
    if current:
        # current executor: BYPASS/CHARGE -> outputLimit 0: solar only into the battery, rest curtailed
        if mode == 'CHARGE':
            g = min(P, room(e) / ETA_C); e += g * ETA_C; imp += g
        if mode in ('CHARGE', 'BYPASS'):
            e += min(S * ETA_S, room(e))
            imp += L
        else:  # DISCHARGE: zero-export load follower up to the planned power
            out = min(L, P)
            from_sol = min(sol_ac, out)
            from_bat = min(out - from_sol, max(0, e - EMIN) * ETA_D)
            e -= from_bat / ETA_D; bout += from_bat
            e += min((S - from_sol / ETA_PV) * ETA_S, room(e))
            imp += L - from_sol - from_bat
        exp += U                                     # uncontrolled PV surplus
        return imp, exp, bout, e
    # proposed executor
    Lr = L
    g = 0.0
    if mode == 'CHARGE':
        g = min(P, room(e) / ETA_C)
    # solar first to the house, then the battery
    from_sol = min(sol_ac, OUT, Lr)
    s_left = S - from_sol / ETA_PV
    target = 0.0
    if mode == 'SELF':
        target = min(Lr, OUT)
    elif mode == 'EXPORT':
        target = min(OUT, Lr + P)
    sol_direct = 0.0
    if mode == 'SOLX' and x > 0:          # sell this slot's solar directly, keep battery room
        sol_direct = min(P, max(0.0, sol_ac - from_sol), OUT - from_sol)
        s_left -= sol_direct / ETA_PV
    from_bat = max(0.0, min(target - from_sol, max(0, e - EMIN) * ETA_D))
    e -= from_bat / ETA_D; bout += from_bat
    e += g * ETA_C
    # own uncontrolled surplus absorbed when planned (mode ABSORB) up to charge limit
    absorbed = 0.0
    if mode == 'ABSORB':
        absorbed = min(U, P, room(e) / ETA_C); e += absorbed * ETA_C
    stored = min(s_left * ETA_S, room(e)); e += stored
    s_left -= stored / ETA_S
    sol_exp = s_left * ETA_PV if x > 0 else 0.0          # battery full: export only at a positive price
    sol_exp = min(sol_exp, max(0, OUT - from_sol - from_bat))
    house_to_grid = from_sol + from_bat - Lr               # only > 0 in EXPORT mode
    imp += max(0, Lr - from_sol - from_bat) + g
    exp += max(0, house_to_grid) + sol_exp + sol_direct + (U - absorbed)
    return imp, exp, bout, e


def run(df, strategy, replan_every=4, forecast='history', e_start=0.5 * CAP, solx=False, noise=0.0, haircut=1.0, seed=1):
    p_all, x_all = df.total.values, df.energy.values
    L_all = np.maximum(0, df.L.values - df.X.values)
    U_all = np.maximum(0, df.X.values - df.L.values)
    S_all = df.S.values
    idx = df.index
    n = len(df)
    e = e_start
    tot = dict(imp=0.0, exp=0.0, cost=0.0, bout=0.0, wear=0.0)
    modes = []
    # load forecast: mean of the same slot-of-day over the previous 7 days
    Ls = pd.Series(L_all, index=idx)
    sod = idx.hour * 4 + idx.minute // 15
    fc = Ls.groupby(sod).transform(lambda s: s.shift(1).rolling(7, min_periods=1).mean()).fillna(Ls.mean()).values
    rng = np.random.default_rng(seed)
    days_u = pd.Index(idx.date).unique()
    fday = dict(zip(days_u, np.exp(rng.normal(0, noise, len(days_u))) if noise else np.ones(len(days_u))))
    S_fc = S_all * np.array([fday[d] for d in idx.date]) * haircut
    i = 0
    while i < n:
        now = idx[i]
        end_day = (now.normalize() + pd.Timedelta(days=2 if now.hour >= 13 else 1))
        j = i + int(np.searchsorted(idx[i:], end_day))
        j = max(j, i + replan_every)
        j = min(j, n)
        sl = slice(i, j)
        Lf = fc[sl] if forecast == 'history' else L_all[sl]
        if strategy == 'current':
            pl = plan(p_all[sl], x_all[sl], Lf, S_all[sl] * 0, U_all[sl] * 0, e, allow_export=False,
                      use_solar=False, load_aware=False, d_cap=OUT)
        elif strategy == 'none':
            pl = None
        else:
            pl = plan(p_all[sl], x_all[sl], Lf, S_fc[sl], U_all[sl], e,
                      allow_export=(strategy != 'proposed_noexport'))
        for k in range(min(replan_every, j - i)):
            t = i + k
            if strategy == 'none':
                sol = S_all[t] * ETA_PV
                imp = max(0, L_all[t] - sol); exp = max(0, sol - L_all[t]) + U_all[t]; bout = 0
            else:
                g, gu, dh, dx = pl['g'][k], pl['gu'][k], pl['dh'][k], pl['dx'][k]
                if strategy == 'current':
                    mode = 'CHARGE' if g >= THR else 'DISCHARGE' if dh >= THR else 'BYPASS'
                    P = g if mode == 'CHARGE' else dh
                else:
                    if g >= THR: mode, P = 'CHARGE', g
                    elif gu >= THR: mode, P = 'ABSORB', gu
                    elif dx >= THR: mode, P = 'EXPORT', dx
                    elif solx and pl['sx'][k] >= THR: mode, P = 'SOLX', pl['sx'][k] * ETA_PV
                    elif dh >= THR: mode, P = 'SELF', dh
                    else: mode, P = 'HOLD', 0
                imp, exp, bout, e = execute(mode, P, L_all[t], S_all[t], U_all[t], x_all[t], e,
                                            strategy == 'current')
                modes.append(mode)
            tot['imp'] += imp; tot['exp'] += exp; tot['bout'] += bout
            tot['cost'] += imp * p_all[t] - exp * x_all[t] + bout * WEAR
            tot['wear'] += bout * WEAR
        i += min(replan_every, j - i)
    # value the end SOC difference at the average import price * eta (fair comparison)
    tot['cost'] -= (e - e_start) * ETA_D * float(np.mean(p_all))
    days = n / 96
    out = {k: round(v / days, 3) for k, v in tot.items()}
    out['days'] = round(days, 1)
    out['modes'] = pd.Series(modes).value_counts(normalize=True).round(3).to_dict() if modes else {}
    return out


def perfect(df, allow_export=True):
    L = np.maximum(0, df.L.values - df.X.values); U = np.maximum(0, df.X.values - df.L.values)
    p, x, S = df.total.values, df.energy.values, df.S.values
    pl = plan(p, x, L, S, U, 0.5 * CAP, allow_export=allow_export, v_end=float(np.mean(p)) * ETA_D)
    sol_house = ETA_PV * pl['sh'] + pl['dh']
    imp = L - sol_house + pl['g']
    exp = ETA_PV * pl['sx'] + pl['dx'] + U - pl['gu']
    cost = (imp * p).sum() - (exp * x).sum() + WEAR * (pl['dh'] + pl['dx']).sum()
    e_end = 0.5 * CAP + (ETA_C * (pl['g'] + pl['gu']) + ETA_S * pl['sb'] - (pl['dh'] + pl['dx']) / ETA_D).sum()
    cost -= (e_end - 0.5 * CAP) * ETA_D * float(np.mean(p))
    d = len(df) / 96
    return {'cost': round(cost / d, 3), 'imp': round(imp.sum() / d, 2), 'exp': round(exp.sum() / d, 2),
            'bat_export': round(pl['dx'].sum() / d, 2), 'bout': round((pl['dh'] + pl['dx']).sum() / d, 2)}



def main():
    global DATA
    if len(sys.argv) >= 5 and sys.argv[1] == "fetch":
        return fetch(sys.argv[2], sys.argv[3], sys.argv[4])
    if len(sys.argv) < 4 or sys.argv[1] != "run":
        sys.exit(__doc__)
    DATA, name = sys.argv[2], sys.argv[3]
    extra = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
    df = dataset(name, extra)
    print(f"== {name}: {len(df) / 96:.1f} days, house {df.L.sum() / len(df) * 96:.1f} kWh/day, "
          f"solar {df.S.sum() / len(df) * 96:.2f} kWh/day, extra PV {df.X.sum() / len(df) * 96:.2f} kWh/day, "
          f"wear EUR {WEAR}/kWh")
    show = lambda r: {k: r[k] for k in ("cost", "imp", "exp", "bout")}
    print(f"{'none':18}", show(run(df, "none")))
    print(f"{'current (v1)':18}", show(run(df, "current")))
    print(f"{'proposed_noexport':18}", show(run(df, "proposed_noexport", solx=True)))
    print(f"{'proposed (v2)':18}", show(run(df, "proposed", solx=True)))
    print(f"{'perfect':18}", perfect(df, True))
    sal = df.copy()
    sal["energy"] = sal["total"]
    print(f"{'perfect+saldering':18}", perfect(sal, True))


if __name__ == "__main__":
    main()
