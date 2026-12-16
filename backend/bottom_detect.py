"""Own bottom detection and tracking on the Ping1D water-column profile.

Detection (per ping, no memory)
    The bottom is the first significant echo in the search region, picked
    on its *leading edge*:
      onset     (default) a line through the 20 % and 80 % crossings of the
                rising edge, extrapolated down to the noise level: the start
                of the echo. It does not depend on the pulse length, on the
                gain or on whether the echo is clipped (a clipped echo still
                rises along the same line below full scale), so gain changes
                do not move the depth.
      threshold the crossing of ``noise + edge_frac * (peak - noise)``; lands
                about edge_frac x the rise length (~pulse length) late and
                moves with clipping.
    Crossings are interpolated between samples. Each ping is detected on its
    own, so the reported range has no filter lag (the stock firmware filters
    over ~1.5 s).

Tracking (across pings, only for prediction)
    A constant-velocity Kalman filter on (range, range rate) predicts where
    the bottom will be in the next ping. The prediction is used to gate the
    detector and to place the dynamic scan window; it is never used as the
    reported depth.

Sample geometry
    Sample i of an N-sample profile is at ``scan_start + i * scan_length /
    (N - 1)`` (same convention as the echogram). Change ``sample_spacing``
    if Blue Robotics confirms a different one.
"""
import math
from dataclasses import dataclass

import numpy as np

SAT_LEVEL = 250          # raw value treated as clipped (firmware tops out at 253-255)


def sample_spacing(scan_length_m: float, n: int) -> float:
    return scan_length_m / (n - 1) if n > 1 else 0.0


@dataclass
class DetectParams:
    method: str = "onset"         # onset | threshold
    edge_frac: float = 0.5        # threshold method: level as a fraction of (peak - noise)
    blank_m: float = 0.2          # ignore everything closer than this to the transducer
    ring_max_m: float = 4.0       # max extent of transducer ringing that is skipped
    rise_frac: float = 0.3        # an echo must rise >= this share of its amplitude above the local minimum before it
    det_k: float = 6.0            # echo threshold = noise + max(det_k * noise_sd, det_min)
    det_min: float = 12.0
    min_energy_frac: float = 0.3  # untracked pick: shallowest echo with >= this share of the strongest
    merge_gap: int = 2            # samples below threshold tolerated inside one echo


@dataclass
class Detection:
    range_m: float | None = None      # leading-edge range, transducer -> bottom (m)
    conf: int = 0                     # detector confidence 0-100
    peak: int = 0                     # raw max of the selected echo (0-255)
    sat_n: int = 0                    # clipped samples in the selected echo
    noise: float = 0.0                # noise floor estimate (raw counts)
    noise_sd: float = 0.0
    edge_idx: float | None = None     # fractional sample index of the edge
    echo_end_m: float | None = None   # end of the selected echo (m)
    at_top: bool = False              # echo starts at the top of the search region
    n_candidates: int = 0
    reason: str | None = None         # why there is no detection


def _smooth(a: np.ndarray) -> np.ndarray:
    s = a.copy()
    if a.size >= 3:
        s[1:-1] = 0.25 * a[:-2] + 0.5 * a[1:-1] + 0.25 * a[2:]
    return s


def _noise_stats(q: np.ndarray) -> tuple[float, float]:
    """Provisional noise level and spread from the low part of the sample
    distribution only: in a narrow dynamic window the bottom echo and its
    tail can fill more than half of the samples, so the median is not noise.
    The windows always keep >= ~30 % water column above the bottom. The
    second detection pass refines both from the water above the echo."""
    if q.size == 0:
        return 0.0, 1.5
    p5, p30 = np.percentile(q, [5, 30])
    return float(p30), float(max(1.5, 1.5 * (p30 - p5)))


def _runs(mask: np.ndarray, offset: int, merge_gap: int) -> list[tuple[int, int]]:
    idx = np.flatnonzero(mask)
    if idx.size == 0:
        return []
    breaks = np.flatnonzero(np.diff(idx) > merge_gap + 1)
    starts = np.concatenate(([idx[0]], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], [idx[-1]]))
    return [(int(s) + offset, int(e) + offset) for s, e in zip(starts, ends)]


