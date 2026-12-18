"""Ping1D serial service: continuous streaming acquisition.

One worker thread owns the serial port and only READS: it decodes every
message that arrives and dispatches it by id. The sonar streams profiles on
its own (continuous_start), so no ping is lost waiting for request/response
round trips (the cause of the 2-of-3 ping losses and the periodic 5 s gaps
of the 28/11 survey).

Writes (settings, requests) can come from any thread through a lock and
never wait inside the reader. Callers that need an answer (HTTP settings
drawer) wait on an event that the reader sets when the reply arrives;
acquisition keeps running meanwhile.

Every profile goes through our own bottom detector + tracker; in "dynamic"
control mode the DynamicController adjusts window, gain and ping rate.

Emits dict messages through `emit`:
  {"type": "ping", ...}             every profile
  {"type": "device_status", ...}    every ~5 s (voltage, temperatures, settings)
  {"type": "control_status", ...}   ~2 Hz (control mode, tracker, link stats)
  {"type": "status", "serial": {}}  connection changes
"""
import threading
import time

from . import ping_protocol as PP
from .bottom_detect import BottomTracker, DetectParams, TrackParams, detect, sample_spacing
from .dynamic_control import GAIN_VALUES, DynamicController  # noqa: F401  (GAIN_VALUES re-exported)

# Documented factory defaults (Ping Sonar Technical Guide). The device has no
# factory-reset message; every setting except device ID resets on power cycle.
FACTORY_DEFAULTS = [
    ("mode_auto", 1),
    ("speed_of_sound", 1_500_000),   # mm/s
    ("ping_interval", 100),          # ms (device may stretch the real interval)
    ("ping_enable", 1),
]

# getters read for the settings drawer
ALL_GETTERS = [PP.SPEED_OF_SOUND, PP.RANGE, PP.MODE_AUTO, PP.PING_INTERVAL,
               PP.GAIN_SETTING, PP.PING_ENABLE, PP.TRANSMIT_DURATION,
               PP.VOLTAGE_5, PP.PROCESSOR_TEMPERATURE, PP.PCB_TEMPERATURE]
HANDSHAKE = [PP.FIRMWARE_VERSION, PP.DEVICE_ID, PP.SPEED_OF_SOUND, PP.PING_INTERVAL,
             PP.MODE_AUTO, PP.RANGE, PP.GAIN_SETTING, PP.PING_ENABLE, PP.VOLTAGE_5]
HOUSEKEEPING = [PP.VOLTAGE_5, PP.PROCESSOR_TEMPERATURE, PP.PCB_TEMPERATURE]
HOUSEKEEPING_SLOW = [PP.SPEED_OF_SOUND, PP.PING_INTERVAL, PP.MODE_AUTO, PP.PING_ENABLE]
DYNAMIC_KEYS = {"gain_setting", "range", "mode_auto", "ping_interval"}

STREAM_WATCHDOG_MIN_S = 0.6   # re-send continuous_start if no profile for max(this, 5 periods, 2.5 requested intervals)
RECONNECT_S = 2.0             # retry period after an established link is lost
STALL_S = 0.15                # reader loop gaps above this are counted as stalls


