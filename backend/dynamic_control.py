"""Dynamic acquisition control: scan window, receiver gain and ping rate.

Runs in the serial reader thread, once per profile, while the control mode
is "dynamic". It never waits for the device: settings are written
fire-and-forget and confirmed through the fields every profile carries
(scan_start, scan_length, gain_setting). A setting that is not confirmed
within ``RESEND_S`` is re-sent.

Window  "bottom" record mode: narrow gate around the predicted bottom,
        margins a fraction of the depth set by the Window slider (slope
        returns spread with the beam footprint), growing with the bottom
        range rate. "column" record mode: from the transducer to below the
        bottom, so the whole water column is logged (gain and ping rate
        stay dynamic). Re-centred only when the bottom leaves the inner part of
        the current window, so the echogram is not re-scaled every ping.
Gain    keeps the median bottom-echo peak of the last pings close to a
        target set by the Gain slider (0 % = faint, 100 % = at full scale):
        it moves to the neighbouring gain step when that step's expected
        peak is clearly closer to the target (log distance, hysteresis), so
        ping-to-ping fading does not make it oscillate. Clipped pings count
        as 1.5 x full scale; a badly clipped echo (> 0.3 m clipped) steps
        down at once. Closed loop, so it follows the depth.
Rate    "dynamic": slider 0 % = 1 Hz, 100 % = fastest safe rate for the
        current depth (the rate follows the depth). "fixed": a constant rate
        in Hz for even along-track spacing, capped at the fastest safe rate
        where the depth does not allow it. "Safe" = the sonar has finished
        listening to the window and no multiple of a previous ping lands
        inside it.
Search  own search when the bottom is lost: windows from the transducer
        down to 1.5x, 3x, 6x... the last depth (gain raised each step), then
        full-range sweeps cycling the gain.
"""
import math
import statistics
import threading
import time

from . import ping_protocol as PP
from .config import DEFAULTS as _CFG_DEFAULTS

# controller parameters fall back to the application defaults
CFG_DEFAULTS = {k: v for k, v in _CFG_DEFAULTS.items() if k.startswith("dyn_")}

GAIN_VALUES = [0.6, 1.8, 5.5, 12.9, 30.2, 66.1, 144.0]
RESEND_S = 1.0           # re-send a setting not confirmed by the profiles after this
T_PROC_S = 0.025         # firmware overhead per ping (measured on the Ping2: 23-26 ms at any window)
T_PROC_MAX_S = 0.1
RATE_SETTLE_PINGS = 3    # pings ignored by the overhead estimate after a window/interval change
GAIN_HYST = math.log(1.25)   # a gain step must bring the peak >25 % closer to the target
CLIPPED_PEAK = 400.0         # stand-in value for a clipped peak (true value unknown)
SEARCH_DWELL = 3         # profiles per search step (after the step is applied)
FULL_SWEEP_GAINS = [4, 6, 2]


# ────────────────────────────────────────────────────────────────────────
# Ping-interval planning
# ────────────────────────────────────────────────────────────────────────
def forbidden_intervals(depth_m, win_lo_m, win_hi_m, c_ms, guard_m=1.0,
                        prev_pings=2, multiples=2):
    """Ping intervals T (s) for which a bottom multiple of a previous ping
    shows up inside the current window.

    The k-th multiple of the ping sent j intervals earlier arrives
    (k+1)*2D/c after that ping, i.e. at apparent range (k+1)*D - j*c*T/2 in
    the current ping. It is inside [win_lo, win_hi] (+/- guard) when
    T is in [2*((k+1)*D - win_hi - g) / (j*c), 2*((k+1)*D - win_lo + g) / (j*c)].
    """
    bands = []
    for j in range(1, prev_pings + 1):
        for k in range(1, multiples + 1):
            lo = 2.0 * ((k + 1) * depth_m - win_hi_m - guard_m) / (j * c_ms)
            hi = 2.0 * ((k + 1) * depth_m - win_lo_m + guard_m) / (j * c_ms)
            if hi > 0:
                bands.append((max(0.0, lo), hi))
    bands.sort()
    merged = []
    for lo, hi in bands:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _push_up(T, bands):
    for lo, hi in bands:
        if lo < T < hi:
            T = hi + 1e-4
    return T


