"""Own bottom detector and tracker on synthetic profiles."""
import numpy as np
import pytest

from backend.bottom_detect import BottomTracker, DetectParams, detect, sample_spacing

N = 200


def make_profile(start, length, depth, peak, pulse=0.4, tail=0.6, noise=3.0,
                 ring=False, extra=(), seed=0, ring_amp=900.0):
    """Linear rise over the pulse length, exponential tail, clipped at 255."""
    rng = np.random.default_rng(seed)
    r = start + np.arange(N) * sample_spacing(length, N)

    def echo(d, a):
        x = r - d
        e = np.zeros_like(r)
        rise = (x >= 0) & (x < pulse)
        e[rise] = x[rise] / pulse
        e[x >= pulse] = np.exp(-(x[x >= pulse] - pulse) / tail)
        return a * e

    v = echo(depth, peak)
    for d, a in extra:
        v += echo(d, a)
    if ring:
        v += ring_amp * np.exp(-np.clip(r, 0, None) / 0.35)
    v += np.abs(rng.normal(0, noise, N)) + 1.0
    return np.clip(np.round(v), 0, 255).astype(np.uint8)


@pytest.mark.parametrize("peak", [80, 150, 230])
def test_onset_unclipped(peak):
    prof = make_profile(18.0, 6.0, 20.0, peak)
    d = detect(prof, 18.0, 6.0)
    assert d.range_m == pytest.approx(20.0, abs=0.04)
    assert d.sat_n == 0 and d.conf >= 70


@pytest.mark.parametrize("peak", [400, 1000, 3000])
def test_onset_does_not_move_with_clipping(peak):
    """Same echo, more gain: the onset estimate must stay put (the 50 %
    threshold would move earlier as the echo clips harder)."""
    prof = make_profile(18.0, 6.0, 20.0, peak)
    d = detect(prof, 18.0, 6.0)
    assert d.sat_n > 0
    assert d.range_m == pytest.approx(20.0, abs=0.05)


def test_threshold_method_lags_by_half_rise():
    prof = make_profile(18.0, 6.0, 20.0, 200, pulse=0.4)
    d = detect(prof, 18.0, 6.0, DetectParams(method="threshold", edge_frac=0.5))
    assert d.range_m == pytest.approx(20.2, abs=0.05)


def test_ringing_is_skipped_in_full_window():
    prof = make_profile(0.0, 30.0, 20.0, 600, ring=True)
    d = detect(prof, 0.0, 30.0)
    assert d.range_m == pytest.approx(20.0, abs=0.2)


def test_first_arrival_beats_stronger_multiple_and_ignores_weak_fish():
    # bottom at 12 m, a fish at 6 m (weak), first multiple at 24 m
    prof = make_profile(0.0, 30.0, 12.0, 200, ring=True,
                        extra=[(6.0, 25), (24.0, 255)])
    d = detect(prof, 0.0, 30.0)
    assert d.range_m == pytest.approx(12.0, abs=0.2)


def test_noise_only_gives_no_detection():
    rng = np.random.default_rng(3)
    prof = np.clip(np.abs(rng.normal(0, 3, N)) + 1, 0, 255).astype(np.uint8)
    d = detect(prof, 10.0, 6.0)
    assert d.range_m is None


def test_narrow_window_filled_by_echo_tail():
    """Regression: a long tail filling most of a narrow window used to push
    the noise estimate up until the echo was declared weak."""
    prof = make_profile(35.1, 6.3, 38.3, 60, pulse=0.9, tail=6.0, noise=1.5)
    d = detect(prof, 35.1, 6.3)
    assert d.range_m == pytest.approx(38.3, abs=0.1)


def test_bytes_profile_accepted():
    prof = make_profile(18.0, 6.0, 20.0, 150)
    assert detect(bytes(prof), 18.0, 6.0).range_m == pytest.approx(20.0, abs=0.04)


def test_tracker_locks_follows_and_loses():
    trk = BottomTracker()
    t, depth = 0.0, 20.0
    for _ in range(4):                               # acquisition
        trk.update(t, detect(make_profile(0, 30, depth, 200), 0, 30), 30 / 199)
        t += 0.1
    assert trk.state == trk.LOCK
    for _ in range(30):                              # bottom deepening at 1 m/s
        depth += 0.1
        g = trk.gate(t)
        assert g[0] < depth < g[1]
        acc, _ = trk.update(t, detect(make_profile(0, 40, depth, 200), 0, 40, gate=g), 40 / 199)
        assert acc
        t += 0.1
    assert trk.rate == pytest.approx(1.0, abs=0.3)
    empty = np.full(N, 2, dtype=np.uint8)            # bottom gone
    for _ in range(12):
        trk.update(t, detect(empty, 0, 40, gate=trk.gate(t)), 40 / 199)
        t += 0.1
    assert trk.state == trk.SEARCH


def test_tracker_rejects_jump_outside_gate():
    trk = BottomTracker()
    t = 0.0
    for _ in range(4):
        trk.update(t, detect(make_profile(0, 40, 20.0, 200), 0, 40), 40 / 199)
        t += 0.1
    acc, conf = trk.update(t, detect(make_profile(0, 40, 35.0, 200), 0, 40), 40 / 199)
    assert not acc and conf <= 30


# ── transducer ringing / very shallow water ───────────────────────────
@pytest.mark.parametrize("ring_amp", [300, 900, 4000])
def test_ringing_alone_is_never_a_bottom(ring_amp):
    """Strong ringing decaying into noise, no bottom in the window: the
    decay tail must not be taken as a first arrival (regression: the
    dynamic mode locked onto it and shrank the window to 0-2 m)."""
    prof = make_profile(0.0, 2.0, 50.0, 0, ring=True, ring_amp=ring_amp, pulse=0.05)
    assert detect(prof, 0.0, 2.0).range_m is None
    prof = make_profile(0.0, 37.0, 80.0, 0, ring=True, ring_amp=ring_amp)
    assert detect(prof, 0.0, 37.0).range_m is None


@pytest.mark.parametrize("depth", [0.45, 0.6, 0.8])
def test_shallow_bottom_inside_ringing_tail(depth):
    """Albufera case: bottom 0.4-0.8 m below the transducer, its echo rising
    out of the ringing tail."""
    prof = make_profile(0.0, 2.0, depth, 200, pulse=0.05, tail=0.15,
                        ring=True, ring_amp=150)
    d = detect(prof, 0.0, 2.0)
    assert d.range_m == pytest.approx(depth, abs=0.05)


def test_shallow_bottom_after_ringing():
    prof = make_profile(0.0, 3.0, 1.5, 230, pulse=0.07, tail=0.2, ring=True, ring_amp=600)
    assert detect(prof, 0.0, 3.0).range_m == pytest.approx(1.5, abs=0.05)
