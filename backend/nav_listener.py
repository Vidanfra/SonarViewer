"""Navigation input: shared state + selectable source (UDP / TCP / simulator).

Payload (newline JSON, one object per datagram), e.g.:
  {"timestamp_utc": "2026-07-09T15:53:11.315Z", "state_lat": ..., "state_lon": ...,
   "state_altitude": ..., "state_speed": ..., "state_course": ..., "state_heading": ...,
   "state_roll": ..., "state_pitch": ..., "state_yaw": ...,
   "state_heading_status": ..., "state_source": ...}
  CRP-referenced variants are also accepted: state_gnss_lat_crp,
  state_gnss_lon_crp, state_gnss_altitude_crp, state_roll_crp,
  state_pitch_crp, state_yaw_crp.
  Optional: state_timestamp, state_ellipsoidal_height, state_fix_type,
  state_ins_active, state_position_source, state_h_accuracy, state_v_accuracy
  and any raw receiver fields prefixed gnss_ (kept as fix["gnss"]).
  state_altitude is above MSL; state_ellipsoidal_height is the CRP height
  above the ellipsoid (ETRS89/GRS80 with RTK corrections).

The boat's ControlUSV JsonBroadcaster can broadcast over UDP or act as a TCP
server. This module can therefore BIND a UDP port, CONNECT to a TCP server, or
generate a simulated survey track in-process. A NavManager owns one active
source at a time plus the persistent NavState (offset estimate, track, stats).
"""
import json
import math
import random
import socket
import statistics
import threading
import time
from collections import deque
from datetime import datetime, timezone


def parse_iso_utc(ts: str) -> float | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _as_float(v) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


def _pick(obj: dict, *keys):
    """First non-null value among `keys`. ControlUSV's JsonBroadcaster may send
    either the fused fields (state_lat, state_roll, ...) or the CRP-referenced
    ones (state_gnss_lat_crp, state_roll_crp, ...) depending on its field list.
    """
    for k in keys:
        v = obj.get(k)
        if v is not None:
            return v
    return None


