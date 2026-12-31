"""Shared HEMS settings. All tunables live here."""

# --- devices (local network) ---------------------------------------------
SOLARFLOW = "http://192.168.2.32"    # starting point; devices.py rediscovers on change
P1_METER = "http://192.168.2.10"     # starting point; devices.py rediscovers on change
ALFEN = "192.168.2.38"               # EV charger, Modbus TCP; alfen.py rediscovers on change

# --- location (approximate, for the weather and the sun) ----------------------
LAT, LON = 52.1, 5.1

# --- battery -----------------------------------------------------------------
CAPACITY_KWH = 8.16          # built-in 2.40 + 2x AB3000L 2.88 (measured 8.0-8.3)
MIN_SOC = 10                 # % fallback; the planner uses the device minSoc
MAX_SOC = 97                 # % fallback; the planner uses the device socSet (wear uses these)
CHARGE_MAX_W = 2000          # AC grid charging limit
DISCHARGE_MAX_W = 2000       # AC output limit: 2 kW is the safe power since 2026-12-31 (user; 1.6 kW
                             # before). The device's own limit (inverseMaxPower) is 2000 W too
ETA_CHARGE = 0.93            # AC -> cells   (to be replaced by measured value)
ETA_DISCHARGE = 0.93         # cells -> AC   (to be replaced by measured value)
ETA_SOLAR_DC = 0.97          # solar -> cells (MPPT)
ETA_SOLAR_AC = 0.95          # solar -> AC output (MPPT + inverter)
# wear per kWh delivered (AC) = price / lifetime energy. The EUR 2500 paid also
# covers the solar panels; the battery share is an assumption.
BATTERY_PRICE_EUR = 2000
BATTERY_CYCLES = 6000        # Zendure rating
AVG_HEALTH = 0.85            # average remaining capacity over its life
# Cycle-limited wear (battery dies only by cycling): about EUR 0.059/kWh.
WEAR_CYCLE_LIMITED = round(BATTERY_PRICE_EUR / (CAPACITY_KWH * (MAX_SOC - MIN_SOC) / 100
                                                * BATTERY_CYCLES * AVG_HEALTH * ETA_DISCHARGE), 3)
# But at the measured ~0.75 cycles/day (Nov-Dec 2026) 6000 cycles take ~20
# years, while calendar aging and the electronics will likely end its life
# after 12-15 years, so part of the cycle budget is never used. Then an
# extra cycle costs only the capacity it takes away (~EUR 0.015/kWh).
# 2026-12-10: 0.04 chosen between the two. 2026-12-21 (user decision): 0.02,
# because after saldering the battery cycles ~0.4-0.7 times a day, so calendar
# aging, not cycling, ends its life.
WEAR_EUR_PER_KWH = 0.02

# Net metering (saldering) ends on this date. Before it, an exported kWh is
# netted against an imported one at the same all-in price (we import far more
# than we export over the year). Only the web page's profit history uses this:
# exports before the date at the all-in price, after it at EXPORT_PRICE. The
# planner values exports at the spot price (since 2026-12-24, a week early).
# None = no net metering.
SALDERING_UNTIL = "2027-01-01"

# Value of exported energy (battery or solar) in the web page's profit, for
# slots after saldering ends (before it: the all-in price).
# "energy" = Tibber's market part of the price per slot (all-in price minus
# energy tax and VAT); or a fixed number in EUR/kWh.
EXPORT_PRICE = "energy"

# --- house -------------------------------------------------------------------
# Flat house load: the planner's fallback when the energy log has fewer than
# 2 days at home (forecast.py).
# Measured Nov-Dec 2026: 22.5 kWh/day without the car, ~1.1 kW in peak hours.
HOUSE_LOAD_W = 900

# --- planner -----------------------------------------------------------------
# Self-consumption plan (planner v2, live since 2026-12-22; v1 was retired the
# same day): grid charging, solar and battery use against a house load and a
# solar forecast, with the import price (all-in) and the export price per slot
# (Tibber's spot price = the 'energy' part).
LOAD_FC_DAYS = 7             # house load forecast: mean of the same slot over this many days
# Solar forecast (since 2026-12-31): the sun on the panels (sun.py) x what the panels
# made of it over the last days, learned from the energy log (forecast.py)
PANEL_TILT, PANEL_AZIMUTH = 35, 0   # assumed: 35 deg, south (- = east); the factor per hour corrects the rest
SOLAR_LEARN_DAYS = 21
SOLAR_FC_DAYS = 3            # without weather data: the mean of this many days
AWAY_DAY_FRACTION = 0.4      # days below this share of a typical day (75th percentile) count as away
SLOT_MIN = 15
MIN_ACTION_W = 100           # planned power below this counts as HOLD
END_VALUE_QUANTILE = 0.25    # value of energy left at horizon end: this price
                             # quantile x ETA_DISCHARGE - wear