class PingService:
    def __init__(self, emit, get_cfg=None):
        self.emit = emit
        self.get_cfg = get_cfg or (lambda: {})
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._io = None
        self._wlock = threading.Lock()
        self._waiters: dict[int, list] = {}
        self._waiters_lock = threading.Lock()
        self.connected = False
        self.port = None
        self.baud = None
        self.info: dict = {}
        self.dev: dict = {}            # latest value of every device field we heard
        self.sim = None                # SimSerial when port == SIM (tests / demo)
        self.control_mode = "default"  # default | dynamic
        self.tracker = BottomTracker()
        self.controller = DynamicController(self.send_set)
        self.reconnects = 0
        self._reset_stats()

    def _reset_stats(self):
        # buffered: profiles that arrived in the same read as an earlier one
        #   (the reader fell behind: their timestamps are late)
        # stalls / max_gap_ms: reader loop pauses (CPU/GIL starvation)
        # proc_ms: mean processing time per profile (decode + detect + control + emit)
        self.stats = {"profiles": 0, "dropped": 0, "checksum_errors": 0,
                      "stream_restarts": 0, "nacks": 0, "last_nack": None,
                      "buffered": 0, "stalls": 0, "max_gap_ms": 0, "proc_ms": None,
                      "period_ms": None, "reconnects": self.reconnects}
        self._last_pn = None
        self._last_profile_t = None
        self._last_t = None
        self._period = None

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

    # -- writing (any thread, never waits for the device) -------------------
    def _write(self, data: bytes) -> bool:
        io = self._io
        if io is None:
            return False
        with self._wlock:
            try:
                io.write(data)
                return True
            except Exception:
                return False

    def send_set(self, key: str, value) -> bool:
        """Fire-and-forget setting write (used by the dynamic controller)."""
        if key == "ping_interval":
            self.dev["ping_interval"] = int(value)
        return self._write(PP.pack_set(key, value))

    def request_async(self, *msg_ids):
        for mid in msg_ids:
            self._write(PP.pack_request(mid))

    def _request_wait(self, msg_ids, timeout=2.0, pre: bytes | None = None) -> dict:
        """Write `pre` (optional) and requests for msg_ids, then wait until the
        reader has received every reply or the timeout expires. Must NOT be
        called from the reader thread. Returns {msg_id: fields}."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("_request_wait called from the reader thread")
        ev = threading.Event()
        holder: dict = {}
        pending = set(msg_ids)
        entry = (ev, holder, pending)
        with self._waiters_lock:
            for mid in pending:
                self._waiters.setdefault(mid, []).append(entry)
        try:
            if pre:
                self._write(pre)
            for mid in msg_ids:
                self._write(PP.pack_request(mid))
            ev.wait(timeout)
        finally:
            with self._waiters_lock:
                for mid in msg_ids:
                    lst = self._waiters.get(mid, [])
                    if entry in lst:
                        lst.remove(entry)
        return holder

    # -- command API (HTTP handlers, any thread except the reader) ------------
    def command(self, name: str, **kw) -> dict:
        if not self.connected:
            return {"ok": False, "error": "sonar not connected"}
        try:
            return self._exec(name, kw)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def read_all_settings(self) -> dict:
        return self.command("get_all")

    def _exec(self, name: str, kw: dict) -> dict:
        if name == "get_all":
            got = self._request_wait(ALL_GETTERS, timeout=2.5)
            vals = {}
            for fields in got.values():
                vals.update(fields)
            vals.update(self.info)
            return {"ok": bool(got), "values": vals,
                    "missing": [m for m in ALL_GETTERS if m not in got]}

        if name == "set":
            key, value = kw["key"], kw["value"]
            if self.control_mode == "dynamic" and key in DYNAMIC_KEYS:
                return {"ok": False, "error": f"'{key}' is driven by dynamic control; "
                                             "switch to Default mode to set it"}
            if key not in PP.SETTINGS and key != "range":
                return {"ok": False, "error": f"unknown setting '{key}'"}
            getter = PP.getter_for(key)
            got = self._request_wait([getter], timeout=2.0, pre=PP.pack_set(key, value))
            rb = got.get(getter, {})
            if key == "range":
                ok = (rb.get("scan_start") == int(value["scan_start"])
                      and rb.get("scan_length") == int(value["scan_length"]))
            else:
                field = PP.SETTINGS[key][3]
                ok = rb.get(field) is not None and int(rb[field]) == int(value)
            return {"ok": ok, "readback": rb}

        if name == "factory":
            results = {k: self._exec("set", {"key": k, "value": v}) for k, v in FACTORY_DEFAULTS}
            return {"ok": all(r.get("ok") for r in results.values()), "results": results}

        return {"ok": False, "error": f"unknown command '{name}'"}

    # -- control mode ---------------------------------------------------------
    def set_control_mode(self, mode: str) -> dict:
        mode = "dynamic" if mode == "dynamic" else "default"   # "sensor" (old name) -> default
        if mode == self.control_mode and (mode == "default" or self.controller.active):
            return {"ok": True, "mode": mode}
        self.control_mode = mode
        if mode == "dynamic":
            if self.connected:
                self.controller.activate()
        else:
            self.controller.deactivate()
        return {"ok": True, "mode": mode}

    def control_status(self) -> dict:
        trk = self.tracker
        st = {
            "type": "control_status",
            "mode": self.control_mode,
            "track": trk.state,
            "bottom_m": round(float(trk.x[0]), 3) if trk.state == trk.LOCK else None,
            "bottom_rate_ms": round(trk.rate, 3),
            "link": dict(self.stats),
            "connected": self.connected,
        }
        st["dynamic"] = self.controller.status() if self.control_mode == "dynamic" else None
        return st

    # -- worker ---------------------------------------------------------------
    def _open(self, port, baud):
        if port.upper() == "SIM":
            from .sonar_sim import SimSerial
            self.sim = SimSerial(baud)
            return self.sim
        import serial
        self.sim = None
        try:
            return serial.Serial(port, baud, timeout=0.05, write_timeout=1.0, exclusive=True)
        except (ValueError, TypeError):
            return serial.Serial(port, baud, timeout=0.05, write_timeout=1.0)

    def _handshake(self, io, decoder) -> dict:
        """Blocking request of the static info before streaming starts (runs
        in the reader thread, before the dispatch loop)."""
        got = {}
        for mid in HANDSHAKE:
            io.write(PP.pack_request(mid))
        t_end = time.time() + 2.0
        while time.time() < t_end and len(got) < len(HANDSHAKE):
            data = io.read(max(1, getattr(io, "in_waiting", 0) or 1))
            for msg in decoder.feed(data):
                if msg.message_id in HANDSHAKE:
                    got[msg.message_id] = PP.message_fields(msg)
        return got

    def _run(self, port, baud):
        """Run sessions until disconnect(). A link that was up and drops
        (USB glitch, power dip, re-enumeration) is retried every RECONNECT_S;
        a port that never answered is reported once and given up."""
        established_once = False
        while not self._stop.is_set():
            established, error = self._session(port, baud)
            established_once |= established
            if self._stop.is_set() or not established_once:
                return
            self.reconnects += 1
            self.emit({"type": "status", "serial": {
                "connected": False, "port": port, "reconnecting": True,
                "error": f"{error or 'sonar link lost'} - reconnecting..."}})
            self._stop.wait(RECONNECT_S)

    def _session(self, port, baud):
        """One connection: open, handshake, stream until stop or error.
        Returns (established, error)."""
        try:
            io = self._open(port, baud)
        except Exception as e:
            self.emit({"type": "status",
                       "serial": {"connected": False, "port": port, "error": str(e)}})
            return False, str(e)

        decoder = PP.StreamDecoder()
        self._reset_stats()
        self.tracker.reset()
        try:
            got = self._handshake(io, decoder)
        except Exception as e:
            got = {}
            err = str(e)
        else:
            err = None
        if not got:
            try:
                io.close()
            except Exception:
                pass
            err = err or f"Ping1D did not respond on {port} @ {baud} baud"
            self.emit({"type": "status", "serial": {
                "connected": False, "port": port, "error": err}})
            return False, err

        for fields in got.values():
            self.dev.update(fields)
        fw = got.get(PP.FIRMWARE_VERSION, {})
        self.info = {k: fw[k] for k in ("device_type", "device_model",
                                        "firmware_version_major", "firmware_version_minor") if k in fw}
        if PP.DEVICE_ID in got:
            self.info["device_id"] = got[PP.DEVICE_ID].get("device_id")

        self._io = io
        self.connected = True
        self.emit({"type": "status",
                   "serial": {"connected": True, "port": port, "baud": baud,
                              "info": self.info, "streaming": True,
                              "simulator": port.upper() == "SIM"}})
        if self.control_mode == "dynamic":
            self.controller.activate()
        self._write(PP.pack_continuous_start())
        t_cs = time.time()
        t_house = t_slow = t_ctrl = time.time()
        t_prev_rx = time.time()
        error = None

        try:
            while not self._stop.is_set():
                try:
                    n = getattr(io, "in_waiting", 0) or 1
                    data = io.read(n)
                except Exception as e:
                    error = f"serial error: {e}"
                    break
                t_rx = time.time()
                gap = t_rx - t_prev_rx - (getattr(io, "timeout", 0.05) or 0.0) * (not data)
                t_prev_rx = t_rx
                if gap > STALL_S:
                    self.stats["stalls"] += 1
                self.stats["max_gap_ms"] = max(self.stats["max_gap_ms"], int(gap * 1000))
                if data:
                    tail = len(data)
                    n_prof = 0
                    for msg, end in decoder.feed_timed(data):
                        # time the message finished arriving: bytes after it
                        # in this chunk came later
                        t_end = t_rx - (tail - end) * 10.0 / baud
                        if msg.message_id == PP.PROFILE:
                            n_prof += 1
                        self._dispatch(msg, t_end, baud)
                    if n_prof > 1:
                        self.stats["buffered"] += n_prof - 1
                    self.stats["checksum_errors"] = decoder.checksum_errors

                now = time.time()
                if now - t_house >= 5.0:
                    t_house = now
                    self.request_async(*HOUSEKEEPING)
                    self.emit({"type": "device_status", "values": self._dev_values()})
                if now - t_slow >= 15.0:
                    t_slow = now
                    self.request_async(*HOUSEKEEPING_SLOW)
                if now - t_ctrl >= 0.5:
                    t_ctrl = now
                    self.emit(self.control_status())
                last = self._last_profile_t or t_cs
                # the requested interval counts too: right after slowing down to
                # 1 Hz the measured period is still the old, short one
                wd = max(STREAM_WATCHDOG_MIN_S, 5.0 * (self._period or 0.2),
                         2.5 * (self.dev.get("ping_interval") or 0) / 1000.0)
                if (self.dev.get("ping_enabled", 1) and now - last > wd
                        and now - t_cs > wd):
                    self._write(PP.pack_continuous_start())
                    t_cs = now
                    self.stats["stream_restarts"] += 1
        finally:
            self.connected = False
            self._io = None
            try:
                io.write(PP.pack_continuous_stop())
            except Exception:
                pass
            try:
                io.close()
            except Exception:
                pass
            self.controller.deactivate()
            if self._stop.is_set():
                self.emit({"type": "status", "serial": {"connected": False, "port": port}})
        return True, error

    def _dev_values(self) -> dict:
        keys = ("voltage_5", "processor_temperature", "pcb_temperature",
                "speed_of_sound", "mode_auto", "ping_interval")
        return {k: self.dev[k] for k in keys if k in self.dev}

    # -- dispatch (reader thread) ----------------------------------------------
    def _dispatch(self, msg, t_end: float, baud: int):
        mid = msg.message_id
        if mid == PP.PROFILE:
            self._on_profile(msg, t_end, baud)
            return
        fields = PP.message_fields(msg)
        if mid == PP.NACK:
            text = fields.get("nack_message")
            if isinstance(text, (bytes, bytearray)):
                text = text.decode(errors="replace").rstrip("\x00")
            self.stats["nacks"] += 1
            self.stats["last_nack"] = {"id": fields.get("nacked_id"), "text": text}
            if self.controller.on_nack(fields.get("nacked_id"), text):
                # the sonar was reset: its speed of sound is lost too
                sos = (self.get_cfg() or {}).get("sonar_speed_of_sound")
                if sos:
                    self.send_set("speed_of_sound", int(sos))
                self.request_async(PP.SPEED_OF_SOUND)
            return
        if mid == PP.ACK:
            return
        self.dev.update(fields)
        with self._waiters_lock:
            entries = list(self._waiters.get(mid, []))
        for ev, holder, pending in entries:
            holder[mid] = fields
            pending.discard(mid)
            if not pending:
                ev.set()

    def _on_profile(self, msg, t_end: float, baud: int):
        t_proc0 = time.perf_counter()
        prof = bytes(msg.profile_data or b"")
        pn = int(msg.ping_number)
        # timestamp = when the message started on the wire (end - transfer time)
        nbytes = PP.OVERHEAD_BYTES + 26 + len(prof)
        t = t_end - nbytes * 10.0 / baud
        if self._last_pn is not None:
            if pn > self._last_pn + 1:
                self.stats["dropped"] += pn - self._last_pn - 1
            if pn == self._last_pn + 1 and 0 < t - self._last_t < 2.0:
                dt = t - self._last_t
                self._period = dt if self._period is None else 0.9 * self._period + 0.1 * dt
                self.stats["period_ms"] = round(self._period * 1000.0, 1)
        self._last_pn, self._last_t = pn, t
        self.stats["profiles"] += 1
        self._last_profile_t = time.time()

        cfg = self.get_cfg() or {}
        start_m = msg.scan_start / 1000.0
        length_m = msg.scan_length / 1000.0
        dparams = DetectParams(method=str(cfg.get("det_method", "onset")),
                               edge_frac=float(cfg.get("det_edge_frac", 0.5)),
                               blank_m=float(cfg.get("det_blank_m", 0.5)))
        self.tracker.p.accel = float(cfg.get("trk_accel", TrackParams.accel))
        gate = self.tracker.gate(t)
        det = detect(prof, start_m, length_m, dparams, gate=gate)
        accepted, bconf = self.tracker.update(t, det, sample_spacing(length_m, len(prof) or 200))

        ping = {
            "type": "ping",
            "t": t,
            "distance": int(msg.distance),
            "confidence": int(msg.confidence),
            "transmit_duration": int(msg.transmit_duration),
            "ping_number": pn,
            "scan_start": int(msg.scan_start),
            "scan_length": int(msg.scan_length),
            "gain_setting": int(msg.gain_setting),
            "profile": list(prof),
            "sound_speed_mms": self.dev.get("speed_of_sound"),
            "ping_interval_ms": self.dev.get("ping_interval"),
            # own detection
            "bottom_mm": int(round(det.range_m * 1000)) if det.range_m is not None else None,
            "bottom_conf": int(bconf),
            "bottom_accepted": bool(accepted),
            "bottom_peak": int(det.peak),
            "bottom_sat": int(det.sat_n),
            "ctrl_mode": self.control_mode,
            "track": self.tracker.state,
        }
        if self.control_mode == "dynamic":
            try:
                self.controller.on_ping(ping, det, accepted, self.tracker, cfg)
            except Exception as e:      # never let control break acquisition
                self.controller._event(f"controller error: {e}")
        self.emit(ping)
        ms = (time.perf_counter() - t_proc0) * 1000.0
        pm = self.stats["proc_ms"]
        self.stats["proc_ms"] = round(ms if pm is None else 0.9 * pm + 0.1 * ms, 2)