# ────────────────────────────────────────────────────────────────────────
# Shared navigation state (survives source restarts)
# ────────────────────────────────────────────────────────────────────────
class NavState:
    def __init__(self, emit, on_fix):
        self.emit = emit
        self.on_fix = on_fix
        self._offsets = deque(maxlen=300)
        self._rate_window = deque(maxlen=300)
        self.last_fix: dict | None = None
        self.last_rx = 0.0
        self.track = deque(maxlen=80_000)
        self._track_last = None
        self._lock = threading.Lock()
        self.mode = "off"           # off | udp | tcp | sim
        self.detail = ""            # human-readable source description
        self.error = ""

    @property
    def clock_offset(self) -> float:
        with self._lock:
            return statistics.median(self._offsets) if self._offsets else 0.0

    def stats(self) -> dict:
        now = time.time()
        with self._lock:
            rate = sum(1 for t in self._rate_window if now - t <= 5.0) / 5.0
        return {
            "mode": self.mode,
            "detail": self.detail,
            "error": self.error,
            "rate_hz": round(rate, 1),
            "last_rx_age_s": round(now - self.last_rx, 1) if self.last_rx else None,
            "clock_offset_s": round(self.clock_offset, 3),
            "has_position": bool(self.last_fix and self.last_fix.get("lat") is not None),
        }

    def get_track(self, max_points: int = 6000) -> list:
        with self._lock:
            pts = list(self.track)
        if len(pts) > max_points:
            step = len(pts) // max_points + 1
            pts = pts[::step]
        return pts

    def clear_track(self):
        with self._lock:
            self.track.clear()
            self._track_last = None

    def process(self, obj: dict, t_pc: float):
        # Two boat-clock times (same unix host clock in ControlUSV):
        #   timestamp_utc   -> when the message was SENT. Sent ~= received, so it
        #                      is what estimates the PC<->boat clock offset.
        #   state_timestamp -> epoch of the navigation SOLUTION (a few tens of ms
        #                      earlier). It is the fix time used for matching
        #                      pings, so position/attitude are not shifted by that
        #                      latency. Using it for the offset would cancel this.
        t_send = parse_iso_utc(obj.get("timestamp_utc") or "")
        with self._lock:
            self.last_rx = t_pc
            self._rate_window.append(t_pc)
            if t_send is not None:
                self._offsets.append(t_send - t_pc)

        t_state = _as_float(obj.get("state_timestamp"))
        if t_state is not None and t_send is not None and abs(t_send - t_state) > 10.0:
            t_state = None          # implausible (stale / other clock): ignore
        if t_state is not None:
            t_fix = t_state
        elif t_send is not None:
            t_fix = t_send
        else:
            t_fix = t_pc + self.clock_offset

        fix = {
            "t": t_fix,
            "t_source": ("state_timestamp" if t_fix is t_state else
                         "timestamp_utc" if t_fix is t_send else "pc_clock"),
            "t_pc": t_pc,
            "state_timestamp": obj.get("state_timestamp"),   # EKF epoch (unix s)
            "lat": _pick(obj, "state_lat", "state_gnss_lat_crp"),
            "lon": _pick(obj, "state_lon", "state_gnss_lon_crp"),
            "altitude": _pick(obj, "state_altitude", "state_gnss_altitude_crp"),  # MSL
            "ellipsoidal_height": obj.get("state_ellipsoidal_height"),            # CRP
            "speed": obj.get("state_speed"),
            "course": obj.get("state_course"),
            "heading": obj.get("state_heading"),
            "roll": _pick(obj, "state_roll", "state_roll_crp"),
            "pitch": _pick(obj, "state_pitch", "state_pitch_crp"),
            "yaw": _pick(obj, "state_yaw", "state_yaw_crp"),
            "heading_status": obj.get("state_heading_status"),
            "fix_type": obj.get("state_fix_type"),
            "ins_active": obj.get("state_ins_active"),
            "position_source": obj.get("state_position_source"),
            "h_accuracy": obj.get("state_h_accuracy"),
            "v_accuracy": obj.get("state_v_accuracy"),
            "source": obj.get("state_source"),
            # raw GNSS receiver block (antenna, not CRP), kept verbatim
            "gnss": {k: v for k, v in obj.items() if k.startswith("gnss_")},
        }
        self.last_fix = fix

        if fix["lat"] is not None and fix["lon"] is not None:
            with self._lock:
                if (self._track_last is None
                        or abs(fix["lat"] - self._track_last[0]) > 2e-6
                        or abs(fix["lon"] - self._track_last[1]) > 2e-6):
                    self.track.append((fix["lat"], fix["lon"]))
                    self._track_last = (fix["lat"], fix["lon"])

        self.emit({"type": "nav", **{k: v for k, v in fix.items() if k != "t_pc"},
                   "clock_offset": round(self.clock_offset, 3)})
        try:
            self.on_fix(fix)
        except Exception:
            pass


# ────────────────────────────────────────────────────────────────────────
# Sources
# ────────────────────────────────────────────────────────────────────────
class _Source(threading.Thread):
    def __init__(self, state: NavState):
        super().__init__(daemon=True)
        self.state = state
        self._stop_ev = threading.Event()
        self._sock = None

    def stop(self):
        self._stop_ev.set()
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass


