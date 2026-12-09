"""Access to the Alfen Eve charger over Modbus TCP (port 502).

The charger is a Modbus server when "EMS Data source" (2530_01) is set; with
"Socket Balancing" (2530_02) = 0 it can be read but ignores current writes,
with 1 it accepts a max current (register 1210, float, A) from the EMS. That
value is only valid for ValidityTime (2530_04, 60 s): it must be re-sent
before then, otherwise the charger falls back to its safe current. Its own
P1-based load balancing stays in charge of the fuse either way.

  unit 200 = station:  100 name (string), 1100 active max current (float)
  unit 1   = socket 1: 300+ meter (floats, energy float64),
                       1200+ status (availability, Mode 3 state, currents)

The charger accepts only two Modbus connections at a time, so this module
keeps one persistent connection and reconnects on errors. Without a
response the charger's address is looked up again on the /24 (any host
whose unit 200 name starts with "ACE"), like devices.py does for Zendure.
"""
import ipaddress
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor

from config import ALFEN

PORT = 502
TIMEOUT_S = 1.5
FAILS_BEFORE_SCAN = 3
MIN_SCAN_INTERVAL_S = 300

# IEC 61851 Mode 3 states as Alfen reports them (first letter)
STATES = {"A": "not connected", "B": "connected", "C": "charging", "D": "charging",
          "E": "error", "F": "fault"}


class ModbusError(Exception):
    pass


def _recv(sock, n):
    buf = b""
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            raise ConnectionError("connection closed")
        buf += part
    return buf


class Client:
    def __init__(self, host):
        self.host = host
        self.sock = None
        self.tid = 0

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def read(self, unit, addr, count):
        """Read holding registers (function 3); returns the raw bytes."""
        if self.sock is None:
            self.sock = socket.create_connection((self.host, PORT), timeout=TIMEOUT_S)
        self.tid = (self.tid + 1) & 0xFFFF
        try:
            self.sock.sendall(struct.pack(">HHHBBHH", self.tid, 0, 6, unit, 3, addr, count))
            tid, _, length = struct.unpack(">HHH", _recv(self.sock, 6))
            body = _recv(self.sock, length)
        except OSError:
            self.close()
            raise
        if tid != self.tid:
            self.close()                       # out of step: start clean
            raise ModbusError(f"transaction id {tid} != {self.tid}")
        if body[1] & 0x80:
            raise ModbusError(f"unit {unit} reg {addr}: exception {body[2]}")
        return body[3:3 + body[2]]

    def write(self, unit, addr, data):
        """Write holding registers (function 16); data = raw bytes (even length)."""
        if self.sock is None:
            self.sock = socket.create_connection((self.host, PORT), timeout=TIMEOUT_S)
        self.tid = (self.tid + 1) & 0xFFFF
        n = len(data) // 2
        try:
            self.sock.sendall(struct.pack(">HHHBBHHB", self.tid, 0, 7 + len(data), unit, 16, addr, n, len(data))
                              + data)
            tid, _, length = struct.unpack(">HHH", _recv(self.sock, 6))
            body = _recv(self.sock, length)
        except OSError:
            self.close()
            raise
        if tid != self.tid:
            self.close()
            raise ModbusError(f"transaction id {tid} != {self.tid}")
        if body[1] & 0x80:
            raise ModbusError(f"unit {unit} write reg {addr}: exception {body[2]}")


def _f32(b, reg, base):
    v = struct.unpack(">f", b[2 * (reg - base):2 * (reg - base) + 4])[0]
    return None if v != v else v               # NaN -> None


def _u16(b, reg, base):
    return struct.unpack(">H", b[2 * (reg - base):2 * (reg - base) + 2])[0]


def _is_alfen(host):
    c = Client(host)
    try:
        return c.read(200, 100, 17)[:3] == b"ACE"
    except Exception:
        return False
    finally:
        c.close()


class Charger:
    def __init__(self, host=ALFEN):
        self.client = Client(host)
        self.fails = 0
        self.last_scan = 0.0

    @property
    def host(self):
        return self.client.host

    def _scan(self):
        self.last_scan = time.time()
        net = ipaddress.ip_network(f"{self.host}/24", strict=False)
        with ThreadPoolExecutor(max_workers=48) as pool:
            for ip, ok in zip(net.hosts(), pool.map(lambda ip: _is_alfen(str(ip)), net.hosts())):
                if ok:
                    if str(ip) != self.host:
                        print(f"alfen: new address {ip}", flush=True)
                        self.client.close()
                        self.client = Client(str(ip))
                    return

    def read(self):
        """Live charger values; raises when the charger cannot be read."""
        try:
            m = self.client.read(1, 300, 78)       # meter 300..377
            s = self.client.read(1, 1200, 16)      # status 1200..1215
            self.fails = 0
        except Exception:
            self.fails += 1
            if self.fails >= FAILS_BEFORE_SCAN and time.time() - self.last_scan >= MIN_SCAN_INTERVAL_S:
                self._scan()
            raise
        mode3 = s[2:12].split(b"\0")[0].decode(errors="replace").strip()
        return {
            "power_w": round(_f32(m, 344, 300) or 0.0),
            "currents_a": [round(_f32(m, r, 300) or 0.0, 1) for r in (320, 322, 324)],
            "voltages_v": [round(_f32(m, r, 300) or 0.0, 1) for r in (306, 308, 310)],
            "energy_wh": struct.unpack(">d", m[2 * 74:2 * 78])[0],   # lifetime, delivered
            "available": _u16(s, 1200, 1200) == 1,
            "mode3": mode3,                                         # e.g. A, B1, C2
            "state": STATES.get(mode3[:1], mode3 or "?"),
            "max_a": round(_f32(s, 1206, 1200) or 0.0, 1),          # actually applied limit
            "modbus_max_a": round(_f32(s, 1210, 1200) or 0.0, 1),
            "safe_a": round(_f32(s, 1212, 1200) or 0.0, 1),
            "valid_s": struct.unpack(">I", s[16:20])[0],            # EMS setpoint validity left
            "ems_used": _u16(s, 1214, 1200) == 1,                   # setpoint accounted for
            "phases": _u16(s, 1215, 1200),
            "ts": time.time(),
        }

    def set_max_current(self, amps):
        """EMS max current for socket 1 (valid for ValidityTime seconds)."""
        self.client.write(1, 1210, struct.pack(">f", float(amps)))


if __name__ == "__main__":
    import json
    print(json.dumps(Charger().read(), indent=1))
