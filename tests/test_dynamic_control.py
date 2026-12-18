"""Ping-rate planning, window planning and controller decisions."""
import pytest

from backend import ping_protocol as PP
from backend.config import DEFAULTS
from backend.dynamic_control import (DynamicController, forbidden_intervals, gain_band,
                                     plan_interval, plan_window, window_frac,
                                     window_needs_change)
from backend.bottom_detect import Detection

C = 1447.0


def _window(D):
    return D - max(1.5, 0.08 * D), D + max(2.0, 0.08 * D)


@pytest.mark.parametrize("D", [5, 15, 30, 50, 70, 95])
@pytest.mark.parametrize("pct", [0, 25, 50, 75, 100])
def test_interval_never_forbidden_and_slider_bounds(D, pct):
    lo, hi = _window(D)
    p = plan_interval(D, lo, hi, C, pct)
    T = p["interval_ms"] / 1000.0
    bands = forbidden_intervals(D, lo, hi, C)
    assert not any(b0 < T < b1 for b0, b1 in bands)
    assert T >= p["t_listen_s"] - 1e-3                 # sonar can listen to the window
    assert 0.99 <= p["f_target_hz"] <= p["f_max_hz"] + 1e-6
    if pct == 0:
        assert p["f_target_hz"] == pytest.approx(1.0, abs=0.05)
    if pct == 100:
        assert p["f_target_hz"] == pytest.approx(p["f_max_hz"], rel=1e-6)


def test_max_rate_drops_with_depth():
    f = [plan_interval(D, *_window(D), C, 100)["f_max_hz"] for D in (30, 50, 70, 95)]
    assert f == sorted(f, reverse=True)


def test_previous_ping_multiple_band():
    # D = 40, window 37-43: the 2nd multiple of the previous ping lands in
    # the window for T around 2*(3D - 43 +- g)/c ~ 106-114 ms
    bands = forbidden_intervals(40.0, 37.0, 43.0, C, guard_m=0.0)
    assert any(b0 <= 0.110 <= b1 for b0, b1 in bands)


def test_plan_window_margins_and_min_length():
    cfg = dict(DEFAULTS)
    m = 50.0 * window_frac(cfg["dyn_window_pct"])                      # ~8 % of 50 m
    s, e = plan_window(50.0, 0.0, 0.5, cfg, 2.0)
    assert m == pytest.approx(4.18, abs=0.05)
    assert s == pytest.approx(50.0 - m) and e == pytest.approx(50.0 + m)
    cfg["dyn_window_pct"] = 100                                        # widest: 35 %
    s, e = plan_window(50.0, 0.0, 0.5, cfg, 2.0)
    assert e - s == pytest.approx(35.0)
    s, e = plan_window(3.0, 0.0, 0.5, cfg, 6.0)
    assert e - s == pytest.approx(6.0) and s >= 0.0


def test_window_hysteresis():
    assert not window_needs_change((18.5, 22.0), (18.5, 22.0), 20.1)
    assert not window_needs_change((18.5, 22.0), (18.6, 22.1), 20.2)
    assert window_needs_change((18.5, 22.0), (19.5, 23.0), 21.5)         # bottom near the end
    assert window_needs_change((10.0, 30.0), (18.5, 22.0), 20.0)         # far too long


class FakeTracker:
    LOCK, SEARCH = "LOCK", "SEARCH"

    def __init__(self, state="LOCK", rng=20.0, rate=0.0):
        import numpy as np
        self.state = state
        self.x = np.array([rng, rate])


def _ping(pn, t, start_mm, length_mm, gain):
    return {"ping_number": pn, "t": t, "scan_start": start_mm, "scan_length": length_mm,
            "gain_setting": gain, "sound_speed_mms": 1_447_000}


def _run(ctrl, trk, det, n=8, gain=4, win=(18000, 4000), accepted=True):
    for i in range(n):
        ctrl.on_ping(_ping(i + 1, 100.0 + 0.1 * i, *win, gain), det, accepted, trk, DEFAULTS)


