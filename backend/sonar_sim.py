"""Byte-level Ping1D (Ping2) simulator behind a pyserial-like object.

The acquisition service talks to it exactly as to the real sonar: it writes
packed Ping protocol messages and parses the bytes that come back, so the
whole protocol path (continuous streaming, fire-and-forget settings,
request/response matching, parsing) is exercised without the hardware.

Emulated device behaviour
  * continuous profile streaming (continuous_start / continuous_stop);
  * the firmware only answers between pings: while streaming, replies are
    held until the end of the ping in progress;
  * ping period = max(ping_interval, listening time to the window end +
    processing);
  * the serial link bandwidth (bytes become readable at the baud rate);
  * auto mode: window 0 .. ~1.5 x depth, high gain (clipped bottom echo)
    and a distance biased by the pulse length and averaged over ~1.5 s, as
    observed on the real unit; set_range / set_gain are refused (NACK) in auto;
  * manual mode: window and gain as set; distance = strongest sample.

Acoustic scene: a bottom that drifts between ~7 and ~55 m, with a steep
ramp and an abrupt 8 m wall every 90 s, slope-dependent echo spreading,
bottom multiples (of this ping and of the previous one), transducer
ringing, occasional fish and gain-dependent noise. 8-bit output clipped at
255.
"""
import collections
import math
import random
import threading
import time

import numpy as np

from . import ping_protocol as PP
from .dynamic_control import GAIN_VALUES

N_SAMPLES = 200
BEAM_DEG = 25.0


