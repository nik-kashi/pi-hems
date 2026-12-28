#!/usr/bin/env python3
"""EV smart charging: a fixed amount of energy in the cheapest slots.

Each charging session (plug in -> plug out, tracked by the logger in
/var/lib/hems/charge-session.json) gets the target before plug-in +
EV_WINDOW_H, in the cheapest 15-min slots. The target is EV_TARGET_KWH unless
the kiosk set another one (/var/lib/hems/ev-target.json, written by web.py,
POST /api/ev/target); it stays until changed and applies at once:

  need   = target - kWh delivered this session
  n      = slots needed at the session's measured power (EV_POWER_KW at first)
  chosen = the n cheapest slots from now to the deadline. A slot without a
           known price yet (tomorrow's prices arrive around 13:00) counts at
           the price of the same time 24 h earlier: night prices are much
           more alike from day to day than night and evening. Without that,
           at the 25 % quantile of the known prices. Re-planned as soon as
           the real prices arrive.
  set    = EV_MAX_A in a chosen slot, 0 A otherwise

Re-planned every loop with the measured energy, so a slower car or a pause
self-corrects. When the target is reached the charger stays at 0 A until
unplugged; past the deadline it charges normally until the target is reached.
A car that takes no power for EV_FULL_MIN while current is offered (Mode 3 B:
connected, not charging) is full, or its own charge limit is reached: the
session is done then too.

Modes (in /run/hems/ev.json for the web page and the kiosk):
  idle      no car                          -> 0 A (a car plugged in waits for the plan)
  smart     planned charging                -> EV_MAX_A or 0 A
  done      target reached, or car full     -> 0 A
  normal    skipped from the kiosk          -> EV_MAX_A at once, also only until the target
  late      deadline passed, target not met -> EV_MAX_A
The skip is /var/lib/hems/ev-override.json, written by web.py (POST
/api/ev/skip). Given without a car, it applies to the next session; it is
cleared when the session ends.

The current is also limited by the fuse guard (ev_guard.py): with the Alfen
data source on "Energy Management System" the HEMS is the charger's load
balancer.

Fail-open: the setpoint is valid for the charger's ValidityTime (60 s). If
this service stops, the charger keeps the last (guarded) value and then falls
back to its safe current (12 A): the car still charges, at a current that
leaves room for the house on a 25 A fuse.
"""
import json
import math
import os
import signal
import statistics
import sys
import time
from datetime import datetime, timedelta

import config as C
import devices
from alfen import Charger, ModbusError
from ev_guard import EvGuard

PRICES = "/var/lib/hems/prices.json"
SESSION = "/var/lib/hems/charge-session.json"
OVERRIDE = "/var/lib/hems/ev-override.json"
TARGET = "/var/lib/hems/ev-target.json"
STATE = "/run/hems/ev.json"
CHARGER = "/run/hems/charger.json"   # logger: live session incl. its peak power
LIVE = "/run/hems/state.json"        # state.py: SolarFlow values (battery grid charging)
SLOT = timedelta(minutes=C.SLOT_MIN)
H = C.SLOT_MIN / 60


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def slot_of(t):
    return t.replace(minute=t.minute - t.minute % C.SLOT_MIN, second=0, microsecond=0)


_price_cache = (0, {})


def prices():
    """{slot start: all-in price} from the planner's Tibber cache."""
    global _price_cache
    try:
        m = os.path.getmtime(PRICES)
    except OSError:
        return {}
    if m != _price_cache[0]:
        raw = load(PRICES) or []
        _price_cache = (m, {datetime.fromisoformat(x["startsAt"]): x["total"] for x in raw})
    return _price_cache[1]


def plan(now, deadline, need_kwh, power_kw, price):
    """Chosen slot starts (sorted) for need_kwh between now and deadline."""
    slots, t = [], slot_of(now)
    while t < deadline:
        slots.append(t)
        t += SLOT
    if not slots or need_kwh <= 0:
        return []
    known = [price[s] for s in slots if s in price]
    fill = statistics.quantiles(known, n=4)[0] if len(known) > 1 else (known[0] if known else 0.0)
    est = {s: price.get(s, price.get(s - timedelta(days=1), fill)) for s in slots}
    n = math.ceil(need_kwh / (power_kw * H))
    ranked = sorted(slots, key=lambda s: (est[s], s))
    return sorted(ranked[:n])