def plan_interval(depth_m, win_lo_m, win_hi_m, c_ms, pct, *,
                  rate_cap_hz=15.0, min_interval_ms=50, t_proc_s=0.02,
                  guard_m=1.0, fixed_hz=None):
    """Ping interval for the rate slider.

    Returns dict: interval_ms, f_target_hz, f_max_hz, t_listen_s, limited.
      fixed_hz: constant-rate mode. The rate is fixed_hz, never above f_max;
              on a forbidden interval the nearest allowed one is used (the
              smallest change of spacing). limited = fixed_hz not reachable.
      f_max = fastest rate that lets the sonar listen to the whole window
              (plus processing) and keeps previous-ping multiples out of it.
      pct   = 0 -> 1 Hz, 100 -> f_max (linear in Hz). A target that falls
              on a forbidden interval is moved to the next allowed slower one.
    """
    c = max(1000.0, float(c_ms))
    t_listen = 2.0 * max(win_hi_m, 0.0) / c + t_proc_s
    t_min = max(t_listen, min_interval_ms / 1000.0, 1.0 / max(rate_cap_hz, 0.1))
    bands = forbidden_intervals(depth_m, win_lo_m, win_hi_m, c, guard_m)
    t_min_ok = _push_up(t_min, bands)
    f_max = 1.0 / t_min_ok
    if fixed_hz:
        T = max(1.0 / max(float(fixed_hz), 0.1), t_min_ok)
        T_ok = T
        for lo, hi in bands:
            if lo < T < hi:
                up = hi + 1e-4
                down = lo - 1e-4
                T_ok = down if (down >= t_min_ok and T - down < up - T) else _push_up(up, bands)
                break
        return {
            "interval_ms": int(round(max(T_ok * 1000.0, min_interval_ms))),
            "f_target_hz": 1.0 / T_ok,
            "f_max_hz": f_max,
            "t_listen_s": t_listen,
            "limited": float(fixed_hz) > f_max + 1e-6,
        }
    f_min = 1.0
    pct = min(100.0, max(0.0, float(pct)))
    f_t = f_max if f_max <= f_min else f_min + pct / 100.0 * (f_max - f_min)
    T = max(1.0 / f_t, t_min_ok)
    T_ok = _push_up(T, bands)
    if T_ok > 1.0 >= T:                         # moving slower would drop below 1 Hz:
        for lo, hi in bands:                    # take the allowed interval just below the band
            if lo < T < hi and lo - 1e-4 >= t_min_ok:
                T_ok = lo - 1e-4
                break
    return {
        "interval_ms": int(round(max(T_ok * 1000.0, min_interval_ms))),
        "f_target_hz": 1.0 / T_ok,
        "f_max_hz": f_max,
        "t_listen_s": t_listen,
        "limited": False,
    }


# ────────────────────────────────────────────────────────────────────────
# Relative sliders
# ────────────────────────────────────────────────────────────────────────
def window_frac(pct) -> float:
    """Window slider -> margin above/below the bottom as a fraction of the
    depth: 0 % -> 2 %, 50 % -> ~8 %, 100 % -> 35 % (exponential)."""
    pct = min(100.0, max(0.0, float(pct)))
    return 0.02 * (0.35 / 0.02) ** (pct / 100.0)


def gain_band(pct):
    """Gain slider -> (target, low, high) bottom-echo peak in raw counts.
    0 % -> peak ~20 (faint), 50 % -> ~135, 100 % -> 250 (just below clipping)."""
    pct = min(100.0, max(0.0, float(pct)))
    target = 20.0 + 2.3 * pct
    return target, target / 1.75, min(250.0, target * 1.75)


