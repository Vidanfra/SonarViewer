"""Ping1D serial service.

Runs a worker thread that owns the serial connection (or a simulator),
streams profile messages, and executes settings commands in between
profile requests so the serial line is never accessed concurrently.

Emits dict messages through the provided `emit` callback:
  {"type": "ping", ...}           every profile
  {"type": "device_status", ...}  every ~5 s (voltage, temps, current settings)
  {"type": "status", "serial": {...}}  connection state changes
"""
import math
import queue
import random
import threading
import time

GAIN_VALUES = [0.6, 1.8, 5.5, 12.9, 30.2, 66.1, 144.0]


def _patch_brping_ping1d_defs():
    """Work around a brping library bug where message definitions from other
    device families (S500, etc.) overwrite Ping1D definitions that share the
    same numeric message id.

    brping builds a single ``payload_dict_all`` by merging every device family
    in sequence; families loaded after Ping1D clobber IDs 1200, 1203, 1204,
    1206, 1207, 1211 and 1213 with different field names/formats. That makes the
    parser decode Ping1D replies into the wrong attributes (or the wrong byte
    count), so every ``get_*``/``set_*`` readback raises ``AttributeError``
    (e.g. ``'Ping1D' object has no attribute '_speed_of_sound'``) and the 2-byte
    processor-temperature message (1213) fails to unpack as 4 bytes.

    Re-applying the Ping1D table over ``payload_dict_all`` restores the correct
    definitions. The dict is shared by reference across ``definitions`` and
    ``pingmessage`` (and thus ``PingDevice.handle_message``), so an in-place
    update fixes every parser. This viewer only ever talks to a Ping1D, so
    giving Ping1D precedence has no downside here. Idempotent.
    """
    try:
        from brping import definitions
    except Exception:
        return
    all_defs = getattr(definitions, "payload_dict_all", None)
    ping1d_defs = getattr(definitions, "payload_dict_ping1d", None)
    if isinstance(all_defs, dict) and isinstance(ping1d_defs, dict):
        all_defs.update(ping1d_defs)

# Documented factory defaults (Ping Sonar Technical Guide). The device has no
# factory-reset message; every setting except device ID resets on power cycle.
FACTORY_DEFAULTS = [
    ("mode_auto", 1),
    ("speed_of_sound", 1_500_000),   # mm/s
    ("ping_interval", 100),          # ms (device may stretch the real interval)
    ("ping_enable", 1),
]


