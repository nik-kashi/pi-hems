#!/usr/bin/env python3
"""HEMS web page for the local network.

  GET  /                the page (hems/web/index.html)
  GET  /api/state       live state, plan, executor status and prices as JSON
  GET  /api/history     daily price/battery history for the last year as JSON
  GET  /api/ev          EV smart charging state (ev.py)
  POST /api/ev/skip     normal charging for this (or the next) session
  POST /api/ev/resume   undo the skip: back to smart charging
  POST /api/ev/target   {"kwh": 20..60, step 5}: the energy per session

Everything comes from files the other services already write, so the web
page never talks to the devices itself. The POST endpoints only write the
override and target files that ev.py reads, and need the header X-API-Key with
HEMS_API_KEY from /etc/hems/secrets.env (none set = no writes at all).
"""
import csv
import hmac
import ipaddress
import json
import os
import socket
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config as C

PORT = int(os.environ.get("HEMS_WEB_PORT", "80"))
HERE = os.path.dirname(os.path.abspath(__file__))
FILES = {
    "state": "/run/hems/state.json",
    "plan": "/run/hems/plan.json",
    "executor": "/run/hems/executor.json",
    "charger": "/run/hems/charger.json",
    "ev": "/run/hems/ev.json",
}
EV_OVERRIDE = "/var/lib/hems/ev-override.json"
EV_TARGET = "/var/lib/hems/ev-target.json"
SESSION = "/var/lib/hems/charge-session.json"
API_KEY = os.environ.get("HEMS_API_KEY", "")
PRICES = "/var/lib/hems/prices.json"
DATA_DIR = "/var/lib/hems"
HISTORY_DAYS = 366
SALDERING_END = datetime.fromisoformat(C.SALDERING_UNTIL).date() if C.SALDERING_UNTIL else None


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _prices():
    raw = _load(PRICES) or []
    today = datetime.now().astimezone().date()
    keep = {today, today + timedelta(days=1)}
    return [{"start": x["startsAt"], "price": x["total"], "level": x["level"]}
            for x in raw if datetime.fromisoformat(x["startsAt"]).date() in keep]


def api_state():
    out = {k: _load(v) for k, v in FILES.items()}
    if out["plan"]:
        out["plan"]["slots"] = out["plan"]["slots"][:200]
    out["prices"] = _prices()
    out["ev_override"] = _load(EV_OVERRIDE)   # fresher than ev.json right after a skip
    kwh = (_load(EV_TARGET) or {}).get("kwh")
    if out["ev"] and kwh:
        out["ev"]["target_kwh"] = kwh            # likewise right after a target change
    out["server_time"] = time.time()
    return out


# ---- history -------------------------------------------------------------------
_file_cache = {}   # path -> (mtime, parsed)


def _cached(path, parse):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _file_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        val = parse(path)
    except (OSError, ValueError, KeyError):
        return None
    _file_cache[path] = (mtime, val)
    return val