def test_gain_steps_down_when_clipped_and_up_when_weak():
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    assert ("mode_auto", 0) in sent
    trk = FakeTracker()
    # 60 clipped samples at 2 cm/sample = 1.2 m clipped: two steps at once
    _run(ctrl, trk, Detection(range_m=20.0, conf=90, peak=255, sat_n=60), n=2, gain=5)
    assert ("gain_setting", 3) in sent
    sent.clear()
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    _run(ctrl, trk, Detection(range_m=20.0, conf=90, peak=40, sat_n=0), n=6, gain=2)
    assert ("gain_setting", 3) in sent                  # 40 x 2.35 < 220
    sent.clear()
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    _run(ctrl, trk, Detection(range_m=20.0, conf=90, peak=95, sat_n=0), n=6, gain=2)
    assert not any(k == "gain_setting" for k, _ in sent)  # 95 x 2.35 = 223: farther from 135


def test_search_windows_start_at_transducer():
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    ctrl.last_lock_range = 25.0
    trk = FakeTracker(state="SEARCH")
    _run(ctrl, trk, Detection(reason="weak"), n=1, win=(22000, 5000))
    ranges = [v for k, v in sent if k == "range"]
    assert ranges and ranges[-1]["scan_start"] == 0
    assert ranges[-1]["scan_length"] == pytest.approx(37500, abs=20)


def test_nack_on_range_raises_min_window():
    ctrl = DynamicController(lambda k, v: None)
    ctrl.activate()
    ctrl.on_nack(PP.SET_RANGE, "too short")
    assert ctrl.min_window_rt == pytest.approx(3.0)


def test_firmware_adjusted_window_is_accepted():
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    trk = FakeTracker(rng=20.0)
    det = Detection(range_m=20.0, conf=90, peak=150, sat_n=0)
    ctrl.on_ping(_ping(1, 100.0, 0, 30000, 3), det, True, trk, DEFAULTS)   # asks ~18.4+3.6 m
    asked = [v for k, v in sent if k == "range"][-1]
    # the device applies a longer window than asked (e.g. a firmware minimum)
    adj = (asked["scan_start"], 5000)
    t = 100.1
    for i in range(30):
        ctrl.on_ping(_ping(2 + i, t, *adj, 3), det, True, trk, DEFAULTS)
        t += 0.2
    assert ctrl.cmd_window is None
    assert ctrl.min_window_rt == pytest.approx(5.0)
    assert any("firmware adjusted" in e["text"] for e in ctrl.events)


def test_gain_slider_moves_the_target():
    t0, lo0, hi0 = gain_band(0)
    t1, lo1, hi1 = gain_band(100)
    assert t0 < 30 and hi1 == 250 and lo0 < lo1
    # peak 180 is fine at 50 % but too strong at 10 %: step down
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    cfg = {**DEFAULTS, "dyn_gain_pct": 10}
    trk = FakeTracker()
    det = Detection(range_m=20.0, conf=90, peak=180, sat_n=0)
    for i in range(3):
        ctrl.on_ping(_ping(i + 1, 100.0 + 0.1 * i, 18000, 4000, 4), det, True, trk, cfg)
    assert ("gain_setting", 3) in sent


def test_high_gain_target_steps_up_despite_fading():
    """At 90 % (target ~227) a mean peak of ~95 must step up even if single
    pings would occasionally clip after the step."""
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    cfg = {**DEFAULTS, "dyn_gain_pct": 90}
    trk = FakeTracker()
    for i, pk in enumerate([80, 118, 95, 72, 110, 99]):
        ctrl.on_ping(_ping(i + 1, 100.0 + 0.1 * i, 18000, 4000, 4),
                     Detection(range_m=20.0, conf=90, peak=pk, sat_n=0), True, trk, cfg)
    assert ("gain_setting", 5) in sent


def test_fading_does_not_make_gain_oscillate():
    """Peaks fading +/-25 % around the target: no gain change."""
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    trk = FakeTracker()
    peaks = [135 * f for f in (0.75, 1.25, 1.0, 0.8, 1.2, 0.9, 1.1, 0.76, 1.24, 1.0)]
    for i, pk in enumerate(peaks):
        ctrl.on_ping(_ping(i + 1, 100.0 + 0.1 * i, 18000, 4000, 3),
                     Detection(range_m=20.0, conf=90, peak=int(pk), sat_n=0), True, trk, DEFAULTS)
    assert not any(k == "gain_setting" for k, _ in sent)