# ────────────────────────────────────────────────────────────────────────
# Simulator — mimics the brping.Ping1D API surface used by this service.
# ────────────────────────────────────────────────────────────────────────
class SimulatedPing1D:
    def __init__(self):
        self._t0 = time.time()
        self._last_ping = 0.0
        self._ping_number = 0
        self.speed_of_sound = 1_500_000
        self.mode_auto = 1
        self.ping_interval = 100
        self.gain_setting = 2
        self.scan_start = 0
        self.scan_length = 12_000
        self.ping_enable = 1

    def initialize(self):
        return True

    def close(self):
        pass

    # -- synthetic seabed ------------------------------------------------
    def _depth_m(self, t):
        return max(0.8,
                   9.0 + 3.5 * math.sin(t / 45.0) + 1.2 * math.sin(t / 13.0)
                   + random.uniform(-0.05, 0.05))

    def get_profile(self):
        if not self.ping_enable:
            time.sleep(0.2)
            return None
        wait = self.ping_interval / 1000.0 - (time.time() - self._last_ping)
        if wait > 0:
            time.sleep(wait)
        self._last_ping = time.time()

        t = time.time() - self._t0
        d_m = self._depth_m(t)
        if self.mode_auto:
            target = max(2000, int(d_m * 1000 * 1.5))
            self.scan_start = 0
            self.scan_length += int((target - self.scan_length) * 0.2)
            self.gain_setting = min(6, max(0, int(d_m / 18) + 1))

        n = 200
        prof = bytearray(n)
        d_mm = d_m * 1000.0
        idx = (d_mm - self.scan_start) / max(1, self.scan_length) * (n - 1)
        for i in range(n):
            v = random.gauss(24, 8)
            v += 190 * math.exp(-((i - idx) ** 2) / (2 * 2.5 ** 2))          # bottom echo
            if idx * 2 < n:                                                   # 2nd multiple
                v += 55 * math.exp(-((i - idx * 2) ** 2) / (2 * 4.0 ** 2))
            if random.random() < 0.01:                                        # fish / debris
                v += random.uniform(30, 110)
            v += 40 * math.exp(-i / 6.0)                                      # transducer ringing
            prof[i] = int(max(0, min(255, v)))

        conf = max(5, min(100, int(random.gauss(96, 3)
                                   - (35 if random.random() < 0.04 else 0))))
        self._ping_number += 1
        return {
            "distance": int(d_mm * random.uniform(0.997, 1.003)),
            "confidence": conf,
            "transmit_duration": int(5 + d_m * 2),
            "ping_number": self._ping_number,
            "scan_start": int(self.scan_start),
            "scan_length": int(self.scan_length),
            "gain_setting": int(self.gain_setting),
            "profile_data_length": n,
            "profile_data": prof,
        }

    # -- setters (brping-compatible signatures) ---------------------------
    def set_speed_of_sound(self, v, verify=True):
        self.speed_of_sound = int(v); return True

    def set_mode_auto(self, v, verify=True):
        self.mode_auto = int(v); return True

    def set_ping_interval(self, v, verify=True):
        self.ping_interval = max(20, int(v)); return True

    def set_gain_setting(self, v, verify=True):
        self.gain_setting = max(0, min(6, int(v))); return True

    def set_range(self, scan_start, scan_length, verify=True):
        self.scan_start = max(0, int(scan_start))
        self.scan_length = max(1000, int(scan_length))
        self.mode_auto = 0
        return True

    def set_ping_enable(self, v, verify=True):
        self.ping_enable = int(v); return True

    # -- getters -----------------------------------------------------------
    def get_speed_of_sound(self):
        return {"speed_of_sound": self.speed_of_sound}

    def get_range(self):
        return {"scan_start": self.scan_start, "scan_length": self.scan_length}

    def get_mode_auto(self):
        return {"mode_auto": self.mode_auto}

    def get_ping_interval(self):
        return {"ping_interval": self.ping_interval}

    def get_gain_setting(self):
        return {"gain_setting": self.gain_setting}

    def get_ping_enable(self):
        return {"ping_enabled": self.ping_enable}

    def get_transmit_duration(self):
        return {"transmit_duration": int(5 + self._depth_m(time.time() - self._t0) * 2)}

    def get_firmware_version(self):
        return {"device_type": 1, "device_model": 1,
                "firmware_version_major": 3, "firmware_version_minor": 28}

    def get_device_id(self):
        return {"device_id": 1}

    def get_voltage_5(self):
        return {"voltage_5": int(random.gauss(4980, 15))}

    def get_processor_temperature(self):
        return {"processor_temperature": int(random.gauss(4150, 40))}

    def get_pcb_temperature(self):
        return {"pcb_temperature": int(random.gauss(3350, 40))}


