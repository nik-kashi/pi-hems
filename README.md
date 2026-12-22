# pi-hems

A lightweight Home Energy Management System on a Raspberry Pi 3B+.

First goal: optimise charging and discharging of a **Zendure SolarFlow 2400 Pro**
(PV + home battery) using local device data and **Tibber** dynamic prices.

<p align="center"><img src="docs/screenshot.png" width="320" alt="HEMS status screen on the 3.5&quot; TFT"></p>

<p align="center"><sub>Status screen (3.5" TFT, portrait): energy flow between solar, grid, battery and home; weather; 15-min prices for today + tomorrow coloured by the plan; current plan step; CPU/RAM/disk.</sub></p>

## Hardware

| Part | Notes |
|---|---|
| Raspberry Pi 3 Model B+ | DietPi 64-bit (Debian 13 Trixie), Ethernet only, 32 GB microSD (since 2026-12-12; the first card died) |
| 3.5" SPI TFT (ILI9486) | removed 2026-12-12; was a 480x320 portrait status display (`piscreen` overlay). `display.py` still runs headless for the web page's live state |
| Zendure SolarFlow 2400 Pro | + 2 extra battery packs, local zenSDK HTTP API |
| Alfen Eve (NG910, 3-phase, 16 A) | EV charger; OCPP stays with Joulo. The Pi sets its max current over Modbus TCP and is its load balancer (ALB protocol "Energy Management System"; safe current 12 A when the Pi stops writing) |
| Zendure Smart Meter P1 | reads the DSMR P1 port, local HTTP API, 3-phase |
| Tibber | dynamic price contract, 15-minute prices via GraphQL API |

## Architecture

```
Zendure P1 meter ───(LAN, read)───────┐
SolarFlow 2400 Pro ─(LAN, control)────┼──► Pi ──► web page + JSON API (port 80)
Alfen Eve ─────────(Modbus, control)──┘    │
                                           ├──► energy log, price archive (15-min CSV)
Tibber API (prices) ──────────────────────►┘
```

All device communication is local (`GET /properties/report`,
`POST /properties/write`). Writes always set `smartMode=1` so the device
does not write them to flash. `EXECUTOR_DRY_RUN` in `config.py` decides
whether commands are actually sent.

## Planner

Two planners run every slot. Until `PLANNER_V2_FROM` (2026-12-22; was 2026-12-25) v1 was live
and v2 runs in shadow; from that date v2 is live and v1 is the shadow. The live
plan goes to `/run/hems/plan.json` (the executor follows it), the other to
`/run/hems/plan-shadow.json`; the web page shows both, and
`/var/lib/hems/plan-compare-YYYY-MM.csv` logs both side by side.

### v2: self-consumption (live since 2026-12-22)

Built for the end of saldering (2027-01-01): Tibber then pays only the spot
price (the `energy` part of the price) for exports, while an imported kWh costs
1.21 x spot + EUR 0.1357. So a kWh used in the house is worth 16-18 ct more
than one exported. v2 plans six flows per slot against a **house load
forecast** and a **solar forecast** (`forecast.py`):

```
minimise  sum p_t (g - eta_pv sh - dh) - x_t (eta_pv sx + dx) + wear (dh + dx) - V_end SOC_end
SOC_t = SOC_t-1 + eta_c g + eta_s sb - (dh + dx) / eta_d      minSoc <= SOC <= socSet
eta_pv sh + dh <= house load forecast    sb + sh + sx <= solar forecast
eta_pv (sh + sx) + dh + dx <= 1.6 kW     g <= 2 kW (fuse guard)
```

g grid -> battery, sb/sh/sx solar -> battery/house/grid, dh/dx battery ->
house/grid; p = all-in import price; x = export price per slot (the all-in price
while saldering lasts, then spot). The first slot becomes a mode:

| Mode | SolarFlow (executor) |
|---|---|
| CHARGE | acMode 1, inputLimit = planned W (fuse guard) |
| HOLD | battery idle; with sun acMode 2, outputLimit = min(solar, house): solar feeds the house, the surplus charges the battery; without sun as BYPASS |
| SELF | zero-export load follower up to 1.6 kW |
| SELL_SOLAR | outputLimit = min(solar, house + planned export): sells solar directly (e.g. in the morning when the day's surplus will not fit in the battery) |
| EXPORT | outputLimit = min(1.6 kW, house + planned export) |

An export price <= 0 never exports (SELL_SOLAR acts as HOLD, EXPORT as SELF).
The proposal behind v2 and its simulation are in `tools/sim/season_sim.py`.

### v1: price arbitrage

Each 15-minute slot gets one mode:

| Mode | Battery |
|---|---|
| CHARGE | charge from the grid |
| BYPASS | hold; house runs on grid (solar may still charge) |
| DISCHARGE | until saldering ends (`SALDERING_UNTIL`, 2027-01-01): planned power (up to 1600 W), exporting what the house does not use; after that: self-use, cover house load, never export |

A charge/discharge pair is only worth it when

```
discharge price > charge price / (eta_charge * eta_discharge) + wear
```

The planner solves this over the whole known price horizon (up to ~44 h after
13:00) as a linear program and re-plans every slot with the measured SOC.

## Components (`hems/`)

| File | Purpose |
|---|---|
| `devices.py` | Read P1 meter and SolarFlow over the local API |
| `tibber.py` | Fetch Tibber 15-min prices, cache in `/var/lib/hems/prices.json`, background refresh; price archive `prices-YYYY-MM.csv` with backfill. Only the planner fetches; the other services read the cache file |
| `display.py` | Live state for the web page (`/run/hems/state.json`: P1 + SolarFlow every 2 s, energy flow, weather, CPU/RAM/disk); runs headless without the TFT. Status screen when `/dev/fb1` exists: 2x2 Solar/Grid/Battery/Home tiles with energy-flow arrows, weather, price chart (today + tomorrow, coloured by plan), plan, CPU/RAM/disk; dims between sunset and sunrise |
| `weather.py` | Current temperature + weather code from Open-Meteo (no key), every 15 min |
| `alfen.py` | Modbus TCP client for the Alfen Eve charger: reads power, phase currents, Mode 3 state, current limits, lifetime kWh; writes the EMS max current (register 1210). One persistent connection (the charger allows two), rediscovers the charger on the /24 |
| `logger.py` | Samples every 5 s; 15-min energy totals by operating mode plus energy, peak and time above 25 A per phase in `/var/lib/hems/energy-YYYY-MM.csv`. A restart continues the running interval. Also samples the EV charger: `car_wh`/`car_max_w` per 15 min, live values in `/run/hems/charger.json`, finished sessions in `/var/lib/hems/charge-sessions.csv` |
| `config.py` | All tunables: device IPs, battery capacity/limits, efficiencies, wear cost, shadow mode |
| `planner.py` | Linear-program battery plans over all known 15-min prices: v1 (CHARGE / BYPASS / DISCHARGE) and v2 (CHARGE / HOLD / SELF / SELL_SOLAR / EXPORT); live + shadow plan; `hems-plan [--v1\|--v2]` prints them |
| `forecast.py` | House load forecast (mean of the same slot over the last 7 days at home; holiday days are detected and left out) and solar forecast (last 3 days) from the energy log; `python3 forecast.py` prints them |
| `guard.py` | Fuse guard: limits grid charging to the spare capacity on the battery's phase (L3, 24 A of 25 A); no P1 data = no grid charging |
| `executor.py` | Turns the current plan slot into SolarFlow commands (`acMode`, `inputLimit`, `outputLimit`, always `smartMode=1`); v1: fixed planned output during saldering, zero-export load follower after it; v2 modes follow the house load from the P1 meter (see Planner). P1 data counts as stale when the meter does not answer or its `messageId` stops moving |
| `ev.py` | EV smart charging: each session gets `EV_TARGET_KWH` (40) in the cheapest 15-min slots before plug-in + `EV_WINDOW_H` (24 h); sets the Alfen max current (16 A / 0 A) over Modbus every 10 s; skip from the kiosk = normal charging for that session; fail-open (stops writing -> the charger's 12 A safe current after 60 s) |
| `ev_guard.py` | Fuse guard for the car: with the Alfen data source on "Energy Management System" the HEMS is the charger's load balancer. Car current = 24 A − highest other load on any phase (P1, car and battery grid charging left out), cuts at once, raises every 20 s, pause below 6 A, 6 A without P1 data; charger safe current 12 A if the HEMS stops |
| `web.py` + `web/index.html` | Read-only web page on port 80 (`http://hems.home/` via the router DNS, or `http://hems.local/`): energy flow, prices + plan, executor, system; JSON at `/api/state`. Clicking the price chart opens the price history (14 d / 30 d / 90 d / 1 year by month): kWh in (grid charging, solar) and out (used in house, exported), average prices, and profit = saved (battery/solar used in the house × full price) + earned (export × all-in price during saldering, then × `EXPORT_PRICE` from config) − grid charging − battery wear; JSON at `/api/history`. EV API: `GET /api/ev`, `POST /api/ev/skip` and `/api/ev/resume` with header `X-API-Key` (`HEMS_API_KEY` in `/etc/hems/secrets.env`) |
| `report.py` | `hems-report [YYYY-MM-DD]`: measured charge/discharge efficiency, round trip, standby drain |

## Setup

1. Flash DietPi (RPi 2/3/4 ARMv8 image), headless, Ethernet, SSH key.
2. Append `boot/config.txt.snippet` to `/boot/firmware/config.txt`, reboot.
3. `apt install python3 python3-pil python3-numpy python3-scipy fonts-dejavu-core avahi-daemon rsync`
   (avahi makes the Pi reachable as `hems.local`)
4. Enable the Zendure local API in the Zendure app (add HEMS).
5. Store the Tibber token on the Pi (root-only, never in git):
   ```bash
   ssh -t root@<pi> 'read -rsp "Tibber token: " t; echo; umask 077; mkdir -p /etc/hems; printf "TIBBER_TOKEN=%s\n" "$t" > /etc/hems/secrets.env'
   ```
6. Set the device IPs in `hems/config.py` as a starting point (they are rediscovered
   automatically if they change), then `./deploy.sh root@<pi>`.
7. Change the default root password (`passwd`), then allow SSH keys only: copy
   `ssh/00-hems-keyonly.conf` to `/etc/ssh/sshd_config.d/` and `systemctl reload ssh`.
   Check that key login works first; `deploy.sh` does not do this step.

## Status

- [x] OS, display, live data, Tibber prices
- [x] Energy logger to measure real losses
- [x] Planner v1 (LP, shadow mode): plan + decision log, shown on the TFT
- [ ] Measured efficiencies and confirmed battery capacity / wear cost
- [x] Executor (dry-run): commands logged, not sent
- [x] P1 export sign verified (export = negative `total_power`)
- [x] Live since 2026-11-24 13:34 (Zendure app: custom mode, all schedules deleted)
- [x] Load forecast instead of fixed house load (planner v2, shadow from 2026-12-21, live since 2026-12-22)
- [ ] Solar forecast from the weather (Open-Meteo tilted irradiance x a factor learned from the log)
- [ ] Daily regime label (DARK / SHOULDER / SUNNY) with guard rails
- [x] Confirmed on the device (2026-12-22, `tools/solartest.py`): in acMode 2, solar above outputLimit charges the battery and the battery does not discharge (HOLD, SELL_SOLAR)

## Read-only SD card

Since 2026-12-12 the SD card is read-only (the old card wore out). A small
init script (`bin/hems-overlay-init`, `init=` in `cmdline.txt`) puts a RAM
overlay over the card before systemd starts. Everything written goes to RAM
and is gone after a reboot. The SD card is at `/media/root-ro` (read-only)
and the RAM layer is at `/media/root-rw`. If the overlay fails, the Pi boots
normally with the card read-write.

- **Data:** `/var/lib/hems` lives in RAM. `hems-sync` keeps it in
  `live/var/lib/hems` on the HEMS-BACKUP stick. `hems-data.service` restores
  it at boot before the HEMS services start and saves it at shutdown, and
  `hems-sync.timer` saves it every hour. A power cut loses at most the last
  hour. If the stick is missing at boot, the services run on the card's old
  copy and saves stay off until `hems-sync restore` succeeds, so old data
  never overwrites the stick.
- **Deploy:** `deploy.sh` runs `hems-persist`, which copies `/opt/hems`,
  `/etc/hems`, `/etc/systemd/system` and `/usr/local/bin` from RAM to the
  card. For other files, run `hems-persist /path/to/file`.
- **Maintenance** (e.g. `apt upgrade`): `hems-ro off && reboot`, do the work,
  then `hems-ro on && reboot`. `hems-ro` on its own shows the status.
- **Emergency off** from another computer: remove
  `init=/usr/local/bin/hems-overlay-init` from `cmdline.txt` on the card's
  boot partition.
- There is no swap while the card is read-only (RAM use is about 200 of 954 MB).

## Backup and restore

A USB stick labelled `HEMS-BACKUP` (ext4) in the Pi gets a nightly backup at
03:30 (`bin/hems-backup`, `hems-backup.timer`): the Tibber token, the energy
log and price archive in `/var/lib/hems`, the deployed code, the HEMS systemd
units, SSH settings and the DietPi/boot config. One `hems-YYYY-MM-DD.tar.gz`
per day (about 300 KB); after 60 days only the first archive of each month is
kept. The stick is mounted only while the backup runs. Result:
`journalctl -u hems-backup`; run one now: `systemctl start hems-backup`.

Restore on a fresh DietPi card (done for real on 2026-12-12, about 15 minutes):

1. Flash the DietPi RPi234 ARMv8 image. Before the first boot, set in
   `dietpi.txt` on the card: `AUTO_SETUP_AUTOMATED=1`,
   `AUTO_SETUP_NET_HOSTNAME=hems`, `AUTO_SETUP_TIMEZONE=Europe/Amsterdam`,
   `AUTO_SETUP_SSH_SERVER_INDEX=-2` (OpenSSH), `AUTO_SETUP_SSH_PUBKEY=<your key>`;
   append `boot/config.txt.snippet` to `config.txt`.
2. Boot with the stick in; first-run setup takes ~5 min (two reboots). The
   router's DHCP reservation gives it the same IP.
3. Restore. Copying selectively keeps the fresh card's boot and network config:

```
mount -o ro /dev/disk/by-label/HEMS-BACKUP /mnt
mkdir /root/restore && tar -xzf /mnt/hems/hems-YYYY-MM-DD.tar.gz -C /root/restore
umount /mnt; cd /root/restore
cp -a etc/hems /etc/; cp -a var/lib/hems /var/lib/; cp -a opt/hems /opt/
cp -a usr/local/bin/hems-* /usr/local/bin/
cp -a etc/systemd/system/hems-* /etc/systemd/system/
cp -a etc/ssh/sshd_config.d/00-hems-keyonly.conf /etc/ssh/sshd_config.d/
apt install python3 python3-pil python3-numpy python3-scipy fonts-dejavu-core avahi-daemon rsync
systemctl daemon-reload; systemctl restart ssh
systemctl enable hems-data          # enable only: starting it restores the stick copy over /var/lib/hems
systemctl enable --now hems-hdmi-off hems-backup.timer hems-sync.timer hems-display hems-logger hems-planner hems-executor hems-ev hems-web
```

4. Make the SD card read-only again: `hems-ro on && reboot`. At boot,
   `hems-data` restores `/var/lib/hems` from the stick's hourly copy
   (`live/var/lib/hems`), which is newer than the nightly archive.

## Findings

- **Zendure app modes overwrite local commands.** In the app's self-consumption
  mode the device's own loop writes `acMode`/`outputLimit` (with `smartMode=1`)
  and overrides local BYPASS within ~12 s and CHARGE within ~22 s. A hybrid
  (app self-consumption + local charge/hold) is not possible; the app must be
  in a mode that does not control the battery. **Custom mode with all
  schedules deleted works**: local commands hold. (Test 2026-11-24, `tools/zcheck.py`.)
- **SOC limits come from the device.** The planner reads `minSoc`/`socSet`
  (as set in the Zendure app) every 30 s and re-plans when they change, so
  e.g. a 60 % charge limit while away is respected; `config.py` values are
  the fallback. HEMS never writes these limits. The wear cost is a fixed
  config value (`WEAR_EUR_PER_KWH`, €0.02/kWh since 2026-12-21, was €0.04:
  below the cycle-limited €0.059, because calendar aging, not cycling, will
  likely end the battery's life).
- **Price history** is kept in `/var/lib/hems/prices-YYYY-MM.csv` by the
  planner. Tibber's `priceInfoRange(resolution: QUARTER_HOURLY, first, after)`
  returns quarter-hour prices at least a year back (max 672 per request, cursor
  = base64 of an ISO time); the planner fills any gap on start (first run: one
  year, about a minute). Tibber's DAILY total equals the mean of the 96
  quarter-hours. Each price is also split into `energy` (market part) and `tax`;
  the archive keeps `energy` as the default export price.
- The TFT backlight is wired permanently on (GPIO22 has no effect), so
  night mode can only dim the image, not switch the backlight off. HDMI
  output is switched off at boot (`hems-hdmi-off`).
- Device IPs can change on DHCP renewal (the P1 meter moved overnight).
  `devices.py` rescans the /24 after 3 failed reads and shares the new
  address via `/run/hems/addresses.json`. DHCP reservations are still advised.
- Native self-consumption reacts to load steps in 10-20 s and keeps the grid
  within about +-15 W in steady state.