# ────────────────────────────────────────────────────────────────────────
# Window planning
# ────────────────────────────────────────────────────────────────────────
def plan_window(range_m, rate_ms, lead_s, cfg, min_window_m):
    """Desired scan window (start_m, end_m) around a predicted bottom range."""
    grow = abs(rate_ms) * lead_s
    if cfg.get("dyn_window_mode") == "column":
        end = range_m + max(float(cfg["dyn_below_min_m"]), 0.25 * range_m) + grow
        return 0.0, max(min_window_m, min(float(cfg["dyn_max_range_m"]), end))
    frac = window_frac(cfg["dyn_window_pct"])
    above = max(float(cfg["dyn_above_min_m"]), frac * range_m) + grow
    below = max(float(cfg["dyn_below_min_m"]), frac * range_m) + grow
    max_range = float(cfg["dyn_max_range_m"])
    start = max(0.0, range_m - above)
    end = min(max_range, range_m + below)
    if end - start < min_window_m:
        end = min(max_range, start + min_window_m)
        start = max(0.0, end - min_window_m)
    return start, end


def window_needs_change(applied, desired, rng):
    """Re-centre only when the bottom gets close to an edge of the current
    window or its length is far from the desired one."""
    a0, a1 = applied
    d0, d1 = desired
    if a1 <= a0:
        return True
    if not (a0 + 0.4 * (rng - d0) <= rng <= a1 - 0.4 * (d1 - rng)):
        return True
    alen, dlen = a1 - a0, d1 - d0
    return alen > 1.5 * dlen or alen < 0.8 * dlen


