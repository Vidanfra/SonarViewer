"""Time matching between sonar pings (PC-timestamped) and nav fixes
(boat-UTC-timestamped).

Each ping's PC time is converted into the nav clock domain using the
rolling clock offset, then interpolated between the two bracketing nav
fixes (linear for position/scalars, shortest-arc for angles). Pings wait
in a pending queue until a newer fix arrives or a timeout expires.
"""
import bisect
import threading
import time


def _lerp(a, b, f):
    if a is None or b is None:
        return a if b is None else b
    return a + (b - a) * f


def _lerp_angle(a, b, f):
    if a is None or b is None:
        return a if b is None else b
    d = ((b - a + 180.0) % 360.0) - 180.0
    return (a + d * f) % 360.0


class TimeMatcher:
    LINEAR = ("speed", "altitude", "ellipsoidal_height", "roll", "pitch")
    ANGULAR = ("heading", "course", "yaw")
    # discrete / status values and raw receiver data: taken from the nearest fix
    NEAREST = ("source", "heading_status", "fix_type", "ins_active",
               "position_source", "h_accuracy", "v_accuracy",
               "state_timestamp", "gnss")

    def __init__(self, get_offset, max_gap_s=2.0, wait_timeout_s=3.0):
        self.get_offset = get_offset
        self.max_gap_s = max_gap_s
        self.wait_timeout_s = wait_timeout_s
        self._lock = threading.Lock()
        self._fix_t: list[float] = []
        self._fixes: list[dict] = []
        self._pending: list[dict] = []

    def set_tolerances(self, max_gap_s=None, wait_timeout_s=None):
        with self._lock:
            if max_gap_s is not None:
                self.max_gap_s = float(max_gap_s)
            if wait_timeout_s is not None:
                self.wait_timeout_s = float(wait_timeout_s)

    # -- inputs -----------------------------------------------------------
    def add_fix(self, fix: dict) -> list:
        """Returns list of resolved (ping, nav|None, gap_s|None, reject_reason|None)."""
        with self._lock:
            if fix.get("lat") is not None and fix.get("lon") is not None:
                t = fix["t"]
                if not self._fix_t or t > self._fix_t[-1]:
                    self._fix_t.append(t)
                    self._fixes.append(fix)
                    if len(self._fix_t) > 2400:
                        del self._fix_t[:800]
                        del self._fixes[:800]
            return self._process()

    def add_ping(self, ping: dict) -> list:
        with self._lock:
            self._pending.append(ping)
            if len(self._pending) > 2000:   # safety valve
                self._pending = self._pending[-1000:]
            return self._process()

    # -- internals ----------------------------------------------------------
    def _interp(self, t: float):
        i = bisect.bisect_left(self._fix_t, t)
        i = max(1, min(i, len(self._fix_t) - 1))
        a, b = self._fixes[i - 1], self._fixes[i]
        gap = self._fix_t[i] - self._fix_t[i - 1]
        f = (t - self._fix_t[i - 1]) / gap if gap > 0 else 0.0
        nav = {
            "t": t,
            "lat": _lerp(a["lat"], b["lat"], f),
            "lon": _lerp(a["lon"], b["lon"], f),
        }
        near = b if f > 0.5 else a
        for k in self.NEAREST:
            nav[k] = near.get(k)
        for k in self.LINEAR:
            nav[k] = _lerp(a.get(k), b.get(k), f)
        for k in self.ANGULAR:
            nav[k] = _lerp_angle(a.get(k), b.get(k), f)
        return nav, gap

    def _process(self) -> list:
        out = []
        keep = []
        now = time.time()
        try:
            off = float(self.get_offset() or 0.0)
        except Exception:
            off = 0.0

        for ping in self._pending:
            t = ping["t"] + off
            if self._fix_t and self._fix_t[0] <= t <= self._fix_t[-1]:
                nav, gap = self._interp(t)
                reason = None if gap <= self.max_gap_s else "nav_gap"
                out.append((ping, nav, round(gap, 3), reason))
            elif now - ping["t"] > self.wait_timeout_s:
                if self._fix_t:
                    if t < self._fix_t[0]:
                        dt, nearest = self._fix_t[0] - t, self._fixes[0]
                    else:
                        dt, nearest = t - self._fix_t[-1], self._fixes[-1]
                    if dt <= self.max_gap_s:
                        nav = dict(nearest)
                        nav["t"] = t
                        out.append((ping, nav, round(dt, 3), None))
                    else:
                        out.append((ping, None, round(dt, 3), "nav_gap"))
                else:
                    out.append((ping, None, None, "no_nav"))
            else:
                keep.append(ping)
        self._pending = keep
        return out