def detect(profile, scan_start_m: float, scan_length_m: float,
           params: DetectParams | None = None,
           gate: tuple[float, float] | None = None) -> Detection:
    """Detect the bottom in one profile.

    gate: (min_m, max_m) search limits from the tracker (None = whole
          window). Inside the region the first significant echo is taken.
    """
    p = params or DetectParams()
    if isinstance(profile, (bytes, bytearray, memoryview)):
        a = np.frombuffer(profile, dtype=np.uint8).astype(float)
    else:
        a = np.asarray(profile, dtype=float)
    n = a.size
    if n < 8 or scan_length_m <= 0:
        return Detection(reason="no_profile")
    dr = sample_spacing(scan_length_m, n)
    r = scan_start_m + np.arange(n) * dr
    s = _smooth(a)

    # near field: fixed blanking, then skip the transducer ringing if the
    # window starts at the transducer (sensor auto mode and searches do)
    i0 = int(np.searchsorted(r, p.blank_m))
    if i0 >= n - 4:
        return Detection(reason="window_in_blanking")
    if scan_start_m < p.ring_max_m:
        noise0, sd0 = _noise_stats(s[i0:])
        i0 = _ring_end(s, r, i0, noise0, sd0, p)
        if i0 >= n - 4:
            return Detection(reason="window_in_ringing")

    lo, hi = i0, n - 1
    if gate is not None:
        lo = max(lo, int(math.ceil((gate[0] - scan_start_m) / dr)))
        hi = min(hi, int(math.floor((gate[1] - scan_start_m) / dr)))
    if hi - lo < 4:
        return Detection(reason="gate_outside_window")

    noise, noise_sd = _noise_stats(s[i0:])
    det = _pick(a, s, r, lo, hi, noise, noise_sd, p, dr)
    if det.range_m is None:
        return det

    # second pass: re-estimate the noise from the water column just above
    # the echo (more representative than the whole window) and re-pick
    k_edge = int(det.edge_idx)
    water = s[i0:max(i0, k_edge - 3)]
    if water.size >= 8:
        n2 = float(np.median(water))
        sd2 = float(max(1.5, np.percentile(water, 84) - n2))
        if abs(n2 - noise) > 2.0 or abs(sd2 - noise_sd) > 2.0:
            det2 = _pick(a, s, r, lo, hi, n2, sd2, p, dr)
            if det2.range_m is not None:
                det = det2
    return det


def _ring_end(s, r, i0, noise, noise_sd, p: DetectParams) -> int:
    """First sample after the transducer ringing.

    Ringing starts at the transducer and only DECAYS. Walk down that decay:
    it ends where the signal reaches the noise (only ringing in the near
    field), or where it rises again above the lowest value seen so far (an
    echo emerging from the ringing tail, e.g. the bottom 0.4 m below the
    transducer in very shallow water); then the search starts at that
    valley so the echo keeps its rising edge. A fixed amplitude threshold
    is not enough: the tail below it was picked as a 'first arrival'."""
    floor = noise + max(p.det_min, 3.0 * noise_sd)
    if s[i0] <= floor:
        return i0                                  # no ringing in this window
    rise_tol = max(p.det_min, 3.0 * noise_sd)
    j = jmin = i0
    while j < s.size and r[j] < p.ring_max_m:
        if s[j] <= floor:
            return j
        if s[j] > s[jmin] + rise_tol:
            return jmin
        if s[j] <= s[jmin]:
            jmin = j
        j += 1
    return j


def _cross_back(a, pk, lo, level):
    """Walk back from the peak to where the rising edge crosses `level`;
    fractional sample index, or None if the edge reaches the region top."""
    j = pk
    while j > lo and a[j - 1] >= level:
        j -= 1
    if j <= lo:
        return None
    if a[j] == a[j - 1]:
        return float(j)
    f = (level - a[j - 1]) / (a[j] - a[j - 1])
    return (j - 1) + min(1.0, max(0.0, f))