# --- executor ----------------------------------------------------------------
# DRY_RUN = compute and log commands, never send them. Live since 2026-11-24
# (the Zendure app is in custom mode with all schedules deleted).
EXECUTOR_DRY_RUN = False
EXEC_INTERVAL_S = 2          # control loop period
WRITE_MIN_INTERVAL_S = 6     # settle time after a power change (device ramp + P1 delay)
TARGET_GRID_W = 10           # discharge aims for this much import (small margin against export)
DEADBAND_W = 15              # ignore smaller output corrections
# Solar following (HOLD / SELL_SOLAR with sun, SELF with a full battery): the output
# follows what the panels give, steered by the battery's own power, so the battery
# neither charges nor discharges (see executor.py)
SOLAR_ON_W = 15              # HOLD feeds solar to the house from this solar input ...
SOLAR_OFF_W = 5              # ... until it drops below this (then acMode 1, as at night)
SOLAR_SWITCH_S = 600         # after feeding switched on or off, keep it at least this long
SOLAR_BAT_W = 15             # battery power above this: the output is off the solar
SOLAR_MARGIN_W = 5           # a step down goes this far below the solar
SOLAR_STEP_W = 25            # battery idle: try this much more output ...
SOLAR_STEP_MAX_W = 200       # ... twice as much after each try the panels covered
SOLAR_TRY_S = 30             # wait between tries; twice as long after each try the
SOLAR_TRY_MAX_S = 300        # battery had to fill in, up to this
# The device shows other limits than were sent this long ago -> send them again,
# waiting twice as long each time while it keeps differing (up to RESEND_MAX_S)
RESEND_S = 30
RESEND_MAX_S = 600
# fuse guard (guard.py): the meter reports watts, not amps, so keep a margin
# below the fuse for power factor, low mains voltage and reaction time
BATTERY_PHASE = 2            # index into phases_w: L3
FUSE_A = 25
SAFE_A = 24
LINE_V = 230
SAFE_PHASE_W = SAFE_A * LINE_V   # 5520 W
GUARD_WINDOW_S = 30          # use the highest other load seen in this window
GUARD_MIN_DATA_S = 10        # data needed before charging may start
GUARD_RAISE_S = 30           # min time between raising the charge power
GUARD_DEADBAND_W = 50        # ignore smaller corrections
GUARD_AC_LAG_S = 6           # the P1 may still show battery power from this long ago
P1_STALE_S = 10              # P1 messageId unchanged this long -> stop discharging
PLAN_STALE_S = 20 * 60       # older plan -> BYPASS

# --- EV smart charging (ev.py) ----------------------------------------------
# Each time the car is plugged in, EV_TARGET_KWH is charged in the cheapest
# 15-min slots before plug-in + EV_WINDOW_H. Outside those slots the charger
# gets 0 A. The kiosk can skip the wait: the session then charges at once, until
# the same target.
# Fail-open: if ev.py stops writing, the charger returns to its safe current
# (12 A) after its ValidityTime (60 s) and charges normally.
EV_ENABLED = True
EV_DRY_RUN = False           # True = log decisions only, write nothing to the charger
EV_TARGET_KWH = 40           # default; the kiosk can set 20..60 in steps of 5 (/var/lib/hems/ev-target.json)
EV_TARGET_MIN, EV_TARGET_MAX, EV_TARGET_STEP = 20, 60, 5
EV_WINDOW_H = 24
EV_MAX_A = 16                # current in charge slots (station limit 16 A, 3-phase)
EV_POWER_KW = 11.0           # planning power until the session has measured it
EV_WRITE_S = 10              # re-send the setpoint this often (ValidityTime is 60 s)
# A car that takes no power for EV_FULL_MIN while current is offered (Mode 3 B:
# connected, not charging) is full, or its own charge limit is reached: the
# session counts as done (0 A). The kiosk's skip still gives normal charging.
EV_FULL_MIN = 10
EV_FULL_W = 100              # below this the car takes no power
# Fuse guard for the car (ev_guard.py). With the Alfen data source set to
# "Energy Management System" the charger no longer reads the P1 meter itself:
# the HEMS is its load balancer. Car current = SAFE_A - highest other load on
# any phase (the car draws on all three). Battery grid charging does not count
# as other load (the battery guard yields to the car instead). The charger's
# own safe current (12 A) applies when the HEMS stops writing for 60 s.
EV_LOOP_S = 2                # control loop period
EV_MIN_A = 6                 # IEC 61851 minimum; below it the car is paused (0 A)
EV_NO_P1_A = 6               # without fresh P1 data: the minimum
EV_GUARD_WINDOW_S = 10       # highest other load seen in this window
EV_GUARD_RAISE_S = 20        # min time between raising the car current
EV_CAR_LAG_S = 6             # the P1 may still show car current from this long ago