class SimSonarModel:
    def __init__(self, scenario: str = "default", seed: int | None = None,
                 min_scan_length_mm: int = 0):
        self.rng = random.Random(seed)
        self.nrng = np.random.default_rng(seed)
        self.scenario = scenario
        self.min_scan_length_mm = min_scan_length_mm
        self.t0 = time.time()
        # device settings (power-on defaults)
        self.speed_of_sound = 1_500_000
        self.mode_auto = 1
        self.ping_interval = 100
        self.gain_setting = 4
        self.scan_start = 0
        self.scan_length = 30_000
        self.ping_enable = 1
        self.continuous = False
        self.ping_number = 0
        self.transmit_duration = 500
        self.device_id = 1
        self.last_period = 0.1
        self._auto_hist = collections.deque()       # (t, biased distance) for the lagged filter
        self.truth: dict[int, float] = {}           # ping_number -> true range (m)

    # -- scene -----------------------------------------------------------------
    def depth_at(self, t: float) -> float:
        s = t - self.t0
        if self.scenario == "flat":
            return 20.0
        if self.scenario == "deep":
            return 70.0 + 8.0 * math.sin(2 * math.pi * s / 120.0)
        if self.scenario == "shallow":             # Albufera-like: 0.4 - 2.0 m below the transducer
            return 1.2 + 0.8 * math.sin(2 * math.pi * s / 60.0)
        if self.scenario == "wall":                # abrupt steps: lost-bottom recovery
            return 25.0 if s < 12.0 else (15.0 if s < 24.0 else 35.0)
        d = 30.0 + 18.0 * math.sin(2 * math.pi * s / 240.0) + 5.0 * math.sin(2 * math.pi * s / 53.0 + 1.0)
        ph = s % 90.0
        if 60.0 <= ph < 66.0:
            d += 8.0 * (ph - 60.0) / 6.0          # steep ramp (1.3 m/s)
        elif 66.0 <= ph < 80.0:
            d += 8.0                               # ...then an 8 m wall back up at 80 s
        return d

    def _c(self) -> float:
        return self.speed_of_sound / 1000.0

    def period(self) -> float:
        end_m = (self.scan_start + self.scan_length) / 1000.0
        listen = 2.0 * end_m / self._c() + 0.03
        return max(self.ping_interval / 1000.0, listen, 0.05)

    # -- one ping ----------------------------------------------------------------
    def ping(self, t: float) -> dict:
        D = self.depth_at(t)
        slope = (self.depth_at(t + 0.25) - self.depth_at(t - 0.25)) / 0.5   # ~ m/m at 1 m/s
        c = self._c()

        if self.mode_auto:
            filt = self._auto_filtered(t, D)
            self.scan_start = 0
            target = max(2000, int(1.5 * filt * 1000))
            self.scan_length += int((target - self.scan_length) * 0.3)
            A = self._amp(D)
            self.gain_setting = int(np.argmin([abs(A * g - 700.0) for g in GAIN_VALUES]))
        end_m = (self.scan_start + self.scan_length) / 1000.0
        self.transmit_duration = int(min(1000, max(50, 25 * end_m + 40)))

        r = self.scan_start / 1000.0 + np.arange(N_SAMPLES) * (self.scan_length / 1000.0) / (N_SAMPLES - 1)
        prof = self._synth(r, D, slope, c)

        self.ping_number += 1
        self.truth[self.ping_number] = D
        if len(self.truth) > 5000:
            for k in list(self.truth)[:1000]:
                del self.truth[k]

        if self.mode_auto:
            distance = int(self._auto_filtered(t, D, push=True) * 1000)
            confidence = 100 if distance < end_m * 1000 else 0
        else:
            i = int(np.argmax(prof))
            distance = int(r[i] * 1000)
            noise = float(np.percentile(prof, 30)) + 1.0
            confidence = int(max(0, min(100, 100 * (1 - noise / max(1.0, prof[i])))))
        return {
            "distance": distance, "confidence": confidence,
            "transmit_duration": self.transmit_duration,
            "ping_number": self.ping_number,
            "scan_start": self.scan_start, "scan_length": self.scan_length,
            "gain_setting": self.gain_setting,
            "profile_data": bytes(prof.astype(np.uint8)),
        }

    def _auto_filtered(self, t, D, push=False):
        """Stock-firmware-like distance: biased by the pulse length and
        averaged over the last ~1.5 s."""
        if push:
            pulse_m = self._c() * self.transmit_duration * 1e-6 / 2.0
            self._auto_hist.append((t, D + pulse_m))
        while self._auto_hist and t - self._auto_hist[0][0] > 1.5:
            self._auto_hist.popleft()
        if not self._auto_hist:
            return D
        return sum(v for _, v in self._auto_hist) / len(self._auto_hist)

    @staticmethod
    def _amp(D):
        return 18.0 * (20.0 / max(D, 1.0)) ** 2

    def _synth(self, r, D, slope, c):
        G = GAIN_VALUES[self.gain_setting]
        pulse = c * self.transmit_duration * 1e-6 / 2.0
        half = math.radians(BEAM_DEG / 2.0)
        spread = 0.1 + D * (1.0 / math.cos(half) - 1.0) + abs(slope) * D * math.tan(half)

        def env(x):
            e = np.zeros_like(x)
            rise = (x >= 0) & (x < pulse)
            e[rise] = x[rise] / max(pulse, 1e-3)
            tail = x >= pulse
            e[tail] = np.exp(-(x[tail] - pulse) / max(spread, 0.05))
            return e

        A = self._amp(D) * self.rng.uniform(0.75, 1.25) / (1.0 + 0.5 * abs(slope))
        v = A * env(r - D)
        v += 0.12 * A * env(r - 2.0 * D)                      # multiple of this ping
        r_prev = 2.0 * D - c * self.last_period / 2.0         # multiple of the previous ping
        if r_prev > 0:
            v += 0.12 * A * env(r - r_prev)
        if self.rng.random() < 0.02 and D > 3:                # a fish
            rf = self.rng.uniform(1.0, D - 1.5)
            v += 0.3 * A * np.exp(-((r - rf) / 0.15) ** 2)
        v *= G
        v += 900.0 * np.exp(-np.clip(r, 0, None) / 0.35) * (G / 30.0) * (r >= 0)   # ringing
        v += 1.5 + np.abs(self.nrng.normal(0.0, 0.05 * G + 0.8, r.size))
        return np.clip(np.round(v), 0, 255)

    # -- protocol replies -----------------------------------------------------------
    def reply_fields(self, msg_id: int):
        m = {
            PP.PROTOCOL_VERSION: dict(version_major=1, version_minor=0, version_patch=0, reserved=0),
            PP.FIRMWARE_VERSION: dict(device_type=2, device_model=1,
                                      firmware_version_major=3, firmware_version_minor=29),
            PP.DEVICE_ID: dict(device_id=self.device_id),
            PP.VOLTAGE_5: dict(voltage_5=int(self.rng.gauss(4980, 15))),
            PP.SPEED_OF_SOUND: dict(speed_of_sound=self.speed_of_sound),
            PP.RANGE: dict(scan_start=self.scan_start, scan_length=self.scan_length),
            PP.MODE_AUTO: dict(mode_auto=self.mode_auto),
            PP.PING_INTERVAL: dict(ping_interval=self.ping_interval),
            PP.GAIN_SETTING: dict(gain_setting=self.gain_setting),
            PP.TRANSMIT_DURATION: dict(transmit_duration=self.transmit_duration),
            PP.GENERAL_INFO: dict(firmware_version_major=3, firmware_version_minor=29,
                                  voltage_5=4980, ping_interval=self.ping_interval,
                                  gain_setting=self.gain_setting, mode_auto=self.mode_auto),
            PP.PROCESSOR_TEMPERATURE: dict(processor_temperature=int(self.rng.gauss(4150, 40))),
            PP.PCB_TEMPERATURE: dict(pcb_temperature=int(self.rng.gauss(3350, 40))),
            PP.PING_ENABLE: dict(ping_enabled=self.ping_enable),
        }
        return m.get(msg_id)

    def apply_set(self, msg_id: int, f: dict):
        """Returns (ok, nack_text)."""
        if msg_id == PP.SET_RANGE:
            if self.mode_auto:                     # texts as sent by the real Ping2
                return False, "can't set range in auto mode"
            if f["scan_length"] < max(1000, self.min_scan_length_mm):
                return False, "range too short"
            self.scan_start, self.scan_length = int(f["scan_start"]), int(f["scan_length"])
        elif msg_id == PP.SET_GAIN_SETTING:
            if not 0 <= f["gain_setting"] <= 6:
                return False, "gain out of range"
            if self.mode_auto:
                return False, "can't set gain in auto mode"
            self.gain_setting = int(f["gain_setting"])
        elif msg_id == PP.SET_MODE_AUTO:
            self.mode_auto = int(bool(f["mode_auto"]))
        elif msg_id == PP.SET_PING_INTERVAL:
            self.ping_interval = int(f["ping_interval"])
        elif msg_id == PP.SET_SPEED_OF_SOUND:
            self.speed_of_sound = int(f["speed_of_sound"])
        elif msg_id == PP.SET_PING_ENABLE:
            self.ping_enable = int(bool(f["ping_enabled"]))
        else:
            return False, "unsupported"
        return True, None


