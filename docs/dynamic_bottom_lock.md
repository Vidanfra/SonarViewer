# Dynamic bottom lock

SonarViewer has two acquisition modes for the Ping2 echosounder, selected in the **Acquisition** box:

- **Default**: the Ping2 runs its own auto mode, which sets the scan window, gain and distance. Depth comes from the firmware's `distance`.
- **Dynamic**: SonarViewer finds the bottom itself on every ping and drives the scan window, receiver gain and ping rate. Depth comes from its own detection (`bottom_mm`).

Both detections are logged in every datagram row (`distance_mm` and `bottom_mm`), so either mode can be reprocessed with the other source.

## Why

On the 28/11/2026 Cortes de Pallás survey, the firmware distance in auto mode showed three problems:

- It sits 0.5–0.9 m behind the start of the bottom echo (median 0.78 m on flat bottom). That is about one pulse length.
- It is smoothed over about 1.5 s, so it lags on slopes, and passes in opposite directions disagree by up to 1 m.
- The bottom echo is clipped at 255 in almost every ping, so the echogram has no echo shape.

## How it works

Every profile goes through the same steps, in the serial reader thread (`backend/bottom_detect.py`, `backend/dynamic_control.py`).

1. **Ringing removal.** Transducer ringing starts at the transducer and only decays. The detector follows that decay until it reaches the noise floor, or until the signal rises again (an echo coming out of the ringing tail, as when the bottom is 0.4 m away).
2. **First arrival.** The bottom is the first echo in the search region that has at least 30 % of the energy of the strongest echo and that clearly rises above the minimum before it. Multiples (deeper and weaker), fish (weak) and ringing tails (which never rise) are rejected.
3. **Onset.** A line through the 20 % and 80 % crossings of the rising edge is extended down to the baseline. That point is the reported range.
   - It does not depend on the gain or on clipping, so gain changes do not move the depth.
   - Each ping is measured on its own, with no averaging between pings, so there is no lag.
4. **Tracking, for prediction only.** A Kalman filter (range and range rate) predicts where the bottom will be on the next ping.
   - The prediction sets the search gate (15 % of depth above, 30 % below, at least 0.5 m) and places the scan window. It never replaces the measurement.
   - **LOCK** after 3 consistent detections.
   - **SEARCH** after 5 misses lasting at least 1 s. The search windows start at the transducer and grow to 1.5×, 3× and 6× the last depth, so a bottom that jumped upward is never confused with its own multiple.
5. **Control.** Commands go to the sonar without waiting for a reply. Each one is confirmed through the fields every profile carries (`scan_start`, `scan_length`, `gain_setting`), and re-sent if it is not applied within 1 s. If the sonar refuses them because it is back in auto mode (it was reset, for example by a power dip), manual mode and the saved speed of sound are sent again.
6. **Confidence.** Combines signal-to-noise ratio, how clear the first arrival is, and agreement with the prediction. It is capped at 40 % while the tracker is not locked, so soundings taken during a search are not valid.

## Default vs Dynamic

![Default vs Dynamic bottom lock (simulated)](img/dynamic_vs_default.png)

*Simulated with SonarViewer's sonar model and its real detection and control code, on the same seabed in both modes. The Default-mode firmware behaviour is modelled on the 28/11 survey. In the middle panel the blue line lies on the dashed true depth. The bright stripes near 73 s and 77 s are short re-acquisitions after sudden depth changes. To regenerate: `python tools/make_dynamic_lock_figure.py` (requires matplotlib).*

| | Default | Dynamic |
|---|---|---|
| Median depth error | +0.41 m (late) | +0.00 m |
| 95 % of soundings within | 1.27 m | 0.03 m |
| Pings with clipped echo | 76 % | 2 % |
| Scan window (median) | 80 m | 9 m (≈ 4.6 cm per sample) |

These are simulation results. The Dynamic mode has not yet been validated against the real Ping2: see *Limits* below.

## Tuning the three parameters

All three sliders in the Acquisition box are relative, so the same setting works at any depth. They only act in Dynamic mode.