def _pick(a, s, r, lo, hi, noise, noise_sd, p: DetectParams, dr) -> Detection:
    thr = noise + max(p.det_k * noise_sd, p.det_min)
    runs = [(st, en) for st, en in _runs(s[lo:hi + 1] > thr, lo, p.merge_gap)
            if en > st]                                   # >= 2 samples
    if not runs:
        return Detection(noise=noise, noise_sd=noise_sd, reason="weak")

    # The bottom is the FIRST significant arrival in the search region: on
    # slopes and rough bottoms the return is spread over several metres and
    # split into sub-echoes; picking the strongest one would make the
    # detection jump inside that return. Multiples are deeper and weaker, so
    # they are never first. The tracker narrows the region with its gate.
    energy = [float(np.sum(np.clip(s[st:en + 1] - noise, 0, None))) for st, en in runs]
    emax = max(energy)

    def peak_of(st, en):
        raw = a[st:en + 1]
        sat = raw >= SAT_LEVEL
        if sat.any():
            return st + int(np.argmax(sat)), 255.0      # first clipped sample
        k = st + int(np.argmax(raw))
        return k, float(a[k])

    # An echo must RISE above the local minimum that precedes it: a run that
    # only decays from the top of the region (ringing tail, tail of an echo
    # cut by the gate) is not an arrival.
    best = None
    for i, (st, en) in enumerate(runs):
        if energy[i] < p.min_energy_frac * emax:
            continue
        pk, peak_level = peak_of(st, en)
        base = float(np.min(s[lo:pk + 1]))
        if peak_level - base >= max(p.det_min, p.rise_frac * (peak_level - noise)):
            best = i
            break
    if best is None:
        return Detection(noise=noise, noise_sd=noise_sd, reason="no_rise",
                         n_candidates=len(runs))
    st, en = runs[best]
    # a weaker echo just before the pick makes the first arrival ambiguous
    before = max((e for e in energy[:best]), default=0.0)

    # rising edge, on the raw samples (smoothing would widen it), measured
    # from the local baseline (noise, or the valley of a ringing tail)
    raw = a[st:en + 1]
    sat = raw >= SAT_LEVEL
    base = max(noise, float(np.min(s[lo:pk + 1])))
    amp = peak_level - base
    at_top = False
    if p.method == "onset":
        i20 = _cross_back(a, pk, lo, base + 0.2 * amp)
        i80 = _cross_back(a, pk, lo, base + 0.8 * amp)
        if i20 is None:
            at_top, edge = True, float(lo)
        elif i80 is not None and i80 > i20:
            edge = max(float(lo), i20 - (i80 - i20) / 3.0)   # line 20-80 % reaches noise here
        else:
            edge = i20
    else:
        ie = _cross_back(a, pk, lo, base + p.edge_frac * amp)
        at_top = ie is None
        edge = float(lo) if ie is None else ie

    # confidence: SNR x ambiguity of the first arrival x position in the region
    snr = (peak_level - noise) / max(noise_sd, 1.0)
    snr_db = 20.0 * math.log10(max(snr, 1.0))
    c_snr = min(1.0, max(0.0, (snr_db - 6.0) / 18.0))     # 6 dB -> 0, 24 dB -> 1
    c_sep = 1.0 - 0.5 * min(1.0, before / max(p.min_energy_frac * emax, 1e-9))
    c_pos = 0.4 if at_top else 1.0
    conf = int(round(100.0 * c_snr * c_sep * c_pos))

    return Detection(
        range_m=float(r[0] + edge * dr),
        conf=conf, peak=int(raw.max()), sat_n=int(sat.sum()),
        noise=noise, noise_sd=noise_sd, edge_idx=edge,
        echo_end_m=float(r[en]), at_top=at_top,
        n_candidates=len(runs),
    )


# ────────────────────────────────────────────────────────────────────────
# Tracker
# ────────────────────────────────────────────────────────────────────────
@dataclass
class TrackParams:
    accel: float = 1.0          # process noise: bottom range acceleration std (m/s^2)
    gate_min_m: float = 0.5     # minimum gate extent on each side of the prediction
    gate_k: float = 4.0         # ...or gate_k x innovation sigma
    gate_up_frac: float = 0.15  # ...or this fraction of the range above the prediction
    gate_down_frac: float = 0.3 # ...and below it (deeper is safe: the first arrival wins)
    conf_min: int = 30          # detections below this do not update the track
    acq_conf: int = 45          # detections needed to (re)acquire
    acq_n: int = 3              # consistent detections to lock
    miss_max: int = 5           # consecutive misses before declaring the bottom lost
    miss_time_s: float = 1.0    # ...and at least this long without a good detection
    vmax: float = 3.0           # max plausible bottom range rate (m/s) during acquisition


