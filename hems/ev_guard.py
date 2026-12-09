"""Fuse guard for the EV charger: the HEMS is the charger's load balancer.

With the Alfen data source on "Energy Management System" the charger follows
only the current the HEMS sends (ev.py). This module computes the highest
safe car current from the P1 meter, per phase (the car draws on all three):

  other_i = phase_i current - car current - battery grid charging (L3 only)
  allowed = SAFE_A - highest other_i of the last EV_GUARD_WINDOW_S seconds

The P1 reading lags the charger in both directions, so (like guard.py) the
highest car current of the last EV_CAR_LAG_S seconds is subtracted. Cuts are
immediate, raises at most every EV_GUARD_RAISE_S. Below EV_MIN_A the car is
paused (0 A). Without fresh P1 data: EV_NO_P1_A. Battery charging from the
grid is left out of "other" because the battery guard (guard.py) already
backs off for the car; counting it here too would make both shrink.
"""
from collections import deque

import config as C


class EvGuard:
    def __init__(self):
        self.hist = deque()          # (t, highest other current over the phases, A)
        self.car = deque()           # (t, highest car phase current, A)
        self.last_msg = None
        self.last_good = None
        self.limit = 0
        self.last_raise = -1e9
        self.other = None            # for the log / page

    def observe(self, now, phases_w, msg, car_a, battery_in_w):
        """phases_w = P1 per phase in W (+ import) or None; car_a = charger
        currents per phase; battery_in_w = SolarFlow AC charging from grid."""
        self.car.append((now, max(car_a)))
        while now - self.car[0][0] > C.EV_CAR_LAG_S:
            self.car.popleft()
        if phases_w is None or (msg is not None and msg == self.last_msg):
            return                                   # no new reading
        if self.last_good is not None and now - self.last_good > C.P1_STALE_S:
            self.hist.clear()
        self.last_good, self.last_msg = now, msg
        car = max(a for _, a in self.car)
        others = []
        for i, w in enumerate(phases_w):
            a = w / C.LINE_V - car
            if i == C.BATTERY_PHASE:
                a -= max(0, battery_in_w or 0) / C.LINE_V
            others.append(a)
        self.hist.append((now, max(others)))
        while self.hist and now - self.hist[0][0] > C.EV_GUARD_WINDOW_S:
            self.hist.popleft()

    def allow(self, now, wanted):
        """(amps, reason) for the wanted current (0 = car should not charge)."""
        if wanted <= 0:
            self.limit = 0
            return 0, "plan"
        if self.last_good is None or now - self.last_good > C.P1_STALE_S or not self.hist:
            self.limit = min(wanted, C.EV_NO_P1_A)
            return self.limit, "no P1 data -> minimum current"
        self.other = max(o for _, o in self.hist)
        spare = int(C.SAFE_A - self.other)          # whole amps, rounded down
        target = max(0, min(wanted, spare))
        if target < C.EV_MIN_A:
            target = 0
        if target < self.limit or target == 0:
            self.limit = target                      # cut now
        elif target > self.limit and now - self.last_raise >= C.EV_GUARD_RAISE_S:
            self.limit, self.last_raise = target, now
        why = "plan" if self.limit >= wanted else \
              f"fuse guard: other load {self.other:.1f} A on the busiest phase"
        return self.limit, why