def target_kwh():
    """The kiosk's target if valid, else EV_TARGET_KWH."""
    kwh = (load(TARGET) or {}).get("kwh")
    if isinstance(kwh, (int, float)) and C.EV_TARGET_MIN <= kwh <= C.EV_TARGET_MAX:
        return kwh
    return C.EV_TARGET_KWH


def decide(now, live, session, override, price, max_w=0, target=None, full=False):
    """(amps, state dict) for this moment. full = the car took no power while
    current was offered (Controller.car_full)."""
    target = C.EV_TARGET_KWH if target is None else target
    st = {"ts": time.time(), "dry_run": C.EV_DRY_RUN, "target_kwh": target,
          "override": override, "slots": []}
    plugged = live["mode3"][:1] not in ("A", "")
    if not plugged or session is None:
        st.update(mode="idle", why="no car" if not plugged else "waiting for the session")
        return 0, st
    start = datetime.fromisoformat(session["start"])
    deadline = start + timedelta(hours=C.EV_WINDOW_H)
    delivered = (live["energy_wh"] - session["start_wh"]) / 1000
    need = target - delivered
    power = (max_w or 0) / 1000
    power = min(power, C.EV_POWER_KW) if power > 2 else C.EV_POWER_KW
    st.update(session_start=session["start"], deadline=deadline.isoformat(timespec="seconds"),
              delivered_kwh=round(delivered, 2), need_kwh=round(max(need, 0), 2), power_kw=round(power, 1))
    if need <= 0.05:                    # before the skip: the target counts for every session
        st.update(mode="done", why=f"{target} kWh charged")
        return 0, st
    if override and override.get("session") == session["start"]:
        st.update(mode="normal", why="skipped from the kiosk: charging now until the target")
        return C.EV_MAX_A, st
    if full:
        st.update(mode="done", full=True, why=f"car full: it took no power for {C.EV_FULL_MIN} min")
        return 0, st
    if now >= deadline:
        st.update(mode="late", why="deadline passed: charging until the target")
        return C.EV_MAX_A, st
    chosen = plan(now, deadline, need, power, price)
    st["slots"] = [{"start": s.isoformat(), "price": price.get(s)} for s in chosen]
    on = slot_of(now) in chosen
    st.update(mode="smart", why="cheap slot" if on else "waiting for a cheap slot")
    return (C.EV_MAX_A if on else 0), st