def _parse_prices(path):
    """{slot epoch: (all-in price, export price)} plus {date: [sum, n]} for one month."""
    slots, days = {}, {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            t, p = datetime.fromisoformat(r["start"]), float(r["total"])
            if SALDERING_END and t.date() < SALDERING_END:
                e = p                               # netted at the all-in price
            elif C.EXPORT_PRICE == "energy":
                e = float(r["energy"]) if r.get("energy") else p
            else:
                e = float(C.EXPORT_PRICE)
            slots[int(t.timestamp())] = (p, e)
            d = days.setdefault(t.date().isoformat(), [0.0, 0])
            d[0] += p
            d[1] += 1
    return slots, days


def _parse_energy(path):
    """Per 15-min row (kWh): grid into battery, solar produced, battery+solar
    used in the house, exported, and battery discharged (for wear)."""
    rows = []
    f0 = lambda r, k: float(r.get(k) or 0) / 1000
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            t = datetime.fromisoformat(r["start"])
            out, solar, exp = f0(r, "ac_out_wh"), f0(r, "solar_wh"), f0(r, "grid_export_wh")
            exp = min(exp, out)                      # only the SolarFlow can export
            rows.append((int(t.timestamp()) // 900 * 900, t.date().isoformat(),
                         f0(r, "ac_in_wh"), solar, out - exp, exp, max(0.0, out - solar)))
    return rows


def _parse_solar_app(path):
    """{date: kWh} from solar-app.csv: day totals read from the Zendure app, for
    the days before the HEMS log (and its first, half logged day)."""
    with open(path, newline="") as f:
        return {r["date"]: float(r["solar_kwh"]) for r in csv.DictReader(f)}


def api_history():
    """One row per day: Tibber day average, kWh and EUR of grid charging (cost),
    battery+solar used in the house (saved at the all-in price), export (earned
    at the export price), solar produced and battery discharged (for wear).
    Days before the HEMS log have only the solar of the Zendure app ("live" false).
    Months and the profit are computed on the page."""
    today = datetime.now().astimezone().date()
    first = today - timedelta(days=HISTORY_DAYS - 1)
    months = sorted({(first + timedelta(days=i)).strftime("%Y-%m") for i in range(HISTORY_DAYS)})
    price, avg = {}, {}
    for m in months:
        got = _cached(f"{DATA_DIR}/prices-{m}.csv", _parse_prices)
        if got:
            price.update(got[0])
            avg.update(got[1])
    keys = ("chg", "solar", "used", "exp", "bat", "chgCost", "saved", "earned")
    acc = {}
    for m in months:
        for slot, day, chg, solar, used, exp, bat in _cached(f"{DATA_DIR}/energy-{m}.csv", _parse_energy) or []:
            a = acc.setdefault(day, dict.fromkeys(keys, 0.0))
            a["chg"] += chg; a["solar"] += solar; a["used"] += used; a["exp"] += exp; a["bat"] += bat
            p, e = price.get(slot, (None, None))
            if p is not None:                       # a slot without a price adds kWh but no EUR
                a["chgCost"] += chg * p
                a["saved"] += used * p
                a["earned"] += exp * e
    app = _cached(f"{DATA_DIR}/solar-app.csv", _parse_solar_app) or {}
    days = []
    for i in range(HISTORY_DAYS):
        d = (first + timedelta(days=i)).isoformat()
        a, s = acc.get(d), avg.get(d)
        if not a and not s and d not in app:
            continue
        row = {"date": d, "avg": round(s[0] / s[1], 4) if s else None, "live": bool(a)}
        row.update({k: round(a[k] if a else 0.0, 4) for k in keys})
        if d in app:
            row["solar"] = app[d]
        days.append(row)
    return {"days": days, "wear": C.WEAR_EUR_PER_KWH,
            "export_price": (f"the all-in price until {C.SALDERING_UNTIL} (saldering), then " if SALDERING_END else "")
                            + ("Tibber energy part" if C.EXPORT_PRICE == "energy" else f"{C.EXPORT_PRICE} EUR/kWh")}


def ev_override(action):
    """Write or remove the skip; returns the new EV state for the caller."""
    if action == "skip":
        session = _load(SESSION)
        ov = {"mode": "normal", "ts": time.time(), "session": session["start"] if session else "next"}
        _write_json(EV_OVERRIDE, ov)
    elif os.path.exists(EV_OVERRIDE):
        os.remove(EV_OVERRIDE)
    return {"ok": True, "override": _load(EV_OVERRIDE), "ev": _load(FILES["ev"])}


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def ev_target(kwh):
    """Store the per-session target (ev.py reads it every loop). ValueError if not allowed."""
    if (not isinstance(kwh, int) or isinstance(kwh, bool) or not C.EV_TARGET_MIN <= kwh <= C.EV_TARGET_MAX
            or (kwh - C.EV_TARGET_MIN) % C.EV_TARGET_STEP):
        raise ValueError(f"kwh must be {C.EV_TARGET_MIN}..{C.EV_TARGET_MAX} in steps of {C.EV_TARGET_STEP}")
    _write_json(EV_TARGET, {"kwh": kwh, "ts": time.time()})
    ev = _load(FILES["ev"])
    if ev:
        ev["target_kwh"] = kwh               # show it before ev.py's next loop
    return {"ok": True, "target_kwh": kwh, "ev": ev}


def _local_client(addr):
    """Only answer the home network. IPv6 addresses are globally routable, so
    accept those only from the Pi's own /64 networks."""
    ip = ipaddress.ip_address(addr.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback or ip.is_link_local:
        return True
    if ip.version == 4:
        return ip.is_private
    try:
        with open("/proc/net/if_inet6") as f:
            return any(ip in ipaddress.ip_network((int(l.split()[0], 16) >> 64 << 64, 64)) for l in f)
    except OSError:
        return False


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)   # IPv4 too
        super().server_bind()

    def verify_request(self, request, client_address):
        return _local_client(client_address[0])


class Handler(BaseHTTPRequestHandler):
    server_version = "hems-web"

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "web", "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._send(200, json.dumps(api_state()).encode(), "application/json")
        elif path == "/api/history":
            self._send(200, json.dumps(api_history()).encode(), "application/json")
        elif path == "/api/ev":
            self._send(200, json.dumps({"ev": _load(FILES["ev"]), "override": _load(EV_OVERRIDE)}).encode(),
                       "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/api/ev/skip", "/api/ev/resume", "/api/ev/target"):
            self._send(404, b"not found", "text/plain")
            return
        key = self.headers.get("X-API-Key", "")
        if not API_KEY or not hmac.compare_digest(key.encode(), API_KEY.encode()):
            self._send(403, b'{"ok": false, "error": "bad or missing API key"}', "application/json")
            return
        if path == "/api/ev/target":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                res = ev_target(json.loads(self.rfile.read(min(n, 4096)) or b"{}").get("kwh"))
            except (ValueError, AttributeError) as e:
                self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")
                return
            print(f"ev target: {res['target_kwh']} kWh from {self.client_address[0]}", flush=True)
            self._send(200, json.dumps(res).encode(), "application/json")
            return
        res = ev_override(path.rsplit("/", 1)[1])
        print(f"ev override: {path} from {self.client_address[0]}", flush=True)
        self._send(200, json.dumps(res).encode(), "application/json")

    def log_message(self, *args):
        pass                                   # keep the journal quiet


if __name__ == "__main__":
    print(f"hems-web on port {PORT}", flush=True)
    Server(("::", PORT), Handler).serve_forever()