# ────────────────────────────────────────────────────────────────────────
# Service
# ────────────────────────────────────────────────────────────────────────
class PingService:
    def __init__(self, emit):
        self.emit = emit
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._cmd_q: queue.Queue = queue.Queue()
        self.device = None
        self.connected = False
        self.port = None
        self.baud = None
        self.info: dict = {}
        # Cached device settings stamped on every ping message
        self._sound_speed_mms: int | None = None   # mm/s
        self._ping_interval_ms: int | None = None  # ms

    # -- lifecycle ---------------------------------------------------------
    def connect(self, port: str, baud: int = 115200) -> dict:
        self.disconnect()
        self._stop.clear()
        self.port, self.baud = port, baud
        self._thread = threading.Thread(target=self._run, args=(port, baud),
                                        daemon=True, name="ping-serial")
        self._thread.start()
        return {"ok": True, "port": port, "baud": baud}

    def disconnect(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)
        self._thread = None
        self.connected = False

    # -- command API (called from HTTP handlers, any thread) ---------------
    def command(self, name: str, **kw) -> dict:
        if not self.connected:
            return {"ok": False, "error": "sonar not connected"}
        done = threading.Event()
        holder: dict = {}
        self._cmd_q.put((name, kw, done, holder))
        if not done.wait(timeout=6.0):
            return {"ok": False, "error": "command timeout"}
        return holder.get("result", {"ok": False, "error": "no result"})

    # -- worker -------------------------------------------------------------
    def _open_device(self, port, baud):
        if port.upper() == "SIM":
            return SimulatedPing1D()
        from brping import Ping1D
        _patch_brping_ping1d_defs()
        dev = Ping1D()
        if hasattr(dev, "connect_serial"):
            dev.connect_serial(port, baud)
        else:  # legacy constructor API
            dev = Ping1D(port, baud)
        if dev.initialize() is False:
            raise RuntimeError(f"Ping1D did not respond on {port} @ {baud} baud")
        return dev

    def _run(self, port, baud):
        try:
            dev = self._open_device(port, baud)
        except Exception as e:
            self.emit({"type": "status",
                       "serial": {"connected": False, "port": port, "error": str(e)}})
            return

        self.device = dev
        self.connected = True
        try:
            self.info = self._read_static_info()
        except Exception:
            self.info = {}
        # Seed the cached settings so the very first pings already carry them.
        dyn = self._read_dynamic_info()
        self._sound_speed_mms = dyn.get("speed_of_sound")
        self._ping_interval_ms = dyn.get("ping_interval")
        self.emit({"type": "status",
                   "serial": {"connected": True, "port": port, "baud": baud,
                              "info": self.info,
                              "simulator": port.upper() == "SIM"}})

        last_status = 0.0
        consecutive_errors = 0
        while not self._stop.is_set():
            self._drain_commands()
            try:
                prof = dev.get_profile()
                consecutive_errors = 0
            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors > 5:
                    self.emit({"type": "status",
                               "serial": {"connected": False, "port": port,
                                          "error": f"serial error: {e}"}})
                    break
                time.sleep(0.2)
                continue

            if prof:
                self.emit({
                    "type": "ping",
                    "t": time.time(),
                    "distance": int(prof["distance"]),
                    "confidence": int(prof["confidence"]),
                    "transmit_duration": int(prof["transmit_duration"]),
                    "ping_number": int(prof["ping_number"]),
                    "scan_start": int(prof["scan_start"]),
                    "scan_length": int(prof["scan_length"]),
                    "gain_setting": int(prof["gain_setting"]),
                    "profile": list(prof["profile_data"]),
                    "sound_speed_mms": self._sound_speed_mms,
                    "ping_interval_ms": self._ping_interval_ms,
                })
            else:
                time.sleep(0.02)

            if time.time() - last_status > 5.0:
                last_status = time.time()
                dyn = self._read_dynamic_info()
                if "speed_of_sound" in dyn:
                    self._sound_speed_mms = dyn["speed_of_sound"]
                if "ping_interval" in dyn:
                    self._ping_interval_ms = dyn["ping_interval"]
                self.emit({"type": "device_status", "values": dyn})

        self.connected = False
        self.device = None
        try:
            if hasattr(dev, "iodev"):
                dev.iodev.close()
            elif hasattr(dev, "close"):
                dev.close()
        except Exception:
            pass
        self.emit({"type": "status", "serial": {"connected": False, "port": port}})

    # -- info helpers --------------------------------------------------------
    @staticmethod
    def _safe(fn, *keys):
        try:
            d = fn()
            if not d:
                return {}
            return {k: d[k] for k in keys if k in d}
        except Exception:
            return {}

    def _read_static_info(self) -> dict:
        d = self.device
        out = {}
        out.update(self._safe(d.get_firmware_version, "device_type", "device_model",
                              "firmware_version_major", "firmware_version_minor"))
        out.update(self._safe(d.get_device_id, "device_id"))
        return out

    def _read_dynamic_info(self) -> dict:
        d = self.device
        if d is None:
            return {}
        out = {}
        out.update(self._safe(d.get_voltage_5, "voltage_5"))
        out.update(self._safe(d.get_processor_temperature, "processor_temperature"))
        out.update(self._safe(d.get_pcb_temperature, "pcb_temperature"))
        out.update(self._safe(d.get_speed_of_sound, "speed_of_sound"))
        out.update(self._safe(d.get_mode_auto, "mode_auto"))
        out.update(self._safe(d.get_ping_interval, "ping_interval"))
        return out

    def read_all_settings(self) -> dict:
        return self.command("get_all")

    # -- command execution (worker thread) ------------------------------------
    def _drain_commands(self):
        while True:
            try:
                name, kw, done, holder = self._cmd_q.get_nowait()
            except queue.Empty:
                return
            try:
                holder["result"] = self._exec(name, kw)
            except Exception as e:
                holder["result"] = {"ok": False, "error": str(e)}
            finally:
                done.set()

    def _exec(self, name: str, kw: dict) -> dict:
        d = self.device
        if d is None:
            return {"ok": False, "error": "device gone"}

        if name == "get_all":
            vals = {}
            vals.update(self._safe(d.get_speed_of_sound, "speed_of_sound"))
            vals.update(self._safe(d.get_range, "scan_start", "scan_length"))
            vals.update(self._safe(d.get_mode_auto, "mode_auto"))
            vals.update(self._safe(d.get_ping_interval, "ping_interval"))
            vals.update(self._safe(d.get_gain_setting, "gain_setting"))
            vals.update(self._safe(d.get_ping_enable, "ping_enabled"))
            vals.update(self._safe(d.get_transmit_duration, "transmit_duration"))
            vals.update(self._read_dynamic_info())
            vals.update(self.info)
            return {"ok": True, "values": vals}

        if name == "set":
            key, value = kw["key"], kw["value"]
            if key == "speed_of_sound":
                ok = d.set_speed_of_sound(int(value))
                rb = self._safe(d.get_speed_of_sound, "speed_of_sound")
                if rb.get("speed_of_sound") is not None:
                    self._sound_speed_mms = rb["speed_of_sound"]
            elif key == "ping_interval":
                ok = d.set_ping_interval(int(value))
                rb = self._safe(d.get_ping_interval, "ping_interval")
                if rb.get("ping_interval") is not None:
                    self._ping_interval_ms = rb["ping_interval"]
            elif key == "gain_setting":
                ok = d.set_gain_setting(int(value))
                rb = self._safe(d.get_gain_setting, "gain_setting")
            elif key == "mode_auto":
                ok = d.set_mode_auto(int(value))
                rb = self._safe(d.get_mode_auto, "mode_auto")
            elif key == "ping_enable":
                ok = d.set_ping_enable(int(value))
                rb = self._safe(d.get_ping_enable, "ping_enabled")
            elif key == "range":
                ok = d.set_range(int(value["scan_start"]), int(value["scan_length"]))
                rb = self._safe(d.get_range, "scan_start", "scan_length")
            else:
                return {"ok": False, "error": f"unknown setting '{key}'"}
            return {"ok": bool(ok), "readback": rb}

        if name == "factory":
            results = {}
            for key, value in FACTORY_DEFAULTS:
                res = self._exec("set", {"key": key, "value": value})
                results[key] = res
            return {"ok": all(r.get("ok") for r in results.values()),
                    "results": results}

        return {"ok": False, "error": f"unknown command '{name}'"}