class UdpSource(_Source):
    def __init__(self, state, host, port):
        super().__init__(state)
        self.name = "nav-udp"
        self.host = host or "0.0.0.0"
        self.port = int(port)

    def run(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock = s
        try:
            s.bind((self.host, self.port))
        except OSError as e:
            self.state.error = f"UDP bind failed on {self.host}:{self.port} - {e}"
            self.state.emit({"type": "status", "nav": self.state.stats()})
            return
        s.settimeout(0.5)
        self.state.error = ""
        while not self._stop_ev.is_set():
            try:
                data, _ = s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            t_pc = time.time()
            for line in data.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                self.state.process(obj, t_pc)


class TcpSource(_Source):
    def __init__(self, state, host, port):
        super().__init__(state)
        self.name = "nav-tcp"
        self.host = host or "127.0.0.1"
        self.port = int(port)

    def run(self):
        while not self._stop_ev.is_set():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(3.0)
            self._sock = s
            try:
                s.connect((self.host, self.port))
            except OSError as e:
                self.state.error = f"TCP connect failed -> {self.host}:{self.port} - {e}"
                self.state.emit({"type": "status", "nav": self.state.stats()})
                if self._stop_ev.wait(3.0):
                    return
                continue
            self.state.error = ""
            s.settimeout(0.5)
            buf = b""
            while not self._stop_ev.is_set():
                try:
                    chunk = s.recv(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    self.state.error = "TCP server closed the connection"
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    self.state.process(obj, time.time())
            try:
                s.close()
            except Exception:
                pass
            if self._stop_ev.wait(2.0):
                return


class SimSource(_Source):
    """In-process survey-track generator (lawnmower-ish weaving)."""
    def __init__(self, state, rate=5.0, speed=1.5,
                 start_lat=39.4400, start_lon=-0.3300):
        super().__init__(state)
        self.name = "nav-sim"
        self.rate = max(0.5, float(rate))
        self.speed = float(speed)
        self.lat = start_lat
        self.lon = start_lon

    def run(self):
        t0 = time.time()
        heading = 45.0
        while not self._stop_ev.is_set():
            t = time.time() - t0
            heading = (45.0 + 60.0 * math.sin(t / 40.0)
                       + 8.0 * math.sin(t / 7.0)) % 360.0
            d = self.speed / self.rate
            self.lat += d * math.cos(math.radians(heading)) / 110_540.0
            self.lon += (d * math.sin(math.radians(heading))
                         / (111_320.0 * math.cos(math.radians(self.lat))))
            obj = {
                "timestamp_utc": datetime.now(timezone.utc)
                    .isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "state_lat": round(self.lat, 8),
                "state_lon": round(self.lon, 8),
                "state_altitude": round(random.gauss(0.4, 0.1), 2),
                "state_speed": round(self.speed + random.gauss(0, 0.05), 3),
                "state_course": round((heading + random.gauss(0, 1.2)) % 360, 2),
                "state_heading": round((heading + random.gauss(0, 0.6)) % 360, 2),
                "state_roll": round(2.0 * math.sin(t / 3.0), 2),
                "state_pitch": round(1.0 * math.sin(t / 4.5), 2),
                "state_yaw": round(heading, 2),
                "state_heading_status": "ok",
                "state_source": "SIM",
            }
            self.state.process(obj, time.time())
            self._stop_ev.wait(1.0 / self.rate)


# ────────────────────────────────────────────────────────────────────────
# Manager
# ────────────────────────────────────────────────────────────────────────
class NavManager:
    def __init__(self, emit, on_fix):
        self.state = NavState(emit, on_fix)
        self._source: _Source | None = None
        self._lock = threading.Lock()
        self.mode = "off"           # off | real | sim
        self.protocol = "udp"       # udp | tcp  (when mode == real)
        self.host = "0.0.0.0"
        self.port = 9000
        self.sim_speed = 1.5
        self.sim_rate = 5.0

    # -- lifecycle -----------------------------------------------------------
    def _stop_source(self):
        if self._source:
            self._source.stop()
            self._source.join(timeout=3.0)
            self._source = None

    def start(self, mode: str | None = None, protocol: str | None = None,
              host: str | None = None, port: int | None = None) -> dict:
        with self._lock:
            if protocol is not None:
                self.protocol = protocol
            if host is not None:
                self.host = host
            if port is not None:
                self.port = int(port)
            if mode is not None:
                self.mode = mode

            self._stop_source()
            self.state.error = ""

            if self.mode == "sim":
                self.state.mode = "sim"
                self.state.detail = f"simulated survey @ {self.sim_rate:g} Hz"
                self._source = SimSource(self.state, self.sim_rate, self.sim_speed)
            elif self.mode == "real":
                if self.protocol == "tcp":
                    self.state.mode = "tcp"
                    self.state.detail = f"TCP client -> {self.host}:{self.port}"
                    self._source = TcpSource(self.state, self.host, self.port)
                else:
                    self.state.mode = "udp"
                    self.state.detail = f"UDP bind :{self.port}"
                    self._source = UdpSource(self.state, self.host, self.port)
            else:
                self.state.mode = "off"
                self.state.detail = ""
                return {"ok": True, "mode": "off"}

            self._source.start()
            return {"ok": True, "mode": self.mode, "protocol": self.protocol,
                    "host": self.host, "port": self.port}

    def stop(self):
        with self._lock:
            self._stop_source()
            self.state.mode = "off"

    def set_mode(self, mode: str) -> dict:
        return self.start(mode="sim" if mode == "sim" else "real")

    def config(self) -> dict:
        return {"mode": self.mode, "protocol": self.protocol,
                "host": self.host, "port": self.port,
                "sim_rate": self.sim_rate, "sim_speed": self.sim_speed}

    # -- delegates -----------------------------------------------------------
    @property
    def clock_offset(self) -> float:
        return self.state.clock_offset

    def stats(self) -> dict:
        return self.state.stats()

    def get_track(self, max_points: int = 6000) -> list:
        return self.state.get_track(max_points)

    def clear_track(self):
        self.state.clear_track()
