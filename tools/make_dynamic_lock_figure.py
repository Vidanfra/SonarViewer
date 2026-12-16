#!/usr/bin/env python3
"""Figure for docs/dynamic_bottom_lock.md: Default vs Dynamic bottom lock.

Runs the real detector, tracker and DynamicController (backend/) against the
simulator's sonar model (backend/sonar_sim.py) offline, ping by ping, over
the same simulated seabed in both modes, and plots the echograms and the
depth error against the simulated true depth.

The Default-mode firmware behaviour in the simulator (clipped echo, distance
biased by the pulse length and averaged over ~1.5 s) is modelled on the
28/11/2026 Cortes de Pallas survey; this is a SIMULATION, not field data.

Usage:  python tools/make_dynamic_lock_figure.py  [-o docs/img/dynamic_vs_default.png]
"""
import argparse
import statistics
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend import ping_protocol as PP                     # noqa: E402
from backend.bottom_detect import BottomTracker, detect, sample_spacing  # noqa: E402
from backend.config import DEFAULTS                          # noqa: E402
from backend.dynamic_control import DynamicController       # noqa: E402
from backend.sonar_sim import SimSonarModel                  # noqa: E402

T_START, T_PLOT0, T_PLOT1 = 20.0, 40.0, 78.0     # s of the simulated scene (ramp at 60-66 s)

# palette (validated: categorical slots 1-2, light + dark steps)
BLUE_L, ORANGE_L = "#257de0", "#f47230"          # on the light error panel
BLUE_D, ORANGE_D = "#338ced", "#e76624"          # over the dark echograms
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"


def run(mode: str, seed: int = 3) -> list[dict]:
    m = SimSonarModel("default", seed=seed)
    m.t0 = 0.0

    def send(key, value):                         # fire-and-forget, applied by the next ping
        if key == "range":
            m.apply_set(PP.SET_RANGE, value)
        else:
            set_id, field, _, _ = PP.SETTINGS[key]
            m.apply_set(set_id, {field: int(value)})

    trk, ctrl = BottomTracker(), DynamicController(send)
    if mode == "dynamic":
        ctrl.activate()
    cfg = dict(DEFAULTS)
    rows, t = [], T_START
    while t < T_PLOT1:
        f = m.ping(t)
        ping = {**f, "t": t, "sound_speed_mms": m.speed_of_sound}
        s, L = f["scan_start"] / 1000.0, f["scan_length"] / 1000.0
        det = detect(f["profile_data"], s, L, gate=trk.gate(t))
        acc, conf = trk.update(t, det, sample_spacing(L, len(f["profile_data"])))
        if mode == "dynamic":
            ctrl.on_ping(ping, det, acc, trk, cfg)
        rows.append({"t": t, "truth": m.truth[f["ping_number"]], "start": s, "length": L,
                     "profile": np.frombuffer(f["profile_data"], dtype=np.uint8),
                     "sensor": f["distance"] / 1000.0, "own": det.range_m if acc else None,
                     "sat": det.sat_n, "gain": f["gain_setting"]})
        per = m.period()
        m.last_period = per
        t += per
    return [r for r in rows if r["t"] >= T_PLOT0]


def echogram(ax, rows, ylim):
    depth = np.linspace(ylim[0], ylim[1], 500)
    t = np.array([r["t"] for r in rows])
    Z = np.full((len(rows), depth.size), np.nan)
    for i, r in enumerate(rows):
        rr = r["start"] + np.arange(r["profile"].size) * sample_spacing(r["length"], r["profile"].size)
        inside = (depth >= rr[0]) & (depth <= rr[-1])
        Z[i, inside] = np.interp(depth[inside], rr, r["profile"])
    ax.set_facecolor("#0b0d10")
    ax.pcolormesh(t, depth, Z.T, cmap="inferno", vmin=0, vmax=255, shading="nearest",
                  rasterized=True)
    ax.set_ylim(ylim[1], ylim[0])
    ax.set_ylabel("range (m)", color=TEXT2)