def test_column_record_mode_logs_whole_water_column():
    cfg = {**DEFAULTS, "dyn_window_mode": "column"}
    s, e = plan_window(40.0, 0.0, 0.5, cfg, 2.0)
    assert s == 0.0 and e == pytest.approx(50.0)          # 40 m + 25 %
    s, e = plan_window(0.5, 0.0, 0.5, cfg, 2.0)
    assert s == 0.0 and e == pytest.approx(2.5)


@pytest.mark.parametrize("D", [5, 15, 30, 50, 70, 95])
@pytest.mark.parametrize("hz", [2.0, 5.0, 12.0])
def test_fixed_rate_never_above_max_and_constant_where_possible(D, hz):
    lo, hi = _window(D)
    p = plan_interval(D, lo, hi, C, 0, fixed_hz=hz)
    T = p["interval_ms"] / 1000.0
    assert not any(b0 < T < b1 for b0, b1 in forbidden_intervals(D, lo, hi, C))
    assert p["f_target_hz"] <= p["f_max_hz"] + 1e-6
    if hz <= p["f_max_hz"]:
        assert not p["limited"]
        assert p["f_target_hz"] == pytest.approx(hz, rel=0.15)   # only band nudges
    else:
        assert p["limited"]


def _drive(ctrl, cfg, n, state, overhead_s=0.023):
    """Closed loop against a device timed like the real Ping2: the period is
    the requested interval, or listening time + overhead when that is longer."""
    det = Detection(range_m=8.0, conf=90, peak=135, sat_n=0)
    for _ in range(n):
        iv = (ctrl.cmd_interval or 100) / 1000.0
        state["t"] += max(iv, 2 * 10.0 / C + overhead_s)
        state["pn"] += 1
        ctrl.on_ping(_ping(state["pn"], state["t"], 6500, 3500, 2), det, True,
                     FakeTracker(rng=8.0), cfg)


def test_rate_recovers_after_a_slow_period():
    """1 Hz followed by a faster rate: the old interval must not be taken
    for processing time (it held the real sonar at ~3 Hz)."""
    ctrl = DynamicController(lambda k, v: None)
    ctrl.activate()
    st = {"t": 100.0, "pn": 0}
    _drive(ctrl, {**DEFAULTS, "dyn_rate_pct": 0}, 8, st)
    assert ctrl.cmd_interval == pytest.approx(1000, abs=20)
    for hz in (3.0, 6.0, 12.0):
        _drive(ctrl, {**DEFAULTS, "dyn_rate_mode": "fixed", "dyn_rate_fixed_hz": hz}, 15, st)
        assert ctrl.cmd_interval == pytest.approx(1000 / hz, rel=0.06)
        assert not ctrl.plan["rate_limited"]
    assert ctrl.t_proc < 0.035


def test_real_overhead_is_learned_and_forgotten():
    ctrl = DynamicController(lambda k, v: None)
    ctrl.activate()
    st = {"t": 100.0, "pn": 0}
    _drive(ctrl, {**DEFAULTS, "dyn_rate_pct": 100}, 60, st, overhead_s=0.09)
    slow = ctrl.t_proc
    assert slow > 0.045
    _drive(ctrl, {**DEFAULTS, "dyn_rate_pct": 100}, 120, st)
    assert ctrl.t_proc < 0.03


def test_nack_in_auto_mode_requests_manual_mode_again():
    sent = []
    ctrl = DynamicController(lambda k, v: sent.append((k, v)))
    ctrl.activate()
    sent.clear()
    assert ctrl.on_nack(PP.SET_RANGE, "can't set range in auto mode")
    assert not ctrl.on_nack(PP.SET_GAIN_SETTING, "can't set gain in auto mode")   # same event
    assert sent == [("mode_auto", 0)]
    assert ctrl.min_window_rt is None and ctrl.cmd_interval is None


def test_nack_too_short_scales_from_the_requested_window():
    ctrl = DynamicController(lambda k, v: None)
    ctrl.activate()
    ctrl._set_window(0.0, 0.8, 100.0, _ping(1, 100.0, 0, 5000, 3))
    ctrl.on_nack(PP.SET_RANGE, "range too short")
    assert ctrl.min_window_rt == pytest.approx(1.2)