class BottomTracker:
    SEARCH = "SEARCH"
    LOCK = "LOCK"

    def __init__(self, params: TrackParams | None = None):
        self.p = params or TrackParams()
        self.reset()

    def reset(self):
        self.state = self.SEARCH
        self.x = np.zeros(2)            # [range m, range rate m/s]
        self.P = np.eye(2)
        self.t = None
        self.t_good = None
        self.misses = 0
        self.last_range = None          # last accepted range (search centre)
        self._cand: list[tuple[float, float]] = []

    # -- prediction -------------------------------------------------------
    def _F_Q(self, dt):
        F = np.array([[1.0, dt], [0.0, 1.0]])
        q = self.p.accel ** 2
        Q = q * np.array([[dt ** 4 / 4, dt ** 3 / 2], [dt ** 3 / 2, dt ** 2]])
        return F, Q

    def prediction(self, t: float):
        """(range, sigma) predicted at time t, or None when not locked."""
        if self.state != self.LOCK or self.t is None:
            return None
        dt = max(0.0, t - self.t)
        F, Q = self._F_Q(dt)
        x = F @ self.x
        P = F @ self.P @ F.T + Q
        return float(x[0]), float(math.sqrt(max(P[0, 0], 1e-6)))

    def _extent(self, rng: float, sigma: float) -> tuple[float, float]:
        """Gate extent (up, down) around a predicted range. The detector takes
        the first significant arrival inside the gate, so the gate only has
        to keep out fish/noise far above and multiples far below; it scales
        with depth because slope returns spread over metres in deep water."""
        k = self.p.gate_k * sigma
        up = max(self.p.gate_min_m, k, self.p.gate_up_frac * rng)
        down = max(self.p.gate_min_m, k, self.p.gate_down_frac * rng)
        return up, down

    def gate(self, t: float, meas_sigma: float = 0.05):
        pr = self.prediction(t)
        if pr is None:
            return None
        rng, sig = pr
        up, down = self._extent(rng, math.sqrt(sig ** 2 + meas_sigma ** 2))
        return max(0.0, rng - up), rng + down

    @property
    def rate(self) -> float:
        return float(self.x[1]) if self.state == self.LOCK else 0.0

    # -- update -------------------------------------------------------------
    def update(self, t: float, det: Detection, dr: float) -> tuple[bool, int]:
        """Feed one detection. Returns (accepted, output confidence 0-100)."""
        if self.state == self.LOCK:
            return self._update_lock(t, det, dr)
        return self._update_search(t, det)

    def _update_lock(self, t, det: Detection, dr):
        dt = max(0.0, t - self.t) if self.t is not None else 0.0
        F, Q = self._F_Q(dt)
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q
        self.t = t

        ok = det.range_m is not None and det.conf >= self.p.conf_min
        if ok:
            sz = max(0.5 * dr, 0.02) * (1.0 + (100 - det.conf) / 50.0)
            S = self.P[0, 0] + sz ** 2
            innov = det.range_m - self.x[0]
            up, down = self._extent(float(self.x[0]), math.sqrt(S))
            ok = -up <= innov <= down
        if ok:
            K = self.P[:, 0] / S
            self.x = self.x + K * innov
            self.P = self.P - np.outer(K, self.P[0, :])
            self.misses = 0
            self.t_good = t
            self.last_range = float(self.x[0])
            c_innov = 0.5 + 0.5 * math.exp(-0.5 * innov ** 2 / S)
            return True, int(round(det.conf * c_innov))

        self.misses += 1
        if (self.misses >= self.p.miss_max
                and (self.t_good is None or t - self.t_good >= self.p.miss_time_s)):
            self.state = self.SEARCH
            self._cand = []
        return False, min(det.conf, 30) if det.range_m is not None else 0

    def _update_search(self, t, det: Detection):
        if det.range_m is None or det.conf < self.p.acq_conf:
            self._cand = []
            return False, min(det.conf, 20)
        if self._cand:
            t0, r0 = self._cand[-1]
            tol = max(1.0, 0.05 * r0) + self.p.vmax * max(0.0, t - t0)
            if abs(det.range_m - r0) > tol:
                self._cand = []
        self._cand.append((t, det.range_m))
        if len(self._cand) < self.p.acq_n:
            return False, min(det.conf, 40)

        ts = np.array([c[0] for c in self._cand])
        rs = np.array([c[1] for c in self._cand])
        v = float(np.polyfit(ts - ts[-1], rs, 1)[0]) if np.ptp(ts) > 1e-3 else 0.0
        v = max(-self.p.vmax, min(self.p.vmax, v))
        self.x = np.array([rs[-1], v])
        self.P = np.diag([0.2 ** 2, 0.5 ** 2])
        self.t = t
        self.t_good = t
        self.misses = 0
        self.last_range = float(rs[-1])
        self.state = self.LOCK
        self._cand = []
        return True, det.conf