class Controller:
    def __init__(self):
        self.charger = Charger()
        self.last = None            # (amps, mode) last logged
        self.last_write = 0.0
        self.sent = None
        self.error = None           # last write problem, shown on the page / kiosk
        self.changed_at = 0.0       # when the setpoint last changed (for the check)
        self.checked = True
        self.guard = EvGuard()
        self.idle_since = None      # the car has taken no power while current was offered since then
        self.full = None            # start of the session whose car was found full

    def override(self, session):
        """The skip, bound to the current session; None when it does not apply."""
        ov = load(OVERRIDE)
        if not ov:
            return None
        if session is None:
            return ov                                   # waits for the next session
        if ov.get("session") in (None, "next"):         # bind it to this session
            ov["session"] = session["start"]
            save(OVERRIDE, ov)
            log(f"skip bound to the session from {session['start']}")
            return ov
        if ov["session"] != session["start"]:           # an old session's skip
            os.remove(OVERRIDE)
            log("old skip removed")
            return None
        return ov

    def step(self):
        now = datetime.now().astimezone()
        live = self.charger.read()
        session = load(SESSION)
        if session is None and live["mode3"][:1] in ("A", "") and os.path.exists(OVERRIDE):
            ov = load(OVERRIDE) or {}
            if ov.get("session") not in (None, "next"):   # its session has ended
                os.remove(OVERRIDE)
                log("skip cleared (car unplugged)")
        live_session = (load(CHARGER) or {}).get("session") or {}
        amps, st = decide(now, live, session, self.override(session), prices(), live_session.get("max_w"),
                          target_kwh(), self.car_full(live, session, time.time()))
        # fuse guard: the HEMS is the charger's load balancer
        try:
            p1 = devices.read_p1()
        except Exception:
            p1 = None
        sf = (load(LIVE) or {}).get("sf") or {}
        bat_in = sf.get("grid_to_bat_w") if time.time() - sf.get("ts", 0) < 10 else 0
        self.guard.observe(time.time(), p1["phases_w"] if p1 else None, p1["msg"] if p1 else None,
                           live["currents_a"], bat_in)
        wanted = amps
        amps, gwhy = self.guard.allow(time.time(), wanted)
        if gwhy != "plan":
            st["why"] = f"{st['why']}; {gwhy}"
        st["guard"] = {"wanted_a": wanted, "other_a": None if self.guard.other is None else round(self.guard.other, 1),
                       "phases_w": p1["phases_w"] if p1 else None}
        st["set_a"] = amps
        if (amps, st["mode"]) != self.last:
            if gwhy != "plan":
                log(f"guard: {wanted} A wanted, {amps} A allowed ({gwhy})")
            log(f"{st['mode']}: {amps} A ({st['why']}"
                + (f", {st.get('delivered_kwh')}/{st['target_kwh']} kWh, {len(st['slots'])} slots planned" if st["mode"] == "smart" else "")
                + ")" + (" [dry run]" if C.EV_DRY_RUN else ""))
            self.last = (amps, st["mode"])
        if not C.EV_DRY_RUN and (amps != self.sent or time.time() - self.last_write >= C.EV_WRITE_S):
            self.write(amps)
        self.check(live, amps)
        st["error"] = self.error
        st["charger"] = {"mode3": live["mode3"], "power_w": live["power_w"], "max_a": live["max_a"],
                         "valid_s": live.get("valid_s"), "ems_used": live.get("ems_used")}
        save(STATE, st)

    def car_full(self, live, session, now):
        """True once this session's car took no power for EV_FULL_MIN while the
        charger offered at least EV_MIN_A (Mode 3 B = connected, not charging).
        Forgotten at plug-out (and on a restart, when it is found again)."""
        if session is None:
            self.idle_since = self.full = None
            return False
        if self.full != session["start"]:
            offered = (self.sent or 0) >= C.EV_MIN_A and live["max_a"] >= C.EV_MIN_A
            if offered and live["mode3"][:1] == "B" and live["power_w"] < C.EV_FULL_W:
                self.idle_since = self.idle_since or now
                if now - self.idle_since >= C.EV_FULL_MIN * 60:
                    self.full = session["start"]
                    log(f"car full: no power for {C.EV_FULL_MIN} min at {live['max_a']:g} A, "
                        f"{(live['energy_wh'] - session['start_wh']) / 1000:.1f} kWh this session")
            else:
                self.idle_since = None
        return self.full == session["start"]

    def write(self, amps):
        try:
            self.charger.set_max_current(amps)
        except ModbusError as e:
            msg = ("charger only allows monitoring (Meter + EMS monitoring): it does not accept a current from the HEMS"
                   if "exception 1" in str(e) else f"write failed: {e}")
            if msg != self.error:
                log(msg)
            self.error, self.last_write = msg, time.time()     # retry at the normal pace
            return
        if self.error:
            log("writes accepted again")
        if amps != self.sent:
            self.changed_at, self.checked = time.time(), False
        self.error, self.sent, self.last_write = None, amps, time.time()

    def check(self, live, amps):
        """Once, 20 s after a change: did the charger apply it?"""
        if self.checked or C.EV_DRY_RUN or self.error or time.time() - self.changed_at < 20:
            return
        self.checked = True
        applied = live["max_a"]
        ok = abs(applied - min(amps, C.EV_MAX_A)) < 0.5 or (amps < 6 and applied < 6)
        log(f"check: set {amps} A, charger applies {applied} A, {live['power_w']} W, Mode 3 {live['mode3']}"
            + ("" if ok else "  <-- NOT APPLIED"))

    def release(self, *_):
        """Stop without a final write: an unguarded current could overload a
        phase. The charger keeps the last guarded value, then its safe current."""
        log("stopping: the charger falls back to its safe current within 60 s")
        sys.exit(0)


def main():
    if not C.EV_ENABLED:
        save(STATE, {"ts": time.time(), "mode": "disabled", "why": "EV_ENABLED = False"})
        log("EV smart charging disabled")
        while True:
            time.sleep(3600)
    ctl = Controller()
    signal.signal(signal.SIGTERM, ctl.release)
    signal.signal(signal.SIGINT, ctl.release)
    log(f"EV smart charging started ({'DRY-RUN' if C.EV_DRY_RUN else 'LIVE'}): "
        f"{target_kwh()} kWh within {C.EV_WINDOW_H} h of plug-in")
    while True:
        t0 = time.monotonic()
        try:
            ctl.step()
        except Exception as e:
            log(f"step failed: {e}")
        time.sleep(max(0.5, C.EV_LOOP_S - (time.monotonic() - t0)))


if __name__ == "__main__":
    main()