class SimSerial:
    """pyserial-like endpoint of the simulated sonar."""

    SET_IDS = {PP.SET_RANGE, PP.SET_SPEED_OF_SOUND, PP.SET_MODE_AUTO,
               PP.SET_PING_INTERVAL, PP.SET_GAIN_SETTING, PP.SET_PING_ENABLE}

    def __init__(self, baud: int = 115200, scenario: str = "default",
                 seed: int | None = None, min_scan_length_mm: int = 0):
        self.baud = baud
        self.timeout = 0.05
        self.model = SimSonarModel(scenario, seed, min_scan_length_mm)
        self._decoder = PP.StreamDecoder()
        self._out = collections.deque()      # (ready_time, bytes)
        self._held = []                      # replies held until the ping in progress ends
        self._link_free = 0.0
        self._next_ping = None
        self._lock = threading.Lock()
        self.is_open = True

    # -- internals --------------------------------------------------------------
    def _queue(self, data: bytes, t_gen: float):
        ready = max(t_gen, self._link_free) + len(data) * 10.0 / self.baud
        self._link_free = ready
        self._out.append((ready, data))

    def _streaming(self):
        m = self.model
        return m.continuous and m.ping_enable

    def _advance(self, now: float):
        m = self.model
        if not self._streaming():
            self._next_ping = None
            for data in self._held:
                self._queue(data, now)
            self._held = []
            return
        if self._next_ping is None:
            self._next_ping = now + m.period()
        while self._next_ping <= now:
            t = self._next_ping
            for data in self._held:                 # replies go out between pings
                self._queue(data, t)
            self._held = []
            f = m.ping(t)
            self._queue(PP.pack(PP.PROFILE, profile_data_length=len(f["profile_data"]), **f), t)
            per = m.period()
            m.last_period = per
            self._next_ping = t + per

    def _reply(self, data: bytes, now: float):
        if self._streaming():
            self._held.append(data)
        else:
            self._queue(data, now + 0.002)

    def _handle(self, msg, now):
        m = self.model
        mid = msg.message_id
        if msg.payload_length == 0 or mid == PP.GENERAL_REQUEST:
            req = msg.requested_id if mid == PP.GENERAL_REQUEST else mid
            if req == PP.PROFILE:
                f = m.ping(now)
                self._reply(PP.pack(PP.PROFILE, profile_data_length=len(f["profile_data"]), **f), now)
                return
            fields = m.reply_fields(req)
            if fields is None:
                self._reply(PP.pack_nack(req, "unknown request"), now)
            else:
                self._reply(PP.pack(req, **fields), now)
            return
        if mid == PP.CONTINUOUS_START:
            if msg.id == PP.PROFILE:
                m.continuous = True
            self._reply(PP.pack(PP.ACK, acked_id=mid), now)
            return
        if mid == PP.CONTINUOUS_STOP:
            m.continuous = False
            self._reply(PP.pack(PP.ACK, acked_id=mid), now)
            return
        if mid in self.SET_IDS:
            ok, text = m.apply_set(mid, PP.message_fields(msg))
            if ok:
                self._reply(PP.pack(PP.ACK, acked_id=mid), now)
            else:
                self._reply(PP.pack_nack(mid, text or "refused"), now)
            return
        self._reply(PP.pack_nack(mid, "unsupported"), now)

    def _ready_bytes(self, now, size):
        out = bytearray()
        while self._out and self._out[0][0] <= now and len(out) < size:
            ready, data = self._out.popleft()
            take = size - len(out)
            out += data[:take]
            if take < len(data):
                self._out.appendleft((ready, data[take:]))
        return bytes(out)

    # -- pyserial API ---------------------------------------------------------------
    @property
    def in_waiting(self) -> int:
        with self._lock:
            now = time.time()
            self._advance(now)
            return sum(len(d) for t, d in self._out if t <= now)

    def read(self, size: int = 1) -> bytes:
        deadline = time.time() + (self.timeout or 0.0)
        while True:
            with self._lock:
                now = time.time()
                self._advance(now)
                data = self._ready_bytes(now, size)
                nxt = self._out[0][0] if self._out else self._next_ping
            if data or not self.is_open:
                return data
            if now >= deadline:
                return b""
            wait = deadline - now if nxt is None else min(deadline - now, max(0.0005, nxt - now))
            time.sleep(wait)

    def write(self, data: bytes) -> int:
        with self._lock:
            now = time.time()
            self._advance(now)
            for msg in self._decoder.feed(data):
                self._handle(msg, now)
        return len(data)

    def reset_input_buffer(self):
        with self._lock:
            self._out.clear()

    def close(self):
        self.is_open = False