**Ping rate.** Choose **Dyn** or **Fix**.
- **Dyn**: 0 % = 1 Hz, 100 % = the fastest safe rate for the current depth (**MAX**). A rate is safe when the sonar has finished listening to the window and no multiple of the previous ping falls inside it.
- **Fix**: a constant rate in Hz, for even point spacing (spacing = boat speed / rate; for example 1.5 m/s ÷ 6 Hz = 0.25 m). Where the depth does not allow it, the rate drops to MAX and the label shows **LIM**.

**Gain.** Sets the target strength of the bottom echo:
- 0 % = faint echo.
- 50 % = about half scale.
- 100 % = just below clipping.

The gain loop keeps that strength at any depth. The label compares **PK**, the median echo peak, with **TGT**, the target. **CLIP** means the echo is saturating.

**Window.** Sets the margin above and below the bottom, as a share of the depth: 0 % = 2 %, 50 % = 8 %, 100 % = 35 %. The minimum margins are 1.5 m above and 2 m below. **MIN** is the narrowest window allowed (2 m, raised automatically if the sonar refuses).
- A narrow window gives more resolution, since every window has 200 samples.
- A wider window keeps steep or fast-changing bottoms inside it.
- **Record: Column** turns the window off and logs from the transducer to below the bottom.

| Conditions | Ping rate | Gain | Window |
|---|---|---|---|
| Flat, uniform bottom; high-resolution survey | Fix, at the spacing you need | 40–60 % | 10–30 % |
| Steep slopes, canyon walls, rocky bottom | Dyn 60–100 % | 50–70 % | 60–100 % |
| Very shallow (under 2 m) | Fix, 5 Hz | 10–40 % | Shortest scan (see *Ringing* below); under about 0.6 m not reliable |
| Deep (> 50 m), soft or muddy bottom, weak echo | Dyn 50–80 % | 70–90 % | 40–60 % |
| Noisy conditions (engine, interference, turbidity) | Dyn, lower % | Lower | Narrower |
| Water column needed (vegetation, fish, plumes) | Any | 40–60 % | Record: Column |

Signs that a setting needs changing:
- **Frequent SEARCH** on slopes: widen the window.
- **CLIP** that persists: lower the gain.
- **PK** far below TGT at maximum gain: the bottom is weak, so widen the window and lower the ping rate.
- **LIM** most of the time: the fixed rate is too high for that depth.

## Limits

- **Checked on the real Ping2 (firmware 1.0, in air, 18/12/2026).**
  - Window, gain and interval are applied exactly, within 1–2 pings. The shortest window is 1 m.
  - Range and gain commands are refused in auto mode.
  - The sonar needs about 23 ms per ping on top of the listening time: about 20 Hz with windows ending at up to 20 m, 6 Hz at 100 m.
- **Not yet validated in water.** The bottom detection on real echoes, and how the gain steps scale the echo.
- **Sample geometry is assumed.** Sample *i* is taken at `scan_start + i·scan_length/199`. If Blue Robotics confirms /200, there is a scale error of about 0.5 %. A bar check at two depths measures both this and the absolute offset of the onset.
- **Slopes.** With a 25° beam, any single-beam echosounder sees first the closest point inside the footprint. On slopes steeper than about 12°, the onset is shallower than the depth directly below the boat.
- **Ringing sets the minimum depth.** The profile is clipped by transducer ringing next to the transducer, and a bottom inside that zone cannot be recovered.
  - It depends mostly on the scan length, because the firmware lengthens the pulse with it (26 µs at 1 m, 139 µs at 5 m, 2765 µs at 100 m). In the 28/11 logs (in water, auto mode) the clipping ended at about 0.2–0.6 m with 2.5 m windows, and at 1.7–1.9 m with 10–20 m windows.
  - In air, lowering the gain did not shorten it. In water the few short-window pings had gain 1–2 only, so the effect of the gain is not known.
  - Moving real bottom echoes from those logs to shallower depths, the detector found them within 5 cm in 6 of 6 pings from 0.9 m with gain 1, in 4–5 of 6 at 0.6–0.8 m, and not reliably at 0.5 m or less. With gain 2 it missed some even at 1 m.
