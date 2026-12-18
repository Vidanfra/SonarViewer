"""End-to-end acquisition against the byte-level simulator (real time,
~35 s in total): streaming without losses, non-blocking settings reads,
dynamic control and lost-bottom recovery."""
import statistics
import time

import pytest

import backend.sonar_sim as S
from backend.config import DEFAULTS
from backend.ping_service import PingService


@pytest.fixture
def service(monkeypatch):
    def make(scenario, seed=1, cfg=None, **sim_kw):
        orig = S.SimSerial.__init__

        def init(self, baud=115200, **_):
            orig(self, baud, scenario=scenario, seed=seed, **sim_kw)
        monkeypatch.setattr(S.SimSerial, "__init__", init)
        pings, ctrl = [], []

        def emit(m):
            if m.get("type") == "ping":
                pings.append(m)
            elif m.get("type") == "control_status":
                ctrl.append(m)
        conf = {**DEFAULTS, **(cfg or {})}
        svc = PingService(emit, lambda: conf)
        made.append(svc)
        return svc, pings, ctrl
    made = []
    yield make
    for s in made:
        s.disconnect()


def _gaps(pings):
    pns = [p["ping_number"] for p in pings]
    return sum(b - a - 1 for a, b in zip(pns, pns[1:]))


def _wait(cond, timeout):
    t_end = time.time() + timeout
    while time.time() < t_end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_streaming_has_no_losses_and_reads_do_not_block(service):
    svc, pings, _ = service("flat")
    svc.connect("SIM")
    time.sleep(1.5)
    t0 = time.time()
    res = svc.read_all_settings()
    assert res["ok"] and not res["missing"]
    assert time.time() - t0 < 1.0
    assert svc.command("set", key="speed_of_sound", value=1_447_000)["ok"]
    time.sleep(2.0)
    assert len(pings) > 25
    assert _gaps(pings) == 0
    assert svc.stats["dropped"] == 0 and svc.stats["checksum_errors"] == 0


def test_dynamic_mode_locks_narrows_and_stops_clipping(service):
    svc, pings, _ = service("flat")
    svc.connect("SIM")
    time.sleep(2.0)
    svc.set_control_mode("dynamic")
    assert not svc.command("set", key="gain_setting", value=3)["ok"]     # owned by the controller
    time.sleep(6.0)
    late = [p for p in pings if p["ctrl_mode"] == "dynamic"][-40:]
    truth = svc.sim.model.truth
    assert all(p["track"] == "LOCK" for p in late)
    assert statistics.median(p["scan_length"] for p in late) < 6000
    assert sum(p["bottom_sat"] > 0 for p in late) <= 2
    errs = [p["bottom_mm"] / 1000 - truth[p["ping_number"]] for p in late if p["bottom_mm"]]
    assert abs(statistics.median(errs)) < 0.05
    assert _gaps(pings) == 0


def test_lost_bottom_recovers_on_real_bottom_not_multiple(service):
    svc, pings, _ = service("wall", seed=2)
    svc.set_control_mode("dynamic")
    svc.connect("SIM")
    time.sleep(16.0)                                   # wall 25 -> 15 m at 12 s
    truth = svc.sim.model.truth
    after = [p for p in pings if truth.get(p["ping_number"]) == 15.0]
    locked = [p for p in after if p["track"] == "LOCK" and p["bottom_accepted"]]
    assert locked, "never re-acquired after the wall"
    t_wall = after[0]["t"]
    assert locked[0]["t"] - t_wall < 2.5
    assert all(abs(p["bottom_mm"] / 1000 - 15.0) < 0.3 for p in locked)


def test_nack_from_firmware_raises_min_window(service):
    svc, pings, ctrl = service("flat", min_scan_length_mm=5000)
    svc.set_control_mode("dynamic")
    svc.connect("SIM")
    time.sleep(6.0)
    late = pings[-20:]
    assert svc.stats["nacks"] >= 1
    assert all(p["scan_length"] >= 5000 for p in late)
    assert all(p["track"] == "LOCK" for p in late)


def test_reconnects_after_link_loss_and_keeps_dynamic_mode(service):
    svc, pings, _ = service("flat")
    svc.set_control_mode("dynamic")
    svc.connect("SIM")
    time.sleep(2.0)
    first_sim = svc.sim

    def broken(*a, **k):
        raise OSError("device disconnected")
    first_sim.read = broken                         # USB glitch
    time.sleep(1.0)
    assert not svc.connected
    time.sleep(3.5)                                 # retry after RECONNECT_S
    assert svc.connected and svc.sim is not first_sim
    n = len(pings)
    time.sleep(3.0)
    assert len(pings) > n + 10
    assert svc.reconnects == 1 and svc.stats["reconnects"] == 1
    assert pings[-1]["ctrl_mode"] == "dynamic" and svc.controller.active


def test_link_stats_report_processing_time(service):
    svc, pings, _ = service("flat")
    svc.connect("SIM")
    time.sleep(2.0)
    st = svc.control_status()["link"]
    assert st["proc_ms"] is not None and st["proc_ms"] < 20
    assert st["period_ms"] is not None and 50 <= st["period_ms"] <= 200


def test_shallow_water_tracks_real_bottom_not_ringing(service):
    """Bottom 0.4-2.0 m below the transducer: dynamic mode must follow it,
    never the transducer ringing."""
    svc, pings, _ = service("shallow")
    svc.set_control_mode("dynamic")
    svc.connect("SIM")
    time.sleep(10.0)
    truth = svc.sim.model.truth
    acc = [p for p in pings if p["bottom_accepted"] and p["bottom_mm"] is not None][10:]
    assert len(acc) > 40
    errs = [abs(p["bottom_mm"] / 1000 - truth[p["ping_number"]]) for p in acc]
    assert statistics.median(errs) < 0.05
    assert max(errs) < 0.3


def test_sonar_reset_to_auto_is_recovered(service):
    """A power dip sends the sonar back to auto mode with default settings
    while the serial port stays up: it NACKs every range/gain command."""
    svc, pings, _ = service("flat", cfg={"sonar_speed_of_sound": 1_447_000})
    svc.set_control_mode("dynamic")
    svc.connect("SIM")

    def narrow():
        return pings and pings[-1]["track"] == "LOCK" and pings[-1]["scan_length"] < 6000
    assert _wait(narrow, 12.0)
    m = svc.sim.model
    m.mode_auto, m.speed_of_sound = 1, 1_500_000
    m.scan_start, m.scan_length = 0, 30_000
    assert _wait(lambda: m.mode_auto == 0, 5.0), "manual mode never requested again"
    assert _wait(lambda: m.speed_of_sound == 1_447_000, 2.0)
    n = len(pings)
    assert _wait(lambda: len(pings) > n + 3 and narrow(), 12.0)
    assert svc.controller.min_window_rt is None      # not mistaken for a short window


def test_slow_ping_rate_does_not_restart_the_stream(service):
    svc, pings, _ = service("flat", cfg={"dyn_rate_pct": 100})
    svc.set_control_mode("dynamic")
    svc.connect("SIM")
    assert _wait(lambda: len(pings) > 30 and pings[-1]["track"] == "LOCK", 12.0)
    before = svc.stats["stream_restarts"]
    svc.get_cfg()["dyn_rate_pct"] = 0                # 1 Hz
    assert _wait(lambda: pings[-1]["ping_interval_ms"] >= 950, 3.0)
    n = len(pings)
    assert _wait(lambda: len(pings) >= n + 4, 8.0)
    assert svc.stats["stream_restarts"] == before