def stats(err):
    a = np.abs(np.array(err))
    return statistics.median(err), float(np.percentile(a, 95))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default=str(ROOT / "docs" / "img" / "dynamic_vs_default.png"))
    a = ap.parse_args()
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    d, y = run("default"), run("dynamic")
    lo = min(r["truth"] for r in d) - 4.0
    hi = max(r["truth"] for r in d) + 6.0

    fig, axs = plt.subplots(3, 1, figsize=(10, 8.2), sharex=True,
                            gridspec_kw={"height_ratios": [1, 1, 0.8], "hspace": 0.12})
    for ax in axs:
        ax.tick_params(colors=TEXT2, labelsize=9)
        for sp in ax.spines.values():
            sp.set_color(GRID)

    echogram(axs[0], d, (lo, hi))
    axs[0].plot([r["t"] for r in d], [r["truth"] for r in d], color="white", lw=1, ls=(0, (4, 3)))
    axs[0].plot([r["t"] for r in d], [r["sensor"] for r in d], color=ORANGE_D, lw=2)
    axs[0].set_title("Default: Ping2 auto window (0 to ~1.5× depth), auto gain, firmware distance",
                     loc="left", fontsize=10, color=TEXT)

    echogram(axs[1], y, (lo, hi))
    axs[1].plot([r["t"] for r in y], [r["truth"] for r in y], color="white", lw=1, ls=(0, (4, 3)))
    axs[1].plot([r["t"] for r in y if r["own"] is not None], [r["own"] for r in y if r["own"] is not None],
                color=BLUE_D, lw=2)
    axs[1].set_title("Dynamic: narrow window around the bottom, gain loop, own leading-edge detection",
                     loc="left", fontsize=10, color=TEXT)
    for ax in axs[:2]:
        ax.text(0.995, 0.04, "dashed = true depth", transform=ax.transAxes, ha="right",
                fontsize=8, color="white")

    ed = [r["sensor"] - r["truth"] for r in d]
    ey = [r["own"] - r["truth"] for r in y if r["own"] is not None]
    md, pd = stats(ed)
    my, py = stats(ey)
    ax = axs[2]
    ax.axhline(0, color=TEXT2, lw=1)
    ax.plot([r["t"] for r in d], ed, color=ORANGE_L, lw=2,
            label=f"Default (firmware distance): median {md:+.2f} m, 95 % within {pd:.2f} m")
    ax.plot([r["t"] for r in y if r["own"] is not None], ey, color=BLUE_L, lw=2,
            label=f"Dynamic (own detection): median {my:+.2f} m, 95 % within {py:.2f} m")
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_ylabel("error vs true depth (m)", color=TEXT2)
    ax.set_xlabel("time (s, simulated survey)", color=TEXT2)
    ax.legend(loc="upper left", fontsize=8.5, frameon=False, labelcolor=TEXT)
    ax.text(69.5, 1.36, "Default", color=TEXT, fontsize=9, fontweight="bold")
    ax.text(41.0, 0.08, "Dynamic", color=TEXT, fontsize=9, fontweight="bold")
    ax.set_ylim(-0.25, 1.75)
    ax.set_xlim(T_PLOT0, T_PLOT1)
    fig.text(0.01, 0.005, "SIMULATED with SonarViewer's sonar model and its real detection/control "
             "code (tools/make_dynamic_lock_figure.py). Default-mode firmware behaviour modelled "
             "on the 28/11/2026 survey.", fontsize=7.5, color=TEXT2)

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(a.out, dpi=130, bbox_inches="tight", facecolor="white")
    sat_d = sum(r["sat"] > 0 for r in d) / len(d)
    sat_y = sum(r["sat"] > 0 for r in y) / len(y)
    rate = lambda rows: (len(rows) - 1) / (rows[-1]["t"] - rows[0]["t"])
    print(f"saved {a.out}")
    print(f"default: median {md:+.3f} m, p95|e| {pd:.3f} m, clipped {sat_d:.0%}, "
          f"window {statistics.median(r['length'] for r in d):.1f} m, {rate(d):.1f} Hz")
    print(f"dynamic: median {my:+.3f} m, p95|e| {py:.3f} m, clipped {sat_y:.0%}, "
          f"window {statistics.median(r['length'] for r in y):.1f} m, {rate(y):.1f} Hz, "
          f"locked {len(ey) / len(y):.0%}")


if __name__ == "__main__":
    main()