# ────────────────────────────────────────────────────────────────────────
# Controller
# ────────────────────────────────────────────────────────────────────────
class DynamicController:
    def __init__(self, send):
        """send(key, value): fire-and-forget setting write (never blocks)."""
        self._send = send
        self._lock = threading.Lock()
        self.active = False
        self._reset()

    def _reset(self):
        self.cmd_window = None        # (start_mm, length_mm, t_sent, tries)
        self.cmd_gain = None          # (gain, t_sent, tries)
        self.cmd_interval = None      # interval_ms last sent
        self.low_count = 0
        self.last_peak = None
        self.peak_hist = []           # recent bottom-echo peaks at the current gain
        self.gain_settle = 0
        self.search_level = 0
        self.search_pings = 0
        self.search_gain_i = 0
        self.last_lock_range = None
        self.last_lock_gain = None
        self.min_window_rt = None     # runtime min window (raised on NACK)
        self.period_ema = None
        self.t_proc = T_PROC_S
        self.last_dt = None           # last ping-to-ping time (s); None after a lost ping
        self._settle_key = None
        self._settle_n = 0
        self.t_reassert = 0.0         # last time manual mode was re-asserted
        self._last_pn = None
        self._last_t = None
        self.plan = {}
        self.events = []              # recent notable events (NACKs, resends)

    # -- mode changes -------------------------------------------------------
    def activate(self):
        with self._lock:
            self._reset()
            self.active = True
            self._send("mode_auto", 0)
            self._event("dynamic control on: manual mode requested")

    def deactivate(self):
        with self._lock:
            self.active = False

    def _event(self, text):
        self.events.append({"t": time.time(), "text": text})
        del self.events[:-12]

    def on_nack(self, nacked_id, text) -> bool:
        """Returns True when the sonar turned out to be back in auto mode (it
        was reset: every volatile setting is lost) and manual mode was
        requested again."""
        with self._lock:
            if self.active and "auto mode" in str(text or "").lower():
                # "can't set range/gain in auto mode": nothing to do with the
                # window length. Every pending command gets this NACK, so
                # react once, then let the next pings re-send everything.
                self.cmd_window = None
                self.cmd_gain = None
                self.cmd_interval = None
                now = time.time()
                if now - self.t_reassert < RESEND_S:
                    return False
                self.t_reassert = now
                self._send("mode_auto", 0)
                self._event("sonar was back in auto mode: manual mode requested again")
                return True
            self._event(f"NACK {nacked_id}: {text}")
            if nacked_id == PP.SET_RANGE:
                cur = self.cmd_window["length"] / 1000.0 if self.cmd_window else 2.0
                self.min_window_rt = min(50.0, max(cur, self.min_window_rt or 0.0) * 1.5)
                self.cmd_window = None
                self._event(f"set_range refused: min window raised to {self.min_window_rt:.1f} m")
            elif nacked_id == PP.SET_PING_INTERVAL:
                self.cmd_interval = None
            return False

    # -- per ping -------------------------------------------------------------
    def on_ping(self, ping: dict, det, accepted: bool, trk, cfg: dict):
        """det: this ping's detection; accepted: the tracker took it."""
        with self._lock:
            if not self.active:
                return
            self._on_ping(ping, det, accepted, trk, {**CFG_DEFAULTS, **(cfg or {})})

    def _measure_period(self, ping):
        pn, t = ping["ping_number"], ping["t"]
        self.last_dt = None
        if self._last_pn is not None and pn == self._last_pn + 1 and t > self._last_t:
            dt = t - self._last_t
            if dt < 2.0:
                self.last_dt = dt
                self.period_ema = dt if self.period_ema is None else 0.8 * self.period_ema + 0.2 * dt
        self._last_pn, self._last_t = pn, t

    def _learn_proc_time(self, win_hi, c):
        """When the device runs slower than requested, learn its processing
        overhead so f_max reflects what the firmware really achieves.

        Uses single ping-to-ping times, and only once the window and the
        interval have been stable for a few pings: an average still holding
        the previous, slower interval looks like a huge overhead. While the
        device keeps up, the estimate decays back to the nominal value, so a
        wrong estimate can never hold the rate down for good."""
        key = (self.cmd_interval, round(win_hi, 1))
        if key != self._settle_key:
            self._settle_key, self._settle_n = key, 0
        self._settle_n += 1
        if (self.last_dt is None or not self.cmd_interval
                or self._settle_n <= RATE_SETTLE_PINGS):
            return
        if self.last_dt > 1.1 * self.cmd_interval / 1000.0 + 0.005:
            est = self.last_dt - 2.0 * win_hi / c
            self.t_proc = min(T_PROC_MAX_S, max(0.005, 0.9 * self.t_proc + 0.1 * est))
        else:
            self.t_proc += 0.05 * (T_PROC_S - self.t_proc)

    def _on_ping(self, ping, det, accepted, trk, cfg):
        now = ping["t"]               # ping time: wall clock live, deterministic in replays
        self._measure_period(ping)
        c = (ping.get("sound_speed_mms") or 1_500_000) / 1000.0
        a_start = ping["scan_start"] / 1000.0
        a_end = a_start + ping["scan_length"] / 1000.0
        a_gain = int(ping["gain_setting"])
        period = self.period_ema or 0.15
        min_win = max(float(cfg["dyn_min_window_m"]), self.min_window_rt or 0.0)
        self._learn_proc_time(a_end, c)

        win_pending = self._window_pending(ping, now)
        gain_pending = self._gain_pending(a_gain, now)

        if trk.state == trk.LOCK:
            self.search_level = 0
            self.search_pings = 0
            rng = float(trk.x[0])
            rate = float(trk.x[1])
            r_next = rng + rate * period
            lead = 2.0 * period + 0.3
            desired = plan_window(r_next, rate, lead, cfg, min_win)
            if not win_pending and window_needs_change((a_start, a_end), desired, r_next):
                self._set_window(*desired, now, ping)
            if not gain_pending and accepted:
                self._gain_control(det, a_gain, cfg, now, ping["scan_length"] / 1000.0 / 199.0)
            plan = plan_interval(
                r_next, desired[0], desired[1], c, cfg["dyn_rate_pct"],
                rate_cap_hz=float(cfg["dyn_rate_cap_hz"]),
                min_interval_ms=int(cfg["dyn_min_interval_ms"]),
                t_proc_s=self.t_proc, guard_m=float(cfg["dyn_multiple_guard_m"]),
                fixed_hz=(float(cfg["dyn_rate_fixed_hz"])
                          if cfg.get("dyn_rate_mode") == "fixed" else None))
            self.last_lock_range = rng
            self.last_lock_gain = a_gain
            state = "LOCK"
        else:
            desired, gain = self._search_step(win_pending, a_gain, cfg, min_win)
            if not win_pending and (abs(desired[0] - a_start) > 0.05 or abs(desired[1] - a_end) > 0.05):
                self._set_window(*desired, now, ping)
            if not gain_pending and gain != a_gain:
                self._set_gain(gain, now)
            mid = 0.5 * (desired[0] + desired[1])
            plan = plan_interval(
                mid, desired[0], desired[1], c, 100,
                rate_cap_hz=float(cfg["dyn_rate_cap_hz"]),
                min_interval_ms=int(cfg["dyn_min_interval_ms"]),
                t_proc_s=self.t_proc, guard_m=0.0)
            state = "SEARCH"

        iv = plan["interval_ms"]
        if self.cmd_interval is None or abs(iv - self.cmd_interval) > max(5, 0.05 * self.cmd_interval):
            self._send("ping_interval", iv)
            self.cmd_interval = iv

        self.plan = {
            "state": state,
            "window": [round(desired[0], 2), round(desired[1], 2)],
            "applied_window": [round(a_start, 2), round(a_end, 2)],
            "gain": a_gain,
            "interval_ms": self.cmd_interval,
            "f_target_hz": round(plan["f_target_hz"], 2),
            "f_max_hz": round(plan["f_max_hz"], 2),
            "rate_mode": cfg.get("dyn_rate_mode", "dynamic"),
            "rate_limited": bool(plan.get("limited")) and state == "LOCK",
            "rate_hz": round(1.0 / self.period_ema, 2) if self.period_ema else None,
            "t_proc_ms": round(self.t_proc * 1000.0, 1),
            "search_level": self.search_level if state == "SEARCH" else None,
            "min_window_m": round(min_win, 2),
            "window_len_m": round(a_end - a_start, 2),
            "window_mode": cfg.get("dyn_window_mode", "bottom"),
            "gain_target": int(round(gain_band(cfg["dyn_gain_pct"])[0])),
            "peak": self.last_peak,
        }

    # -- window -----------------------------------------------------------------
    def _set_window(self, start_m, end_m, now, ping):
        s = int(round(start_m * 100)) * 10          # 1 cm steps, in mm
        ln = int(round((end_m - start_m) * 100)) * 10
        self._send("range", {"scan_start": s, "scan_length": ln})
        self.cmd_window = {"start": s, "length": ln, "t": now, "tries": 0,
                           "before": (ping["scan_start"], ping["scan_length"])}

    def _window_pending(self, ping, now):
        cw = self.cmd_window
        if cw is None:
            return False
        applied = (ping["scan_start"], ping["scan_length"])
        tol = max(2, 0.005 * cw["length"])
        if abs(applied[0] - cw["start"]) <= tol and abs(applied[1] - cw["length"]) <= tol:
            self.cmd_window = None
            return False
        if now - cw["t"] <= RESEND_S:
            return True
        if cw["tries"] >= 1 and applied != cw["before"]:
            # the device moved the window, but not exactly where asked:
            # accept the firmware's adjustment and learn its minimum length
            if applied[1] > cw["length"]:
                self.min_window_rt = max(self.min_window_rt or 0.0, applied[1] / 1000.0)
            self._event(f"firmware adjusted window to {applied[0]/1000:.2f}+"
                        f"{applied[1]/1000:.2f} m (asked {cw['start']/1000:.2f}+{cw['length']/1000:.2f})")
            self.cmd_window = None
            return False
        if cw["tries"] >= 3:
            self._event("window not applied after 3 tries: re-asserting manual mode")
            self._send("mode_auto", 0)
            cw["tries"] = 0
        self._send("range", {"scan_start": cw["start"], "scan_length": cw["length"]})
        cw["t"] = now
        cw["tries"] += 1
        return True

    # -- gain -------------------------------------------------------------------
    def _set_gain(self, g, now):
        g = max(0, min(6, int(g)))
        self._send("gain_setting", g)
        self.cmd_gain = (g, now, 0)
        self.gain_settle = 1
        self.low_count = 0
        self.peak_hist = []

    def _gain_pending(self, applied, now):
        if self.cmd_gain is None:
            return False
        g, t_sent, tries = self.cmd_gain
        if applied == g:
            self.cmd_gain = None
            return False
        if now - t_sent > RESEND_S:
            self._send("gain_setting", g)
            self.cmd_gain = (g, now, tries + 1)
        return True

    def _gain_control(self, det, g, cfg, now, dr):
        if self.gain_settle > 0:            # one profile at the new gain before judging
            self.gain_settle -= 1
            return
        if det.range_m is None:
            return
        target = gain_band(cfg["dyn_gain_pct"])[0]
        clipped_m = det.sat_n * dr
        if clipped_m > max(0.3, 3 * dr) and g > 0 and target < 245:
            # badly clipped (e.g. entering dynamic mode from the stock auto
            # gain): no need to wait for statistics
            self._set_gain(g - (2 if clipped_m > 1.0 and g >= 2 else 1), now)
            return
        self.peak_hist.append(CLIPPED_PEAK if det.sat_n > 0 else float(det.peak))
        del self.peak_hist[:-6]
        if len(self.peak_hist) < 3:
            return
        m = statistics.median(self.peak_hist)
        self.last_peak = m
        err = abs(math.log(max(m, 1.0) / target))
        best, best_err = g, err
        for ng in (g + 1, g - 1):
            if 0 <= ng <= 6:
                e = abs(math.log(max(m, 1.0) * GAIN_VALUES[ng] / GAIN_VALUES[g] / target))
                if e + GAIN_HYST < err and e < best_err:
                    best, best_err = ng, e
        if best != g:
            self._set_gain(best, now)

    # -- search -------------------------------------------------------------------
    def _search_step(self, win_pending, a_gain, cfg, min_win):
        """Window and gain for the current search step."""
        if not win_pending:
            self.search_pings += 1
            if self.search_pings > SEARCH_DWELL:
                self.search_level += 1
                self.search_pings = 0
        # Search windows always start at the transducer: a window centred on
        # the last bottom would hide a bottom that came up above it and show
        # its first multiple (at twice the depth) as the first echo instead.
        # With the window open from 0 the real bottom is always the first
        # arrival. The window end grows x2 per step (1.5, 3, 6 x last depth).
        max_range = float(cfg["dyn_max_range_m"])
        r0 = self.last_lock_range
        base_gain = self.last_lock_gain if self.last_lock_gain is not None else 3
        if r0 is not None:
            end = max(1.5 * r0 * 2 ** min(self.search_level, 12),
                      r0 + 2.0 * float(cfg["dyn_below_min_m"]), min_win)
            if end < max_range:
                return (0.0, end), min(6, base_gain + 1 + self.search_level)
        # full-range sweep, cycling the gain each dwell
        gain = FULL_SWEEP_GAINS[self.search_level % len(FULL_SWEEP_GAINS)]
        return (0.0, max_range), gain

    def status(self) -> dict:
        with self._lock:
            out = dict(self.plan)
            out["active"] = self.active
            out["events"] = list(self.events[-5:])
            return out
